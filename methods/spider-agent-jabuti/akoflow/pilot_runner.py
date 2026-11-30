"""Publish one offline Spider measurement in a fresh AkôFlow activity workspace."""

import csv
import datetime
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path

from spider_agent.agent.agents import PromptAgent
from spider_agent.agent.provenance import calculate_file_hash


from akoflow.sql_contract import REAL_MODEL, REAL_QUERY, REAL_TASK


TASK_ID = "local_jabuti_000"
MODEL = "fixture:pilot"
MODE = "scripted-pilot"
COHORT = (TASK_ID, "local_jabuti_001", "local_jabuti_002")


def _inputs(args):
    if not (args.akoflow and args.scripted_pilot):
        raise ValueError("both pilot flags are required")
    cohort = args.model == "fixture:sql-cohort"
    real = args.model == REAL_MODEL
    if args.task_id not in (COHORT if cohort else (REAL_TASK,) if real else (TASK_ID,)) or args.model not in (
            MODEL, "fixture:sql", "fixture:sql-cohort", REAL_MODEL):
        raise ValueError("this pilot accepts only its designated task and fixture model")
    if args.dry_run or args.overwriting or args.retry_failed:
        raise ValueError("the pilot requires a fresh, real activity invocation")
    if args.output_dir != f"handoff/{args.task_id}":
        raise ValueError("output must be the task's relative handoff path")
    if not args.test_path or not args.task_dir:
        raise ValueError("explicit prediction records and resources are required")

    manifest = Path(args.test_path)
    resources = Path(args.task_dir)
    if manifest.is_symlink() or not manifest.is_file():
        raise ValueError("prediction manifest must be a regular file")
    if resources.is_symlink() or not resources.is_dir() or resources.name != args.task_id:
        raise ValueError("expected an independent resource directory for the designated task")
    records = [json.loads(line) for line in manifest.read_text(encoding="utf-8").splitlines()
               if line.strip()]
    if len(records) != 1 or not isinstance(records[0], dict):
        raise ValueError("exactly one prediction record is required")
    record = records[0]
    if real:
        from akoflow.real_task import real_input_digests
        inputs = real_input_digests(manifest, resources)
        if inputs != json.loads((manifest.parent / "bundle.json").read_text()):
            raise ValueError("real-task inputs differ from the staged bundle")
        return record, resources, inputs
    allowed = {"instance_id", "question", "type", "db", "persona", "persona_description",
               "parent_id", "difficulty"}
    if record.keys() - allowed or record.get("instance_id") != args.task_id:
        raise ValueError("unexpected fields or identity in prediction manifest")
    if record.get("type") != "PostgreSQL" or not isinstance(record.get("question"), str) or not record["question"].strip():
        raise ValueError("a PostgreSQL task and question are required")
    resource_hashes = {}
    for source in resources.iterdir():
        if (source.name != "README.md"
                or source.is_symlink() or not source.is_file()):
            raise ValueError("unexpected pilot resource")
        resource_hashes[source.name] = calculate_file_hash(source)
    if not resource_hashes:
        raise ValueError("empty pilot resource bundle")
    return record, resources, {"manifest_sha256": calculate_file_hash(manifest),
                               "resource_sha256": resource_hashes}


def _write_json(path, value):
    with path.open("x", encoding="utf-8") as output:
        json.dump(value, output, indent=2, ensure_ascii=False)
        output.write("\n")


def _collect_answer(result, workspace, destination):
    """Materialize the batch extractor's selected file, empty answer or literal."""
    selected = result.removeprefix("/workspace/")
    relative = Path(selected)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("answer is outside the attempt workspace")
    source = workspace
    for part in relative.parts:
        source = source / part
        if source.is_symlink():
            raise ValueError("a symlink cannot be a submitted answer")
    if selected and source.exists():
        if not source.is_file() or source.stat().st_nlink != 1:
            raise ValueError("the selected answer must be a private regular file")
        shutil.copyfile(source, destination)
        return "file"
    with destination.open("x", encoding="utf-8", newline="") as output:
        writer = csv.writer(output)
        writer.writerows([["output"], [selected]])
    if not selected:
        return "empty"
    return "missing_file" if selected.endswith(".csv") else "literal"


def execute_scripted_pilot(args):
    try:
        record, resources, input_digests = _inputs(args)
        # Reserve this single-task activity before starting any tool. A previous
        # or concurrent invocation owns an existing handoff, including a partial one.
        handoff = Path("handoff")
        handoff.mkdir(mode=0o700)
        _measure(args, record, resources, input_digests, handoff)
    except Exception as error:
        print(f"Scripted pilot failed: {error}", file=sys.stderr)
        return 1
    return 0


def _measure(args, record, resources, input_digests, handoff):
    from akoflow.pilot_fixture import scripted_provider
    from spider_agent.envs.activity import ActivityEnvironment

    cohort = args.model == "fixture:sql-cohort"
    task_id = args.task_id
    attempt = str(uuid.uuid4())
    identity = {"task_id": task_id, "attempt_id": attempt, "mode": MODE}
    real = args.model == REAL_MODEL
    sql_pilot = cohort or real or args.model == "fixture:sql"
    if sql_pilot:
        from akoflow.sql_contract import SQL_QUERY
        identity["scenario"] = "postgresql-readonly"
        identity["query_sha256"] = hashlib.sha256((REAL_QUERY if real else SQL_QUERY).encode()).hexdigest()
    if real:
        from akoflow.real_task import script_digests, validate_snapshot
        from spider_agent.envs.pilot_shell import connection_config
        identity.update(script_digests(), snapshot=validate_snapshot(connection_config()["snapshot"]))
    started = datetime.datetime.now(datetime.timezone.utc).isoformat()
    clock = time.monotonic()
    agent = PromptAgent(model=args.model, provider="scripted", model_call=(lambda payload: scripted_provider(payload, task_id=task_id)) if cohort else scripted_provider,
                        max_steps=args.max_steps, max_memory_length=args.max_memory_length,
                        max_tokens=args.max_tokens, top_p=args.top_p, temperature=args.temperature,
                        use_plan=args.plan)
    if real:
        environment = ActivityEnvironment(record, str(resources), sql_pilot=True, real_task=True)
    elif sql_pilot:
        environment = ActivityEnvironment(record, str(resources), sql_pilot=True)
    else:
        environment = ActivityEnvironment(record, str(resources))
    try:
        if real:
            environment.check_real_snapshot(identity["snapshot"])
        agent.set_env_and_task(environment)
        done, selected = agent.run()
        trajectory = agent.get_trajectory()
        environment.post_process()
        if real:
            environment.check_real_snapshot(identity["snapshot"])
    finally:
        environment.close()

    if cohort and not environment.shell.sql_completed:
        raise ValueError("cohort prediction did not execute its SQL fixture")
    if not done:
        raise ValueError("the deterministic agent did not terminate successfully")
    if cohort:
        # Capture an attempt record before the interruption point. This log
        # never confers evaluation eligibility.
        print("COHORT_READY " + json.dumps(identity), flush=True)
        time.sleep(45 if os.getenv("JABUTI_COHORT_INTERRUPT") == "1" else 5)
    # Only the trusted controller can write here. Stage on the same filesystem as
    # the receipt, and expose all files with one rename after the tool has stopped.
    with tempfile.TemporaryDirectory(dir=handoff) as staging_root:
        staging = Path(staging_root) / "measurement"
        staging.mkdir(mode=0o700)
        answer = staging / "result.csv"
        kind = _collect_answer(selected, Path(environment.mnt_dir), answer)
        if real and (kind != "file" or selected.removeprefix("/workspace/") != "chosen.csv"
                     or answer.read_bytes() == (Path(environment.mnt_dir) / "result.csv").read_bytes()):
            raise ValueError("expected the selected SQL export to differ from the provisional answer")
        if kind == "missing_file":
            raise ValueError("the scripted agent's selected file was never produced")
        _write_json(staging / "trajectory.json", trajectory)
        ended = datetime.datetime.now(datetime.timezone.utc).isoformat()
        metrics = {
            **identity, "instance_id": task_id, "model": args.model, "provider": "scripted",
            "done": done, "finished": done, "exit_code": 0,
            "step_count": len(trajectory["trajectory"]), "max_steps": args.max_steps,
            "has_result_csv": True, "csv_sha256": calculate_file_hash(answer),
            "selected_answer": selected, "answer_kind": kind,
            "start_time": started, "end_time": ended,
            "measurement_through_collection_ms": (time.monotonic() - clock) * 1000,
            "scripted_provider_ms": agent.t_llm_ms, "selected_tool_action_ms": agent.t_db_ms,
        }
        _write_json(staging / "metrics.json", metrics)
        files = {p.name: calculate_file_hash(p) for p in staging.iterdir()}
        measure = f"pilot:attempt-{attempt}"
        prediction = f"pilot:answer-{attempt}"
        task = f"pilot:input-{input_digests['manifest_sha256']}"
        prov = {
            "prefix": {"pilot": "urn:jabuti:pilot:"},
            "activity": {measure: {"prov:startTime": started, "prov:endTime": ended,
                                   "pilot:mode": MODE, "pilot:task": task_id,
                                   "pilot:model": args.model, "pilot:provider": "scripted"}},
            "entity": {task: {"pilot:sha256": input_digests["manifest_sha256"]},
                       prediction: {"pilot:sha256": files["result.csv"]}},
            "used": {"_:input": {"prov:activity": measure, "prov:entity": task}},
            "wasGeneratedBy": {"_:answer": {"prov:activity": measure, "prov:entity": prediction}},
        }
        _write_json(staging / "task_provenance.json", prov)
        files["task_provenance.json"] = calculate_file_hash(staging / "task_provenance.json")
        _write_json(staging / "receipt.json", {
            **identity, "outcome": "completed", "files": files, **input_digests,
            "prompt_sha256": hashlib.sha256(agent.system_message.encode("utf-8")).hexdigest(),
            "selected_answer": selected, "answer_kind": kind,
            "parameters": {"temperature": args.temperature, "top_p": args.top_p,
                           "max_tokens": args.max_tokens, "max_steps": args.max_steps,
                           "max_memory_length": args.max_memory_length, "plan": args.plan},
        })
        os.rename(staging, handoff / task_id)
