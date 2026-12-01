#!/usr/bin/env python3
"""Top-level one-command AkôFlow benchmark runner for JABUTI-SQL."""
from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple
import uuid

METHOD_DIR = Path(__file__).resolve().parent
REPO_ROOT = METHOD_DIR.parent.parent
if str(METHOD_DIR) not in sys.path:
    sys.path.insert(0, str(METHOD_DIR))

from akoflow import benchmark_task, generate_akoflow_workflow, submit_benchmark
from akoflow.operator import probes, restore
from provenance.ingest_provenance_sqlite import ingest_run
from spider_agent.agent.decoding_config import (
    DecodingConfig,
    UNSET,
    VALID_MAX_TOKENS_PARAMS,
    format_cli_optional_value,
    resolve_decoding_config,
)


DEFAULT_DAEMON = "akoflow-desktop-akoflow-1"
DEFAULT_NAMESPACE = "escience-jabuti"
DEFAULT_JABUTI_JSONL = METHOD_DIR / "examples" / "jabuti.jsonl"
STOCK_RELATIONS = ("instituicao_estoca_produto", "mv_estoque_mais_recente")
NON_SECRET_OPERATOR_FILES = (
    "restore.json",
    "scope.json",
    "snapshot.json",
    "probes.log",
    "concurrency-probe.json",
)
TOP_LEVEL_BUILD_CONTEXT_EXCLUDES = frozenset({
    "configs",
    "output",
    "logs",
})
BUILD_CONTEXT_EXCLUDES = frozenset({
    "__pycache__",
    ".git",
    ".pytest_cache",
    ".mypy_cache",
    "benchmark-input",
    ".DS_Store",
})
DB_STATE_SCHEMA_VERSION = "jabuti-db-state-v1"
DECODING_PROVENANCE_SCHEMA_VERSION = "jabuti-decoding-provenance-v1"


@dataclass(frozen=True)
class ValidatedPlan:
    tasks: List[Dict[str, Any]]
    task_ids: List[str]
    stock_task_ids: List[str]
    provider: str
    model: str
    profile: str
    api_key_env: Optional[str]
    base_url: Optional[str]
    statement_timeout_ms: int
    psql_timeout_s: int
    deadline: int
    concurrency: int
    output_dir: Path
    prediction_image: Optional[str]
    evaluation_image: Optional[str]
    reuse_db_state: Optional[Dict[str, Any]]
    reuse_db_path: Optional[Path]
    decoding_config: DecodingConfig
    decoding_sources: Dict[str, str]
    model_config_path: Optional[Path]


def is_stock_task(task: Mapping[str, Any]) -> bool:
    """Return True if task's gold_sql references stock tables absent in core14."""
    gold_sql = str(task.get("gold_sql") or "").lower()
    return any(rel in gold_sql for rel in STOCK_RELATIONS)


def resolve_api_key_env(
    provider: str,
    api_key_env: Optional[str] = None,
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Resolve and validate the host environment variable holding the LLM API key."""
    env_map = os.environ if environ is None else environ

    if provider == "scripted-sql":
        if api_key_env is not None:
            raise ValueError("--api-key-env cannot be used with provider 'scripted-sql'")
        return None

    if provider == "ollama":
        if api_key_env is None:
            return None
        restore.resolve_llm_api_key(api_key_env, environ=env_map)
        return api_key_env

    if provider in benchmark_task.CLOUD_PROVIDERS:
        if api_key_env is not None:
            restore.resolve_llm_api_key(api_key_env, environ=env_map)
            return api_key_env
        candidates = benchmark_task.PROVIDER_API_KEY_ENVS.get(provider, ())
        for candidate in candidates:
            val = env_map.get(candidate)
            if isinstance(val, str) and val.strip():
                return candidate
        raise ValueError(
            f"Missing API key for provider '{provider}': set {' or '.join(candidates)} "
            f"in the environment, or pass --api-key-env"
        )

    raise ValueError(f"Unsupported provider: {provider!r}")


def resolve_scaling_defaults(
    profile: str,
    num_tasks: int,
    concurrency: int,
    *,
    wall_seconds: int = 600,
    statement_timeout_ms: Optional[int] = None,
    psql_timeout_s: Optional[int] = None,
    deadline: Optional[int] = None,
) -> Tuple[int, int, int]:
    """Resolve profile-aware SQL timeouts and task-scaled workflow deadline."""
    if profile not in ("core14", "full15"):
        raise ValueError(f"Invalid --profile {profile!r}; expected 'core14' or 'full15'")
    if isinstance(concurrency, bool) or concurrency < 1:
        raise ValueError("--concurrency must be an integer >= 1")
    if isinstance(wall_seconds, bool) or wall_seconds <= 0:
        raise ValueError("--wall-seconds must be a positive integer")
    if num_tasks <= 0:
        raise ValueError("Selected task list must be non-empty")

    if statement_timeout_ms is None:
        resolved_stmt_ms = 60000 if profile == "full15" else 30000
    else:
        if isinstance(statement_timeout_ms, bool) or not (1000 <= statement_timeout_ms <= 120000):
            raise ValueError("--statement-timeout-ms must be an integer in [1000, 120000]")
        resolved_stmt_ms = int(statement_timeout_ms)

    if psql_timeout_s is None:
        resolved_psql_s = 75 if profile == "full15" else 45
        min_psql = ((resolved_stmt_ms + 999) // 1000) + 15
        if resolved_psql_s < min_psql:
            resolved_psql_s = min_psql
    else:
        if isinstance(psql_timeout_s, bool) or psql_timeout_s <= 0:
            raise ValueError("--psql-timeout-s must be a positive integer")
        resolved_psql_s = int(psql_timeout_s)

    if deadline is None:
        waves = math.ceil(num_tasks / concurrency)
        per_task_budget_s = int(wall_seconds)
        resolved_deadline = max(600, waves * per_task_budget_s + 300)
    else:
        if isinstance(deadline, bool) or deadline <= 0:
            raise ValueError("--deadline must be a positive integer")
        resolved_deadline = int(deadline)

    return resolved_stmt_ms, resolved_psql_s, resolved_deadline


def format_pg_statement_timeout(statement_timeout_ms: int) -> str:
    """Format millisecond timeout into restore.py's validated '<N>s' or '<N>ms' literal."""
    if statement_timeout_ms % 1000 == 0:
        return f"{statement_timeout_ms // 1000}s"
    return f"{statement_timeout_ms}ms"


def resolve_dictionary_pdf(
    *,
    method_dir: Path = METHOD_DIR,
    repo_root: Path = REPO_ROOT,
) -> Path:
    """Locate regular dicionario_dados_Jabuti.pdf in JABUTI-SQL/docs or local example."""
    candidates = (
        repo_root / "JABUTI-SQL" / "docs" / "dicionario_dados_Jabuti.pdf",
        method_dir / "examples" / "local_jabuti_000" / "dicionario_dados_Jabuti.pdf",
    )
    for candidate in candidates:
        if not candidate.is_symlink() and candidate.is_file():
            return candidate
    raise FileNotFoundError(
        f"Could not find regular dicionario_dados_Jabuti.pdf in {[str(p) for p in candidates]}"
    )


def _load_and_validate_reuse_db(
    reuse_db_path: Path,
    target_profile: str,
) -> Dict[str, Any]:
    """Load non-secret db-state.json and validate profile compatibility & structure."""
    if reuse_db_path.is_symlink() or not reuse_db_path.is_file():
        raise ValueError(f"--reuse-db must point to an existing regular JSON file: {reuse_db_path}")
    try:
        state = json.loads(reuse_db_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in --reuse-db file {reuse_db_path}: {exc}") from exc

    if not isinstance(state, dict):
        raise ValueError(f"--reuse-db file must contain a JSON object: {reuse_db_path}")

    for key in ("db", "net", "profile", "snapshot"):
        if key not in state or not state[key]:
            raise ValueError(f"--reuse-db state missing required field {key!r}: {reuse_db_path}")

    db_profile = str(state["profile"])
    if db_profile not in ("core14", "full15"):
        raise ValueError(f"Invalid profile {db_profile!r} in --reuse-db state")

    snapshot = benchmark_task.validate_benchmark_snapshot(state["snapshot"])
    if snapshot["restore_profile"] != db_profile:
        raise ValueError(
            f"--reuse-db snapshot profile {snapshot['restore_profile']!r} "
            f"differs from state profile {db_profile!r}"
        )

    if target_profile == "full15" and db_profile != "full15":
        raise ValueError(
            f"Cannot run --profile full15 against a {db_profile!r} database ({reuse_db_path}); "
            "restore a full15 database or use --profile core14."
        )

    conn_raw = state.get("connection_path") or (
        str(Path(state["run_dir"]) / "connection.json") if state.get("run_dir") else None
    )
    if not conn_raw:
        raise ValueError(f"--reuse-db state missing connection_path/run_dir: {reuse_db_path}")
    conn_path = Path(conn_raw)
    if conn_path.is_symlink() or not conn_path.is_file():
        raise ValueError(f"Kept connection.json not found for --reuse-db: {conn_path}")

    return state


def validate_plan_inputs(
    args: argparse.Namespace,
    *,
    environ: Optional[Mapping[str, str]] = None,
    method_dir: Path = METHOD_DIR,
    repo_root: Path = REPO_ROOT,
) -> ValidatedPlan:
    """Validate CLI inputs, fail fast on missing secrets/existing output, and guard stock tasks."""
    provider = str(args.provider or "").strip()
    if provider not in generate_akoflow_workflow.ALLOWED_BENCHMARK_PROVIDERS:
        raise ValueError(
            f"Unsupported provider {provider!r}; expected one of "
            f"{sorted(generate_akoflow_workflow.ALLOWED_BENCHMARK_PROVIDERS)}"
        )

    model = str(args.model or "")
    if not model.strip() or any(ord(c) < 32 for c in model):
        raise ValueError("--model must be a non-empty string without control characters")

    raw_temp = getattr(args, "temperature", None)
    raw_top_p = getattr(args, "top_p", None)
    raw_max_tokens = getattr(args, "max_tokens", None)
    raw_max_tokens_param = getattr(args, "max_tokens_param", None)
    raw_model_config = getattr(args, "model_config", None)
    model_config_path = Path(raw_model_config) if raw_model_config is not None else None

    decoding_config, decoding_sources = resolve_decoding_config(
        provider=provider,
        model=model,
        cli_temperature=UNSET if raw_temp is None else raw_temp,
        cli_top_p=UNSET if raw_top_p is None else raw_top_p,
        cli_max_tokens=UNSET if raw_max_tokens is None else raw_max_tokens,
        cli_max_tokens_param=UNSET if raw_max_tokens_param is None else raw_max_tokens_param,
        config_path=model_config_path,
    )

    profile = str(args.profile or "core14")
    if profile not in ("core14", "full15"):
        raise ValueError(f"Invalid --profile {profile!r}; expected 'core14' or 'full15'")

    if isinstance(args.concurrency, bool) or int(args.concurrency) < 1:
        raise ValueError("--concurrency must be >= 1")
    concurrency = int(args.concurrency)

    if isinstance(args.max_steps, bool) or int(args.max_steps) <= 0:
        raise ValueError("--max-steps must be a positive integer")
    if isinstance(args.wall_seconds, bool) or int(args.wall_seconds) <= 0:
        raise ValueError("--wall-seconds must be a positive integer")

    pred_img = args.prediction_image
    eval_img = args.evaluation_image
    if (pred_img is None) != (eval_img is None):
        raise ValueError(
            "Provide both --prediction-image and --evaluation-image, or omit both to build cached offline images"
        )
    if pred_img is not None and eval_img is not None:
        if not pred_img.strip() or not eval_img.strip():
            raise ValueError("--prediction-image and --evaluation-image must be non-empty")
        if pred_img == eval_img:
            raise ValueError("--prediction-image and --evaluation-image must be distinct")
        if any(any(c.isspace() or ord(c) < 32 for c in img) for img in (pred_img, eval_img)):
            raise ValueError("Image references must not contain whitespace or control characters")

    raw_output = Path(args.output)
    if os.path.lexists(raw_output):
        raise FileExistsError(f"--output path already exists (or is a symlink): {raw_output}")
    output_dir = Path(os.path.abspath(raw_output))

    api_key_env = resolve_api_key_env(provider, args.api_key_env, environ=environ)

    validated_base_url: Optional[str] = None
    if args.base_url is not None:
        if provider == "scripted-sql":
            raise ValueError("--base-url is not supported with provider 'scripted-sql'")
        validated_base_url = benchmark_task.validate_endpoint(args.base_url, provider)
    elif provider == "openai_compatible":
        raise ValueError("Provider 'openai_compatible' requires --base-url")

    reuse_db_state: Optional[Dict[str, Any]] = None
    reuse_db_path: Optional[Path] = None
    if args.reuse_db is not None:
        reuse_db_path = Path(args.reuse_db)
        reuse_db_state = _load_and_validate_reuse_db(reuse_db_path, profile)

    jabuti_jsonl = Path(args.jabuti_jsonl) if getattr(args, "jabuti_jsonl", None) else (method_dir / "examples" / "jabuti.jsonl")
    all_tasks = generate_akoflow_workflow.load_jabuti_tasks(str(jabuti_jsonl))
    selected_tasks = generate_akoflow_workflow.filter_tasks(all_tasks, args.instances)
    task_ids = [str(t.get("instance_id") or t.get("id")) for t in selected_tasks]
    stock_task_ids = [
        str(t.get("instance_id") or t.get("id"))
        for t in selected_tasks
        if is_stock_task(t)
    ]

    if stock_task_ids and profile != "full15":
        preview = ", ".join(stock_task_ids[:5])
        suffix = f" (+{len(stock_task_ids) - 5} more)" if len(stock_task_ids) > 5 else ""
        raise ValueError(
            f"Stock-task safety guard: {len(stock_task_ids)} selected task(s) ({preview}{suffix}) "
            f"query instituicao_estoca_produto or mv_estoque_mais_recente, which are empty under "
            f"--profile core14. Re-run with --profile full15, or use --instances core14 (54 tasks)."
        )

    statement_timeout_ms, psql_timeout_s, deadline = resolve_scaling_defaults(
        profile,
        len(selected_tasks),
        concurrency,
        wall_seconds=int(args.wall_seconds),
        statement_timeout_ms=args.statement_timeout_ms,
        psql_timeout_s=args.psql_timeout_s,
        deadline=args.deadline,
    )

    return ValidatedPlan(
        tasks=selected_tasks,
        task_ids=task_ids,
        stock_task_ids=stock_task_ids,
        provider=provider,
        model=model,
        profile=profile,
        api_key_env=api_key_env,
        base_url=validated_base_url,
        statement_timeout_ms=statement_timeout_ms,
        psql_timeout_s=psql_timeout_s,
        deadline=deadline,
        concurrency=concurrency,
        output_dir=output_dir,
        prediction_image=pred_img,
        evaluation_image=eval_img,
        reuse_db_state=reuse_db_state,
        reuse_db_path=reuse_db_path,
        decoding_config=decoding_config,
        decoding_sources=decoding_sources,
        model_config_path=model_config_path,
    )


def compute_build_context_tag(context_dir: Path) -> str:
    """Compute deterministic 12-char SHA-256 content tag over staged build context files."""
    hasher = hashlib.sha256()
    files = sorted(
        (p for p in context_dir.rglob("*") if p.is_file() and not p.is_symlink() and p.name != ".DS_Store"),
        key=lambda p: p.relative_to(context_dir).as_posix(),
    )
    for path in files:
        rel = path.relative_to(context_dir).as_posix().encode("utf-8")
        data = path.read_bytes()
        hasher.update(rel)
        hasher.update(b"\0")
        hasher.update(str(len(data)).encode("ascii"))
        hasher.update(b"\0")
        hasher.update(data)
    return hasher.hexdigest()[:12]


def _make_copytree_ignore(root_dir: Path):
    resolved_root = root_dir.resolve()

    def _ignore(directory: str, entries: List[str]) -> set[str]:
        is_root = Path(directory).resolve() == resolved_root
        ignored = set()
        for name in entries:
            if (
                name in BUILD_CONTEXT_EXCLUDES
                or (is_root and name in TOP_LEVEL_BUILD_CONTEXT_EXCLUDES)
                or name.endswith((".pyc", ".pyo"))
            ):
                ignored.add(name)
        return ignored

    return _ignore


def prepare_and_build_images(
    plan: ValidatedPlan,
    *,
    method_dir: Path = METHOD_DIR,
    repo_root: Path = REPO_ROOT,
) -> Tuple[str, str, Optional[Path]]:
    """Stage sanitized benchmark inputs and build missing Docker images offline."""
    if plan.prediction_image and plan.evaluation_image:
        return plan.prediction_image, plan.evaluation_image, None

    ctx_dir = Path(tempfile.mkdtemp(prefix="jabuti-build-"))
    os.chmod(ctx_dir, 0o700)
    try:
        shutil.copytree(
            method_dir,
            ctx_dir,
            ignore=_make_copytree_ignore(method_dir),
            dirs_exist_ok=True,
        )
        source_jsonl = ctx_dir / "examples" / "jabuti.jsonl"
        dictionary_pdf = resolve_dictionary_pdf(method_dir=method_dir, repo_root=repo_root)
        staged_dir = ctx_dir / "akoflow" / "pilot_images" / "benchmark-input"
        benchmark_task.stage_benchmark(source_jsonl, dictionary_pdf, staged_dir, instances="all")

        tag = compute_build_context_tag(ctx_dir)
        pred_image = f"jabuti-bench-predict:{tag}"
        eval_image = f"jabuti-bench-eval:{tag}"

        for target, image_name in (
            ("benchmark-prediction", pred_image),
            ("benchmark-evaluation", eval_image),
        ):
            inspect_proc = subprocess.run(
                ["docker", "image", "inspect", image_name],
                capture_output=True,
                text=True,
            )
            if inspect_proc.returncode != 0:
                subprocess.run(
                    [
                        "docker",
                        "build",
                        "--network=none",
                        "--pull=false",
                        "--target",
                        target,
                        "-t",
                        image_name,
                        "-f",
                        "akoflow/pilot_images/Dockerfile",
                        ".",
                    ],
                    cwd=ctx_dir,
                    check=True,
                )
        return pred_image, eval_image, ctx_dir
    except Exception:
        shutil.rmtree(ctx_dir, ignore_errors=True)
        raise


def provision_fresh_db(
    plan: ValidatedPlan,
    run_dir: Path,
    db_name: str,
    remote_config: str,
    daemon: str,
    *,
    method_dir: Path = METHOD_DIR,
    repo_root: Path = REPO_ROOT,
    environ: Optional[Mapping[str, str]] = None,
) -> None:
    """Provision disposable read-only Postgres, run concurrency probes, and install 0400 daemon secret."""
    base_env = dict(os.environ if environ is None else environ)
    base_env.update({
        "RUN": str(run_dir),
        "REPO": str(repo_root),
        "METHOD": str(method_dir),
        "DB": db_name,
        "CONFIG": remote_config,
        "DAEMON": daemon,
    })

    stmt_timeout_str = format_pg_statement_timeout(plan.statement_timeout_ms)
    restore_cmd = [
        sys.executable,
        "-B",
        str(method_dir / "akoflow" / "operator" / "restore.py"),
        "--profile",
        plan.profile,
        "--mode",
        "benchmark",
        "--statement-timeout",
        stmt_timeout_str,
    ]
    if plan.api_key_env is not None:
        restore_cmd.extend(["--llm-api-key-env", plan.api_key_env])
    if plan.base_url is not None:
        restore_cmd.extend(["--llm-base-url", plan.base_url])

    subprocess.run(restore_cmd, env=base_env, check=True)

    probe_concurrency = min(6, max(plan.concurrency, 2))
    probes_cmd = [
        sys.executable,
        "-B",
        str(method_dir / "akoflow" / "operator" / "probes.py"),
        "--concurrency",
        str(probe_concurrency),
    ]
    subprocess.run(probes_cmd, env=base_env, check=True)


def prepare_reused_db(
    plan: ValidatedPlan,
    run_dir: Path,
    remote_config: str,
    daemon: str,
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> Tuple[str, str, Dict[str, Any]]:
    """Verify kept DB is live, check snapshot, refresh connection.json, and install 0400 daemon secret."""
    state = plan.reuse_db_state
    if state is None:
        raise ValueError("prepare_reused_db called without reuse_db_state")

    db_name = str(state["db"])
    net_name = str(state["net"])
    snapshot = state["snapshot"]

    inspect_proc = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Running}}", db_name],
        capture_output=True,
        text=True,
    )
    if inspect_proc.returncode != 0 or inspect_proc.stdout.strip() != "true":
        raise RuntimeError(
            f"Reused PostgreSQL container {db_name!r} is not running "
            f"(rc={inspect_proc.returncode}, stdout={inspect_proc.stdout.strip()!r})"
        )

    conn_raw = state.get("connection_path") or str(Path(state["run_dir"]) / "connection.json")
    conn_path = Path(conn_raw)
    base_conn = json.loads(conn_path.read_text(encoding="utf-8"))
    if base_conn.get("snapshot") != snapshot:
        raise ValueError(f"Snapshot mismatch between db-state.json and {conn_path}")

    host = str(base_conn["host"])
    port = int(base_conn["port"])
    password = str(base_conn["password"])

    probe_res = probes._run_psql_probe(
        "bridge",
        host,
        port,
        benchmark_task.REAL_READER,
        password,
        benchmark_task.BENCHMARK_SNAPSHOT_QUERY,
    )
    if probe_res.returncode != 0:
        err_text = (
            probe_res.stderr.decode("utf-8", errors="replace")
            if isinstance(probe_res.stderr, bytes)
            else str(probe_res.stderr or "")
        )
        raise RuntimeError(f"Live snapshot verification failed on {db_name!r}: {err_text}")
    stdout_bytes = (
        probe_res.stdout
        if isinstance(probe_res.stdout, bytes)
        else str(probe_res.stdout).encode("utf-8")
    )
    benchmark_task.check_benchmark_snapshot(stdout_bytes, snapshot)

    refreshed_conn = restore.build_connection_payload(
        host,
        port,
        password,
        snapshot,
        llm_api_key_env=plan.api_key_env,
        llm_base_url=plan.base_url,
        environ=environ,
    )
    new_conn_path = run_dir / "connection.json"
    new_conn_path.write_text(json.dumps(refreshed_conn, indent=2), encoding="utf-8")
    os.chmod(new_conn_path, 0o600)

    probes.install_daemon_config(run_dir, daemon, remote_config)
    return db_name, net_name, snapshot


def copy_non_secret_operator_metadata(
    source_run_dir: Optional[Path],
    output_dir: Path,
    *,
    snapshot_fallback: Optional[Dict[str, Any]] = None,
) -> Path:
    """Copy non-secret operator artifacts into <output>/operator-metadata/."""
    meta_dir = output_dir / "operator-metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    if source_run_dir is not None and source_run_dir.is_dir():
        for name in NON_SECRET_OPERATOR_FILES:
            src = source_run_dir / name
            if not src.is_symlink() and src.is_file():
                shutil.copy2(src, meta_dir / name)
    if snapshot_fallback is not None and not (meta_dir / "snapshot.json").exists():
        (meta_dir / "snapshot.json").write_text(
            json.dumps(snapshot_fallback, indent=2) + "\n",
            encoding="utf-8",
        )
    return meta_dir


def write_decoding_config_metadata(meta_dir: Path, plan: ValidatedPlan) -> Path:
    """Write non-secret decoding parameter provenance into <meta_dir>/decoding-config.json."""
    meta_dir.mkdir(parents=True, exist_ok=True)
    dest_path = meta_dir / "decoding-config.json"
    payload = {
        "schema_version": DECODING_PROVENANCE_SCHEMA_VERSION,
        "provider": plan.provider,
        "model": plan.model,
        "parameters": plan.decoding_config.to_dict(),
        "sources": dict(plan.decoding_sources),
        "model_config_path": str(plan.model_config_path) if plan.model_config_path is not None else None,
    }
    dest_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return dest_path


def write_db_state_file(
    dest_path: Path,
    *,
    db_name: str,
    net_name: str,
    profile: str,
    statement_timeout: str,
    run_dir: Path,
    snapshot: Dict[str, Any],
) -> Path:
    """Write non-secret db-state.json for --reuse-db and manual teardown."""
    teardown_cmd = (
        f"docker stop {shlex.quote(db_name)} && "
        f"docker rm -v {shlex.quote(db_name)} && "
        f"docker network rm {shlex.quote(net_name)} && "
        f"rm -rf {shlex.quote(str(run_dir))}"
    )
    payload = {
        "schema_version": DB_STATE_SCHEMA_VERSION,
        "db": db_name,
        "net": net_name,
        "profile": profile,
        "mode": "benchmark",
        "statement_timeout": statement_timeout,
        "run_dir": str(run_dir),
        "connection_path": str(run_dir / "connection.json"),
        "snapshot": snapshot,
        "teardown_command": teardown_cmd,
    }
    dest_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return dest_path


def cleanup_resources(
    *,
    daemon: str,
    remote_config: Optional[str],
    remote_config_active: bool,
    db_name: Optional[str],
    net_name: Optional[str],
    keep_db: bool,
    reuse_db: bool,
    restore_succeeded: bool,
    run_dir: Optional[Path],
    build_ctx_dir: Optional[Path],
) -> None:
    """Guaranteed cleanup of daemon 0400 secret, temp build context, secret files, and DB."""
    if remote_config_active and remote_config:
        subprocess.run(
            ["docker", "exec", "-u", "0", daemon, "rm", "-f", remote_config],
            capture_output=True,
            text=True,
        )

    if build_ctx_dir is not None:
        shutil.rmtree(build_ctx_dir, ignore_errors=True)

    should_teardown_db = (not reuse_db) and ((not keep_db) or (not restore_succeeded))
    if should_teardown_db:
        if db_name:
            subprocess.run(["docker", "stop", db_name], capture_output=True, text=True)
            subprocess.run(["docker", "rm", "-v", db_name], capture_output=True, text=True)
        if net_name:
            subprocess.run(["docker", "network", "rm", net_name], capture_output=True, text=True)

    if reuse_db or should_teardown_db:
        if run_dir is not None:
            for secret_name in ("private.json", "connection.json"):
                secret_file = run_dir / secret_name
                if secret_file.exists():
                    try:
                        secret_file.unlink()
                    except OSError:
                        pass
            shutil.rmtree(run_dir, ignore_errors=True)


def run_benchmark(
    args: argparse.Namespace,
    *,
    environ: Optional[Mapping[str, str]] = None,
    method_dir: Path = METHOD_DIR,
    repo_root: Path = REPO_ROOT,
) -> int:
    """Execute the full validated AkôFlow benchmark lifecycle."""
    plan = validate_plan_inputs(args, environ=environ, method_dir=method_dir, repo_root=repo_root)

    run_uid = uuid.uuid4().hex[:12]
    remote_config = f"/tmp/akoflow/workspace/.jabuti-{run_uid}.json"
    run_dir = Path(tempfile.mkdtemp(prefix="jabuti-run-"))
    os.chmod(run_dir, 0o700)

    build_ctx_dir: Optional[Path] = None
    db_name: Optional[str] = None
    net_name: Optional[str] = None
    snapshot: Optional[Dict[str, Any]] = None
    meta_source_dir: Optional[Path] = None
    kept_run_dir: Optional[Path] = None
    remote_config_active = False
    restore_succeeded = False
    metadata_copied = False
    db_state_written = False

    try:
        pred_img, eval_img, build_ctx_dir = prepare_and_build_images(
            plan, method_dir=method_dir, repo_root=repo_root
        )

        if plan.reuse_db_state is not None:
            remote_config_active = True
            db_name, net_name, snapshot = prepare_reused_db(
                plan, run_dir, remote_config, args.daemon, environ=environ
            )
            kept_raw = plan.reuse_db_state.get("run_dir")
            kept_run_dir = Path(kept_raw) if kept_raw else None
            meta_source_dir = kept_run_dir
        else:
            db_name = f"jabuti-bench-{run_uid}"
            net_name = f"{db_name}-net"
            remote_config_active = True
            provision_fresh_db(
                plan,
                run_dir,
                db_name,
                remote_config,
                args.daemon,
                method_dir=method_dir,
                repo_root=repo_root,
                environ=environ,
            )
            restore_succeeded = True
            snapshot_file = run_dir / "snapshot.json"
            if snapshot_file.is_file():
                snapshot = json.loads(snapshot_file.read_text(encoding="utf-8"))
            meta_source_dir = run_dir
            kept_run_dir = run_dir

        print(
            "Decoding parameters: "
            f"temperature={format_cli_optional_value(plan.decoding_config.temperature)} ({plan.decoding_sources['temperature']}), "
            f"top_p={format_cli_optional_value(plan.decoding_config.top_p)} ({plan.decoding_sources['top_p']}), "
            f"max_tokens={format_cli_optional_value(plan.decoding_config.max_tokens)} ({plan.decoding_sources['max_tokens']}), "
            f"max_tokens_param={plan.decoding_config.max_tokens_param} ({plan.decoding_sources['max_tokens_param']})"
        )

        decoding_kwargs: Dict[str, Any] = {}
        for field_name in ("temperature", "top_p", "max_tokens", "max_tokens_param"):
            if plan.decoding_sources.get(field_name) != "default":
                decoding_kwargs[field_name] = getattr(plan.decoding_config, field_name)

        workflow = generate_akoflow_workflow.build_benchmark_dag(
            tasks=plan.tasks,
            prediction_image=pred_img,
            evaluation_image=eval_img,
            sql_config_path=remote_config,
            model=plan.model,
            provider=plan.provider,
            base_url=plan.base_url,
            namespace=args.namespace,
            max_steps=int(args.max_steps),
            wall_seconds=int(args.wall_seconds),
            statement_timeout_ms=plan.statement_timeout_ms,
            workflow_name=args.workflow_name,
            psql_timeout_s=plan.psql_timeout_s,
            **decoding_kwargs,
        )
        workflow_path = run_dir / "workflow.yaml"
        workflow_path.write_text(
            generate_akoflow_workflow.dump_workflow_yaml(workflow),
            encoding="utf-8",
        )

        submit_argv = [
            "--workflow",
            str(workflow_path),
            "--concurrency",
            str(plan.concurrency),
            "--export_dir",
            str(plan.output_dir),
            "--daemon",
            args.daemon,
            "--deadline",
            str(plan.deadline),
        ]
        if args.resource_id:
            submit_argv.extend(["--resource_id", args.resource_id])
        if args.scope_id:
            submit_argv.extend(["--scope_id", args.scope_id])

        submit_rc = submit_benchmark.main(submit_argv)

        if plan.output_dir.is_dir():
            meta_dir = copy_non_secret_operator_metadata(
                meta_source_dir,
                plan.output_dir,
                snapshot_fallback=snapshot,
            )
            write_decoding_config_metadata(meta_dir, plan)
            metadata_copied = True

        if args.keep_db and (restore_succeeded or plan.reuse_db_state is not None) and db_name and net_name and snapshot and kept_run_dir:
            state_dest = (
                plan.output_dir / "db-state.json"
                if plan.output_dir.is_dir()
                else kept_run_dir / "db-state.json"
            )
            write_db_state_file(
                state_dest,
                db_name=db_name,
                net_name=net_name,
                profile=str(snapshot.get("restore_profile") or plan.profile),
                statement_timeout=format_pg_statement_timeout(plan.statement_timeout_ms),
                run_dir=kept_run_dir,
                snapshot=snapshot,
            )
            db_state_written = True
            print(f"Kept disposable DB '{db_name}'; reusable state written to: {state_dest}")
            print(f"Manual teardown: {json.loads(state_dest.read_text(encoding='utf-8'))['teardown_command']}")

        if submit_rc != 0:
            raise RuntimeError(f"submit_benchmark failed with exit code {submit_rc}")

        if not args.no_ingest:
            ingest_run(
                results_dir=str(plan.output_dir),
                db_path=str(plan.output_dir / "provenance.db"),
            )

        return 0
    finally:
        if not metadata_copied and meta_source_dir is not None and plan.output_dir.is_dir():
            meta_dir = copy_non_secret_operator_metadata(
                meta_source_dir,
                plan.output_dir,
                snapshot_fallback=snapshot,
            )
            write_decoding_config_metadata(meta_dir, plan)
        if (
            not db_state_written
            and args.keep_db
            and (restore_succeeded or plan.reuse_db_state is not None)
            and db_name
            and net_name
            and snapshot
            and kept_run_dir
        ):
            state_dest = (
                plan.output_dir / "db-state.json"
                if plan.output_dir.is_dir()
                else kept_run_dir / "db-state.json"
            )
            write_db_state_file(
                state_dest,
                db_name=db_name,
                net_name=net_name,
                profile=str(snapshot.get("restore_profile") or plan.profile),
                statement_timeout=format_pg_statement_timeout(plan.statement_timeout_ms),
                run_dir=kept_run_dir,
                snapshot=snapshot,
            )
        cleanup_resources(
            daemon=args.daemon,
            remote_config=remote_config,
            remote_config_active=remote_config_active,
            db_name=db_name,
            net_name=net_name,
            keep_db=bool(args.keep_db),
            reuse_db=plan.reuse_db_state is not None,
            restore_succeeded=restore_succeeded,
            run_dir=run_dir,
            build_ctx_dir=build_ctx_dir,
        )


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--provider",
        required=True,
        choices=sorted(generate_akoflow_workflow.ALLOWED_BENCHMARK_PROVIDERS),
        help="LLM provider (or 'scripted-sql' for zero-token E2E verification).",
    )
    parser.add_argument(
        "--model",
        required=True,
        help="Model identifier (e.g. gemini-3.1-flash-lite, llama-3.3-70b-versatile, fixture:benchmark-sql).",
    )
    parser.add_argument(
        "--instances",
        default="core14",
        help="Task filter: 'core14' (54 non-stock tasks), 'all' (69 tasks), or ranges/IDs (e.g. '0-5', '16').",
    )
    parser.add_argument(
        "--profile",
        choices=("core14", "full15"),
        default="core14",
        help="PostgreSQL restore profile (default: core14).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=4,
        help="Maximum concurrent producer lanes (default: 4).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Fresh non-existing export directory for benchmark results and provenance.db.",
    )
    parser.add_argument(
        "--keep-db",
        action="store_true",
        help="Keep disposable Postgres container/network at exit and emit db-state.json for --reuse-db.",
    )
    parser.add_argument(
        "--reuse-db",
        type=Path,
        default=None,
        help="Path to db-state.json from a previous --keep-db run.",
    )
    parser.add_argument(
        "--no-ingest",
        action="store_true",
        help="Skip automatic SQLite provenance ingestion into <output>/provenance.db.",
    )
    parser.add_argument(
        "--prediction-image",
        default=None,
        help="Prebuilt prediction Docker image (must be paired with --evaluation-image).",
    )
    parser.add_argument(
        "--evaluation-image",
        default=None,
        help="Prebuilt evaluation Docker image (must be paired with --prediction-image).",
    )
    parser.add_argument("--base-url", default=None, help="Optional LLM endpoint base URL override.")
    parser.add_argument("--api-key-env", default=None, help="Override host env var name holding the LLM API key.")
    parser.add_argument(
        "--temperature",
        default=None,
        help="Sampling temperature in [0.0, 2.0], or 'none' to omit from API request (default: 0.5).",
    )
    parser.add_argument(
        "--top-p",
        default=None,
        help="Nucleus sampling top_p in (0.0, 1.0], or 'none' to omit from API request (default: 0.9).",
    )
    parser.add_argument(
        "--max-tokens",
        default=None,
        help="Max output tokens (>= 1), or 'none' to omit from API request (default: 2500).",
    )
    parser.add_argument(
        "--max-tokens-param",
        choices=sorted(VALID_MAX_TOKENS_PARAMS),
        default=None,
        help="JSON field name for output token limit (default: max_tokens; use max_completion_tokens for OpenAI reasoning models).",
    )
    parser.add_argument(
        "--model-config",
        type=Path,
        default=None,
        help="Optional YAML/JSON file mapping models/defaults to decoding parameters (CLI flags override file values).",
    )
    parser.add_argument("--max-steps", type=int, default=20, help="Max ReAct steps per task (default: 20).")
    parser.add_argument("--wall-seconds", type=int, default=600, help="Per-task wall-clock limit in seconds (default: 600).")
    parser.add_argument("--statement-timeout-ms", type=int, default=None, help="PostgreSQL statement_timeout in ms (default: 30000 core14, 60000 full15).")
    parser.add_argument("--psql-timeout-s", type=int, default=None, help="Subprocess psql timeout in seconds (default: 45 core14, 75 full15).")
    parser.add_argument("--deadline", type=int, default=None, help="Workflow schedule deadline in seconds (default: auto-scaled).")
    parser.add_argument("--daemon", default=DEFAULT_DAEMON, help=f"AkôFlow daemon container name (default: {DEFAULT_DAEMON}).")
    parser.add_argument("--namespace", default=DEFAULT_NAMESPACE, help=f"AkôFlow workflow namespace (default: {DEFAULT_NAMESPACE}).")
    parser.add_argument("--resource-id", default=None, help="Optional AkôFlow resource ID override.")
    parser.add_argument("--scope-id", default=None, help="Optional AkôFlow execution scope ID override.")
    parser.add_argument("--workflow-name", default=None, help="Optional AkôFlow workflow name override.")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    try:
        return run_benchmark(args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
