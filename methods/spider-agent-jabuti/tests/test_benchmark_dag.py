import copy
import hashlib
import json
import os
from pathlib import Path
import shlex
import tempfile
import unittest
from uuid import uuid4

if __package__:
    from .test_generate_akoflow_workflow import _parse_yaml_with_ruby_or_fallback, gen
else:
    from test_generate_akoflow_workflow import _parse_yaml_with_ruby_or_fallback, gen

from akoflow import evaluate_benchmark_dag as eval_dag
from akoflow import submit_benchmark as submit


EXAMPLES_JSONL = Path(__file__).resolve().parents[1] / "examples" / "jabuti.jsonl"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_snapshot(
    *,
    cluster_id: str = "7400000000000000001",
    server_version_num: str = "160015",
    restore_profile: str = "core14",
    schema_fingerprint: str = "c" * 64,
    archive_sha256: str = "a" * 64,
) -> dict:
    return {
        "pair_id": str(uuid4()),
        "archive_sha256": archive_sha256,
        "source_revision": "rev-benchmark-1",
        "restore_profile": restore_profile,
        "restore_log_sha256": "b" * 64,
        "cluster_id": cluster_id,
        "server_version_num": server_version_num,
        "schema_fingerprint": schema_fingerprint,
    }


def _populate_task_handoff(
    handoff_dir: Path,
    task_id: str,
    csv_bytes: bytes,
    *,
    outcome: str = "completed",
    failure_reason: str | None = None,
    attempt_id: str | None = None,
    snapshot: dict | None = None,
    manifest_sha: str | None = None,
    resource_sha: dict | None = None,
) -> dict:
    task_dir = handoff_dir / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    attempt_id = attempt_id or str(uuid4())
    snapshot = snapshot or _make_snapshot()
    manifest_sha = manifest_sha or _sha256(f"manifest:{task_id}".encode())
    resource_sha = resource_sha or {
        "README.md": _sha256(b"readme"),
        "ddl.sql": _sha256(b"ddl"),
        "dicionario_dados_Jabuti.pdf": _sha256(b"pdf"),
    }
    prompt = f"System prompt for {task_id}"
    prompt_sha = _sha256(prompt.encode("utf-8"))

    trajectory = {
        "Task": f"Question for {task_id}",
        "system_message": prompt,
        "trajectory": [
            {"thought": "Query DB", "action": "Bash", "observation": "ok"},
            {"thought": "Done", "action": "Terminate", "observation": "chosen.csv"},
        ],
    }
    sql_history = [{"sql": "SELECT 1", "rows": 1}]
    csv_sha = _sha256(csv_bytes)

    metrics = {
        "schema_version": "jabuti-benchmark-v1",
        "task_id": task_id,
        "instance_id": task_id,
        "attempt_id": attempt_id,
        "mode": "benchmark-live",
        "model": "llama-3.3-70b-versatile",
        "resolved_model": "llama-3.3-70b-versatile",
        "provider": "groq",
        "outcome": outcome,
        "failure_reason": failure_reason,
        "selected_answer": "chosen.csv" if outcome == "completed" else None,
        "answer_kind": "file" if outcome == "completed" else None,
        "csv_sha256": csv_sha,
        "snapshot": snapshot,
        "steps": 2,
        "t_llm_ms": 120.5,
        "t_tool_actions_ms": 45.2,
        "total_tokens": 350,
    }

    activity_id = f"jabuti:attempt-{attempt_id}"
    input_id = f"jabuti:input-{manifest_sha}"
    answer_id = f"jabuti:answer-{attempt_id}"
    provenance = {
        "prefix": {"jabuti": "urn:jabuti:benchmark:"},
        "activity": {
            activity_id: {
                "jabuti:task": task_id,
                "jabuti:mode": "benchmark-live",
            }
        },
        "entity": {
            input_id: {"jabuti:sha256": manifest_sha},
            answer_id: {"jabuti:sha256": csv_sha},
        },
        "used": {"_:input": {"prov:activity": activity_id, "prov:entity": input_id}},
        "wasGeneratedBy": {"_:answer": {"prov:activity": activity_id, "prov:entity": answer_id}},
    }

    files_bytes = {
        "result.csv": csv_bytes,
        "metrics.json": (json.dumps(metrics, indent=2) + "\n").encode("utf-8"),
        "trajectory.json": (json.dumps(trajectory, indent=2) + "\n").encode("utf-8"),
        "sql_history.json": (json.dumps(sql_history, indent=2) + "\n").encode("utf-8"),
        "task_provenance.json": (json.dumps(provenance, indent=2) + "\n").encode("utf-8"),
    }
    for name, payload in files_bytes.items():
        (task_dir / name).write_bytes(payload)

    receipt = {
        "schema_version": "jabuti-benchmark-v1",
        "task_id": task_id,
        "attempt_id": attempt_id,
        "mode": "benchmark-live",
        "model": "llama-3.3-70b-versatile",
        "resolved_model": "llama-3.3-70b-versatile",
        "provider": "groq",
        "outcome": outcome,
        "failure_reason": failure_reason,
        "selected_answer": metrics["selected_answer"],
        "answer_kind": metrics["answer_kind"],
        "manifest_sha256": manifest_sha,
        "resource_sha256": resource_sha,
        "prompt_sha256": prompt_sha,
        "snapshot": snapshot,
        "snapshot_checks": ["before", "after"],
        "parameters": {"max_steps": 20, "wall_seconds": 600, "statement_timeout_ms": 30000},
        "files": {name: _sha256(payload) for name, payload in files_bytes.items()},
    }
    receipt_bytes = (json.dumps(receipt, indent=2) + "\n").encode("utf-8")
    (task_dir / "receipt.json").write_bytes(receipt_bytes)
    return {"receipt": receipt, "receipt_bytes": receipt_bytes, "files_bytes": files_bytes}


class BenchmarkDagGeneratorTests(unittest.TestCase):
    def test_benchmark_dag_cli_0_to_5_and_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_yaml = Path(tmp) / "benchmark.yaml"
            rc = gen.main([
                "--benchmark-dag",
                "--instances", "0-5",
                "--prediction-image", "jabuti-bench-predict:v1",
                "--evaluation-image", "jabuti-bench-eval:v1",
                "--sql-config-path", "/etc/jabuti/sql config.json",
                "--model", "qwen/qwen3-32b",
                "--output_yaml", str(out_yaml),
            ])
            self.assertEqual(rc, 0)
            doc = _parse_yaml_with_ruby_or_fallback(str(out_yaml))
            self.assertEqual(doc["name"], "jabuti-benchmark-qwen3-32b")
            self.assertEqual(doc["spec"]["namespace"], "escience-jabuti")
            activities = doc["spec"]["activities"]
            self.assertEqual(len(activities), 7)

            expected_tasks = [f"local_jabuti_{i:03d}" for i in range(6)]
            producers = activities[:-1]
            for tid, act in zip(expected_tasks, producers):
                self.assertEqual(act["name"], f"predict-{tid}")
                self.assertEqual(act["image"], "jabuti-bench-predict:v1")
                self.assertEqual(act["cpuLimit"], "1")
                self.assertEqual(act["memoryLimit"], "512Mi")
                self.assertEqual(act["expectedOutputs"], [f"handoff/{tid}/receipt.json"])
                argv = shlex.split(act["run"])
                self.assertEqual(argv[0], "JABUTI_SQL_CONFIG=/etc/jabuti/sql config.json")
                self.assertEqual(argv[1:5], ["python", "-u", "-m", "akoflow.benchmark_task"])
                self.assertEqual(argv[argv.index("--task_id") + 1], tid)
                self.assertEqual(argv[argv.index("--model") + 1], "qwen/qwen3-32b")
                self.assertEqual(argv[argv.index("--provider") + 1], "groq")
                self.assertNotIn("--base_url", argv)
                self.assertEqual(argv[argv.index("--max_steps") + 1], "20")
                self.assertEqual(argv[argv.index("--wall_seconds") + 1], "600")
                self.assertEqual(argv[argv.index("--statement_timeout_ms") + 1], "30000")

            evaluate = activities[-1]
            self.assertEqual(evaluate["name"], "evaluate")
            self.assertEqual(evaluate["image"], "jabuti-bench-eval:v1")
            self.assertEqual(evaluate["dependsOn"], [f"predict-{tid}" for tid in expected_tasks])
            self.assertEqual(evaluate["cpuLimit"], "1")
            self.assertEqual(evaluate["memoryLimit"], "1Gi")
            self.assertEqual(
                evaluate["run"],
                f"python -u -m akoflow.evaluate_benchmark_dag --expected_tasks {','.join(expected_tasks)}",
            )
            self.assertEqual(
                evaluate["expectedOutputs"],
                ["retained/evaluation_report.json", *[f"retained/{tid}/receipt.json" for tid in expected_tasks]],
            )

    def test_benchmark_dag_options_and_validation_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_yaml = Path(tmp) / "custom.yaml"
            rc = gen.main([
                "--benchmark-dag",
                "--instances", "0,1",
                "--prediction-image", "pred:v2",
                "--evaluation-image", "eval:v2",
                "--sql-config-path", "/trusted/sql.json",
                "--model", "qwen2.5-coder:32b",
                "--provider", "ollama",
                "--base-url", "http://host.docker.internal:11434/v1",
                "--memory_limit", "1Gi",
                "--max-steps", "12",
                "--wall-seconds", "300",
                "--statement-timeout-ms", "15000",
                "--workflow-name", "custom-bench",
                "--output_yaml", str(out_yaml),
            ])
            self.assertEqual(rc, 0)
            doc = _parse_yaml_with_ruby_or_fallback(str(out_yaml))
            self.assertEqual(doc["name"], "custom-bench")
            self.assertEqual(doc["spec"]["activities"][0]["memoryLimit"], "1Gi")
            argv = shlex.split(doc["spec"]["activities"][0]["run"])
            self.assertEqual(argv[argv.index("--base_url") + 1], "http://host.docker.internal:11434/v1")
            self.assertEqual(argv[argv.index("--provider") + 1], "ollama")

            base = [
                "--benchmark-dag", "--instances", "0", "--prediction-image", "pred:1",
                "--evaluation-image", "eval:1", "--sql-config-path", "/trusted/sql.json",
                "--model", "m",
            ]
            invalid_cases = [
                ["--benchmark-dag", "--instances", "0", "--prediction-image", "same:1", "--evaluation-image", "same:1", "--sql-config-path", "/a/b", "--model", "m"],
                ["--benchmark-dag", "--instances", "0", "--prediction-image", "bad img", "--evaluation-image", "eval:1", "--sql-config-path", "/a/b", "--model", "m"],
                ["--benchmark-dag", "--instances", "0", "--prediction-image", "pred:1", "--evaluation-image", "eval:1", "--sql-config-path", "relative/sql.json", "--model", "m"],
                ["--benchmark-dag", "--instances", "0", "--prediction-image", "pred:1", "--evaluation-image", "eval:1", "--sql-config-path", "/a/b\n", "--model", "m"],
                ["--benchmark-dag", "--instances", "0", "--prediction-image", "pred:1", "--evaluation-image", "eval:1", "--sql-config-path", "/a/b", "--model", ""],
                base + ["--provider", "unknown-provider"],
                base + ["--image", "extra-image"],
                ["--provider", "groq", "--output_yaml", str(out_yaml)],
            ]
            for bad in invalid_cases:
                with self.subTest(bad=bad):
                    self.assertEqual(gen.main(bad), 1)
            with self.assertRaises(SystemExit):
                gen.parse_args(["--benchmark-dag", "--local-pilot"])

    def test_build_benchmark_dag_decoding_flags_and_backward_compat(self):
        tasks = [{"instance_id": "local_jabuti_000"}]
        default_wf = gen.build_benchmark_dag(
            tasks=tasks,
            prediction_image="pred:1",
            evaluation_image="eval:1",
            sql_config_path="/trusted/sql.json",
            model="gpt-4o",
            provider="openai",
        )
        default_argv = shlex.split(default_wf["spec"]["activities"][0]["run"])
        for flag in ("--temperature", "--top_p", "--max_tokens", "--max_tokens_param"):
            self.assertNotIn(flag, default_argv)

        explicit_wf = gen.build_benchmark_dag(
            tasks=tasks,
            prediction_image="pred:1",
            evaluation_image="eval:1",
            sql_config_path="/trusted/sql.json",
            model="gpt-5",
            provider="openai",
            temperature=0.0,
            top_p=None,
            max_tokens=8192,
            max_tokens_param="max_completion_tokens",
        )
        explicit_argv = shlex.split(explicit_wf["spec"]["activities"][0]["run"])
        self.assertEqual(explicit_argv[explicit_argv.index("--temperature") + 1], "0.0")
        self.assertEqual(explicit_argv[explicit_argv.index("--top_p") + 1], "none")
        self.assertEqual(explicit_argv[explicit_argv.index("--max_tokens") + 1], "8192")
        self.assertEqual(
            explicit_argv[explicit_argv.index("--max_tokens_param") + 1],
            "max_completion_tokens",
        )

        default_param_wf = gen.build_benchmark_dag(
            tasks=tasks,
            prediction_image="pred:1",
            evaluation_image="eval:1",
            sql_config_path="/trusted/sql.json",
            model="gpt-4o",
            provider="openai",
            temperature=0.0,
            max_tokens_param="max_tokens",
        )
        default_param_argv = shlex.split(default_param_wf["spec"]["activities"][0]["run"])
        self.assertEqual(default_param_argv[default_param_argv.index("--temperature") + 1], "0.0")
        self.assertNotIn("--max_tokens_param", default_param_argv)

        for bad_kwargs in (
            {"temperature": -0.5},
            {"top_p": 0.0},
            {"max_tokens": 0},
            {"max_tokens_param": "invalid_param"},
        ):
            with self.subTest(bad_kwargs=bad_kwargs), self.assertRaises(ValueError):
                gen.build_benchmark_dag(
                    tasks=tasks,
                    prediction_image="pred:1",
                    evaluation_image="eval:1",
                    sql_config_path="/trusted/sql.json",
                    model="gpt-4o",
                    provider="openai",
                    **bad_kwargs,
                )

    def test_benchmark_dag_cli_decoding_flags_and_model_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_args = [
                "--benchmark-dag",
                "--instances", "0",
                "--prediction-image", "pred:v1",
                "--evaluation-image", "eval:v1",
                "--sql-config-path", "/trusted/sql.json",
                "--provider", "openai",
                "--model", "gpt-5",
            ]

            # 1. Direct CLI flags
            out_cli = root / "cli.yaml"
            rc = gen.main(base_args + [
                "--temperature", "0.0",
                "--top-p", "none",
                "--max-tokens", "8192",
                "--max-tokens-param", "max_completion_tokens",
                "--output_yaml", str(out_cli),
            ])
            self.assertEqual(rc, 0)
            cli_doc = _parse_yaml_with_ruby_or_fallback(str(out_cli))
            cli_argv = shlex.split(cli_doc["spec"]["activities"][0]["run"])
            self.assertEqual(cli_argv[cli_argv.index("--temperature") + 1], "0.0")
            self.assertEqual(cli_argv[cli_argv.index("--top_p") + 1], "none")
            self.assertEqual(cli_argv[cli_argv.index("--max_tokens") + 1], "8192")
            self.assertEqual(cli_argv[cli_argv.index("--max_tokens_param") + 1], "max_completion_tokens")

            # 2. JSON model-config file (with defaults and model-specific entry)
            json_cfg = root / "models.json"
            json_cfg.write_text(json.dumps({
                "schema_version": "jabuti-model-config-v1",
                "defaults": {"temperature": 0.2},
                "models": {
                    "openai/gpt-5": {
                        "temperature": None,
                        "top_p": None,
                        "max_tokens": 4096,
                        "max_tokens_param": "max_completion_tokens",
                    }
                },
            }), encoding="utf-8")
            out_json = root / "from_json.yaml"
            rc_json = gen.main(base_args + [
                "--model-config", str(json_cfg),
                "--output_yaml", str(out_json),
            ])
            self.assertEqual(rc_json, 0)
            json_doc = _parse_yaml_with_ruby_or_fallback(str(out_json))
            json_argv = shlex.split(json_doc["spec"]["activities"][0]["run"])
            self.assertEqual(json_argv[json_argv.index("--temperature") + 1], "none")
            self.assertEqual(json_argv[json_argv.index("--top_p") + 1], "none")
            self.assertEqual(json_argv[json_argv.index("--max_tokens") + 1], "4096")
            self.assertEqual(json_argv[json_argv.index("--max_tokens_param") + 1], "max_completion_tokens")

            # 3. YAML model-config with CLI override
            yaml_cfg = root / "models.yaml"
            yaml_cfg.write_text(
                "schema_version: jabuti-model-config-v1\n"
                "defaults:\n"
                "  temperature: 0.3\n"
                "models:\n"
                "  openai/gpt-5:\n"
                "    top_p: none\n"
                "    max_tokens: 4096\n"
                "    max_tokens_param: max_completion_tokens\n",
                encoding="utf-8",
            )
            out_override = root / "override.yaml"
            rc_override = gen.main(base_args + [
                "--model-config", str(yaml_cfg),
                "--temperature", "0.0",
                "--max-tokens", "none",
                "--output_yaml", str(out_override),
            ])
            self.assertEqual(rc_override, 0)
            ov_doc = _parse_yaml_with_ruby_or_fallback(str(out_override))
            ov_argv = shlex.split(ov_doc["spec"]["activities"][0]["run"])
            self.assertEqual(ov_argv[ov_argv.index("--temperature") + 1], "0.0")
            self.assertEqual(ov_argv[ov_argv.index("--top_p") + 1], "none")
            self.assertEqual(ov_argv[ov_argv.index("--max_tokens") + 1], "none")
            self.assertEqual(ov_argv[ov_argv.index("--max_tokens_param") + 1], "max_completion_tokens")

            # 4. Reject decoding flags without --benchmark-dag
            for flag_pair in (
                ["--temperature", "0.0"],
                ["--top-p", "0.9"],
                ["--max-tokens", "2500"],
                ["--max-tokens-param", "max_tokens"],
                ["--model-config", str(json_cfg)],
            ):
                with self.subTest(without_benchmark_dag=flag_pair):
                    self.assertEqual(gen.main(flag_pair + ["--output_yaml", str(root / "no.yaml")]), 1)

            # 5. Reject invalid decoding values under --benchmark-dag
            for bad_flags in (
                ["--temperature", "2.5"],
                ["--temperature", "not-a-float"],
                ["--top-p", "0.0"],
                ["--max-tokens", "0"],
                ["--max-tokens", "12.5"],
                ["--model-config", str(root / "missing.yaml")],
            ):
                with self.subTest(invalid_decoding=bad_flags):
                    self.assertEqual(gen.main(base_args + bad_flags + ["--output_yaml", str(root / "bad.yaml")]), 1)

            with self.assertRaises(SystemExit):
                gen.parse_args(base_args + ["--max-tokens-param", "invalid"])


class ParallelPlanTests(unittest.TestCase):
    def test_memory_parsing_and_lane_assignment_w3(self):
        self.assertEqual(submit.parse_memory_bytes("512Mi"), 512 * 1024 ** 2)
        self.assertEqual(submit.parse_memory_bytes("1Gi"), 1024 ** 3)
        self.assertEqual(submit.parse_memory_bytes("2Gi"), 2 * 1024 ** 3)
        self.assertEqual(submit.parse_memory_bytes("1024M"), 1024 * 1000 ** 2)
        for bad in ("", "0Gi", "-512Mi", "512Xi", "abc"):
            with self.assertRaises(ValueError):
                submit.parse_memory_bytes(bad)

        tasks = [{"instance_id": f"local_jabuti_{i:03d}"} for i in range(6)]
        spec = gen.build_benchmark_dag(
            tasks=tasks,
            prediction_image="pred:1",
            evaluation_image="eval:1",
            sql_config_path="/etc/jabuti/sql.json",
            model="llama-3.3-70b-versatile",
        )
        version = {
            "id": "wf-v1",
            "activities": [{"id": f"wf-{a['name']}", "name": a["name"]} for a in spec["spec"]["activities"]],
        }
        resource = {
            "id": "local-machine",
            "cpuCapacity": 8,
            "memoryBytes": int(5.42 * (1024 ** 3)),
        }
        scope = {"id": "scope-1"}
        top = {"id": "top-1"}
        plan = submit.build_parallel_plan(spec, version, resource, scope, top, "plan-1", concurrency=3)

        self.assertEqual(plan["source"], "manual")
        self.assertEqual(plan["algorithm"], "manual")
        self.assertEqual(plan["predicted"], {"makespanSeconds": 125, "feasible": True})
        assignments = plan["assignments"]
        self.assertEqual(len(assignments), 7)

        for i in range(6):
            a = assignments[i]
            self.assertEqual(a["coreId"], f"core-{i % 3}")
            self.assertEqual(a["orderOnResource"], i // 3)
            self.assertEqual(a["priority"], i)
            self.assertEqual(a["predictedReadyAt"], 0)
            self.assertEqual(a["predictedStartAt"], (i // 3) * 60)
            self.assertEqual(a["predictedFinishAt"], ((i // 3) + 1) * 60)
            self.assertEqual(a["predictedRuntimeSeconds"], 60)

        ev = assignments[6]
        self.assertEqual(ev["activityId"], "wf-evaluate")
        self.assertEqual(ev["coreId"], "core-0")
        self.assertEqual(ev["orderOnResource"], 2)
        self.assertEqual(ev["priority"], 6)
        self.assertEqual(ev["predictedStartAt"], 120)
        self.assertEqual(ev["predictedFinishAt"], 125)
        self.assertEqual(ev["predictedRuntimeSeconds"], 5)

    def test_memory_budget_overflow_and_cpu_bounds(self):
        tasks = [{"instance_id": f"local_jabuti_{i:03d}"} for i in range(6)]
        spec = gen.build_benchmark_dag(
            tasks=tasks,
            prediction_image="pred:1",
            evaluation_image="eval:1",
            sql_config_path="/etc/jabuti/sql.json",
            model="m",
            memory_limit="2Gi",
        )
        version = {
            "id": "wf-v1",
            "activities": [{"id": f"wf-{a['name']}", "name": a["name"]} for a in spec["spec"]["activities"]],
        }
        resource = {"id": "local", "cpuCapacity": 8, "memoryBytes": int(5.42 * (1024 ** 3))}
        with self.assertRaisesRegex(ValueError, "memory"):
            submit.build_parallel_plan(spec, version, resource, {"id": "s"}, {"id": "t"}, "p", concurrency=3)
        with self.assertRaises(ValueError):
            submit.build_parallel_plan(spec, version, resource, {"id": "s"}, {"id": "t"}, "p", concurrency=9)
        with self.assertRaises(ValueError):
            submit.build_parallel_plan(spec, version, resource, {"id": "s"}, {"id": "t"}, "p", concurrency=0)


class EvaluateBenchmarkDagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "ws"
        self.handoff = self.workspace / "handoff"
        self.handoff.mkdir(parents=True)
        self.gold = self.root / "gold"
        self.gold.mkdir()
        self.tasks = ["local_jabuti_000", "local_jabuti_001", "local_jabuti_002"]
        for tid in self.tasks:
            (self.gold / f"{tid}.csv").write_text("col,val\na,10\nb,20\n", encoding="utf-8")

    def _populate_cohort(self, snapshot=None, roster=False):
        snap = snapshot or _make_snapshot()
        bundles = {}
        # 000: right (reordered + within 1e-2 tolerance), 001: wrong, 002: benchmark_failure
        p0 = _populate_task_handoff(self.handoff, "local_jabuti_000", b"col,val\nb,20.005\na,10\n", snapshot=snap)
        p1 = _populate_task_handoff(self.handoff, "local_jabuti_001", b"col,val\na,999\nb,20\n", snapshot=snap)
        p2 = _populate_task_handoff(
            self.handoff,
            "local_jabuti_002",
            b"output\n\n",
            outcome="benchmark_failure",
            failure_reason="agent_unfinished",
            snapshot=snap,
        )
        for tid, pub in zip(self.tasks, (p0, p1, p2)):
            bundles[tid] = {
                "manifest_sha256": pub["receipt"]["manifest_sha256"],
                "resource_sha256": pub["receipt"]["resource_sha256"],
            }
        roster_path = None
        if roster:
            roster_path = self.root / "roster.json"
            roster_path.write_text(json.dumps({
                "schema_version": "jabuti-benchmark-v1",
                "tasks": self.tasks,
                "bundles": bundles,
            }), encoding="utf-8")
        return snap, roster_path

    def test_happy_path_no_denominator_censoring_and_atomic_retain(self):
        snap, roster_path = self._populate_cohort(roster=True)
        report = eval_dag.evaluate_dag(
            self.workspace, self.tasks, self.gold, EXAMPLES_JSONL, roster_path=roster_path
        )
        self.assertEqual(report["planned"], 3)
        self.assertEqual(report["completed"], 2)
        self.assertEqual(report["benchmark_failed"], 1)
        self.assertEqual(report["correct"], 1)
        self.assertAlmostEqual(report["accuracy"], 1 / 3)
        self.assertEqual(report["snapshot"], snap)
        self.assertEqual(len(report["tasks"]), 3)
        self.assertEqual(report["tasks"][2]["score"], 0)
        self.assertIn("benchmark_failure:agent_unfinished", report["tasks"][2]["error_info"])

        # Complete parent_id=0 group across all 3 personas
        self.assertEqual(report["by_parent_id"]["0"]["complete_group"], True)
        self.assertEqual(report["by_parent_id"]["0"]["correct"], 1)
        self.assertEqual(report["complete_group_consistency"]["complete_groups"], 1)
        self.assertEqual(report["complete_group_consistency"]["fully_correct"], 0)
        self.assertEqual(report["complete_group_consistency"]["consistency_rate"], 0.0)

        retained = self.workspace / "retained"
        self.assertTrue((retained / "evaluation_report.json").is_file())
        self.assertEqual(json.loads((retained / "evaluation_report.json").read_text()), report)
        for tid in self.tasks:
            for fname in eval_dag.HANDOFF_FILES:
                self.assertEqual((retained / tid / fname).read_bytes(), (self.handoff / tid / fname).read_bytes())

        with self.assertRaises(FileExistsError):
            eval_dag.evaluate_dag(self.workspace, self.tasks, self.gold, EXAMPLES_JSONL)

    def test_incomplete_parent_group_not_counted_as_complete(self):
        snap = _make_snapshot()
        _populate_task_handoff(self.handoff, "local_jabuti_000", b"col,val\na,10\nb,20\n", snapshot=snap)
        _populate_task_handoff(self.handoff, "local_jabuti_001", b"col,val\na,10\nb,20\n", snapshot=snap)
        report = eval_dag.evaluate_dag(self.workspace, self.tasks[:2], self.gold, EXAMPLES_JSONL)
        self.assertFalse(report["by_parent_id"]["0"]["complete_group"])
        self.assertEqual(report["complete_group_consistency"]["complete_groups"], 0)
        self.assertIsNone(report["complete_group_consistency"]["consistency_rate"])

    def test_rejections_preserve_no_retained_dir(self):
        snap, roster_path = self._populate_cohort(roster=True)

        # 1. Missing task
        backup = self.root / "backup_002"
        (self.handoff / "local_jabuti_002").rename(backup)
        with self.assertRaises(ValueError):
            eval_dag.evaluate_dag(self.workspace, self.tasks, self.gold, EXAMPLES_JSONL)
        backup.rename(self.handoff / "local_jabuti_002")

        # 2. Duplicate attempt_id
        dup_attempt = json.loads((self.handoff / "local_jabuti_000" / "receipt.json").read_text())["attempt_id"]
        _populate_task_handoff(
            self.handoff, "local_jabuti_001", b"col,val\na,10\nb,20\n",
            attempt_id=dup_attempt, snapshot=snap,
        )
        with self.assertRaisesRegex(ValueError, "duplicate attempt_id"):
            eval_dag.evaluate_dag(self.workspace, self.tasks, self.gold, EXAMPLES_JSONL)

        # 3. Snapshot mismatch across tasks
        _populate_task_handoff(
            self.handoff, "local_jabuti_001", b"col,val\na,10\nb,20\n",
            snapshot=_make_snapshot(cluster_id="9999999"),
        )
        with self.assertRaisesRegex(ValueError, "snapshot mismatch"):
            eval_dag.evaluate_dag(self.workspace, self.tasks, self.gold, EXAMPLES_JSONL)

        # 4. Tampered result.csv
        _populate_task_handoff(self.handoff, "local_jabuti_001", b"col,val\na,10\nb,20\n", snapshot=snap)
        (self.handoff / "local_jabuti_001" / "result.csv").write_text("tampered\n1\n")
        with self.assertRaises(ValueError):
            eval_dag.evaluate_dag(self.workspace, self.tasks, self.gold, EXAMPLES_JSONL)

        # 5. Missing provenance link
        _populate_task_handoff(self.handoff, "local_jabuti_001", b"col,val\na,10\nb,20\n", snapshot=snap)
        prov_path = self.handoff / "local_jabuti_001" / "task_provenance.json"
        prov = json.loads(prov_path.read_text())
        prov["used"] = {}
        prov_bytes = json.dumps(prov).encode("utf-8")
        prov_path.write_bytes(prov_bytes)
        rec_path = self.handoff / "local_jabuti_001" / "receipt.json"
        rec = json.loads(rec_path.read_text())
        rec["files"]["task_provenance.json"] = _sha256(prov_bytes)
        rec_path.write_text(json.dumps(rec))
        with self.assertRaisesRegex(ValueError, "used"):
            eval_dag.evaluate_dag(self.workspace, self.tasks, self.gold, EXAMPLES_JSONL)

        # 6. Symlinked artifact
        _populate_task_handoff(self.handoff, "local_jabuti_001", b"col,val\na,10\nb,20\n", snapshot=snap)
        (self.handoff / "local_jabuti_001" / "result.csv").unlink()
        (self.handoff / "local_jabuti_001" / "result.csv").symlink_to(self.gold / "local_jabuti_001.csv")
        with self.assertRaises(ValueError):
            eval_dag.evaluate_dag(self.workspace, self.tasks, self.gold, EXAMPLES_JSONL)
        (self.handoff / "local_jabuti_001" / "result.csv").unlink()

        # 7. Roster mismatch
        _populate_task_handoff(
            self.handoff, "local_jabuti_001", b"col,val\na,10\nb,20\n",
            snapshot=snap, manifest_sha="f" * 64,
        )
        with self.assertRaisesRegex(ValueError, "roster"):
            eval_dag.evaluate_dag(self.workspace, self.tasks, self.gold, EXAMPLES_JSONL, roster_path=roster_path)

        self.assertFalse(os.path.lexists(self.workspace / "retained"))


class VerifyNativeCohortTests(unittest.TestCase):
    def _build_synthetic_run_and_retained(self, root: Path, *, hyphenated: bool = True):
        tasks = ["local_jabuti_000", "local_jabuti_001", "local_jabuti_002"]
        retained = root / "retained"
        retained.mkdir()
        snap = _make_snapshot()
        run_id = "jabuti-benchmark-run-r1"
        plan_id = "jabuti-benchmark-run-plan"

        handles = []
        attempts = []
        eval_initial = []
        eval_files = []
        timings = [(100.0, 110.0), (102.0, 112.0), (110.0, 120.0)]

        for tid, (t_start, t_end) in zip(tasks, timings):
            pub = _populate_task_handoff(retained, tid, f"id\n{tid}\n".encode("utf-8"), snapshot=snap)
            normalized_tid = tid.replace("_", "-") if hyphenated else tid
            act_id = f"jabuti-benchmark-run-predict-{normalized_tid}"
            hid = f"{run_id}:{act_id}"
            r_sha = f"sha256:{_sha256(pub['receipt_bytes'])}"
            c_sha = f"sha256:{_sha256(pub['files_bytes']['result.csv'])}"
            handles.append({
                "id": hid,
                "runId": run_id,
                "activityId": act_id,
                "status": "completed",
                "exitCode": 0,
                "externalId": f"container-{tid}",
                "artifacts": {
                    "runId": run_id,
                    "activityId": act_id,
                    "attempt": 1,
                    "files": [
                        {"path": f"handoff/{tid}/receipt.json", "checksum": r_sha},
                        {"path": f"handoff/{tid}/result.csv", "checksum": c_sha},
                    ],
                },
            })
            attempts.append({
                "id": hid,
                "executionRunId": run_id,
                "activityId": act_id,
                "attempt": 1,
                "status": "completed",
                "startedAt": t_start,
                "finishedAt": t_end,
            })
            eval_initial.extend([
                {"path": f"handoff/{tid}/receipt.json", "checksum": r_sha},
                {"path": f"handoff/{tid}/result.csv", "checksum": c_sha},
            ])
            eval_files.extend([
                {"path": f"retained/{tid}/receipt.json", "checksum": r_sha},
                {"path": f"retained/{tid}/result.csv", "checksum": c_sha},
            ])

        report_bytes = json.dumps({"planned": 3, "correct": 3}).encode("utf-8")
        (retained / "evaluation_report.json").write_bytes(report_bytes)
        eval_files.append({
            "path": "retained/evaluation_report.json",
            "checksum": f"sha256:{_sha256(report_bytes)}",
        })

        eval_act = "jabuti-benchmark-run-evaluate"
        eval_hid = f"{run_id}:{eval_act}"
        handles.append({
            "id": eval_hid,
            "runId": run_id,
            "activityId": eval_act,
            "status": "completed",
            "exitCode": 0,
            "externalId": "container-eval",
            "artifacts": {
                "runId": run_id,
                "activityId": eval_act,
                "attempt": 1,
                "root": "/tmp/akoflow/eval",
                "initialSnapshot": eval_initial,
                "files": eval_files,
            },
        })
        attempts.append({
            "id": eval_hid,
            "executionRunId": run_id,
            "activityId": eval_act,
            "attempt": 1,
            "status": "completed",
            "startedAt": 120.0,
            "finishedAt": 122.0,
        })

        native_run = {
            "run": {"id": run_id, "schedulePlanId": plan_id, "mode": "real", "status": "completed"},
            "handles": handles,
            "activityAttempts": attempts,
        }
        return native_run, retained, tasks

    def test_verify_native_cohort_and_concurrency_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            native_run, retained, tasks = self._build_synthetic_run_and_retained(Path(tmp))
            attestation = submit.verify_native_cohort(native_run, retained, tasks)

            self.assertEqual(attestation["run_id"], "jabuti-benchmark-run-r1")
            self.assertEqual(attestation["plan_id"], "jabuti-benchmark-run-plan")
            self.assertEqual(set(attestation["tasks"]), set(tasks))
            conc = attestation["concurrency"]
            self.assertEqual(conc["max_observed_concurrency"], 2)
            # [102, 110] (8s, tasks 0+1) + [110, 112] (2s, tasks 1+2) = 10.0s
            self.assertAlmostEqual(conc["overlap_seconds"], 10.0)
            self.assertAlmostEqual(conc["sum_producer_runtime_s"], 30.0)
            self.assertAlmostEqual(conc["producer_makespan_s"], 20.0)
            self.assertAlmostEqual(conc["parallel_speedup"], 1.5)

            # Reject tampered receipt digest on disk
            tampered_rec_path = retained / "local_jabuti_001" / "receipt.json"
            original_rec = tampered_rec_path.read_bytes()
            tampered = json.loads(original_rec)
            tampered["selected_answer"] = "tampered.csv"
            tampered_rec_path.write_text(json.dumps(tampered))
            with self.assertRaises(ValueError):
                submit.verify_native_cohort(native_run, retained, tasks)
            tampered_rec_path.write_bytes(original_rec)

            # Reject mismatched activity ID
            bad_run = copy.deepcopy(native_run)
            bad_run["handles"][0]["activityId"] = "jabuti-benchmark-run-predict-wrong_task"
            with self.assertRaises(ValueError):
                submit.verify_native_cohort(bad_run, retained, tasks)

            # Reject non-completed run status
            failed_run = copy.deepcopy(native_run)
            failed_run["run"]["status"] = "failed"
            with self.assertRaises(ValueError):
                submit.verify_native_cohort(failed_run, retained, tasks)

            # Reject ambiguous duplicate producer handles (both hyphenated and literal)
            ambiguous_run = copy.deepcopy(native_run)
            dup_handle = copy.deepcopy(ambiguous_run["handles"][0])
            dup_handle["activityId"] = "jabuti-benchmark-run-predict-local_jabuti_000"
            ambiguous_run["handles"].append(dup_handle)
            with self.assertRaises(ValueError):
                submit.verify_native_cohort(ambiguous_run, retained, tasks)

    def test_verify_native_cohort_accepts_literal_underscore_activity_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            native_run, retained, tasks = self._build_synthetic_run_and_retained(Path(tmp), hyphenated=False)
            attestation = submit.verify_native_cohort(native_run, retained, tasks)
            self.assertEqual(
                attestation["tasks"]["local_jabuti_000"]["activity_id"],
                "jabuti-benchmark-run-predict-local_jabuti_000",
            )


if __name__ == "__main__":
    unittest.main()
