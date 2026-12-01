"""Unit tests for the top-level AkôFlow benchmark runner (run_akoflow_benchmark.py)."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import run_akoflow_benchmark as runner
from akoflow import benchmark_task
from spider_agent.agent.decoding_config import DecodingConfig


def _make_snapshot(profile: str = "core14") -> dict:
    return {
        "pair_id": str(uuid4()),
        "archive_sha256": "a" * 64,
        "source_revision": "rev-test-001",
        "restore_profile": profile,
        "restore_log_sha256": "b" * 64,
        "cluster_id": "7400000000000000001",
        "server_version_num": "160015",
        "schema_fingerprint": "c" * 64,
    }


def _write_fake_operator_artifacts(run_dir: Path, profile: str = "core14", llm_key: str | None = None) -> dict:
    snap = _make_snapshot(profile=profile)
    (run_dir / "private.json").write_text('["admin-secret", "reader-secret"]', encoding="utf-8")
    os.chmod(run_dir / "private.json", 0o600)
    conn = {
        "host": "host.docker.internal",
        "port": 55432,
        "password": "reader-secret",
        "snapshot": snap,
    }
    if llm_key is not None:
        conn["llm_api_key"] = llm_key
    (run_dir / "connection.json").write_text(json.dumps(conn), encoding="utf-8")
    os.chmod(run_dir / "connection.json", 0o600)
    (run_dir / "restore.json").write_text(json.dumps({"profile": profile, "tables": {"mantenedora": 10}}), encoding="utf-8")
    (run_dir / "scope.json").write_text(json.dumps({"relations": ["mantenedora"]}), encoding="utf-8")
    (run_dir / "snapshot.json").write_text(json.dumps(snap), encoding="utf-8")
    (run_dir / "probes.log").write_text("bridge pilot_reader ok PASS\nconcurrency W=3 PASS\n", encoding="utf-8")
    (run_dir / "concurrency-probe.json").write_text(json.dumps({"concurrency": 3}), encoding="utf-8")
    return snap


class TestStockTaskGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out_dir = Path(self.tmp.name) / "fresh_out"

    def test_rejects_all_and_stock_task_under_core14(self):
        for instances in ("all", "009", "local_jabuti_068"):
            with self.subTest(instances=instances):
                args = runner.parse_args([
                    "--provider", "scripted-sql",
                    "--model", "fixture:benchmark-sql",
                    "--instances", instances,
                    "--profile", "core14",
                    "--output", str(self.out_dir),
                ])
                with self.assertRaisesRegex(ValueError, "Stock-task safety guard"):
                    runner.validate_plan_inputs(args, environ={})

    def test_accepts_core14_and_full15(self):
        args_core14 = runner.parse_args([
            "--provider", "scripted-sql",
            "--model", "fixture:benchmark-sql",
            "--instances", "core14",
            "--profile", "core14",
            "--output", str(self.out_dir),
        ])
        plan_core14 = runner.validate_plan_inputs(args_core14, environ={})
        self.assertEqual(len(plan_core14.tasks), 54)
        self.assertEqual(plan_core14.stock_task_ids, [])

        args_all_full15 = runner.parse_args([
            "--provider", "scripted-sql",
            "--model", "fixture:benchmark-sql",
            "--instances", "all",
            "--profile", "full15",
            "--output", str(self.out_dir),
        ])
        plan_full15 = runner.validate_plan_inputs(args_all_full15, environ={})
        self.assertEqual(len(plan_full15.tasks), 69)
        self.assertEqual(len(plan_full15.stock_task_ids), 15)


class TestScalingDefaults(unittest.TestCase):
    def test_core14_vs_full15_timeouts_and_deadline_scaling(self):
        stmt_14, psql_14, dl_14 = runner.resolve_scaling_defaults("core14", 6, 3)
        self.assertEqual(stmt_14, 30000)
        self.assertEqual(psql_14, 45)
        self.assertEqual(dl_14, 1500)  # ceil(6/3)=2 * 600 + 300

        stmt_15, psql_15, dl_15 = runner.resolve_scaling_defaults("full15", 69, 4)
        self.assertEqual(stmt_15, 60000)
        self.assertEqual(psql_15, 75)
        self.assertEqual(dl_15, 11100)  # ceil(69/4)=18 * 600 + 300

        # Floor at 600s for short runs
        _, _, dl_min = runner.resolve_scaling_defaults("core14", 1, 1, wall_seconds=60)
        self.assertEqual(dl_min, 600)

        # Explicit overrides win
        stmt_ov, psql_ov, dl_ov = runner.resolve_scaling_defaults(
            "full15", 69, 4, statement_timeout_ms=45000, psql_timeout_s=90, deadline=5000
        )
        self.assertEqual((stmt_ov, psql_ov, dl_ov), (45000, 90, 5000))


class TestProviderAndValidation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_provider_api_key_env_mapping_and_fail_fast(self):
        self.assertEqual(
            runner.resolve_api_key_env("gemini", environ={"GEMINI_API_KEY": "gem-1"}),
            "GEMINI_API_KEY",
        )
        self.assertEqual(
            runner.resolve_api_key_env("gemini", environ={"GOOGLE_API_KEY": "goog-1"}),
            "GOOGLE_API_KEY",
        )
        self.assertEqual(
            runner.resolve_api_key_env("groq", environ={"GROQ_API_KEY": "gsk-1"}),
            "GROQ_API_KEY",
        )
        self.assertEqual(
            runner.resolve_api_key_env("openai", environ={"OPENAI_API_KEY": "sk-1"}),
            "OPENAI_API_KEY",
        )
        self.assertEqual(
            runner.resolve_api_key_env("openai_compatible", environ={"LLM_API_KEY": "custom-1"}),
            "LLM_API_KEY",
        )
        self.assertEqual(
            runner.resolve_api_key_env("gemini", api_key_env="MY_GEM_KEY", environ={"MY_GEM_KEY": "k"}),
            "MY_GEM_KEY",
        )
        self.assertIsNone(runner.resolve_api_key_env("ollama", environ={}))
        self.assertIsNone(runner.resolve_api_key_env("scripted-sql", environ={}))

        with self.assertRaisesRegex(ValueError, "GEMINI_API_KEY"):
            runner.resolve_api_key_env("gemini", environ={"GEMINI_API_KEY": "   "})
        with self.assertRaisesRegex(ValueError, "GROQ_API_KEY"):
            runner.resolve_api_key_env("groq", environ={})
        with self.assertRaisesRegex(ValueError, "MY_KEY"):
            runner.resolve_api_key_env("groq", api_key_env="MY_KEY", environ={})

    def test_refuses_existing_output_and_symlinks(self):
        existing = self.root / "existing_out"
        existing.mkdir()
        args = runner.parse_args([
            "--provider", "scripted-sql",
            "--model", "fixture:benchmark-sql",
            "--instances", "0-1",
            "--output", str(existing),
        ])
        with self.assertRaises(FileExistsError):
            runner.validate_plan_inputs(args, environ={})

        dangling_link = self.root / "dangling_out"
        dangling_link.symlink_to(self.root / "nonexistent_target")
        args_link = runner.parse_args([
            "--provider", "scripted-sql",
            "--model", "fixture:benchmark-sql",
            "--instances", "0-1",
            "--output", str(dangling_link),
        ])
        with self.assertRaises(FileExistsError):
            runner.validate_plan_inputs(args_link, environ={})

    def test_rejects_partial_image_flags(self):
        out = self.root / "fresh"
        args = runner.parse_args([
            "--provider", "scripted-sql",
            "--model", "fixture:benchmark-sql",
            "--instances", "0-1",
            "--prediction-image", "pred:v1",
            "--output", str(out),
        ])
        with self.assertRaisesRegex(ValueError, "both --prediction-image and --evaluation-image"):
            runner.validate_plan_inputs(args, environ={})

    def test_main_fails_fast_without_running_docker_on_missing_key(self):
        out = self.root / "fresh"
        with patch.dict(os.environ, {}, clear=True), \
             patch("run_akoflow_benchmark.subprocess.run") as sub_run:
            rc = runner.main([
                "--provider", "gemini",
                "--model", "gemini-3.1-flash-lite",
                "--instances", "0-1",
                "--output", str(out),
            ])
        self.assertEqual(rc, 1)
        sub_run.assert_not_called()
        self.assertFalse(out.exists())


class TestImageBuild(unittest.TestCase):
    def test_cached_and_uncached_offline_image_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = runner.parse_args([
                "--provider", "scripted-sql",
                "--model", "fixture:benchmark-sql",
                "--instances", "0-1",
                "--output", str(Path(tmp) / "out"),
            ])
            plan = runner.validate_plan_inputs(args, environ={})

            # Case 1: uncached -> docker image inspect fails -> offline docker build runs
            calls = []

            def fake_run_uncached(cmd, cwd=None, check=False, capture_output=False, text=False):
                calls.append((cmd, cwd))
                if cmd[:3] == ["docker", "image", "inspect"]:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="No such image")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch("run_akoflow_benchmark.subprocess.run", side_effect=fake_run_uncached):
                pred_img, eval_img, ctx_dir = runner.prepare_and_build_images(plan)
            try:
                self.assertTrue(pred_img.startswith("jabuti-bench-predict:"))
                self.assertTrue(eval_img.startswith("jabuti-bench-eval:"))
                tag1 = pred_img.split(":", 1)[1]
                self.assertEqual(tag1, eval_img.split(":", 1)[1])
                self.assertIsNotNone(ctx_dir)
                self.assertTrue((ctx_dir / "akoflow" / "pilot_images" / "benchmark-input" / "roster.json").is_file())
                build_cmds = [c for c, _ in calls if c[:2] == ["docker", "build"]]
                self.assertEqual(len(build_cmds), 2)
                for bcmd in build_cmds:
                    self.assertIn("--network=none", bcmd)
                    self.assertIn("--pull=false", bcmd)
            finally:
                if ctx_dir is not None:
                    import shutil
                    shutil.rmtree(ctx_dir, ignore_errors=True)

            # Case 2: cached -> docker image inspect succeeds -> no docker build, deterministic same tag
            calls_cached = []

            def fake_run_cached(cmd, cwd=None, check=False, capture_output=False, text=False):
                calls_cached.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

            with patch("run_akoflow_benchmark.subprocess.run", side_effect=fake_run_cached):
                pred_img2, eval_img2, ctx_dir2 = runner.prepare_and_build_images(plan)
            if ctx_dir2 is not None:
                import shutil
                shutil.rmtree(ctx_dir2, ignore_errors=True)
            self.assertEqual(pred_img2, pred_img)
            self.assertEqual(eval_img2, eval_img)
            self.assertEqual([c for c in calls_cached if c[:2] == ["docker", "build"]], [])


class TestBenchmarkOrchestration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _run_mocked_pipeline(
        self,
        argv_extra: list[str],
        *,
        environ: dict[str, str],
        submit_rc: int = 0,
        submit_raises: Exception | None = None,
        create_export_dir: bool = True,
        profile: str = "core14",
        llm_key_value: str | None = None,
    ):
        docker_cmds: list[list[str]] = []
        sub_cmds: list[list[str]] = []
        captured_submit_argv: list[list[str]] = []
        captured_workflow_yaml: list[str] = []
        captured_run_dirs: list[Path] = []
        ingest_calls: list[tuple[str, str]] = []

        def fake_subprocess_run(cmd, env=None, cwd=None, check=False, capture_output=False, text=False):
            sub_cmds.append(list(cmd))
            if cmd[0] == "docker":
                docker_cmds.append(list(cmd))
                if cmd[1:3] == ["image", "inspect"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
                if cmd[1] == "inspect":
                    return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if len(cmd) >= 3 and cmd[2].endswith("restore.py"):
                run_dir = Path(env["RUN"])
                captured_run_dirs.append(run_dir)
                _write_fake_operator_artifacts(run_dir, profile=profile, llm_key=llm_key_value)
                return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
            if len(cmd) >= 3 and cmd[2].endswith("probes.py"):
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        def fake_submit_main(submit_argv):
            captured_submit_argv.append(list(submit_argv))
            wf_path = Path(submit_argv[submit_argv.index("--workflow") + 1])
            captured_workflow_yaml.append(wf_path.read_text(encoding="utf-8"))
            export_dir = Path(submit_argv[submit_argv.index("--export_dir") + 1])
            if create_export_dir:
                export_dir.mkdir(parents=True, exist_ok=True)
                (export_dir / "retained").mkdir(exist_ok=True)
            if submit_raises is not None:
                raise submit_raises
            return submit_rc

        def fake_ingest_run(*, results_dir: str, db_path: str, **kwargs):
            ingest_calls.append((results_dir, db_path))
            Path(db_path).write_bytes(b"sqlite-placeholder")
            return (6, 18)

        with patch("run_akoflow_benchmark.subprocess.run", side_effect=fake_subprocess_run), \
             patch("run_akoflow_benchmark.submit_benchmark.main", side_effect=fake_submit_main), \
             patch("run_akoflow_benchmark.ingest_run", side_effect=fake_ingest_run):
            args = runner.parse_args(argv_extra)
            rc = runner.run_benchmark(args, environ=environ)

        return {
            "rc": rc,
            "docker_cmds": docker_cmds,
            "sub_cmds": sub_cmds,
            "submit_argv": captured_submit_argv[0] if captured_submit_argv else [],
            "workflow_yaml": captured_workflow_yaml[0] if captured_workflow_yaml else "",
            "run_dirs": captured_run_dirs,
            "ingest_calls": ingest_calls,
        }

    def test_e2e_fresh_gemini_metadata_and_no_secret_leak(self):
        out = self.root / "gemini_0_5"
        res = self._run_mocked_pipeline(
            [
                "--provider", "gemini",
                "--model", "gemini-3.1-flash-lite",
                "--instances", "0-5",
                "--concurrency", "3",
                "--prediction-image", "jabuti-bench-predict:test",
                "--evaluation-image", "jabuti-bench-eval:test",
                "--output", str(out),
            ],
            environ={"GEMINI_API_KEY": "AIza-fake-test-key"},
            llm_key_value="AIza-fake-test-key",
        )
        self.assertEqual(res["rc"], 0)
        self.assertIn("--provider gemini", res["workflow_yaml"])
        self.assertIn("--psql_timeout_s 45", res["workflow_yaml"])
        self.assertIn("JABUTI_SQL_CONFIG=/tmp/akoflow/workspace/.jabuti-", res["workflow_yaml"])

        # restore.py and probes.py invocation flags
        restore_cmd = next(c for c in res["sub_cmds"] if len(c) >= 3 and c[2].endswith("restore.py"))
        self.assertIn("--llm-api-key-env", restore_cmd)
        self.assertEqual(restore_cmd[restore_cmd.index("--llm-api-key-env") + 1], "GEMINI_API_KEY")
        self.assertEqual(restore_cmd[restore_cmd.index("--statement-timeout") + 1], "30s")
        probes_cmd = next(c for c in res["sub_cmds"] if len(c) >= 3 and c[2].endswith("probes.py"))
        self.assertEqual(probes_cmd[probes_cmd.index("--concurrency") + 1], "3")

        # operator-metadata/ copied without secret files
        meta_dir = out / "operator-metadata"
        for name in runner.NON_SECRET_OPERATOR_FILES:
            self.assertTrue((meta_dir / name).is_file(), f"missing {name}")
        for secret in ("private.json", "connection.json"):
            self.assertFalse((meta_dir / secret).exists(), f"secret leaked: {secret}")
            self.assertFalse((out / secret).exists(), f"secret leaked: {secret}")

        # provenance.db ingested
        self.assertEqual(res["ingest_calls"], [(str(out), str(out / "provenance.db"))])

        # cleanup: daemon 0400 secret removed + DB stopped/removed + network removed + run_dir removed
        self.assertTrue(any(c[:5] == ["docker", "exec", "-u", "0", runner.DEFAULT_DAEMON] and c[5] == "rm" for c in res["docker_cmds"]))
        self.assertTrue(any(c[:2] == ["docker", "stop"] for c in res["docker_cmds"]))
        self.assertTrue(any(c[:3] == ["docker", "rm", "-v"] for c in res["docker_cmds"]))
        self.assertTrue(any(c[:3] == ["docker", "network", "rm"] for c in res["docker_cmds"]))
        self.assertFalse(res["run_dirs"][0].exists())

    def test_no_ingest_skips_sqlite_ingestion(self):
        out = self.root / "no_ingest_out"
        res = self._run_mocked_pipeline(
            [
                "--provider", "scripted-sql",
                "--model", "fixture:benchmark-sql",
                "--instances", "0-1",
                "--concurrency", "2",
                "--prediction-image", "pred:v1",
                "--evaluation-image", "eval:v1",
                "--no-ingest",
                "--output", str(out),
            ],
            environ={},
        )
        self.assertEqual(res["rc"], 0)
        self.assertEqual(res["ingest_calls"], [])
        self.assertTrue((out / "operator-metadata" / "snapshot.json").is_file())

    def test_cleanup_runs_when_submit_fails(self):
        out = self.root / "failed_out"
        with self.assertRaisesRegex(RuntimeError, "submit_benchmark failed"):
            self._run_mocked_pipeline(
                [
                    "--provider", "groq",
                    "--model", "llama-3.3-70b-versatile",
                    "--instances", "0-1",
                    "--prediction-image", "pred:v1",
                    "--evaluation-image", "eval:v1",
                    "--output", str(out),
                ],
                environ={"GROQ_API_KEY": "gsk-fake"},
                submit_rc=1,
            )
        # Even on failure: operator-metadata captured without secrets, no provenance.db
        self.assertTrue((out / "operator-metadata" / "restore.json").is_file())
        self.assertFalse((out / "operator-metadata" / "private.json").exists())
        self.assertFalse((out / "operator-metadata" / "connection.json").exists())
        self.assertFalse((out / "provenance.db").exists())

        # Also test exception path from submit_benchmark.main
        out2 = self.root / "exception_out"
        docker_cmds: list[list[str]] = []

        def fake_sub(cmd, env=None, cwd=None, check=False, capture_output=False, text=False):
            if cmd[0] == "docker":
                docker_cmds.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
            if len(cmd) >= 3 and cmd[2].endswith("restore.py"):
                _write_fake_operator_artifacts(Path(env["RUN"]), profile="core14", llm_key="gsk-fake")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("run_akoflow_benchmark.subprocess.run", side_effect=fake_sub), \
             patch("run_akoflow_benchmark.submit_benchmark.main", side_effect=RuntimeError("daemon unreachable")), \
             patch("run_akoflow_benchmark.ingest_run") as ingest_mock:
            args = runner.parse_args([
                "--provider", "groq",
                "--model", "llama-3.3-70b-versatile",
                "--instances", "0-1",
                "--prediction-image", "pred:v1",
                "--evaluation-image", "eval:v1",
                "--output", str(out2),
            ])
            with self.assertRaisesRegex(RuntimeError, "daemon unreachable"):
                runner.run_benchmark(args, environ={"GROQ_API_KEY": "gsk-fake"})
        ingest_mock.assert_not_called()
        self.assertTrue(any(c[:5] == ["docker", "exec", "-u", "0", runner.DEFAULT_DAEMON] and c[5] == "rm" for c in docker_cmds))
        self.assertTrue(any(c[:2] == ["docker", "stop"] for c in docker_cmds))
        self.assertTrue(any(c[:3] == ["docker", "rm", "-v"] for c in docker_cmds))
        self.assertTrue(any(c[:3] == ["docker", "network", "rm"] for c in docker_cmds))

    def test_keep_db_and_reuse_db_lifecycle(self):
        out1 = self.root / "run1_keep_full15"
        res1 = self._run_mocked_pipeline(
            [
                "--provider", "gemini",
                "--model", "gemini-3.1-flash-lite",
                "--instances", "all",
                "--profile", "full15",
                "--concurrency", "4",
                "--keep-db",
                "--prediction-image", "pred:v1",
                "--evaluation-image", "eval:v1",
                "--output", str(out1),
            ],
            environ={"GEMINI_API_KEY": "AIza-keep-test"},
            profile="full15",
            llm_key_value="AIza-keep-test",
        )
        self.assertEqual(res1["rc"], 0)
        self.assertIn("--statement_timeout_ms 60000", res1["workflow_yaml"])
        self.assertIn("--psql_timeout_s 75", res1["workflow_yaml"])
        # Daemon 0400 secret STILL removed, but Postgres container & network are NOT stopped/removed
        self.assertTrue(any(c[:5] == ["docker", "exec", "-u", "0", runner.DEFAULT_DAEMON] and c[5] == "rm" for c in res1["docker_cmds"]))
        self.assertFalse(any(c[:2] == ["docker", "stop"] for c in res1["docker_cmds"]))
        self.assertFalse(any(c[:2] == ["docker", "rm"] for c in res1["docker_cmds"]))
        self.assertFalse(any(c[:3] == ["docker", "network", "rm"] for c in res1["docker_cmds"]))

        state_file = out1 / "db-state.json"
        self.assertTrue(state_file.is_file())
        state_text = state_file.read_text(encoding="utf-8")
        state = json.loads(state_text)
        self.assertEqual(state["profile"], "full15")
        self.assertNotIn("password", state)
        self.assertNotIn("llm_api_key", state)
        self.assertNotIn("reader-secret", state_text)
        self.assertNotIn("AIza-keep-test", state_text)
        self.assertTrue(Path(state["connection_path"]).is_file())
        self.addCleanup(lambda: __import__("shutil").rmtree(state["run_dir"], ignore_errors=True))

        # Run 2: --reuse-db switching to groq
        out2 = self.root / "run2_reuse_groq"
        docker_cmds2: list[list[str]] = []
        installed_payloads: list[dict] = []
        sub_calls2: list[list[str]] = []
        ingest2: list[tuple[str, str]] = []

        snap = state["snapshot"]
        expected_snap_bytes = (
            f"jabuti_sql|pilot_reader|{snap['server_version_num']}|{snap['schema_fingerprint']}|t\n"
        ).encode("utf-8")

        def fake_sub2(cmd, env=None, cwd=None, check=False, capture_output=False, text=False):
            sub_calls2.append(list(cmd))
            if cmd[0] == "docker":
                docker_cmds2.append(list(cmd))
                if cmd[1] == "inspect":
                    return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        def fake_install(run_dir_arg: Path, daemon_arg: str, remote_arg: str):
            installed_payloads.append(json.loads((run_dir_arg / "connection.json").read_text(encoding="utf-8")))

        def fake_submit2(submit_argv):
            exp = Path(submit_argv[submit_argv.index("--export_dir") + 1])
            exp.mkdir(parents=True, exist_ok=True)
            return 0

        with patch("run_akoflow_benchmark.subprocess.run", side_effect=fake_sub2), \
             patch("run_akoflow_benchmark.probes._run_psql_probe",
                   return_value=subprocess.CompletedProcess(["psql"], 0, stdout=expected_snap_bytes, stderr=b"")), \
             patch("run_akoflow_benchmark.probes.install_daemon_config", side_effect=fake_install), \
             patch("run_akoflow_benchmark.submit_benchmark.main", side_effect=fake_submit2), \
             patch("run_akoflow_benchmark.ingest_run", side_effect=lambda **kw: ingest2.append((kw["results_dir"], kw["db_path"])) or (6, 12)):
            args2 = runner.parse_args([
                "--provider", "groq",
                "--model", "llama-3.3-70b-versatile",
                "--instances", "0-5",
                "--profile", "full15",
                "--reuse-db", str(state_file),
                "--prediction-image", "pred:v1",
                "--evaluation-image", "eval:v1",
                "--output", str(out2),
            ])
            rc2 = runner.run_benchmark(args2, environ={"GROQ_API_KEY": "gsk-fresh-key"})

        self.assertEqual(rc2, 0)
        # restore.py and probes.py CLI were NOT invoked
        self.assertFalse(any(len(c) >= 3 and c[2].endswith(("restore.py", "probes.py")) for c in sub_calls2))
        # Refreshed connection.json used new GROQ key
        self.assertEqual(len(installed_payloads), 1)
        self.assertEqual(installed_payloads[0]["llm_api_key"], "gsk-fresh-key")
        # Daemon secret removed, but DB container & network NOT torn down
        self.assertTrue(any(c[:5] == ["docker", "exec", "-u", "0", runner.DEFAULT_DAEMON] and c[5] == "rm" for c in docker_cmds2))
        self.assertFalse(any(c[:2] == ["docker", "stop"] for c in docker_cmds2))
        self.assertFalse(any(c[:2] == ["docker", "rm"] for c in docker_cmds2))
        self.assertFalse(any(c[:3] == ["docker", "network", "rm"] for c in docker_cmds2))
        self.assertEqual(ingest2, [(str(out2), str(out2 / "provenance.db"))])

        # Switching to scripted-sql on --reuse-db drops stale llm_api_key
        out3 = self.root / "run3_reuse_scripted"
        installed_payloads3: list[dict] = []
        with patch("run_akoflow_benchmark.subprocess.run", side_effect=fake_sub2), \
             patch("run_akoflow_benchmark.probes._run_psql_probe",
                   return_value=subprocess.CompletedProcess(["psql"], 0, stdout=expected_snap_bytes, stderr=b"")), \
             patch("run_akoflow_benchmark.probes.install_daemon_config",
                   side_effect=lambda rd, d, rc: installed_payloads3.append(json.loads((rd / "connection.json").read_text()))), \
             patch("run_akoflow_benchmark.submit_benchmark.main", side_effect=fake_submit2), \
             patch("run_akoflow_benchmark.ingest_run", return_value=(6, 12)):
            args3 = runner.parse_args([
                "--provider", "scripted-sql",
                "--model", "fixture:benchmark-sql",
                "--instances", "0-5",
                "--profile", "core14",
                "--reuse-db", str(state_file),
                "--prediction-image", "pred:v1",
                "--evaluation-image", "eval:v1",
                "--output", str(out3),
            ])
            rc3 = runner.run_benchmark(args3, environ={})
        self.assertEqual(rc3, 0)
        self.assertNotIn("llm_api_key", installed_payloads3[0])

    def test_reuse_db_refuses_full15_against_core14_state(self):
        run_dir = self.root / "kept_core14_run"
        run_dir.mkdir()
        snap = _write_fake_operator_artifacts(run_dir, profile="core14")
        state_path = self.root / "core14_state.json"
        runner.write_db_state_file(
            state_path,
            db_name="jabuti-bench-core14",
            net_name="jabuti-bench-core14-net",
            profile="core14",
            statement_timeout="30s",
            run_dir=run_dir,
            snapshot=snap,
        )
        args = runner.parse_args([
            "--provider", "scripted-sql",
            "--model", "fixture:benchmark-sql",
            "--instances", "all",
            "--profile", "full15",
            "--reuse-db", str(state_path),
            "--output", str(self.root / "out_bad_reuse"),
        ])
        with self.assertRaisesRegex(ValueError, "Cannot run --profile full15 against a 'core14' database"):
            runner.validate_plan_inputs(args, environ={})


class TestDecodingConfigIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _run_mocked_pipeline(
        self,
        argv_extra: list[str],
        *,
        environ: dict[str, str],
        submit_rc: int = 0,
        submit_raises: Exception | None = None,
        profile: str = "core14",
        llm_key_value: str | None = None,
    ):
        captured_workflow_yaml: list[str] = []
        stdout_buf = io.StringIO()

        def fake_subprocess_run(cmd, env=None, cwd=None, check=False, capture_output=False, text=False):
            if cmd[0] == "docker":
                if cmd[1:3] == ["image", "inspect"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
                if cmd[1] == "inspect":
                    return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if len(cmd) >= 3 and cmd[2].endswith("restore.py"):
                _write_fake_operator_artifacts(Path(env["RUN"]), profile=profile, llm_key=llm_key_value)
                return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        def fake_submit_main(submit_argv):
            wf_path = Path(submit_argv[submit_argv.index("--workflow") + 1])
            captured_workflow_yaml.append(wf_path.read_text(encoding="utf-8"))
            export_dir = Path(submit_argv[submit_argv.index("--export_dir") + 1])
            export_dir.mkdir(parents=True, exist_ok=True)
            if submit_raises is not None:
                raise submit_raises
            return submit_rc

        with patch("run_akoflow_benchmark.subprocess.run", side_effect=fake_subprocess_run), \
             patch("run_akoflow_benchmark.submit_benchmark.main", side_effect=fake_submit_main), \
             patch("run_akoflow_benchmark.ingest_run", return_value=(2, 4)), \
             contextlib.redirect_stdout(stdout_buf):
            args = runner.parse_args(argv_extra)
            rc = runner.run_benchmark(args, environ=environ)

        return {
            "rc": rc,
            "workflow_yaml": captured_workflow_yaml[0] if captured_workflow_yaml else "",
            "stdout": stdout_buf.getvalue(),
        }

    def test_defaults_preserved_without_decoding_flags(self):
        out = self.root / "defaults_out"
        argv = [
            "--provider", "gemini",
            "--model", "gemini-3.1-flash-lite",
            "--instances", "0-1",
            "--prediction-image", "pred:v1",
            "--evaluation-image", "eval:v1",
            "--output", str(out),
        ]
        env = {"GEMINI_API_KEY": "AIza-secret-default-test"}
        plan = runner.validate_plan_inputs(runner.parse_args(argv), environ=env)
        self.assertEqual(
            plan.decoding_config,
            DecodingConfig(temperature=0.5, top_p=0.9, max_tokens=2500, max_tokens_param="max_tokens"),
        )
        self.assertEqual(
            plan.decoding_sources,
            {
                "temperature": "default",
                "top_p": "default",
                "max_tokens": "default",
                "max_tokens_param": "default",
            },
        )
        self.assertIsNone(plan.model_config_path)

        res = self._run_mocked_pipeline(argv, environ=env, llm_key_value="AIza-secret-default-test")
        self.assertEqual(res["rc"], 0)
        self.assertNotIn("--temperature", res["workflow_yaml"])
        self.assertNotIn("--top_p", res["workflow_yaml"])
        self.assertNotIn("--max_tokens", res["workflow_yaml"])
        self.assertNotIn("--max_tokens_param", res["workflow_yaml"])
        self.assertIn(
            "Decoding parameters: temperature=0.5 (default), top_p=0.9 (default), "
            "max_tokens=2500 (default), max_tokens_param=max_tokens (default)",
            res["stdout"],
        )

        decoding_meta_path = out / "operator-metadata" / "decoding-config.json"
        self.assertTrue(decoding_meta_path.is_file())
        raw_text = decoding_meta_path.read_text(encoding="utf-8")
        self.assertNotIn("AIza-secret-default-test", raw_text)
        self.assertNotIn("reader-secret", raw_text)
        payload = json.loads(raw_text)
        self.assertEqual(payload, {
            "schema_version": runner.DECODING_PROVENANCE_SCHEMA_VERSION,
            "provider": "gemini",
            "model": "gemini-3.1-flash-lite",
            "parameters": {
                "temperature": 0.5,
                "top_p": 0.9,
                "max_tokens": 2500,
                "max_tokens_param": "max_tokens",
            },
            "sources": {
                "temperature": "default",
                "top_p": "default",
                "max_tokens": "default",
                "max_tokens_param": "default",
            },
            "model_config_path": None,
        })

    def test_direct_cli_decoding_flags(self):
        out = self.root / "cli_flags_out"
        argv = [
            "--provider", "openai",
            "--model", "o3-mini",
            "--instances", "0-1",
            "--temperature", "0.0",
            "--top-p", "none",
            "--max-tokens", "8192",
            "--max-tokens-param", "max_completion_tokens",
            "--prediction-image", "pred:v1",
            "--evaluation-image", "eval:v1",
            "--output", str(out),
        ]
        env = {"OPENAI_API_KEY": "sk-secret-cli-test"}
        plan = runner.validate_plan_inputs(runner.parse_args(argv), environ=env)
        self.assertEqual(
            plan.decoding_config,
            DecodingConfig(
                temperature=0.0,
                top_p=None,
                max_tokens=8192,
                max_tokens_param="max_completion_tokens",
            ),
        )
        self.assertEqual(
            plan.decoding_sources,
            {
                "temperature": "cli",
                "top_p": "cli",
                "max_tokens": "cli",
                "max_tokens_param": "cli",
            },
        )

        res = self._run_mocked_pipeline(argv, environ=env, llm_key_value="sk-secret-cli-test")
        self.assertEqual(res["rc"], 0)
        self.assertIn(
            "--temperature 0.0 --top_p none --max_tokens 8192 --max_tokens_param max_completion_tokens",
            res["workflow_yaml"],
        )
        self.assertIn(
            "Decoding parameters: temperature=0.0 (cli), top_p=none (cli), "
            "max_tokens=8192 (cli), max_tokens_param=max_completion_tokens (cli)",
            res["stdout"],
        )

        decoding_meta_path = out / "operator-metadata" / "decoding-config.json"
        raw_text = decoding_meta_path.read_text(encoding="utf-8")
        self.assertNotIn("sk-secret-cli-test", raw_text)
        payload = json.loads(raw_text)
        self.assertEqual(payload["parameters"], {
            "temperature": 0.0,
            "top_p": None,
            "max_tokens": 8192,
            "max_tokens_param": "max_completion_tokens",
        })
        self.assertEqual(payload["sources"], {
            "temperature": "cli",
            "top_p": "cli",
            "max_tokens": "cli",
            "max_tokens_param": "cli",
        })

    def test_model_config_and_cli_override_precedence(self):
        example_yaml = runner.METHOD_DIR / "configs" / "model_params.example.yaml"
        self.assertTrue(example_yaml.is_file())
        env = {"OPENAI_API_KEY": "sk-secret-cfg-test"}

        # 1. Pure example YAML config for openai/o3-mini
        out_yaml = self.root / "o3_yaml_out"
        argv_yaml = [
            "--provider", "openai",
            "--model", "o3-mini",
            "--instances", "0-1",
            "--model-config", str(example_yaml),
            "--prediction-image", "pred:v1",
            "--evaluation-image", "eval:v1",
            "--output", str(out_yaml),
        ]
        plan_yaml = runner.validate_plan_inputs(runner.parse_args(argv_yaml), environ=env)
        self.assertEqual(
            plan_yaml.decoding_config,
            DecodingConfig(
                temperature=None,
                top_p=None,
                max_tokens=8192,
                max_tokens_param="max_completion_tokens",
            ),
        )
        self.assertEqual(
            plan_yaml.decoding_sources,
            {
                "temperature": "model-config:openai/o3-mini",
                "top_p": "model-config:openai/o3-mini",
                "max_tokens": "model-config:openai/o3-mini",
                "max_tokens_param": "model-config:openai/o3-mini",
            },
        )
        self.assertEqual(plan_yaml.model_config_path, example_yaml)

        # 2. Example YAML + CLI --max-tokens 4096 override
        out_override = self.root / "o3_override_out"
        argv_override = [
            "--provider", "openai",
            "--model", "o3-mini",
            "--instances", "0-1",
            "--model-config", str(example_yaml),
            "--max-tokens", "4096",
            "--prediction-image", "pred:v1",
            "--evaluation-image", "eval:v1",
            "--output", str(out_override),
        ]
        plan_override = runner.validate_plan_inputs(runner.parse_args(argv_override), environ=env)
        self.assertEqual(
            plan_override.decoding_config,
            DecodingConfig(
                temperature=None,
                top_p=None,
                max_tokens=4096,
                max_tokens_param="max_completion_tokens",
            ),
        )
        self.assertEqual(
            plan_override.decoding_sources,
            {
                "temperature": "model-config:openai/o3-mini",
                "top_p": "model-config:openai/o3-mini",
                "max_tokens": "cli",
                "max_tokens_param": "model-config:openai/o3-mini",
            },
        )
        res = self._run_mocked_pipeline(argv_override, environ=env, llm_key_value="sk-secret-cfg-test")
        self.assertEqual(res["rc"], 0)
        self.assertIn(
            "--temperature none --top_p none --max_tokens 4096 --max_tokens_param max_completion_tokens",
            res["workflow_yaml"],
        )
        payload = json.loads((out_override / "operator-metadata" / "decoding-config.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["parameters"]["max_tokens"], 4096)
        self.assertIsNone(payload["parameters"]["temperature"])
        self.assertIsNone(payload["parameters"]["top_p"])
        self.assertEqual(payload["parameters"]["max_tokens_param"], "max_completion_tokens")
        self.assertEqual(payload["sources"]["max_tokens"], "cli")
        self.assertEqual(payload["sources"]["temperature"], "model-config:openai/o3-mini")
        self.assertEqual(payload["model_config_path"], str(example_yaml))

        # 3. Temp JSON config with defaults + model entry + CLI override
        tmp_json = self.root / "custom_decoding.json"
        tmp_json.write_text(
            json.dumps({
                "schema_version": "jabuti-model-config-v1",
                "defaults": {"temperature": 0.1},
                "models": {
                    "openai/o3-mini": {
                        "temperature": None,
                        "top_p": None,
                        "max_tokens": 8192,
                        "max_tokens_param": "max_completion_tokens",
                    }
                },
            }),
            encoding="utf-8",
        )
        out_json = self.root / "o3_json_out"
        plan_json = runner.validate_plan_inputs(
            runner.parse_args([
                "--provider", "openai",
                "--model", "o3-mini",
                "--instances", "0-1",
                "--model-config", str(tmp_json),
                "--max-tokens", "4096",
                "--output", str(out_json),
            ]),
            environ=env,
        )
        self.assertEqual(
            plan_json.decoding_config,
            DecodingConfig(
                temperature=None,
                top_p=None,
                max_tokens=4096,
                max_tokens_param="max_completion_tokens",
            ),
        )
        self.assertEqual(plan_json.decoding_sources["max_tokens"], "cli")
        self.assertEqual(plan_json.decoding_sources["temperature"], "model-config:openai/o3-mini")

        # 4. Temp YAML config with defaults fallback + built-in fallback
        tmp_yaml = self.root / "custom_defaults.yaml"
        tmp_yaml.write_text(
            "schema_version: jabuti-model-config-v1\n"
            "defaults:\n"
            "  temperature: 0.2\n",
            encoding="utf-8",
        )
        plan_defaults_yaml = runner.validate_plan_inputs(
            runner.parse_args([
                "--provider", "scripted-sql",
                "--model", "fixture:benchmark-sql",
                "--instances", "0-1",
                "--model-config", str(tmp_yaml),
                "--output", str(self.root / "yaml_defaults_out"),
            ]),
            environ={},
        )
        self.assertEqual(plan_defaults_yaml.decoding_config.temperature, 0.2)
        self.assertEqual(plan_defaults_yaml.decoding_sources["temperature"], "model-config:defaults")
        self.assertEqual(plan_defaults_yaml.decoding_sources["top_p"], "default")

    def test_fail_fast_validation_before_docker_or_postgres(self):
        missing_cfg = self.root / "does_not_exist.yaml"
        malformed_cfg = self.root / "malformed.json"
        malformed_cfg.write_text("{not valid json", encoding="utf-8")

        cases = [
            ("temp_out_of_range", ["--temperature", "3.0"]),
            ("top_p_zero", ["--top-p", "0"]),
            ("max_tokens_zero", ["--max-tokens", "0"]),
            ("missing_model_config", ["--model-config", str(missing_cfg)]),
            ("malformed_model_config", ["--model-config", str(malformed_cfg)]),
        ]
        for label, extra_flags in cases:
            with self.subTest(case=label):
                out = self.root / f"fail_fast_{label}"
                err_buf = io.StringIO()
                with patch("run_akoflow_benchmark.subprocess.run") as sub_run, \
                     contextlib.redirect_stderr(err_buf):
                    rc = runner.main([
                        "--provider", "scripted-sql",
                        "--model", "fixture:benchmark-sql",
                        "--instances", "0-1",
                        "--output", str(out),
                        *extra_flags,
                    ])
                self.assertEqual(rc, 1)
                sub_run.assert_not_called()
                self.assertFalse(out.exists())
                self.assertIn("ERROR:", err_buf.getvalue())

    def test_configs_excluded_from_docker_build_context_tag(self):
        self.assertIn("configs", runner.TOP_LEVEL_BUILD_CONTEXT_EXCLUDES)
        self.assertNotIn("configs", runner.BUILD_CONTEXT_EXCLUDES)

        staged_method = self.root / "method_copy"
        shutil.copytree(
            runner.METHOD_DIR,
            staged_method,
            ignore=shutil.ignore_patterns("output", "logs", "__pycache__", ".git", ".pytest_cache", ".mypy_cache"),
        )
        ignore_fn = runner._make_copytree_ignore(staged_method)
        self.assertIn(
            "configs",
            ignore_fn(str(staged_method), ["configs", "akoflow", "run_akoflow_benchmark.py"]),
        )
        self.assertNotIn(
            "configs",
            ignore_fn(str(staged_method / "spider_agent"), ["configs", "agent", "__init__.py"]),
        )

        args = runner.parse_args([
            "--provider", "scripted-sql",
            "--model", "fixture:benchmark-sql",
            "--instances", "0-1",
            "--output", str(self.root / "tag_out"),
        ])
        plan = runner.validate_plan_inputs(args, environ={}, method_dir=staged_method)

        def fake_inspect_ok(cmd, cwd=None, check=False, capture_output=False, text=False):
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

        with patch("run_akoflow_benchmark.subprocess.run", side_effect=fake_inspect_ok):
            pred1, eval1, ctx1 = runner.prepare_and_build_images(plan, method_dir=staged_method)
        try:
            self.assertIsNotNone(ctx1)
            self.assertFalse((ctx1 / "configs").exists())
            self.assertTrue((ctx1 / "spider_agent" / "configs" / "__init__.py").is_file())
            self.assertTrue((ctx1 / "spider_agent" / "configs" / "general.py").is_file())
            self.assertTrue((ctx1 / "spider_agent" / "agent" / "decoding_config.py").is_file())
            tag1 = runner.compute_build_context_tag(ctx1)
        finally:
            if ctx1 is not None:
                shutil.rmtree(ctx1, ignore_errors=True)

        # Create and modify files under top-level configs/ inside the method directory
        configs_dir = staged_method / "configs"
        configs_dir.mkdir(exist_ok=True)
        (configs_dir / "sweep_override.yaml").write_text(
            "schema_version: jabuti-model-config-v1\ndefaults:\n  temperature: 0.0\n",
            encoding="utf-8",
        )
        example_copy = configs_dir / "model_params.example.yaml"
        example_copy.write_text("# modified config file\n", encoding="utf-8")

        with patch("run_akoflow_benchmark.subprocess.run", side_effect=fake_inspect_ok):
            pred2, eval2, ctx2 = runner.prepare_and_build_images(plan, method_dir=staged_method)
        try:
            self.assertIsNotNone(ctx2)
            self.assertFalse((ctx2 / "configs").exists())
            self.assertTrue((ctx2 / "spider_agent" / "configs" / "__init__.py").is_file())
            self.assertTrue((ctx2 / "spider_agent" / "configs" / "general.py").is_file())
            self.assertTrue((ctx2 / "spider_agent" / "agent" / "decoding_config.py").is_file())
            tag2 = runner.compute_build_context_tag(ctx2)
        finally:
            if ctx2 is not None:
                shutil.rmtree(ctx2, ignore_errors=True)

        self.assertEqual(tag1, tag2)
        self.assertEqual(pred1, pred2)
        self.assertEqual(eval1, eval2)

        # Modifying nested spider_agent/configs/general.py MUST remain in context and change the tag
        nested_general = staged_method / "spider_agent" / "configs" / "general.py"
        nested_general.write_text(
            nested_general.read_text(encoding="utf-8") + "\n# tag sensitivity check\n",
            encoding="utf-8",
        )
        with patch("run_akoflow_benchmark.subprocess.run", side_effect=fake_inspect_ok):
            pred3, eval3, ctx3 = runner.prepare_and_build_images(plan, method_dir=staged_method)
        try:
            self.assertIsNotNone(ctx3)
            self.assertTrue((ctx3 / "spider_agent" / "configs" / "general.py").is_file())
            tag3 = runner.compute_build_context_tag(ctx3)
        finally:
            if ctx3 is not None:
                shutil.rmtree(ctx3, ignore_errors=True)

        self.assertNotEqual(tag1, tag3)
        self.assertNotEqual(pred1, pred3)
        self.assertNotEqual(eval1, eval3)

    def test_reuse_db_sweep_updates_decoding_flags_without_restore(self):
        kept_run_dir = self.root / "kept_db_run"
        kept_run_dir.mkdir()
        snap = _write_fake_operator_artifacts(kept_run_dir, profile="core14", llm_key="AIza-old-key")
        state_file = self.root / "db-state.json"
        runner.write_db_state_file(
            state_file,
            db_name="jabuti-bench-sweep",
            net_name="jabuti-bench-sweep-net",
            profile="core14",
            statement_timeout="30s",
            run_dir=kept_run_dir,
            snapshot=snap,
        )

        expected_snap_bytes = (
            f"jabuti_sql|pilot_reader|{snap['server_version_num']}|{snap['schema_fingerprint']}|t\n"
        ).encode("utf-8")
        sub_calls: list[list[str]] = []
        captured_workflow_yaml: list[str] = []

        def fake_sub(cmd, env=None, cwd=None, check=False, capture_output=False, text=False):
            sub_calls.append(list(cmd))
            if cmd[0] == "docker" and cmd[1] == "inspect":
                return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        def fake_submit(submit_argv):
            wf_path = Path(submit_argv[submit_argv.index("--workflow") + 1])
            captured_workflow_yaml.append(wf_path.read_text(encoding="utf-8"))
            exp = Path(submit_argv[submit_argv.index("--export_dir") + 1])
            exp.mkdir(parents=True, exist_ok=True)
            return 0

        out_sweep = self.root / "sweep_temp0"
        with patch("run_akoflow_benchmark.subprocess.run", side_effect=fake_sub), \
             patch(
                 "run_akoflow_benchmark.probes._run_psql_probe",
                 return_value=subprocess.CompletedProcess(["psql"], 0, stdout=expected_snap_bytes, stderr=b""),
             ), \
             patch("run_akoflow_benchmark.probes.install_daemon_config"), \
             patch("run_akoflow_benchmark.submit_benchmark.main", side_effect=fake_submit), \
             patch("run_akoflow_benchmark.ingest_run", return_value=(2, 4)), \
             contextlib.redirect_stdout(io.StringIO()):
            args = runner.parse_args([
                "--provider", "groq",
                "--model", "llama-3.3-70b-versatile",
                "--instances", "0-1",
                "--profile", "core14",
                "--reuse-db", str(state_file),
                "--temperature", "0.0",
                "--max-tokens", "4096",
                "--prediction-image", "pred:v1",
                "--evaluation-image", "eval:v1",
                "--output", str(out_sweep),
            ])
            rc = runner.run_benchmark(args, environ={"GROQ_API_KEY": "gsk-sweep-secret"})

        self.assertEqual(rc, 0)
        self.assertFalse(any(len(c) >= 3 and c[2].endswith(("restore.py", "probes.py")) for c in sub_calls))
        wf_yaml = captured_workflow_yaml[0]
        self.assertIn("--temperature 0.0 --max_tokens 4096", wf_yaml)
        self.assertNotIn("--top_p", wf_yaml)
        self.assertNotIn("--max_tokens_param", wf_yaml)

        decoding_meta_path = out_sweep / "operator-metadata" / "decoding-config.json"
        self.assertTrue(decoding_meta_path.is_file())
        raw_text = decoding_meta_path.read_text(encoding="utf-8")
        self.assertNotIn("gsk-sweep-secret", raw_text)
        payload = json.loads(raw_text)
        self.assertEqual(payload["parameters"], {
            "temperature": 0.0,
            "top_p": 0.9,
            "max_tokens": 4096,
            "max_tokens_param": "max_tokens",
        })
        self.assertEqual(payload["sources"], {
            "temperature": "cli",
            "top_p": "default",
            "max_tokens": "cli",
            "max_tokens_param": "default",
        })

    def test_decoding_metadata_preserved_when_submit_raises(self):
        out = self.root / "submit_exc_out"
        with self.assertRaisesRegex(RuntimeError, "daemon timeout"):
            self._run_mocked_pipeline(
                [
                    "--provider", "groq",
                    "--model", "llama-3.3-70b-versatile",
                    "--instances", "0-1",
                    "--temperature", "0.0",
                    "--prediction-image", "pred:v1",
                    "--evaluation-image", "eval:v1",
                    "--output", str(out),
                ],
                environ={"GROQ_API_KEY": "gsk-exc-secret"},
                submit_raises=RuntimeError("daemon timeout"),
                llm_key_value="gsk-exc-secret",
            )
        decoding_meta_path = out / "operator-metadata" / "decoding-config.json"
        self.assertTrue(decoding_meta_path.is_file())
        raw_text = decoding_meta_path.read_text(encoding="utf-8")
        self.assertNotIn("gsk-exc-secret", raw_text)
        payload = json.loads(raw_text)
        self.assertEqual(payload["parameters"]["temperature"], 0.0)
        self.assertEqual(payload["sources"]["temperature"], "cli")


if __name__ == "__main__":
    unittest.main()
