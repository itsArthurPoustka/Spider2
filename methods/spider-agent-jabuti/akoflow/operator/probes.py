"""Route, privilege, timeout, and concurrency probes for disposable JABUTI-SQL PostgreSQL."""
from __future__ import annotations

import argparse
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

_METHOD_ROOT = Path(__file__).resolve().parents[2]
if str(_METHOD_ROOT) not in sys.path:
    sys.path.insert(0, str(_METHOD_ROOT))

CONCURRENT_PROBE_QUERIES: tuple[str, ...] = (
    (
        "SELECT e.municipio_id, COUNT(*) AS total_instituicoes "
        "FROM public.instituicao i "
        "JOIN public.endereco e ON e.endereco_id = i.endereco_id "
        "GROUP BY e.municipio_id "
        "ORDER BY total_instituicoes DESC, e.municipio_id ASC NULLS LAST "
        "LIMIT 10"
    ),
    (
        "SELECT i.tipo_de_gestao, SUM(COALESCE(l.quantidade_leitos_gerais, 0)) AS total_leitos "
        "FROM public.leitos l "
        "JOIN public.instituicao i ON i.instituicao_id = l.instituicao_id "
        "GROUP BY i.tipo_de_gestao "
        "ORDER BY total_leitos DESC, i.tipo_de_gestao ASC NULLS LAST "
        "LIMIT 10"
    ),
    (
        "SELECT mu.sigla_uf, COUNT(*) AS total_mantenedoras "
        "FROM public.mantenedora m "
        "JOIN public.municipio mu ON mu.codigo_do_municipio = m.municipio_id "
        "GROUP BY mu.sigla_uf "
        "ORDER BY total_mantenedoras DESC, mu.sigla_uf ASC NULLS LAST "
        "LIMIT 10"
    ),
    (
        "SELECT m.mantenedora_id, COUNT(*) AS total_compras, SUM(COALESCE(c.preco_total, 0)) AS valor_total "
        "FROM public.mantenedora_compra_produto c "
        "JOIN public.mantenedora m ON m.mantenedora_id = c.mantenedora_id "
        "GROUP BY m.mantenedora_id "
        "ORDER BY valor_total DESC, m.mantenedora_id ASC "
        "LIMIT 10"
    ),
    (
        "SELECT mu.codigo_do_municipio, mu.municipio, COUNT(i.instituicao_id) AS n_instituicoes "
        "FROM public.municipio mu "
        "JOIN public.endereco e ON e.municipio_id = mu.codigo_do_municipio "
        "JOIN public.instituicao i ON i.endereco_id = e.endereco_id "
        "GROUP BY mu.codigo_do_municipio, mu.municipio "
        "ORDER BY n_instituicoes DESC, mu.codigo_do_municipio ASC "
        "LIMIT 10"
    ),
    (
        "WITH latest_leitos AS ("
        "SELECT instituicao_id, MAX(quantidade_leitos_uti) AS max_uti "
        "FROM public.leitos GROUP BY instituicao_id"
        ") "
        "SELECT m.mantenedora_id, SUM(COALESCE(ll.max_uti, 0)) AS total_max_uti "
        "FROM latest_leitos ll "
        "JOIN public.instituicao i ON i.instituicao_id = ll.instituicao_id "
        "JOIN public.mantenedora m ON m.mantenedora_id = i.mantenedora_id "
        "GROUP BY m.mantenedora_id "
        "ORDER BY total_max_uti DESC, m.mantenedora_id ASC "
        "LIMIT 10"
    ),
)


def _validate_concurrency(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid concurrency {value!r}") from exc
    if parsed < 1 or parsed > 16:
        raise argparse.ArgumentTypeError("--concurrency must be between 1 and 16")
    return parsed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for PostgreSQL operator probes."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--concurrency",
        type=_validate_concurrency,
        default=6,
        help="Number of concurrent read-only probe workers (1..16, default: 6)",
    )
    parser.add_argument(
        "--skip-daemon-install",
        action="store_true",
        help="Skip copying connection.json into the Akoflow daemon container",
    )
    return parser.parse_args(argv)


def detect_snapshot_mode(snapshot: dict) -> tuple[str, str, Callable[[bytes, dict], None]]:
    """Select benchmark or legacy snapshot query and verifier from attested snapshot."""
    if not isinstance(snapshot, dict):
        raise ValueError("snapshot must be a dictionary")
    has_benchmark = "schema_fingerprint" in snapshot
    has_legacy = "table_sha256" in snapshot
    if has_benchmark and not has_legacy:
        from akoflow.benchmark_task import BENCHMARK_SNAPSHOT_QUERY, check_benchmark_snapshot

        return ("benchmark", BENCHMARK_SNAPSHOT_QUERY, check_benchmark_snapshot)
    if has_legacy and not has_benchmark:
        from akoflow.real_task import check_snapshot
        from akoflow.sql_contract import SNAPSHOT_QUERY

        return ("legacy", SNAPSHOT_QUERY, check_snapshot)
    raise ValueError("Snapshot must contain exactly one of 'schema_fingerprint' or 'table_sha256'")


def _run_psql_probe(
    route: str,
    host: str,
    portnum: int,
    login: str,
    password: str,
    query: str,
) -> subprocess.CompletedProcess[bytes]:
    cmd = [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--network",
        route,
        "-e",
        "PGPASSWORD",
        "postgres:16-alpine",
        "psql",
        "-XwAt",
        "-F",
        "|",
        "-h",
        host,
        "-p",
        str(portnum),
        "-U",
        login,
        "-d",
        "jabuti_sql",
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        query,
    ]
    return subprocess.run(
        cmd,
        env=dict(os.environ, PGPASSWORD=password),
        capture_output=True,
    )


def _decode_text(raw: bytes | str | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return raw


def _max_overlap(intervals: list[tuple[float, float]]) -> int:
    events: list[tuple[float, int]] = []
    for start, end in intervals:
        events.append((start, 1))
        events.append((end, -1))
    events.sort(key=lambda item: (item[0], item[1]))
    active = 0
    peak = 0
    for _, delta in events:
        active += delta
        if active > peak:
            peak = active
    return peak


def run_concurrency_probe(
    port: int,
    pw: str,
    concurrency: int,
    log_path: Path | str,
) -> dict:
    """Run W simultaneous read-only queries over bridge and fail if any worker errors."""
    if concurrency < 1 or concurrency > 16:
        raise ValueError("--concurrency must be between 1 and 16")
    log_file = Path(log_path)
    report_path = log_file.parent / "concurrency-probe.json"

    def run_worker(worker_idx: int) -> dict:
        query_idx = worker_idx % len(CONCURRENT_PROBE_QUERIES)
        query = CONCURRENT_PROBE_QUERIES[query_idx]
        t0 = time.monotonic()
        res = _run_psql_probe(
            "bridge",
            "host.docker.internal",
            port,
            "pilot_reader",
            pw,
            query,
        )
        t1 = time.monotonic()
        stdout_text = _decode_text(res.stdout).strip()
        stderr_text = _decode_text(res.stderr).strip()
        return {
            "worker_id": worker_idx,
            "query_index": query_idx,
            "start": t0,
            "end": t1,
            "elapsed_seconds": t1 - t0,
            "returncode": res.returncode,
            "stdout_text": stdout_text,
            "stderr_text": stderr_text,
        }

    wall_start = time.monotonic()
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        results = list(executor.map(run_worker, range(concurrency)))
    wall_elapsed = time.monotonic() - wall_start

    failures = [
        r for r in results if r["returncode"] != 0 or not r["stdout_text"]
    ]
    if failures:
        first = failures[0]
        raise RuntimeError(
            f"Concurrency probe failed for {len(failures)}/{concurrency} workers "
            f"(first failure worker={first['worker_id']} rc={first['returncode']} "
            f"stderr={first['stderr_text']!r})"
        )

    intervals = [(r["start"], r["end"]) for r in results]
    sum_elapsed = sum(r["elapsed_seconds"] for r in results)
    report = {
        "concurrency": concurrency,
        "wall_elapsed_seconds": wall_elapsed,
        "sum_worker_elapsed_seconds": sum_elapsed,
        "speedup_ratio": (sum_elapsed / wall_elapsed) if wall_elapsed > 0 else 1.0,
        "max_concurrent_overlap": _max_overlap(intervals),
        "workers": [
            {
                "worker_id": r["worker_id"],
                "query_index": r["query_index"],
                "elapsed_seconds": r["elapsed_seconds"],
                "returncode": r["returncode"],
                "output_lines": len(r["stdout_text"].splitlines()),
            }
            for r in results
        ],
    }
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    with log_file.open("a", encoding="utf-8") as handle:
        print(f"concurrency W={concurrency} PASS", file=handle)
    return report


def run_route_probes(
    run_dir: Path,
    db: str,
    port: int,
    pw: str,
    snapshot: dict,
) -> None:
    """Execute snapshot, join, auth, privilege, and timeout probes across both routes."""
    net = f"{db}-net"
    _, snapshot_query, check_fn = detect_snapshot_mode(snapshot)
    log_path = run_dir / "probes.log"

    probe_specs = (
        ("pilot_reader", pw, snapshot_query, "ok"),
        (
            "pilot_reader",
            pw,
            "select count(*) from (select i.endereco_id from public.instituicao i "
            "join public.endereco e using (endereco_id) limit 1) x",
            "join",
        ),
        ("pilot_reader", "bad", "select 1", "authentication failed"),
        ("postgres", pw, "select 1", "authentication failed"),
        (
            "pilot_reader",
            pw,
            "begin read write; update public.mantenedora set municipio_id=municipio_id where false; rollback",
            "permission denied",
        ),
        ("pilot_reader", pw, "SHOW default_transaction_read_only;", "read_only_on"),
        ("pilot_reader", pw, "SHOW statement_timeout;", "statement_timeout_nonzero"),
        (
            "pilot_reader",
            pw,
            "SET statement_timeout = '200ms'; SELECT pg_sleep(1);",
            "canceling statement due to statement timeout",
        ),
    )

    for route, host, portnum in ((net, db, 5432), ("bridge", "host.docker.internal", port)):
        for login, password, query, expect in probe_specs:
            res = _run_psql_probe(route, host, portnum, login, password, query)
            if expect == "ok":
                assert res.returncode == 0, res.stderr
                check_fn(res.stdout, snapshot)
            elif expect == "join":
                assert res.returncode == 0 and res.stdout.strip() == b"1", res.stderr
            elif expect == "read_only_on":
                assert res.returncode == 0 and res.stdout.strip() == b"on", (res.stdout, res.stderr)
            elif expect == "statement_timeout_nonzero":
                timeout_val = _decode_text(res.stdout).strip()
                assert res.returncode == 0, res.stderr
                assert timeout_val and not re.fullmatch(r"0(?:ms|s|min|h|d)?", timeout_val), (
                    f"Expected non-zero statement_timeout, got {timeout_val!r}"
                )
            else:
                assert res.returncode != 0 and expect.encode() in res.stderr, (
                    res.returncode,
                    res.stderr,
                )
            with log_path.open("a", encoding="utf-8") as handle:
                print(route, login, expect, "PASS", file=handle)


def install_daemon_config(run_dir: Path, daemon: str, remote_path: str) -> None:
    """Install connection.json into daemon container as root:root 0400."""
    subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            "--user",
            "0",
            daemon,
            "sh",
            "-ec",
            'umask 077; set -C; cat > "$1"; chmod 400 "$1"',
            "sh",
            remote_path,
        ],
        input=(run_dir / "connection.json").read_bytes(),
        check=True,
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    method_env = os.environ.get("METHOD")
    if method_env and method_env not in sys.path:
        sys.path.insert(0, method_env)

    run_dir = Path(os.environ["RUN"])
    db = os.environ["DB"]
    cfg = json.loads((run_dir / "connection.json").read_text(encoding="utf-8"))
    port = int(cfg["port"])
    pw = cfg["password"]

    run_route_probes(run_dir, db, port, pw, cfg["snapshot"])
    run_concurrency_probe(port, pw, args.concurrency, run_dir / "probes.log")

    if not args.skip_daemon_install:
        remote = os.environ["CONFIG"]
        daemon = os.environ["DAEMON"]
        install_daemon_config(run_dir, daemon, remote)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
