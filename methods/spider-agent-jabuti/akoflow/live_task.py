"""Run one unscored, local JABUTI task in the AkôFlow-managed activity."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import signal
import tempfile
import time
from urllib.parse import urlsplit
from uuid import uuid4

from akoflow.pilot_runner import _collect_answer, _write_json
from akoflow.real_task import digest, real_input_digests, validate_snapshot
from akoflow.sql_contract import REAL_TASK
from spider_agent.agent.agents import PromptAgent
from spider_agent.envs.live_activity import LiveActivityEnvironment
from spider_agent.envs.pilot_shell import connection_config


MODEL = "qwen2.5-coder:32b"
BUNDLE = Path("/app/pilot-input")
PARAMETERS = dict(max_steps=20, max_memory_length=25, max_tokens=2500,
                  temperature=0.5, top_p=0.9, use_plan=False)


class WallTimeout(BaseException):
    """Escape provider retry loops which catch Exception."""


def timeout_handler(signum, frame):
    raise WallTimeout("Activity wall-clock limit exceeded")


def preflight_provider(payload):
    replies = (
        """Bash(code="psql -U postgres jabuti_sql -c 'SELECT 1 AS ready'")""",
        """Bash(code="psql -U postgres jabuti_sql -c 'SELECT * FROM no_such_preflight_relation'")""",
        """Bash(code="psql -U postgres jabuti_sql --csv -c 'SELECT 42 AS probe' > probe.csv")""",
        """Terminate(output="probe.csv")""",
    )
    index = sum(m["role"] == "assistant" for m in payload["messages"])
    return True, "Thought: Exercise the local tool.\nAction: " + replies[index]


def local_endpoint():
    raw = os.environ["OLLAMA_BASE_URL"].rstrip("/")
    endpoint = urlsplit(raw)
    if (endpoint.scheme != "http" or endpoint.hostname not in
            ("host.docker.internal", "localhost", "127.0.0.1", "::1")
            or endpoint.username or endpoint.password or endpoint.path not in ("", "/v1")
            or endpoint.query or endpoint.fragment):
        raise ValueError("Expected a local Ollama endpoint")
    return raw


def run(preflight):
    attempt = str(uuid4())
    handoff = Path("handoff")
    handoff.mkdir(mode=0o700)
    mode = "deterministic-preflight" if preflight else "local-live-unscored"
    identity = {"task_id": REAL_TASK, "attempt_id": attempt, "mode": mode,
                "model": "fixture:live-preflight" if preflight else MODEL,
                "provider": "scripted" if preflight else "ollama"}
    print("START", json.dumps(identity), flush=True)
    started = datetime.now(timezone.utc).isoformat()
    clock = time.monotonic()
    limit = int(os.getenv("JABUTI_WALL_SECONDS", "1800"))
    if limit <= 0:
        raise ValueError("Expected positive activity wall-clock limit")
    agent = None
    env = None
    snapshot_checks = []
    selected = None
    outcome = "infrastructure_failure"
    error = None
    answer_kind = None
    with tempfile.TemporaryDirectory(dir=handoff) as temp:
        stage = Path(temp) / "measurement"
        stage.mkdir()
        signal.signal(signal.SIGALRM, timeout_handler)
        signal.alarm(limit)
        try:
            manifest = BUNDLE / "tasks.jsonl"
            resources = BUNDLE / REAL_TASK
            inputs = real_input_digests(manifest, resources)
            if inputs != json.loads((BUNDLE / "bundle.json").read_text()):
                raise ValueError("Input resources differ from the frozen bundle")
            record = json.loads(manifest.read_text())
            snapshot = validate_snapshot(connection_config()["snapshot"])
            identity.update(inputs, snapshot=snapshot, parameters=PARAMETERS, wall_seconds=limit)
            if preflight:
                options = dict(model_call=preflight_provider)
            else:
                url = local_endpoint()
                model_digest = os.environ["JABUTI_MODEL_DIGEST"].removeprefix("sha256:")
                if not re.fullmatch("[0-9a-f]{64}", model_digest):
                    raise ValueError("Expected a full Ollama model manifest digest")
                identity.update(model_digest=model_digest, endpoint=url)
                options = dict(base_url=url, api_key="ollama")
            agent = PromptAgent(model=identity["model"], provider=identity["provider"],
                                **PARAMETERS, **options)
            env = LiveActivityEnvironment(record, str(resources))
            if real_input_digests(manifest, resources) != inputs or {
                f.name: digest(f) for f in Path(env.mnt_dir).iterdir()
            } != inputs["resource_sha256"]:
                raise ValueError("Tool inputs differ from the frozen bundle")
            env.check_real_snapshot(snapshot)
            snapshot_checks.append("before")
            agent.set_env_and_task(env)
            identity["prompt_sha256"] = hashlib.sha256(agent.system_message.encode()).hexdigest()
            done, selected = agent.run()
            env.check_real_snapshot(snapshot)
            snapshot_checks.append("after")
            if not done:
                outcome = "agent_unfinished"
            else:
                env.post_process()
                answer_kind = _collect_answer(selected, Path(env.mnt_dir), stage / "result.csv")
                if preflight and (answer_kind != "file" or (stage / "result.csv").read_bytes()
                                  != b"probe\n42\n"):
                    raise ValueError("Preflight file selection or SQL recovery failed")
                outcome = "completed" if answer_kind in ("file", "literal") else "agent_invalid_answer"
        except WallTimeout as exc:
            outcome = "activity_timeout"
            error = str(exc)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            logging.exception("Live activity failed")
        finally:
            signal.alarm(0)
            if env is not None:
                env.close()

        finished = datetime.now(timezone.utc).isoformat()
        metrics = dict(identity, outcome=outcome, error=error, started_at=started,
                       finished_at=finished, elapsed_seconds=time.monotonic() - clock,
                       selected_answer=selected, answer_kind=answer_kind,
                       snapshot_checks=snapshot_checks)
        if agent is not None and agent.system_message:
            trajectory = agent.get_trajectory()
            _write_json(stage / "trajectory.json", trajectory)
            metrics.update(steps=len(trajectory["trajectory"]), t_llm_ms=agent.t_llm_ms,
                           t_tool_actions_ms=agent.t_db_ms, prompt_tokens=agent.tokens_prompt,
                           completion_tokens=agent.tokens_completion, total_tokens=agent.tokens_total)
        if env is not None:
            _write_json(stage / "sql_history.json", env.shell.sql_history)
        _write_json(stage / "metrics.json", metrics)
        receipt = dict(metrics, files={f.name: digest(f) for f in stage.iterdir()})
        _write_json(stage / ("receipt.json" if outcome == "completed" else "failure.json"), receipt)
        stage.rename(handoff / REAL_TASK)
    print("FINISHED", json.dumps(dict(attempt_id=attempt, outcome=outcome, error=error)), flush=True)
    return 0 if outcome == "completed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preflight", action="store_true")
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(run(parser.parse_args().preflight))
