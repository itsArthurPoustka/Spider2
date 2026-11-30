"""Disposable PostgreSQL restore and hardened read-only provisioning for JABUTI-SQL."""
from __future__ import annotations

import argparse
from collections.abc import Mapping
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
import uuid

EXPECTED_DUMP_SHA256 = "ccc3324edd811fe2ae3062387759ee005947f2729cbd1009177392922e8f877b"
ENV_VAR_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
STATEMENT_TIMEOUT_RE = re.compile(r"([0-9]+)(ms|s)")


def validate_statement_timeout(value: str) -> str:
    """Validate PostgreSQL statement_timeout literal (digits + 'ms' or 's', > 0)."""
    if not isinstance(value, str):
        raise ValueError("statement_timeout must be a string")
    match = STATEMENT_TIMEOUT_RE.fullmatch(value)
    if not match or int(match.group(1)) <= 0:
        raise ValueError(
            f"Invalid statement_timeout {value!r}; expected positive integer followed by 'ms' or 's'"
        )
    return value


def _validate_base_url(base_url: str) -> str:
    if not isinstance(base_url, str) or not base_url:
        raise ValueError("llm_base_url must be a non-empty string")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in base_url):
        raise ValueError("llm_base_url must not contain whitespace or control characters")
    return base_url


def resolve_llm_api_key(
    llm_api_key_env: str,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Validate env var name and look up cloud LLM API key from environment."""
    if not isinstance(llm_api_key_env, str) or not ENV_VAR_NAME_RE.fullmatch(llm_api_key_env):
        raise ValueError(f"Invalid llm_api_key_env variable name: {llm_api_key_env!r}")
    env_map = environ if environ is not None else os.environ
    value = env_map.get(llm_api_key_env)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Environment variable {llm_api_key_env} is missing or empty")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for disposable PostgreSQL restore."""
    default_profile = os.environ.get("JABUTI_RESTORE_PROFILE") or "core14"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--profile",
        choices=("core14", "full15"),
        default=default_profile,
        help="Dataset restore profile (default: JABUTI_RESTORE_PROFILE or 'core14')",
    )
    parser.add_argument(
        "--mode",
        choices=("benchmark", "legacy"),
        default="benchmark",
        help="Snapshot attestation mode (default: benchmark)",
    )
    parser.add_argument(
        "--shm-size",
        default="512m",
        help="Docker /dev/shm size for PostgreSQL (default: 512m)",
    )
    parser.add_argument(
        "--statement-timeout",
        type=validate_statement_timeout,
        default="30s",
        help="Role-level statement_timeout for pilot_reader (default: 30s)",
    )
    parser.add_argument(
        "--llm-api-key-env",
        default=None,
        help="Name of host env var holding cloud LLM API key (never pass raw secrets)",
    )
    parser.add_argument(
        "--llm-base-url",
        default=None,
        help="Optional HTTPS/local LLM base URL to store in connection.json",
    )
    args = parser.parse_args(argv)
    if args.profile not in ("core14", "full15"):
        parser.error(f"invalid --profile {args.profile!r}; expected 'core14' or 'full15'")
    return args


def build_postgres_run_cmd(
    db: str,
    net: str,
    dump_path: Path | str,
    shm_size: str = "512m",
) -> list[str]:
    """Build docker run argv for hardened disposable PostgreSQL 16 container."""
    return [
        "docker",
        "run",
        "--name",
        db,
        "--network",
        net,
        "-p",
        "127.0.0.1::5432",
        "--shm-size",
        shm_size,
        "--mount",
        f"type=bind,source={dump_path},target=/input.dump,readonly",
        "--pull=never",
        "-d",
        "-e",
        "POSTGRES_PASSWORD",
        "-e",
        "POSTGRES_INITDB_ARGS=--auth-local=scram-sha-256 --auth-host=scram-sha-256",
        "-e",
        "POSTGRES_DB=jabuti_sql",
        "postgres:16-alpine",
        "-c",
        "shared_buffers=512MB",
        "-c",
        "work_mem=16MB",
        "-c",
        "max_connections=100",
        "-c",
        "max_parallel_workers=4",
        "-c",
        "max_parallel_workers_per_gather=1",
    ]


def build_connection_payload(
    host: str,
    port: int,
    reader_password: str,
    snapshot: dict,
    *,
    llm_api_key_env: str | None = None,
    llm_base_url: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict:
    """Construct connection.json payload without leaking secrets onto argv."""
    payload: dict = {
        "host": host,
        "port": int(port),
        "password": reader_password,
        "snapshot": snapshot,
    }
    if llm_api_key_env is not None:
        payload["llm_api_key"] = resolve_llm_api_key(llm_api_key_env, environ=environ)
    if llm_base_url is not None:
        payload["llm_base_url"] = _validate_base_url(llm_base_url)
    return payload


def _cmd(*args: str, env: Mapping[str, str] | None = None, input_text: str | None = None) -> str:
    return subprocess.check_output(args, text=True, env=env, input=input_text).strip()


def _docker(*args: str, env: Mapping[str, str] | None = None, input_text: str | None = None) -> str:
    return _cmd("docker", *args, env=env, input_text=input_text)


def _write_json(path: Path, payload: object, mode: int | None = None) -> None:
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    if mode is not None:
        os.chmod(path, mode)


def _wait_for_postgres(db: str, timeout_steps: int = 60, interval_s: float = 0.5) -> None:
    for _ in range(timeout_steps):
        running = _docker("inspect", "-f", "{{.State.Running}}", db) == "true"
        ready = subprocess.run(
            ["docker", "exec", db, "pg_isready", "-h", "127.0.0.1"],
            capture_output=True,
        ).returncode == 0
        if running and ready:
            return
        time.sleep(interval_s)
    raise RuntimeError(f"PostgreSQL container {db!r} did not become ready in time")


def _ensure_method_on_path(method_dir: Path) -> None:
    for path_str in (str(method_dir / "jabuti_db"), str(method_dir)):
        if path_str not in sys.path:
            sys.path.insert(0, path_str)


def restore_database(args: argparse.Namespace) -> dict:
    """Restore JABUTI-SQL into a disposable PostgreSQL container and attest snapshot."""
    run_dir = Path(os.environ["RUN"])
    repo_dir = Path(os.environ["REPO"])
    method_dir = Path(os.environ["METHOD"])
    db = os.environ["DB"]
    net = f"{db}-net"
    dump = repo_dir / "JABUTI-SQL/jabuti_sql.dump"

    statement_timeout = validate_statement_timeout(args.statement_timeout)
    if args.llm_api_key_env is not None:
        resolve_llm_api_key(args.llm_api_key_env)
    if args.llm_base_url is not None:
        _validate_base_url(args.llm_base_url)

    run_dir.mkdir(parents=True, exist_ok=True)
    if any((run_dir / name).exists() for name in ("private.json", "connection.json", "snapshot.json")):
        raise SystemExit("Choose a fresh RUN directory for each restore")

    _ensure_method_on_path(method_dir)
    from akoflow.benchmark_task import (
        BENCHMARK_SNAPSHOT_QUERY,
        check_benchmark_snapshot,
        validate_benchmark_snapshot,
    )
    from akoflow.real_task import check_snapshot, validate_snapshot
    from akoflow.sql_contract import SNAPSHOT_QUERY
    from load_dump import ALL_15_TABLES, CORE_14_TABLES

    admin = secrets.token_hex(32)
    reader = secrets.token_hex(32)
    os.umask(0o077)
    _write_json(run_dir / "private.json", [admin, reader], mode=0o600)

    admin_env = dict(os.environ, POSTGRES_PASSWORD=admin)
    pg_admin_env = dict(os.environ, PGPASSWORD=admin)
    pg_reader_env = dict(os.environ, PGPASSWORD=reader)

    def psql_admin(query: str) -> str:
        return _docker(
            "exec", "-i", "-e", "PGPASSWORD", db,
            "psql", "-XwAt", "-U", "postgres", "-d", "jabuti_sql", "-v", "ON_ERROR_STOP=1",
            env=pg_admin_env,
            input_text=query,
        )

    def psql_reader(query: str) -> str:
        return _docker(
            "exec", "-i", "-e", "PGPASSWORD", db,
            "psql", "-XwAt", "-F", "|", "-U", "pilot_reader", "-d", "jabuti_sql", "-v", "ON_ERROR_STOP=1",
            env=pg_reader_env,
            input_text=query,
        )

    def pg_restore(*restore_args: str) -> None:
        _docker(
            "exec", "-e", "PGPASSWORD", db,
            "pg_restore", "--exit-on-error", "--no-owner", "--no-privileges",
            "-U", "postgres", "-d", "jabuti_sql", *restore_args, "/input.dump",
            env=pg_admin_env,
        )

    _docker("network", "create", net)
    run_cmd = build_postgres_run_cmd(db, net, dump, shm_size=args.shm_size)
    subprocess.check_output(run_cmd, text=True, env=admin_env)
    _wait_for_postgres(db)

    psql_admin("create role datalake_user nologin")

    target_tables = CORE_14_TABLES if args.profile == "core14" else ALL_15_TABLES
    pg_restore("--section=pre-data")
    pg_restore("--data-only", *[arg for table in target_tables for arg in ("-t", table)])
    pg_restore("--section=post-data")

    matviews = psql_admin(
        "select matviewname from pg_matviews where schemaname='public' order by 1"
    ).splitlines()
    for view in matviews:
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", view):
            raise ValueError(f"Unexpected materialized view name: {view!r}")
        psql_admin(f"refresh materialized view public.{view}")
    psql_admin("ANALYZE;")

    counts = {
        table: int(psql_admin(f"select count(*) from public.{table}"))
        for table in CORE_14_TABLES
    }
    if args.profile == "core14":
        counts["instituicao_estoca_produto"] = int(
            psql_admin("select count(*) from public.instituicao_estoca_produto")
        )
        assert counts["mantenedora"] > 0 and counts["instituicao_estoca_produto"] == 0, counts
        has_stock_rows = False
        data_stage_label = "14 table data"
    else:
        has_stock_rows = (
            psql_admin("select exists(select 1 from public.instituicao_estoca_produto limit 1)") == "t"
        )
        assert counts["mantenedora"] > 0 and has_stock_rows, (counts, has_stock_rows)
        data_stage_label = "15 table data"

    ddl = repo_dir / "methods/spider-agent-jabuti/examples/local_jabuti_016/ddl.sql"
    names = sorted(
        re.findall(r"^CREATE (?:MATERIALIZED VIEW|VIEW|TABLE) public\.([a-z_]+)\b", ddl.read_text(), re.M)
    )
    inventory = psql_admin(
        "select relname from pg_class where relnamespace='public'::regnamespace "
        "and relkind in ('r','v','m','p') order by 1"
    ).splitlines()
    assert names == inventory and len(names) == 19, (names, inventory)

    relations = ", ".join(f"public.{name}" for name in names)
    psql_admin(
        f"create role pilot_reader login password '{reader}'; "
        "revoke create,temp on database jabuti_sql from public; "
        "revoke create on schema public from public; "
        "grant usage on schema public to pilot_reader; "
        f"grant select on {relations} to pilot_reader; "
        "alter role pilot_reader set default_transaction_read_only = on; "
        f"alter role pilot_reader set statement_timeout = '{statement_timeout}';"
    )
    privs = psql_admin(
        "select relname,has_table_privilege('pilot_reader',oid,'select'),"
        "has_table_privilege('pilot_reader',oid,'insert,update,delete,truncate,references,trigger') "
        "from pg_class where relnamespace='public'::regnamespace "
        "and relkind in ('r','v','m','p') order by 1"
    ).splitlines()
    assert privs == [f"{name}|t|f" for name in names], privs

    _write_json(
        run_dir / "scope.json",
        {
            "relations": names,
            "select_and_any_write": privs,
            "ddl_sha256": hashlib.sha256(ddl.read_bytes()).hexdigest(),
        },
    )

    port = int(_docker("port", db, "5432/tcp").rsplit(":", 1)[1])
    restore_record = {
        "tables": counts,
        "has_stock_rows": has_stock_rows,
        "profile": args.profile,
        "stages": ["pre-data", data_stage_label, "post-data", "refresh views", "analyze"],
    }
    _write_json(run_dir / "restore.json", restore_record)

    with dump.open("rb") as handle:
        archive_sha = hashlib.file_digest(handle, "sha256").hexdigest()
    assert archive_sha == EXPECTED_DUMP_SHA256, archive_sha

    base_snap = {
        "pair_id": str(uuid.uuid4()),
        "archive_sha256": archive_sha,
        "source_revision": _cmd("git", "-C", str(repo_dir / "JABUTI-SQL"), "rev-parse", "HEAD"),
        "restore_profile": args.profile,
        "restore_log_sha256": hashlib.sha256((run_dir / "restore.json").read_bytes()).hexdigest(),
        "cluster_id": psql_admin("select system_identifier from pg_control_system()"),
    }

    if args.mode == "benchmark":
        obs_raw = psql_reader(BENCHMARK_SNAPSHOT_QUERY)
        obs = obs_raw.splitlines()[-1].split("|")
        assert obs[-1] == "t", obs
        snap = dict(
            base_snap,
            server_version_num=obs[2],
            schema_fingerprint=obs[3],
        )
        validate_benchmark_snapshot(snap)
        check_benchmark_snapshot(obs_raw.encode("utf-8"), snap)
    else:
        obs_raw = psql_reader(SNAPSHOT_QUERY)
        obs = obs_raw.splitlines()[-1].split("|")
        assert obs[-1] == "t", obs
        snap = dict(
            base_snap,
            server_version_num=obs[2],
            table_sha256=obs[3],
        )
        validate_snapshot(snap)
        check_snapshot(obs_raw.encode("utf-8"), snap)

    _write_json(run_dir / "snapshot.json", snap)
    conn_payload = build_connection_payload(
        "host.docker.internal",
        port,
        reader,
        snap,
        llm_api_key_env=args.llm_api_key_env,
        llm_base_url=args.llm_base_url,
    )
    _write_json(run_dir / "connection.json", conn_payload, mode=0o600)

    return {
        "tables": counts,
        "has_stock_rows": has_stock_rows,
        "profile": args.profile,
        "mode": args.mode,
        "snapshot": snap,
        "has_llm_api_key": "llm_api_key" in conn_payload,
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    summary = restore_database(args)
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
