"""Run the offline fixture through the standalone batch runner, extractor and scorer."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New directory for reference outputs")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--sql-pilot", action="store_true")
    modes.add_argument("--real-task", action="store_true")
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--gold-directory", type=Path)
    parser.add_argument("--gold-lineage", type=Path)
    parser.add_argument("--network", help="Private Docker network containing the disposable fixture")
    parser.add_argument("--pg-host", help="Fixture service name on its private network")
    args = parser.parse_args()
    sql = args.sql_pilot or args.real_task
    if sql:
        if (not args.network or args.network in ("none", "host", "bridge", "spider-net")
                or not args.pg_host or args.pg_host in ("localhost", "jabuti-postgres")
                or not os.getenv("PGPASSWORD")):
            parser.error("SQL reference requires a dedicated fixture network, host and reader PGPASSWORD")
    elif args.network or args.pg_host:
        parser.error("network options require --sql-pilot")
    if args.real_task:
        if not all((args.bundle, args.snapshot, args.gold_directory)):
            parser.error("--real-task requires --bundle, --snapshot and --gold-directory")
        for key in ("bundle", "snapshot", "gold_directory", "gold_lineage"):
            if value := getattr(args, key):
                setattr(args, key, value.resolve(strict=True))
    elif any((args.bundle, args.snapshot, args.gold_directory, args.gold_lineage)):
        parser.error("real-task input options require --real-task")
    destination = args.directory.resolve()
    destination.mkdir(mode=0o700)
    os.chdir(destination)
    Path("logs").mkdir()
    method = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(method))
    # The standalone logger opens its files at import time.
    import run
    from get_jabuti_submission_data import postprocess
    from akoflow.pilot_fixture import scripted_provider

    fixture = method / "akoflow/pilot_images" / ("sql-fixture" if args.sql_pilot else "fixture")
    model = "fixture:sql" if args.sql_pilot else "fixture:pilot"
    manifest = str(fixture / "input/tasks.jsonl")
    task, reader, database = "local_jabuti_000", "pilot_reader", "jabuti_fixture"
    attempt = uuid4()
    reference_image = None
    if args.real_task:
        from akoflow.real_task import check_snapshot, digest, real_input_digests, script_digests, validate_snapshot
        from akoflow.sql_contract import REAL_COMMAND, REAL_DATABASE, REAL_MODEL, REAL_QUERY, REAL_READER, REAL_TASK, SNAPSHOT_ARGS
        from evaluate_local_pilot import real_score, sha256

        from spider_agent.agent.action import Bash, Terminate

        task, model, reader, database = REAL_TASK, REAL_MODEL, REAL_READER, REAL_DATABASE
        manifest = str(args.bundle / "tasks.jsonl")
        inputs = real_input_digests(Path(manifest), args.bundle / task)
        if inputs != json.loads((args.bundle / "bundle.json").read_text()):
            raise ValueError("standalone inputs differ from the staged bundle")
        snapshot = validate_snapshot(json.loads(args.snapshot.read_text()))
        if args.gold_directory.is_relative_to(args.bundle):
            raise ValueError("keep gold outside the prediction bundle")

        def verify_route(environment):
            result = environment.container.exec_run(["psql", *SNAPSHOT_ARGS], workdir="/workspace")
            if result.exit_code != 0:
                raise ValueError("standalone PostgreSQL snapshot probe failed")
            check_snapshot(result.output, snapshot)

    suffix = "reference-" + attempt.hex
    batch_args = ["run.py", "--test_path", manifest, "--model", model,
                  "--provider", "scripted", "--suffix", suffix, "--pg_only",
                  "--docker_network", args.network or "none", "--output_dir", str(destination / "output")]
    with ExitStack() as stack:
        if sql:
            batch_args.extend(["--pg_host", args.pg_host, "--pg_port", "5432"])
            original = run.Spider_Agent_Env

            def fixture_environment(*, env_config, **kwargs):
                nonlocal reference_image
                connection = env_config["init_args"]["environment"]
                connection.update(PGPASSWORD=os.environ["PGPASSWORD"], PGUSER=reader,
                                  PGDATABASE=database, PGCONNECT_TIMEOUT="5",
                                  PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=5000")
                environment = original(env_config=env_config, **kwargs)
                if args.real_task:
                    try:
                        environment.container.reload()
                        mounts = environment.container.attrs["Mounts"]
                        if len(mounts) != 1 or mounts[0]["Destination"] != "/workspace":
                            raise ValueError("standalone tool must mount only its private task workspace")
                        captured = Path(environment.mnt_dir)
                        expected_names = inputs["resource_sha256"]
                        if ({path.name for path in captured.iterdir()} != set(expected_names)
                                or any(digest(captured / name) != sha for name, sha in expected_names.items())):
                            raise ValueError("standalone workspace differs from the staged resources")
                        reference_image = environment.container.attrs["Image"]
                        verify_route(environment)
                    except Exception:
                        environment.close()
                        raise
                    post_process = environment.post_process
                    step = environment.step
                    execute_command = environment.controller.execute_command
                    provisional = scripted_provider({"model": model, "messages": []})[1]
                    provisional_command = Bash.parse_action_from_text(provisional).code
                    sql_completed = False

                    def checked_step(action):
                        if not (isinstance(action, Terminate) or
                                isinstance(action, Bash) and action.code in (provisional_command, REAL_COMMAND)):
                            raise ValueError("unexpected action in the standalone real-task script")
                        return step(action)

                    def checked_command(command):
                        nonlocal sql_completed
                        if command != REAL_COMMAND:
                            return execute_command(command)
                        if sql_completed:
                            raise ValueError("duplicate standalone SQL action")
                        response = environment.container.exec_run(["bash", "-c", command], workdir="/workspace")
                        if response.exit_code != 0:
                            raise ValueError("standalone fixed SQL command failed")
                        sql_completed = True
                        return response.output.decode("utf-8", errors="ignore").strip()

                    environment.step = checked_step
                    environment.controller.execute_command = checked_command

                    def checked_post_process():
                        if not sql_completed:
                            raise ValueError("no successful standalone SQL invocation")
                        verify_route(environment)
                        return post_process()

                    environment.post_process = checked_post_process
                return environment

            stack.enter_context(patch.object(run, "Spider_Agent_Env", fixture_environment))
        stack.enter_context(patch.object(sys, "argv", batch_args))
        stack.enter_context(patch.dict(os.environ, {"LLM_WEIGHTS_DIGEST": "scripted"}))
        stack.enter_context(patch("spider_agent.agent.agents.call_llm", scripted_provider))
        config = run.config()
        run.test(config)
    experiment = model.replace(":", "_") + "-" + suffix
    result = destination / "output" / experiment / task
    metrics = json.loads((result / "metrics.json").read_text())
    if metrics["exit_code"] != 0 or not metrics["done"]:
        raise RuntimeError("Standalone batch failed. See the reference task logs.")
    postprocess(SimpleNamespace(all_results_path=str(destination / "output"),
                                experiment_suffix=experiment, results_folder_name="submission",
                                jabuti_jsonl=manifest))
    if args.real_task:
        trajectory = json.loads((result / "spider/result.json").read_text())
        selected = trajectory["result"].removeprefix("/workspace/")
        submission = destination / "submission"
        answer = submission / f"{task}.csv"
        if (selected != "chosen.csv" or not answer.is_file() or not answer.stat().st_size
                or digest(answer) != digest(result / selected)
                or digest(answer) == digest(result / "result.csv")):
            raise ValueError("standalone extractor failed to submit the explicitly selected SQL export")
        score = real_score(submission, args.gold_directory, snapshot, args.gold_lineage)
        receipt = {
            **inputs, **script_digests(), "task_id": task, "attempt_id": str(attempt),
            "snapshot": snapshot, "image_id": reference_image, "selected_answer": selected, "answer_kind": "file",
            "prompt_sha256": sha256(trajectory["system_message"].encode()),
            "query_sha256": sha256(REAL_QUERY.encode()), "prediction_sha256": digest(answer),
            "parameters": {name: getattr(config, name) for name in
                           ("temperature", "top_p", "max_tokens", "max_steps", "max_memory_length", "plan")},
            "score": score,
        }
        (destination / "reference.json").write_text(json.dumps(receipt, indent=2) + "\n")
        return
    subprocess.run([sys.executable, "-B", str(method / "evaluate_jabuti.py"),
                    "--result_dir", "submission", "--gold_dir", str(fixture / "gold"),
                    "--jabuti_jsonl", manifest], check=True)


if __name__ == "__main__":
    main()
