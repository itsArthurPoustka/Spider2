"""Unit tests for multi-task benchmark runner, SQL parity, and outcome separation."""
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4

from akoflow import benchmark_task as bt
from spider_agent.agent.action import Bash, Terminate
from spider_agent.envs.live_shell import parse_psql
from spider_agent.envs.pilot_shell import connection_env


REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_DIR = REPO_ROOT / "examples"


def _sample_snapshot():
    return {
        "pair_id": str(uuid4()),
        "archive_sha256": "a" * 64,
        "source_revision": "rev-001",
        "restore_profile": "full15",
        "restore_log_sha256": "b" * 64,
        "cluster_id": "12345",
        "server_version_num": "160015",
        "schema_fingerprint": "c" * 64,
    }


def _stage_sample_bundle(root: Path, instances: str = "0-2"):
    dictionary = root / "dicionario_dados_Jabuti.pdf"
    dictionary.write_bytes(b"%PDF-1.4 sample")
    bundle = root / "bundle"
    roster = bt.stage_benchmark(EXAMPLES_DIR / "jabuti.jsonl", dictionary, bundle, instances=instances)
    return bundle, roster


class LiveShellParityTests(unittest.TestCase):
    def test_line_comments_allowed_and_literals_preserved(self):
        cmd = (
            "psql -U postgres -d jabuti_sql --csv -c "
            "\"-- inspect institutions\n"
            "SELECT '-- keep literal' AS note, COUNT(*) AS total FROM public.instituicao; -- trailing\" "
            "> result.csv"
        )
        argv, output, record = parse_psql(cmd)
        self.assertEqual(output, "result.csv")
        self.assertEqual(record["requested_login"], "postgres")
        self.assertEqual(argv[argv.index("-U") + 1], "pilot_reader")
        self.assertIn("'-- keep literal'", argv[-1])

    def test_backslash_copy_rewritten_to_stdout_with_destination(self):
        cases = [
            (
                r"""psql -U postgres jabuti_sql -c "\copy (SELECT id FROM public.instituicao LIMIT 5) TO 'result.csv' WITH CSV HEADER" """,
                "COPY (SELECT id FROM public.instituicao LIMIT 5) TO STDOUT WITH CSV HEADER",
                "result.csv",
            ),
            (
                r"""psql -c '\COPY (WITH cte AS (SELECT 1 AS x) SELECT * FROM cte) TO chosen.csv CSV HEADER'""",
                "COPY (WITH cte AS (SELECT 1 AS x) SELECT * FROM cte) TO STDOUT WITH CSV HEADER",
                "chosen.csv",
            ),
            (
                r"""psql -c "\copy (SELECT '(ok)' FROM public.leitos) TO '/workspace/out_1.csv' WITH (FORMAT csv, HEADER true)" """,
                "COPY (SELECT '(ok)' FROM public.leitos) TO STDOUT WITH CSV HEADER",
                "out_1.csv",
            ),
        ]
        for command, expected_sql, expected_out in cases:
            with self.subTest(command=command):
                argv, output, record = parse_psql(command)
                self.assertEqual(output, expected_out)
                self.assertEqual(record["output"], expected_out)
                self.assertEqual(argv[-1], expected_sql)

    def test_rejects_unsafe_copy_comments_and_ddl_dml(self):
        bad_commands = [
            r"""psql -c "\copy (SELECT 1) FROM 'in.csv' CSV HEADER" """,
            r"""psql -c "\copy public.instituicao TO 'out.csv' CSV HEADER" """,
            r"""psql -c "\copy (SELECT 1) TO PROGRAM 'cat' CSV HEADER" """,
            r"""psql -c "\copy (SELECT 1) TO '../escape.csv' CSV HEADER" """,
            r"""psql -c "\copy (SELECT 1) TO 'result.csv' WITH CSV HEADER" > other.csv""",
            "psql -c 'SELECT 1; DROP TABLE public.instituicao'",
            "psql -c 'SELECT /* comment */ 1'",
            "psql -c '\\! env'",
            "psql -c 'INSERT INTO public.instituicao VALUES (1)'",
            "psql -c 'UPDATE public.instituicao SET nome = 1'",
            "psql -c 'DELETE FROM public.instituicao'",
            "psql -c 'TRUNCATE public.instituicao'",
            "psql -c 'ALTER TABLE public.instituicao ADD COLUMN x int'",
            "psql -c 'CREATE TABLE evil (x int)'",
            "psql -c 'GRANT ALL ON public.instituicao TO PUBLIC'",
            "psql -c 'REVOKE ALL ON public.instituicao FROM PUBLIC'",
            "psql -c 'SET ROLE postgres'",
            "psql -c 'SELECT set_config($$a$$, $$b$$, false)'",
            "psql -h other -c 'SELECT 1'",
            "psql --host=other -c 'SELECT 1'",
            "psql -p 5432 -c 'SELECT 1'",
            "psql --port 5432 -c 'SELECT 1'",
            "psql postgresql://pilot_reader@localhost/jabuti_sql -c 'SELECT 1'",
            "psql -c \"SELECT $$'$$; DELETE FROM foo; SELECT $$'$$\"",
            "psql -c 'SELECT $tag$foo$tag$'",
            "psql -c 'COPY (SELECT 1 AS \") TO STDOUT\") TO '\\''/tmp/x'\\'''",
        ]
        for cmd in bad_commands:
            with self.subTest(command=cmd), self.assertRaises(ValueError):
                parse_psql(cmd)


class PilotShellEnvTests(unittest.TestCase):
    def test_statement_timeout_and_secret_isolation(self):
        cfg = {
            "host": "127.0.0.1",
            "port": 55432,
            "password": "db-secret",
            "llm_api_key": "sk-secret-must-not-leak",
            "llm_base_url": "https://api.groq.com/openai/v1",
        }
        with patch("spider_agent.envs.pilot_shell.connection_config", return_value=cfg):
            with patch.dict(os.environ, {}, clear=True):
                env = connection_env()
                self.assertIn("-c statement_timeout=5000", env["PGOPTIONS"])
                self.assertIn("-c default_transaction_read_only=on", env["PGOPTIONS"])
                self.assertNotIn("llm_api_key", env)
                self.assertNotIn("sk-secret-must-not-leak", json.dumps(env))

            with patch.dict(os.environ, {"JABUTI_STATEMENT_TIMEOUT_MS": "30000"}, clear=True):
                env = connection_env()
                self.assertIn("-c statement_timeout=30000", env["PGOPTIONS"])

            for bad in (999, 120001, True, "bad"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    connection_env(statement_timeout_ms=bad)


class BenchmarkStagingAndSnapshotTests(unittest.TestCase):
    def test_stage_benchmark_strips_gold_and_validates_roster(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle, roster = _stage_sample_bundle(root, instances="0-2")
            self.assertEqual(roster["schema_version"], bt.SCHEMA_VERSION)
            self.assertEqual(roster["tasks"], ["local_jabuti_000", "local_jabuti_001", "local_jabuti_002"])
            roster_disk = json.loads((bundle / "roster.json").read_text(encoding="utf-8"))
            self.assertEqual(roster_disk, roster)

            for tid in roster["tasks"]:
                task_dir = bundle / tid
                manifest = task_dir / "tasks.jsonl"
                record = json.loads(manifest.read_text(encoding="utf-8").strip())
                self.assertNotIn("gold_sql", record)
                self.assertEqual(record["instance_id"], tid)
                digests = bt.task_input_digests(manifest, task_dir, tid)
                self.assertEqual(digests, roster["bundles"][tid])

            with self.assertRaises(ValueError):
                bt.stage_benchmark(EXAMPLES_DIR / "jabuti.jsonl", root / "dicionario_dados_Jabuti.pdf", bundle, instances="0")

            extra = bundle / "local_jabuti_000" / "unexpected.txt"
            extra.write_text("oops", encoding="utf-8")
            with self.assertRaises(ValueError):
                bt.task_input_digests(bundle / "local_jabuti_000" / "tasks.jsonl", bundle / "local_jabuti_000", "local_jabuti_000")

    def test_validate_and_check_benchmark_snapshot(self):
        snap = bt.validate_benchmark_snapshot(_sample_snapshot())
        ok_obs = f"jabuti_sql|pilot_reader|160015|{snap['schema_fingerprint']}|t\n".encode("utf-8")
        bt.check_benchmark_snapshot(ok_obs, snap)

        for bad_obs in (
            f"jabuti_sql|postgres|160015|{snap['schema_fingerprint']}|t\n".encode("utf-8"),
            f"jabuti_sql|pilot_reader|160015|{'f' * 64}|t\n".encode("utf-8"),
            f"jabuti_sql|pilot_reader|160015|{snap['schema_fingerprint']}|f\n".encode("utf-8"),
        ):
            with self.subTest(bad_obs=bad_obs), self.assertRaises(ValueError):
                bt.check_benchmark_snapshot(bad_obs, snap)

        bad_snap = dict(snap, restore_profile="unknown")
        with self.assertRaises(ValueError):
            bt.validate_benchmark_snapshot(bad_snap)

    def test_endpoint_validation_and_scripted_sql_actions(self):
        self.assertEqual(bt.validate_endpoint("https://api.groq.com/openai/v1/", "groq"), "https://api.groq.com/openai/v1")
        self.assertEqual(bt.validate_endpoint("http://host.docker.internal:11434/v1", "ollama"), "http://host.docker.internal:11434/v1")
        for bad in (
            "http://api.groq.com/openai/v1",
            "https://user:pass@api.groq.com/openai/v1",
            "ftp://localhost/v1",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                bt.validate_endpoint(bad, "groq")

        for tid in ("local_jabuti_000", "local_jabuti_003", "local_jabuti_016"):
            msgs = []
            for step in range(3):
                ok, text = bt.scripted_sql_provider({"messages": msgs}, task_id=tid)
                self.assertTrue(ok)
                if step < 2:
                    action = Bash.parse_action_from_text(text)
                    self.assertIsNotNone(action)
                    if step == 1:
                        _, out, _ = parse_psql(action.code)
                        self.assertEqual(out, "chosen.csv")
                else:
                    action = Terminate.parse_action_from_text(text)
                    self.assertIsNotNone(action)
                    self.assertEqual(action.output, "chosen.csv")
                msgs.append({"role": "assistant"})


class BenchmarkOutcomeSeparationTests(unittest.TestCase):
    def _run_with_mocks(self, *, run_result=None, run_side_effect=None, snapshot_after_error=None, create_chosen=True):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle, _ = _stage_sample_bundle(root, instances="0")
            handoff = root / "handoff"
            mnt_dir = root / "mnt"
            mnt_dir.mkdir()
            task_dir = bundle / "local_jabuti_000"
            for name in bt.REAL_RESOURCES:
                shutil.copyfile(task_dir / name, mnt_dir / name)

            snap = _sample_snapshot()
            cfg = {
                "host": "127.0.0.1",
                "port": 55432,
                "password": "secret",
                "snapshot": snap,
            }

            mock_env = MagicMock()
            mock_env.mnt_dir = str(mnt_dir)
            mock_env.shell.sql_history = [{"output": "chosen.csv", "exit_code": 0}]
            if snapshot_after_error is not None:
                mock_env.check_benchmark_snapshot.side_effect = [None, snapshot_after_error]

            mock_agent = MagicMock()
            mock_agent.system_message = "system prompt"
            mock_agent.t_llm_ms = 12.5
            mock_agent.t_db_ms = 3.5
            mock_agent.tokens_prompt = 100
            mock_agent.tokens_completion = 20
            mock_agent.tokens_total = 120
            mock_agent.llm_retries = 0
            mock_agent.get_trajectory.return_value = {
                "Task": "q",
                "system_message": "system prompt",
                "trajectory": [{"observation": "o", "thought": "t", "action": "a", "response": "r"}],
            }
            if run_side_effect is not None:
                mock_agent.run.side_effect = run_side_effect
            else:
                def _fake_run():
                    if create_chosen:
                        (mnt_dir / "chosen.csv").write_text(
                            "tipo_de_gestao,total_instituicoes\nMUNICIPAL,10\n",
                            encoding="utf-8",
                        )
                    return run_result
                mock_agent.run.side_effect = _fake_run

            with patch.object(bt, "connection_config", return_value=cfg), \
                 patch.object(bt, "LiveActivityEnvironment", return_value=mock_env), \
                 patch.object(bt, "PromptAgent", return_value=mock_agent):
                exit_code = bt.run_benchmark_task(
                    task_id="local_jabuti_000",
                    model="scripted-sql",
                    provider="scripted-sql",
                    bundle_dir=bundle,
                    handoff_dir=handoff,
                )

            out_dir = handoff / "local_jabuti_000"
            entries = {p.name: p.read_bytes() for p in out_dir.iterdir()}
            return exit_code, entries

    def test_completed_outcome_writes_receipt_and_exits_zero(self):
        code, entries = self._run_with_mocks(run_result=(True, "chosen.csv"), create_chosen=True)
        self.assertEqual(code, 0)
        self.assertIn("receipt.json", entries)
        self.assertNotIn("failure.json", entries)
        receipt = json.loads(entries["receipt.json"])
        self.assertEqual(receipt["outcome"], "completed")
        self.assertIsNone(receipt["failure_reason"])
        self.assertEqual(receipt["schema_version"], bt.SCHEMA_VERSION)
        self.assertEqual(receipt["snapshot_checks"], ["before", "after"])
        self.assertEqual(set(receipt["files"].keys()), {
            "result.csv", "metrics.json", "trajectory.json", "sql_history.json", "task_provenance.json",
        })
        metrics = json.loads(entries["metrics.json"])
        self.assertEqual(metrics["exit_code"], 0)
        self.assertEqual(metrics["outcome"], "completed")

    def test_benchmark_failure_writes_receipt_and_exits_zero(self):
        code, entries = self._run_with_mocks(run_result=(False, ""), create_chosen=False)
        self.assertEqual(code, 0)
        self.assertIn("receipt.json", entries)
        self.assertNotIn("failure.json", entries)
        self.assertEqual(entries["result.csv"], b"output\n\n")
        receipt = json.loads(entries["receipt.json"])
        self.assertEqual(receipt["outcome"], "benchmark_failure")
        self.assertEqual(receipt["failure_reason"], "max_steps_or_unfinished")
        metrics = json.loads(entries["metrics.json"])
        self.assertEqual(metrics["exit_code"], 0)
        self.assertEqual(metrics["outcome"], "benchmark_failure")

        code_rep, entries_rep = self._run_with_mocks(run_result=(False, "ERROR: Repeated action"), create_chosen=False)
        self.assertEqual(code_rep, 0)
        self.assertEqual(json.loads(entries_rep["receipt.json"])["failure_reason"], "repeated_action")

        code_miss, entries_miss = self._run_with_mocks(run_result=(True, "missing.csv"), create_chosen=False)
        self.assertEqual(code_miss, 0)
        self.assertEqual(json.loads(entries_miss["receipt.json"])["failure_reason"], "missing_file")

        code_bad_path, entries_bad_path = self._run_with_mocks(run_result=(True, "../etc/passwd"), create_chosen=False)
        self.assertEqual(code_bad_path, 0)
        self.assertIn("receipt.json", entries_bad_path)
        self.assertNotIn("failure.json", entries_bad_path)
        self.assertEqual(entries_bad_path["result.csv"], b"output\n\n")
        bad_receipt = json.loads(entries_bad_path["receipt.json"])
        self.assertEqual(bad_receipt["outcome"], "benchmark_failure")
        self.assertTrue(bad_receipt["failure_reason"].startswith("invalid_answer_path:"))

    def test_infrastructure_failure_writes_failure_json_no_receipt_and_exits_one(self):
        code, entries = self._run_with_mocks(run_side_effect=bt.ProviderInfraError("rate limit 503"))
        self.assertEqual(code, 1)
        self.assertIn("failure.json", entries)
        self.assertNotIn("receipt.json", entries)
        failure = json.loads(entries["failure.json"])
        self.assertEqual(failure["outcome"], "infrastructure_failure")
        self.assertIn("ProviderInfraError", failure["failure_reason"])
        self.assertEqual(failure["exit_code"], 1)

        code_snap, entries_snap = self._run_with_mocks(
            run_result=(True, "chosen.csv"),
            snapshot_after_error=ValueError("snapshot mismatch"),
        )
        self.assertEqual(code_snap, 1)
        self.assertIn("failure.json", entries_snap)
        self.assertNotIn("receipt.json", entries_snap)
        self.assertEqual(json.loads(entries_snap["failure.json"])["outcome"], "infrastructure_failure")

    def test_cloud_provider_secret_loading_and_live_shell_timeout(self):
        from spider_agent.envs.live_activity import LiveShell

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle, _ = _stage_sample_bundle(root, instances="0")
            handoff = root / "handoff"
            mnt_dir = root / "mnt"
            mnt_dir.mkdir()
            for name in bt.REAL_RESOURCES:
                shutil.copyfile(bundle / "local_jabuti_000" / name, mnt_dir / name)

            cfg = {
                "host": "127.0.0.1",
                "port": 55432,
                "password": "secret",
                "llm_api_key": "gsk_test_from_root_config",
                "snapshot": _sample_snapshot(),
            }
            mock_env = MagicMock()
            mock_env.mnt_dir = str(mnt_dir)
            mock_env.shell.sql_history = []
            mock_agent = MagicMock()
            mock_agent.system_message = "sys"
            mock_agent.t_llm_ms = 1.0
            mock_agent.t_db_ms = 1.0
            mock_agent.tokens_prompt = 10
            mock_agent.tokens_completion = 5
            mock_agent.tokens_total = 15
            mock_agent.llm_retries = 0
            mock_agent.get_trajectory.return_value = {"Task": "q", "system_message": "sys", "trajectory": []}

            def _fake_run():
                (mnt_dir / "chosen.csv").write_text("col\n1\n", encoding="utf-8")
                return True, "chosen.csv"

            mock_agent.run.side_effect = _fake_run

            with patch.object(bt, "connection_config", return_value=cfg), \
                 patch.object(bt, "LiveActivityEnvironment", return_value=mock_env), \
                 patch.object(bt, "PromptAgent", return_value=mock_agent) as agent_cls:
                code = bt.run_benchmark_task(
                    task_id="local_jabuti_000",
                    model="llama-3.3-70b-versatile",
                    provider="groq",
                    bundle_dir=bundle,
                    handoff_dir=handoff,
                    statement_timeout_ms=30000,
                    psql_timeout_s=45,
                )
            self.assertEqual(code, 0)
            self.assertEqual(agent_cls.call_args.kwargs["api_key"], "gsk_test_from_root_config")
            self.assertEqual(agent_cls.call_args.kwargs["base_url"], "https://api.groq.com/openai/v1")

        shell = LiveShell(psql_timeout_s=45, statement_timeout_ms=30000)
        proc_result = MagicMock(returncode=0)
        with patch.dict(os.environ, {"JABUTI_SQL_CONFIG": "/trusted/runtime.json"}, clear=True), \
             patch("spider_agent.envs.live_activity.subprocess.run", return_value=proc_result) as sub_run:
            status, _ = shell.exec_run(["bash", "-c", "psql -c 'SELECT 1'"], "/workspace")
        self.assertEqual(status, 0)
        self.assertEqual(sub_run.call_args.kwargs["timeout"], 45)
        self.assertEqual(sub_run.call_args.kwargs["env"], {
            "JABUTI_SQL_CONFIG": "/trusted/runtime.json",
            "JABUTI_STATEMENT_TIMEOUT_MS": "30000",
        })

        import subprocess
        with patch.dict(os.environ, {"JABUTI_SQL_CONFIG": "/trusted/runtime.json"}, clear=True), \
             patch("spider_agent.envs.live_activity.subprocess.run",
                   side_effect=subprocess.TimeoutExpired(cmd="live_shell.py", timeout=45)):
            t_status, t_obs = shell.exec_run(["bash", "-c", "psql -c 'SELECT 1'"], "/workspace")
        self.assertEqual(t_status, 124)
        self.assertIn(b"timed out after 45s", t_obs)
        self.assertEqual(shell.sql_history[-1]["exit_code"], 124)

    def test_resolve_model_name_preserves_vendor_namespaces(self):
        self.assertEqual(bt._resolve_model_name("openai/gpt-oss-120b", "groq"), "openai/gpt-oss-120b")
        self.assertEqual(bt._resolve_model_name("openai/gpt-4o", "openrouter"), "openai/gpt-4o")
        self.assertEqual(bt._resolve_model_name("groq/llama-3.3-70b-versatile", "groq"), "llama-3.3-70b-versatile")
        self.assertEqual(bt._resolve_model_name("vllm/qwen2.5-coder:32b", "ollama"), "qwen2.5-coder:32b")

    def test_cli_stage_subcommand(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dictionary = root / "dict.pdf"
            dictionary.write_bytes(b"%PDF-1.4")
            out = root / "staged"
            code = bt.main([
                "stage",
                str(EXAMPLES_DIR / "jabuti.jsonl"),
                str(dictionary),
                str(out),
                "--instances",
                "0-1",
            ])
            self.assertEqual(code, 0)
            roster = json.loads((out / "roster.json").read_text(encoding="utf-8"))
            self.assertEqual(roster["tasks"], ["local_jabuti_000", "local_jabuti_001"])

    def test_decoding_parameters_forwarded_and_recorded_in_receipt_and_provenance(self):
        for provider, model in (("scripted-sql", "scripted-sql"), ("openai", "gpt-5")):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                bundle, _ = _stage_sample_bundle(root, instances="0")
                handoff = root / "handoff"
                mnt_dir = root / "mnt"
                mnt_dir.mkdir()
                for name in bt.REAL_RESOURCES:
                    shutil.copyfile(bundle / "local_jabuti_000" / name, mnt_dir / name)

                cfg = {
                    "host": "127.0.0.1",
                    "port": 55432,
                    "password": "secret",
                    "llm_api_key": "sk-test",
                    "snapshot": _sample_snapshot(),
                }
                mock_env = MagicMock()
                mock_env.mnt_dir = str(mnt_dir)
                mock_env.shell.sql_history = []
                mock_agent = MagicMock()
                mock_agent.system_message = "sys"
                mock_agent.t_llm_ms = 2.0
                mock_agent.t_db_ms = 1.0
                mock_agent.tokens_prompt = 10
                mock_agent.tokens_completion = 5
                mock_agent.tokens_total = 15
                mock_agent.llm_retries = 0
                mock_agent.get_trajectory.return_value = {"Task": "q", "system_message": "sys", "trajectory": []}

                def _fake_run():
                    (mnt_dir / "chosen.csv").write_text("col\n1\n", encoding="utf-8")
                    return True, "chosen.csv"

                mock_agent.run.side_effect = _fake_run

                with patch.object(bt, "connection_config", return_value=cfg), \
                     patch.object(bt, "LiveActivityEnvironment", return_value=mock_env), \
                     patch.object(bt, "PromptAgent", return_value=mock_agent) as agent_cls:
                    code = bt.run_benchmark_task(
                        task_id="local_jabuti_000",
                        model=model,
                        provider=provider,
                        bundle_dir=bundle,
                        handoff_dir=handoff,
                        temperature=0.0,
                        top_p=None,
                        max_tokens=8192,
                        max_tokens_param="max_completion_tokens",
                    )

                self.assertEqual(code, 0)
                self.assertEqual(agent_cls.call_args.kwargs["temperature"], 0.0)
                self.assertIsNone(agent_cls.call_args.kwargs["top_p"])
                self.assertEqual(agent_cls.call_args.kwargs["max_tokens"], 8192)
                self.assertEqual(agent_cls.call_args.kwargs["max_tokens_param"], "max_completion_tokens")

                out_dir = handoff / "local_jabuti_000"
                receipt = json.loads((out_dir / "receipt.json").read_text(encoding="utf-8"))
                self.assertEqual(receipt["parameters"]["temperature"], 0.0)
                self.assertIsNone(receipt["parameters"]["top_p"])
                self.assertEqual(receipt["parameters"]["max_tokens"], 8192)
                self.assertEqual(receipt["parameters"]["max_tokens_param"], "max_completion_tokens")

                prov = json.loads((out_dir / "task_provenance.json").read_text(encoding="utf-8"))
                activity_attrs = next(iter(prov["activity"].values()))
                self.assertEqual(activity_attrs["jabuti:temperature"], 0.0)
                self.assertIsNone(activity_attrs["jabuti:top_p"])
                self.assertEqual(activity_attrs["jabuti:max_tokens"], 8192)
                self.assertEqual(activity_attrs["jabuti:max_tokens_param"], "max_completion_tokens")

    def test_cli_parses_optional_decoding_flags(self):
        with patch.object(bt, "run_benchmark_task", return_value=0) as mock_run:
            code = bt.main([
                "--task_id", "local_jabuti_000",
                "--model", "gpt-5",
                "--provider", "openai",
                "--temperature", "0.0",
                "--top_p", "none",
                "--max_tokens", "4096",
                "--max_tokens_param", "max_completion_tokens",
            ])
        self.assertEqual(code, 0)
        kwargs = mock_run.call_args.kwargs
        self.assertEqual(kwargs["temperature"], 0.0)
        self.assertIsNone(kwargs["top_p"])
        self.assertEqual(kwargs["max_tokens"], 4096)
        self.assertEqual(kwargs["max_tokens_param"], "max_completion_tokens")

        with patch.object(bt, "run_benchmark_task", return_value=0) as mock_run_none:
            code_none = bt.main([
                "--task_id", "local_jabuti_000",
                "--model", "gpt-5",
                "--provider", "openai",
                "--temperature", "none",
                "--max_tokens", "none",
            ])
        self.assertEqual(code_none, 0)
        kwargs_none = mock_run_none.call_args.kwargs
        self.assertIsNone(kwargs_none["temperature"])
        self.assertIsNone(kwargs_none["max_tokens"])
        self.assertEqual(kwargs_none["top_p"], 0.9)
        self.assertEqual(kwargs_none["max_tokens_param"], "max_tokens")

    def test_fail_fast_validation_before_creating_handoff_dir(self):
        bad_kwargs_list = [
            {"temperature": -0.1},
            {"temperature": 2.5},
            {"top_p": 0.0},
            {"top_p": 1.1},
            {"max_tokens": 0},
            {"max_tokens": 1.5},
            {"max_tokens_param": "max_output_tokens"},
        ]
        for bad_kwargs in bad_kwargs_list:
            with self.subTest(bad_kwargs=bad_kwargs), tempfile.TemporaryDirectory() as tmp:
                handoff = Path(tmp) / "handoff"
                with self.assertRaises(ValueError):
                    bt.run_benchmark_task(
                        task_id="local_jabuti_000",
                        model="m",
                        provider="scripted-sql",
                        handoff_dir=handoff,
                        **bad_kwargs,
                    )
                self.assertFalse(handoff.exists())


if __name__ == "__main__":
    unittest.main()
