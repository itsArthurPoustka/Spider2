"""Multi-task benchmark staging, validation, and isolated task runner for JABUTI-SQL."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import tempfile
import time
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from akoflow.generate_akoflow_workflow import filter_tasks, load_jabuti_tasks
from akoflow.pilot_runner import _collect_answer, _write_json
from spider_agent.agent.agents import PromptAgent
from spider_agent.agent.decoding_config import (
    DEFAULT_MAX_TOKENS,
    DEFAULT_MAX_TOKENS_PARAM,
    DEFAULT_TEMPERATURE,
    DEFAULT_TOP_P,
    VALID_MAX_TOKENS_PARAMS,
    parse_optional_max_tokens,
    parse_optional_temperature,
    parse_optional_top_p,
    validate_max_tokens_param,
)
from spider_agent.agent.models import ProviderInfraError
from spider_agent.envs.live_activity import LiveActivityEnvironment
from spider_agent.envs.pilot_shell import connection_config


SCHEMA_VERSION = "jabuti-benchmark-v1"
REAL_DATABASE = "jabuti_sql"
REAL_READER = "pilot_reader"
REAL_RESOURCES = frozenset({"README.md", "ddl.sql", "dicionario_dados_Jabuti.pdf"})
PREDICTION_FIELDS = frozenset({
    "instance_id",
    "question",
    "type",
    "db",
    "persona",
    "persona_description",
    "parent_id",
    "difficulty",
})

BENCHMARK_SNAPSHOT_QUERY = r"""SELECT
  current_database(),
  current_user,
  current_setting('server_version_num'),
  encode(sha256(convert_to(
    (SELECT string_agg(relname::text || ':' || relkind::text, E'\n' ORDER BY relname)
     FROM pg_class
     WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r','v','m','p'))
    || E'\n' ||
    (SELECT count(*) FROM public.mantenedora)::text || ':' ||
    (SELECT count(*) FROM public.instituicao)::text || ':' ||
    (SELECT count(*) FROM public.leitos)::text || ':' ||
    (SELECT count(*) FROM public.municipio)::text || ':' ||
    (SELECT EXISTS(SELECT 1 FROM public.instituicao_estoca_produto LIMIT 1))::text,
    'UTF8')), 'hex'),
  NOT (
    (SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
     FROM pg_roles WHERE rolname = current_user)
    OR EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON m.member = r.oid WHERE r.rolname = current_user)
    OR has_database_privilege(current_database(), 'CREATE,TEMP')
    OR has_schema_privilege('public', 'CREATE')
    OR EXISTS (
      SELECT 1 FROM pg_class
      WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r','v','m','p')
        AND (NOT has_table_privilege(current_user, oid, 'SELECT')
             OR has_table_privilege(current_user, oid, 'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'))
    )
  )"""

BENCHMARK_SNAPSHOT_ARGS = (
    "-X", "-w", "-At", "-F", "|", "-v", "ON_ERROR_STOP=1",
    "-U", REAL_READER, "-d", REAL_DATABASE, "-c", BENCHMARK_SNAPSHOT_QUERY,
)

CLOUD_PROVIDERS = frozenset({
    "groq", "openai", "openai_compatible", "openrouter", "together", "deepseek", "gemini",
})
LOCAL_HOSTS = frozenset({"host.docker.internal", "localhost", "127.0.0.1", "::1"})
DEFAULT_PROVIDER_BASE_URLS = {
    "groq": "https://api.groq.com/openai/v1",
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "together": "https://api.together.xyz/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
}
PROVIDER_API_KEY_ENVS = {
    "groq": ("GROQ_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY", "OPENAI_API_KEY"),
    "together": ("TOGETHER_API_KEY",),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "openai_compatible": ("LLM_API_KEY", "OPENAI_API_KEY"),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
}
SNAPSHOT_FIELDS = frozenset({
    "pair_id",
    "archive_sha256",
    "source_revision",
    "restore_profile",
    "restore_log_sha256",
    "cluster_id",
    "server_version_num",
    "schema_fingerprint",
})


class WallTimeout(BaseException):
    """Escape provider retry loops which catch Exception."""


def _timeout_handler(signum, frame):
    raise WallTimeout("Activity wall-clock limit exceeded")


def digest(path: Path) -> str:
    """Return lowercase hex SHA-256 of a regular file."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate_benchmark_snapshot(snapshot: dict) -> dict:
    """Validate restore attestation fields for the full multi-task benchmark."""
    if not isinstance(snapshot, dict) or snapshot.keys() != SNAPSHOT_FIELDS:
        raise ValueError("invalid benchmark restore attestation inventory")
    if any(not isinstance(value, str) or not value.strip() for value in snapshot.values()):
        raise ValueError("empty benchmark restore attestation field")
    if UUID(snapshot["pair_id"]).version != 4:
        raise ValueError("expected a UUIDv4 pair_id")
    for field in ("archive_sha256", "restore_log_sha256", "schema_fingerprint"):
        if not re.fullmatch(r"[0-9a-f]{64}", snapshot[field]):
            raise ValueError(f"invalid attested digest for {field}")
    if snapshot["restore_profile"] not in ("core14", "full15"):
        raise ValueError("restore_profile must be 'core14' or 'full15'")
    for field in ("cluster_id", "server_version_num"):
        if not snapshot[field].isascii() or not snapshot[field].isdecimal():
            raise ValueError(f"invalid attested {field}")
    return snapshot


def check_benchmark_snapshot(observation: bytes, snapshot: dict) -> None:
    """Compare live psql snapshot observation against attested benchmark snapshot."""
    expected = "|".join((
        REAL_DATABASE,
        REAL_READER,
        snapshot["server_version_num"],
        snapshot["schema_fingerprint"],
        "t",
    ))
    if observation.decode("utf-8").strip() != expected:
        raise ValueError(
            "PostgreSQL route, role, version, schema fingerprint or privileges differs from the attestation"
        )


def task_input_digests(manifest: Path, resources: Path, task_id: str) -> dict:
    """Validate one staged task manifest and resource directory without gold_sql."""
    if (manifest.is_symlink() or not manifest.is_file()
            or resources.is_symlink() or not resources.is_dir() or resources.name != task_id):
        raise ValueError("expected regular task manifest and task-named resource directory")
    lines = [line for line in manifest.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(lines) != 1:
        raise ValueError("expected exactly one task manifest record")
    record = json.loads(lines[0])
    if not isinstance(record, dict):
        raise ValueError("invalid task manifest record")
    if ("gold_sql" in record or record.keys() - PREDICTION_FIELDS
            or record.get("instance_id") != task_id
            or record.get("db") != REAL_DATABASE
            or record.get("type") != "PostgreSQL"
            or not isinstance(record.get("question"), str)
            or not record["question"].strip()):
        raise ValueError("invalid benchmark prediction record")

    manifest_in_resources = manifest.resolve() == (resources / "tasks.jsonl").resolve()
    entries = [
        entry for entry in resources.iterdir()
        if not (manifest_in_resources and entry.name == "tasks.jsonl")
    ]
    if ({entry.name for entry in entries} != REAL_RESOURCES
            or any(entry.is_symlink() or not entry.is_file() for entry in entries)):
        raise ValueError("invalid benchmark task resource inventory")
    return {
        "manifest_sha256": digest(manifest),
        "resource_sha256": {
            entry.name: digest(entry) for entry in sorted(entries, key=lambda p: p.name)
        },
    }


def stage_benchmark(
    source_jsonl: Path,
    dictionary_pdf: Path,
    output_dir: Path,
    instances: str = "all",
) -> dict:
    """Stage sanitized task inputs (no gold_sql) and write roster.json."""
    source_jsonl = Path(source_jsonl)
    dictionary_pdf = Path(dictionary_pdf)
    output_dir = Path(output_dir)
    if output_dir.exists():
        raise ValueError(f"Staging directory already exists: {output_dir}")
    if source_jsonl.is_symlink() or not source_jsonl.is_file():
        raise ValueError(f"Expected regular source JSONL file: {source_jsonl}")
    if dictionary_pdf.is_symlink() or not dictionary_pdf.is_file():
        raise ValueError(f"Expected regular dictionary PDF file: {dictionary_pdf}")

    all_tasks = load_jabuti_tasks(str(source_jsonl))
    selected = filter_tasks(all_tasks, instances)
    output_dir.mkdir(parents=True)

    task_ids = []
    bundles = {}
    for task in selected:
        task_id = str(task.get("instance_id") or task.get("id"))
        task_dir = output_dir / task_id
        task_dir.mkdir()
        safe = {key: value for key, value in task.items() if key in PREDICTION_FIELDS}
        manifest = task_dir / "tasks.jsonl"
        manifest.write_text(
            json.dumps(safe, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        for name in sorted(REAL_RESOURCES):
            src = dictionary_pdf if name == "dicionario_dados_Jabuti.pdf" else source_jsonl.parent / task_id / name
            if src.is_symlink() or not src.is_file():
                raise ValueError(f"Missing regular task resource: {src}")
            shutil.copyfile(src, task_dir / name)
        bundles[task_id] = task_input_digests(manifest, task_dir, task_id)
        task_ids.append(task_id)

    roster = {
        "schema_version": SCHEMA_VERSION,
        "tasks": task_ids,
        "bundles": bundles,
    }
    _write_json(output_dir / "roster.json", roster)
    return roster


def validate_endpoint(base_url: str, provider: str) -> str:
    """Validate LLM endpoint URL: https:// for cloud, http:// only for local hosts."""
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("LLM endpoint URL must be a non-empty string")
    raw = base_url.strip().rstrip("/")
    parsed = urlsplit(raw)
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("LLM endpoint URL must not include credentials, query, or fragment")
    hostname = parsed.hostname
    if not hostname or any(ch.isspace() for ch in hostname):
        raise ValueError("LLM endpoint URL must include a valid hostname")
    if parsed.scheme == "http":
        if hostname not in LOCAL_HOSTS:
            raise ValueError("http:// endpoints are restricted to local hosts")
    elif parsed.scheme == "https":
        if provider not in CLOUD_PROVIDERS and provider != "ollama":
            raise ValueError(f"Unsupported provider for https:// endpoint: {provider}")
    else:
        raise ValueError(f"Unsupported LLM endpoint scheme: {parsed.scheme}")
    return raw


def _resolve_model_name(model: str, provider: str) -> str:
    if "/" not in model:
        return model
    prefix, rest = model.split("/", 1)
    p = prefix.lower()
    prov = (provider or "").lower()
    if p == prov or (prov == "ollama" and p in ("ollama", "local", "vllm")):
        return rest
    return model


def _resolve_provider_config(provider: str, model: str, base_url: str | None, cfg: dict) -> dict:
    if provider == "scripted-sql":
        return {"mode": "benchmark-scripted", "resolved_model": model, "endpoint": None, "api_key": None}
    if provider == "ollama":
        raw_url = base_url or cfg.get("llm_base_url") or os.environ.get("OLLAMA_BASE_URL") or os.environ.get("OLLAMA_HOST") or "http://host.docker.internal:11434/v1"
        endpoint = validate_endpoint(raw_url, provider)
        return {
            "mode": "benchmark-live",
            "resolved_model": _resolve_model_name(model, provider),
            "endpoint": endpoint,
            "api_key": cfg.get("llm_api_key") or "ollama",
        }
    if provider in CLOUD_PROVIDERS:
        raw_url = base_url or cfg.get("llm_base_url") or DEFAULT_PROVIDER_BASE_URLS.get(provider)
        if not raw_url:
            raise ProviderInfraError(f"Missing base_url for provider {provider}")
        endpoint = validate_endpoint(raw_url, provider)
        api_key = cfg.get("llm_api_key")
        if not api_key:
            for env_name in PROVIDER_API_KEY_ENVS.get(provider, ()):
                api_key = os.environ.get(env_name)
                if api_key:
                    break
        if not api_key:
            raise ProviderInfraError(f"Missing API key for cloud provider {provider}")
        return {
            "mode": "benchmark-live",
            "resolved_model": _resolve_model_name(model, provider),
            "endpoint": endpoint,
            "api_key": api_key,
        }
    raise ValueError(f"Unsupported benchmark provider: {provider}")


def scripted_sql_provider(payload: dict, *, task_id: str | None = None):
    """Deterministic 3-step read-only SQL provider for multi-task parity and concurrency tests."""
    index = sum(message["role"] == "assistant" for message in payload["messages"])
    if index == 1:
        delay_raw = os.environ.get("JABUTI_SCRIPTED_DELAY_S")
        if delay_raw:
            delay = float(delay_raw)
            if delay < 0:
                raise ValueError("JABUTI_SCRIPTED_DELAY_S must be non-negative")
            if delay > 0:
                time.sleep(delay)

    tid = task_id or "unknown_task"
    if tid in ("local_jabuti_000", "local_jabuti_001", "local_jabuti_002"):
        query = (
            "SELECT tipo_de_gestao, COUNT(*) AS total_instituicoes "
            "FROM public.instituicao "
            "WHERE motivo_da_desabilitacao IS NULL "
            "GROUP BY tipo_de_gestao "
            "ORDER BY total_instituicoes DESC, tipo_de_gestao ASC NULLS LAST"
        )
    elif tid in ("local_jabuti_003", "local_jabuti_004", "local_jabuti_005"):
        query = (
            "SELECT mantenedora_id, SUM(preco_total) AS total_gasto, COUNT(*) AS numero_compras "
            "FROM public.mantenedora_compra_produto "
            "WHERE data_de_compra BETWEEN '2025-01-01' AND '2025-12-31' AND preco_total IS NOT NULL "
            "GROUP BY mantenedora_id "
            "ORDER BY total_gasto DESC, mantenedora_id ASC LIMIT 50"
        )
    else:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", tid):
            raise ValueError(f"Invalid scripted task_id: {tid}")
        query = (
            f"SELECT current_database() AS db, '{tid}' AS task_id, "
            "COUNT(*) AS n_instituicoes FROM public.instituicao"
        )

    psql_cmd = f'psql -U postgres jabuti_sql -c "COPY ({query}) TO STDOUT WITH CSV HEADER" > chosen.csv'
    escaped_psql_cmd = psql_cmd.replace('"', '\\"')
    replies = (
        'Thought: Write provisional placeholder table.\nAction: Bash(code="printf \'status\\nprovisional\\n\' > result.csv")',
        f'Thought: Run deterministic read-only query.\nAction: Bash(code="{escaped_psql_cmd}")',
        'Thought: Submit chosen CSV result.\nAction: Terminate(output="chosen.csv")',
    )
    if index >= len(replies):
        raise RuntimeError("Unexpected extra model request in scripted-sql provider")
    return True, replies[index]


def _stage_clean_resources(task_dir: Path, dest_parent: Path, task_id: str) -> Path:
    res_dir = dest_parent / task_id
    res_dir.mkdir(mode=0o700)
    for name in sorted(REAL_RESOURCES):
        src = task_dir / name
        if src.is_symlink() or not src.is_file():
            raise ValueError(f"Missing regular task resource: {src}")
        shutil.copyfile(src, res_dir / name)
    return res_dir


def run_benchmark_task(
    *,
    task_id: str,
    model: str,
    provider: str,
    base_url: str | None = None,
    bundle_dir: Path = Path("/app/benchmark-input"),
    max_steps: int = 20,
    max_tokens: int | None = DEFAULT_MAX_TOKENS,
    temperature: float | None = DEFAULT_TEMPERATURE,
    top_p: float | None = DEFAULT_TOP_P,
    max_tokens_param: str = DEFAULT_MAX_TOKENS_PARAM,
    max_memory_length: int = 25,
    wall_seconds: int = 600,
    statement_timeout_ms: int = 30000,
    psql_timeout_s: int = 45,
    handoff_dir: Path | None = None,
) -> int:
    """Execute one benchmark task with full snapshot attestation and outcome separation."""
    temperature = parse_optional_temperature(temperature)
    top_p = parse_optional_top_p(top_p)
    max_tokens = parse_optional_max_tokens(max_tokens)
    max_tokens_param = validate_max_tokens_param(max_tokens_param)
    if wall_seconds <= 0:
        raise ValueError("Expected positive wall_seconds")
    if psql_timeout_s <= 0:
        raise ValueError("Expected positive psql_timeout_s")
    effective_psql_timeout_s = (
        max(psql_timeout_s, ((statement_timeout_ms + 999) // 1000) + 15)
        if statement_timeout_ms > 0
        else psql_timeout_s
    )
    handoff = Path("handoff") if handoff_dir is None else Path(handoff_dir)
    handoff.mkdir(mode=0o700)

    attempt = str(uuid4())
    started = datetime.now(timezone.utc).isoformat()
    clock = time.monotonic()

    parameters = {
        "max_steps": max_steps,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "top_p": top_p,
        "max_tokens_param": max_tokens_param,
        "max_memory_length": max_memory_length,
        "wall_seconds": wall_seconds,
        "statement_timeout_ms": statement_timeout_ms,
        "psql_timeout_s": effective_psql_timeout_s,
    }
    mode = "benchmark-scripted" if provider == "scripted-sql" else "benchmark-live"
    resolved_model = _resolve_model_name(model, provider) if provider != "scripted-sql" else model

    print("START", json.dumps({"task_id": task_id, "attempt_id": attempt, "mode": mode, "model": model, "provider": provider}), flush=True)

    agent = None
    env = None
    snapshot = None
    snapshot_checks = []
    inputs_before = None
    prompt_sha256 = None
    done = False
    selected = None
    answer_kind = None
    outcome = "infrastructure_failure"
    failure_reason = None
    trajectory = None

    with tempfile.TemporaryDirectory(dir=handoff) as temp:
        stage = Path(temp) / "measurement"
        stage.mkdir(mode=0o700)
        signal.signal(signal.SIGALRM, _timeout_handler)
        signal.alarm(wall_seconds)
        try:
            roster_path = Path(bundle_dir) / "roster.json"
            if roster_path.is_symlink() or not roster_path.is_file():
                raise ValueError(f"Missing regular benchmark roster: {roster_path}")
            roster = json.loads(roster_path.read_text(encoding="utf-8"))
            if (roster.get("schema_version") != SCHEMA_VERSION
                    or task_id not in roster.get("tasks", [])
                    or task_id not in roster.get("bundles", {})):
                raise ValueError(f"Task {task_id} is not present in benchmark roster")
            expected_inputs = roster["bundles"][task_id]

            task_dir = Path(bundle_dir) / task_id
            manifest = task_dir / "tasks.jsonl"
            inputs_before = task_input_digests(manifest, task_dir, task_id)
            if inputs_before != expected_inputs:
                raise ValueError("Task inputs differ from benchmark roster before staging")
            record = json.loads(manifest.read_text(encoding="utf-8"))

            cfg = connection_config()
            snapshot = validate_benchmark_snapshot(cfg["snapshot"])
            provider_cfg = _resolve_provider_config(provider, model, base_url, cfg)
            mode = provider_cfg["mode"]
            resolved_model = provider_cfg["resolved_model"]

            if provider == "scripted-sql":
                agent = PromptAgent(
                    model=model,
                    provider="scripted",
                    model_call=lambda payload: scripted_sql_provider(payload, task_id=task_id),
                    max_steps=max_steps,
                    max_memory_length=max_memory_length,
                    max_tokens=max_tokens,
                    top_p=top_p,
                    temperature=temperature,
                    max_tokens_param=max_tokens_param,
                    use_plan=False,
                )
            else:
                agent = PromptAgent(
                    model=model,
                    provider=provider,
                    base_url=provider_cfg["endpoint"],
                    api_key=provider_cfg["api_key"],
                    max_steps=max_steps,
                    max_memory_length=max_memory_length,
                    max_tokens=max_tokens,
                    top_p=top_p,
                    temperature=temperature,
                    max_tokens_param=max_tokens_param,
                    use_plan=False,
                )

            with tempfile.TemporaryDirectory() as resource_stage:
                clean_res = _stage_clean_resources(task_dir, Path(resource_stage), task_id)
                env = LiveActivityEnvironment(
                    record,
                    str(clean_res),
                    psql_timeout_s=effective_psql_timeout_s,
                    statement_timeout_ms=statement_timeout_ms,
                    allow_any_task=True,
                )

            if task_input_digests(manifest, task_dir, task_id) != inputs_before or {
                f.name: digest(f) for f in Path(env.mnt_dir).iterdir()
            } != inputs_before["resource_sha256"]:
                raise ValueError("Staged tool inputs differ from benchmark roster")

            env.check_benchmark_snapshot(snapshot)
            snapshot_checks.append("before")

            agent.set_env_and_task(env)
            prompt_sha256 = hashlib.sha256(agent.system_message.encode("utf-8")).hexdigest()
            done, selected = agent.run()
            trajectory = agent.get_trajectory()

            env.check_benchmark_snapshot(snapshot)
            snapshot_checks.append("after")

            if not done:
                outcome = "benchmark_failure"
                failure_reason = "repeated_action" if selected == "ERROR: Repeated action" else "max_steps_or_unfinished"
                (stage / "result.csv").write_text("output\n\n", encoding="utf-8")
                answer_kind = "unfinished"
            else:
                env.post_process()
                try:
                    answer_kind = _collect_answer(selected, Path(env.mnt_dir), stage / "result.csv")
                except ValueError as exc:
                    outcome = "benchmark_failure"
                    failure_reason = f"invalid_answer_path:{exc}"
                    (stage / "result.csv").write_text("output\n\n", encoding="utf-8")
                    answer_kind = "empty"
                else:
                    if answer_kind in ("file", "literal"):
                        outcome = "completed"
                        failure_reason = None
                    else:
                        outcome = "benchmark_failure"
                        failure_reason = "missing_file" if answer_kind == "missing_file" else "empty_answer"
        except (ProviderInfraError, WallTimeout, Exception) as exc:
            outcome = "infrastructure_failure"
            failure_reason = f"{type(exc).__name__}: {exc}"
            logging.exception("Benchmark task infrastructure failure")
        finally:
            signal.alarm(0)
            if env is not None:
                env.close()

        ended = datetime.now(timezone.utc).isoformat()
        elapsed_seconds = time.monotonic() - clock
        exit_code = 0 if outcome in ("completed", "benchmark_failure") else 1

        if trajectory is None and agent is not None and agent.system_message:
            trajectory = agent.get_trajectory()
        if trajectory is not None:
            _write_json(stage / "trajectory.json", trajectory)
        if env is not None:
            _write_json(stage / "sql_history.json", env.shell.sql_history)

        result_csv = stage / "result.csv"
        has_result_csv = result_csv.is_file()
        csv_sha256 = digest(result_csv) if has_result_csv else None
        if provider != "scripted-sql" and agent is not None:
            meta = getattr(agent, "last_llm_meta", None)
            if isinstance(meta, dict) and meta.get("model"):
                resolved_model = str(meta["model"])

        metrics = {
            "task_id": task_id,
            "instance_id": task_id,
            "attempt_id": attempt,
            "schema_version": SCHEMA_VERSION,
            "mode": mode,
            "model": model,
            "resolved_model": resolved_model,
            "provider": provider,
            "outcome": outcome,
            "failure_reason": failure_reason,
            "done": done,
            "finished": done,
            "exit_code": exit_code,
            "step_count": len(trajectory["trajectory"]) if trajectory is not None else 0,
            "max_steps": max_steps,
            "has_result_csv": has_result_csv,
            "csv_sha256": csv_sha256,
            "selected_answer": selected,
            "answer_kind": answer_kind,
            "start_time": started,
            "end_time": ended,
            "elapsed_seconds": elapsed_seconds,
            "t_llm_ms": getattr(agent, "t_llm_ms", 0.0) if agent is not None else 0.0,
            "t_tool_actions_ms": getattr(agent, "t_db_ms", 0.0) if agent is not None else 0.0,
            "prompt_tokens": getattr(agent, "tokens_prompt", 0) if agent is not None else 0,
            "completion_tokens": getattr(agent, "tokens_completion", 0) if agent is not None else 0,
            "total_tokens": getattr(agent, "tokens_total", 0) if agent is not None else 0,
            "llm_retries": getattr(agent, "llm_retries", 0) if agent is not None else 0,
            "snapshot": snapshot,
            "snapshot_checks": snapshot_checks,
        }
        _write_json(stage / "metrics.json", metrics)

        if outcome in ("completed", "benchmark_failure"):
            manifest_sha256 = inputs_before["manifest_sha256"]
            activity_id = f"jabuti:attempt-{attempt}"
            input_id = f"jabuti:input-{manifest_sha256}"
            answer_id = f"jabuti:answer-{attempt}"
            prov = {
                "prefix": {"jabuti": "urn:jabuti:benchmark:"},
                "activity": {
                    activity_id: {
                        "prov:startTime": started,
                        "prov:endTime": ended,
                        "jabuti:mode": mode,
                        "jabuti:task": task_id,
                        "jabuti:model": model,
                        "jabuti:provider": provider,
                        "jabuti:temperature": temperature,
                        "jabuti:top_p": top_p,
                        "jabuti:max_tokens": max_tokens,
                        "jabuti:max_tokens_param": max_tokens_param,
                    }
                },
                "entity": {
                    input_id: {"jabuti:sha256": manifest_sha256},
                    answer_id: {"jabuti:sha256": csv_sha256},
                },
                "used": {"_:input": {"prov:activity": activity_id, "prov:entity": input_id}},
                "wasGeneratedBy": {"_:answer": {"prov:activity": activity_id, "prov:entity": answer_id}},
            }
            _write_json(stage / "task_provenance.json", prov)

            artifact_names = (
                "result.csv",
                "metrics.json",
                "trajectory.json",
                "sql_history.json",
                "task_provenance.json",
            )
            files = {name: digest(stage / name) for name in artifact_names}
            receipt = {
                "schema_version": SCHEMA_VERSION,
                "task_id": task_id,
                "attempt_id": attempt,
                "mode": mode,
                "model": model,
                "resolved_model": resolved_model,
                "provider": provider,
                "outcome": outcome,
                "failure_reason": failure_reason,
                "selected_answer": selected,
                "answer_kind": answer_kind,
                "manifest_sha256": manifest_sha256,
                "resource_sha256": inputs_before["resource_sha256"],
                "prompt_sha256": prompt_sha256,
                "snapshot": snapshot,
                "snapshot_checks": snapshot_checks,
                "parameters": parameters,
                "files": files,
            }
            _write_json(stage / "receipt.json", receipt)
        else:
            failure_payload = dict(metrics, parameters=parameters, prompt_sha256=prompt_sha256)
            if inputs_before is not None:
                failure_payload.update(inputs_before)
            _write_json(stage / "failure.json", failure_payload)

        stage.rename(handoff / task_id)

    print("FINISHED", json.dumps({"attempt_id": attempt, "outcome": outcome, "failure_reason": failure_reason}), flush=True)
    return exit_code


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "stage":
        parser = argparse.ArgumentParser(prog="akoflow.benchmark_task stage", description="Stage sanitized benchmark inputs")
        parser.add_argument("source_jsonl", type=Path)
        parser.add_argument("dictionary_pdf", type=Path)
        parser.add_argument("output_dir", type=Path)
        parser.add_argument("--instances", default="all")
        args = parser.parse_args(argv[1:])
        roster = stage_benchmark(args.source_jsonl, args.dictionary_pdf, args.output_dir, instances=args.instances)
        print(json.dumps(roster, sort_keys=True))
        return 0

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task_id", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--provider", required=True)
    parser.add_argument("--base_url", default=None)
    parser.add_argument("--bundle_dir", type=Path, default=Path("/app/benchmark-input"))
    parser.add_argument("--max_steps", type=int, default=20)
    parser.add_argument("--max_tokens", type=parse_optional_max_tokens, default=DEFAULT_MAX_TOKENS)
    parser.add_argument("--temperature", type=parse_optional_temperature, default=DEFAULT_TEMPERATURE)
    parser.add_argument("--top_p", type=parse_optional_top_p, default=DEFAULT_TOP_P)
    parser.add_argument(
        "--max_tokens_param",
        type=validate_max_tokens_param,
        choices=sorted(VALID_MAX_TOKENS_PARAMS),
        default=DEFAULT_MAX_TOKENS_PARAM,
    )
    parser.add_argument("--max_memory_length", type=int, default=25)
    parser.add_argument("--wall_seconds", type=int, default=600)
    parser.add_argument("--statement_timeout_ms", type=int, default=30000)
    parser.add_argument("--psql_timeout_s", type=int, default=45)
    args = parser.parse_args(argv)

    return run_benchmark_task(
        task_id=args.task_id,
        model=args.model,
        provider=args.provider,
        base_url=args.base_url,
        bundle_dir=args.bundle_dir,
        max_steps=args.max_steps,
        max_tokens=args.max_tokens,
        temperature=args.temperature,
        top_p=args.top_p,
        max_tokens_param=args.max_tokens_param,
        max_memory_length=args.max_memory_length,
        wall_seconds=args.wall_seconds,
        statement_timeout_ms=args.statement_timeout_ms,
        psql_timeout_s=args.psql_timeout_s,
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
