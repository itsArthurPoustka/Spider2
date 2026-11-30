"""Unit tests for hardened PostgreSQL restore and concurrency probes."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from akoflow import benchmark_task
from akoflow.operator import probes, restore
from akoflow.real_task import check_snapshot
from akoflow.sql_contract import SNAPSHOT_QUERY


WRITE_OR_ADMIN_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE|COPY|BEGIN|COMMIT|ROLLBACK|PG_SLEEP)\b",
    re.IGNORECASE,
)


class OperatorRestoreTests(unittest.TestCase):
    def test_build_postgres_run_cmd_hardened_flags_and_no_secret_in_argv(self):
        cmd = restore.build_postgres_run_cmd(
            "jabuti-db-1",
            "jabuti-db-1-net",
            Path("/tmp/jabuti_sql.dump"),
        )
        self.assertEqual(cmd[:2], ["docker", "run"])
        pairs = set(zip(cmd, cmd[1:]))
        for pair in (
            ("--name", "jabuti-db-1"),
            ("--network", "jabuti-db-1-net"),
            ("-p", "127.0.0.1::5432"),
            ("--shm-size", "512m"),
            ("--mount", "type=bind,source=/tmp/jabuti_sql.dump,target=/input.dump,readonly"),
            ("-c", "shared_buffers=512MB"),
            ("-c", "work_mem=16MB"),
            ("-c", "max_connections=100"),
            ("-c", "max_parallel_workers=4"),
            ("-c", "max_parallel_workers_per_gather=1"),
        ):
            self.assertIn(pair, pairs)

        self.assertIn("--pull=never", cmd)
        self.assertIn("-d", cmd)
        self.assertIn("postgres:16-alpine", cmd)
        self.assertIn(
            "POSTGRES_INITDB_ARGS=--auth-local=scram-sha-256 --auth-host=scram-sha-256",
            cmd,
        )
        self.assertIn("POSTGRES_DB=jabuti_sql", cmd)
        env_idx = cmd.index("POSTGRES_PASSWORD")
        self.assertEqual(cmd[env_idx - 1], "-e")
        for token in cmd:
            self.assertFalse(token.startswith("POSTGRES_PASSWORD="))

    def test_build_connection_payload_optional_llm_fields(self):
        snap = {"schema_fingerprint": "a" * 64}
        base = restore.build_connection_payload(
            "host.docker.internal",
            55432,
            "reader-pw",
            snap,
        )
        self.assertEqual(
            base,
            {
                "host": "host.docker.internal",
                "port": 55432,
                "password": "reader-pw",
                "snapshot": snap,
            },
        )
        self.assertNotIn("llm_api_key", base)
        self.assertNotIn("llm_base_url", base)

        with_llm = restore.build_connection_payload(
            "host.docker.internal",
            55432,
            "reader-pw",
            snap,
            llm_api_key_env="GROQ_API_KEY",
            llm_base_url="https://api.groq.com/openai/v1",
            environ={"GROQ_API_KEY": "gsk_test_123"},
        )
        self.assertEqual(with_llm["llm_api_key"], "gsk_test_123")
        self.assertEqual(with_llm["llm_base_url"], "https://api.groq.com/openai/v1")

    def test_build_connection_payload_rejects_bad_llm_inputs(self):
        snap = {"schema_fingerprint": "a" * 64}
        with self.assertRaises(ValueError):
            restore.build_connection_payload(
                "host.docker.internal",
                55432,
                "pw",
                snap,
                llm_api_key_env="GROQ_API_KEY",
                environ={},
            )
        with self.assertRaises(ValueError):
            restore.build_connection_payload(
                "host.docker.internal",
                55432,
                "pw",
                snap,
                llm_api_key_env="GROQ_API_KEY",
                environ={"GROQ_API_KEY": "   "},
            )
        for bad_env in ("", "123_KEY", "BAD-NAME", "FOO=bar"):
            with self.assertRaises(ValueError):
                restore.build_connection_payload(
                    "host.docker.internal",
                    55432,
                    "pw",
                    snap,
                    llm_api_key_env=bad_env,
                    environ={"FOO": "secret"},
                )
        for bad_url in ("", "https://example.com/v1 ", "https://example.com/\nv1"):
            with self.assertRaises(ValueError):
                restore.build_connection_payload(
                    "host.docker.internal",
                    55432,
                    "pw",
                    snap,
                    llm_base_url=bad_url,
                )

    def test_validate_statement_timeout(self):
        self.assertEqual(restore.validate_statement_timeout("30s"), "30s")
        self.assertEqual(restore.validate_statement_timeout("5000ms"), "5000ms")
        for bad in (
            "30s; DROP TABLE x",
            "0s",
            "0ms",
            "-10s",
            "30s\n",
            "30m",
            "abc",
            "",
        ):
            with self.assertRaises(ValueError):
                restore.validate_statement_timeout(bad)

    def test_restore_parse_args_defaults_and_env_profile(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JABUTI_RESTORE_PROFILE", None)
            args = restore.parse_args([])
            self.assertEqual(args.profile, "core14")
            self.assertEqual(args.mode, "benchmark")
            self.assertEqual(args.shm_size, "512m")
            self.assertEqual(args.statement_timeout, "30s")
            self.assertIsNone(args.llm_api_key_env)
            self.assertIsNone(args.llm_base_url)

        with patch.dict(os.environ, {"JABUTI_RESTORE_PROFILE": "full15"}, clear=False):
            args = restore.parse_args([])
            self.assertEqual(args.profile, "full15")


class OperatorProbesTests(unittest.TestCase):
    def test_detect_snapshot_mode(self):
        mode, query, fn = probes.detect_snapshot_mode({"schema_fingerprint": "a" * 64})
        self.assertEqual(mode, "benchmark")
        self.assertEqual(query, benchmark_task.BENCHMARK_SNAPSHOT_QUERY)
        self.assertIs(fn, benchmark_task.check_benchmark_snapshot)

        mode, query, fn = probes.detect_snapshot_mode({"table_sha256": "b" * 64})
        self.assertEqual(mode, "legacy")
        self.assertEqual(query, SNAPSHOT_QUERY)
        self.assertIs(fn, check_snapshot)

        with self.assertRaises(ValueError):
            probes.detect_snapshot_mode({})
        with self.assertRaises(ValueError):
            probes.detect_snapshot_mode({"schema_fingerprint": "a" * 64, "table_sha256": "b" * 64})

    def test_concurrent_probe_queries_are_strictly_read_only(self):
        self.assertEqual(len(probes.CONCURRENT_PROBE_QUERIES), 6)
        self.assertEqual(len(set(probes.CONCURRENT_PROBE_QUERIES)), 6)
        for query in probes.CONCURRENT_PROBE_QUERIES:
            stripped = query.strip()
            self.assertTrue(
                stripped.upper().startswith(("SELECT ", "WITH ")),
                f"Expected SELECT/WITH query: {query}",
            )
            self.assertIn("ORDER BY", stripped.upper())
            self.assertIsNone(
                WRITE_OR_ADMIN_RE.search(stripped),
                f"Disallowed keyword found in query: {query}",
            )

    def test_probes_parse_args_concurrency_bounds(self):
        args = probes.parse_args([])
        self.assertEqual(args.concurrency, 6)
        self.assertFalse(args.skip_daemon_install)

        args = probes.parse_args(["--concurrency", "16", "--skip-daemon-install"])
        self.assertEqual(args.concurrency, 16)
        self.assertTrue(args.skip_daemon_install)

        for bad in ("0", "17", "abc"):
            with self.assertRaises(SystemExit):
                probes.parse_args(["--concurrency", bad])

    def test_run_concurrency_probe_all_workers_pass(self):
        seen_queries: list[str] = []

        def fake_run(cmd, env=None, capture_output=False):
            self.assertEqual(env["PGPASSWORD"], "reader-secret")
            self.assertIn("bridge", cmd)
            self.assertIn("host.docker.internal", cmd)
            query = cmd[cmd.index("-c") + 1]
            seen_queries.append(query)
            return subprocess.CompletedProcess(cmd, 0, stdout=b"1|10\n", stderr=b"")

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "probes.log"
            with patch("akoflow.operator.probes.subprocess.run", side_effect=fake_run):
                report = probes.run_concurrency_probe(55432, "reader-secret", 6, log_path)

            self.assertEqual(report["concurrency"], 6)
            self.assertEqual(len(report["workers"]), 6)
            self.assertEqual(set(seen_queries), set(probes.CONCURRENT_PROBE_QUERIES))
            self.assertTrue((Path(tmp) / "concurrency-probe.json").is_file())
            written = json.loads((Path(tmp) / "concurrency-probe.json").read_text(encoding="utf-8"))
            self.assertEqual(written["concurrency"], 6)
            self.assertEqual(log_path.read_text(encoding="utf-8").strip(), "concurrency W=6 PASS")

    def test_run_concurrency_probe_fails_loudly_on_single_worker_error(self):
        call_count = 0

        def fake_run(cmd, env=None, capture_output=False):
            nonlocal call_count
            call_count += 1
            query = cmd[cmd.index("-c") + 1]
            if query == probes.CONCURRENT_PROBE_QUERIES[3]:
                return subprocess.CompletedProcess(
                    cmd,
                    2,
                    stdout=b"",
                    stderr=b"FATAL: could not resize shared memory segment",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout=b"row1\n", stderr=b"")

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "probes.log"
            with patch("akoflow.operator.probes.subprocess.run", side_effect=fake_run):
                with self.assertRaises(RuntimeError) as ctx:
                    probes.run_concurrency_probe(55432, "reader-secret", 6, log_path)

            self.assertIn("1/6", str(ctx.exception))
            self.assertIn("shared memory", str(ctx.exception))
            self.assertEqual(call_count, 6)
            self.assertFalse(log_path.exists())
            self.assertFalse((Path(tmp) / "concurrency-probe.json").exists())


if __name__ == "__main__":
    unittest.main()
