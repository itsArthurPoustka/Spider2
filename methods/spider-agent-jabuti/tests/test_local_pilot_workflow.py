import hashlib
import json
import shlex
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

if __package__:
    from .test_generate_akoflow_workflow import _parse_yaml_with_ruby_or_fallback, gen
else:
    from test_generate_akoflow_workflow import _parse_yaml_with_ruby_or_fallback, gen
import evaluate_local_pilot as pilot


class LocalPilotWorkflowTests(unittest.TestCase):
    def test_sql_command_survives_spider_parser(self):
        from akoflow.pilot_fixture import scripted_provider
        from akoflow.sql_contract import SQL_COMMAND
        from spider_agent.agent.action import Bash

        _, response = scripted_provider({"model": "fixture:sql", "messages": [{"role": "assistant"}]})
        self.assertEqual(Bash.parse_action_from_text(response).code, SQL_COMMAND)

    def test_real_case_is_opt_in_and_uses_the_same_parsed_sql_command(self):
        from akoflow.pilot_fixture import scripted_provider
        from akoflow.sql_contract import REAL_ARGS, REAL_COMMAND, REAL_MODEL, REAL_TASK
        from spider_agent.agent.action import Bash

        workflow = gen.build_local_pilot("pred:trial", "eval:trial", "study", "1", "2Gi",
                                         real_task=True, sql_config_path="/trusted/runtime.json")
        predict, evaluate = workflow["spec"]["activities"]
        self.assertIn(REAL_MODEL, predict["run"])
        self.assertEqual(predict["expectedOutputs"], [f"handoff/{REAL_TASK}/receipt.json"])
        self.assertEqual(evaluate["dependsOn"], ["predict"])
        self.assertTrue(evaluate["run"].endswith("--real-task"))
        _, response = scripted_provider({"model": REAL_MODEL, "messages": [{"role": "assistant"}]})
        self.assertEqual(Bash.parse_action_from_text(response).code, REAL_COMMAND)
        self.assertEqual(shlex.split(REAL_COMMAND), ["psql", *REAL_ARGS, ">", "chosen.csv"])

    def test_real_bundle_projects_gold_and_rejects_unexpected_resources(self):
        from akoflow.real_task import real_input_digests, stage
        from akoflow.sql_contract import REAL_TASK

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            examples = Path(__file__).resolve().parents[1] / "examples"
            dictionary = root / "source.pdf"
            dictionary.write_bytes(b"test dictionary")
            bundle = root / "staged"
            expected = stage(examples / "jabuti.jsonl", dictionary, bundle)
            manifest = bundle / "tasks.jsonl"
            self.assertNotIn("gold_sql", json.loads(manifest.read_text()))
            self.assertEqual(real_input_digests(manifest, bundle / REAL_TASK), expected)
            (bundle / REAL_TASK / "extra").symlink_to(manifest)
            with self.assertRaises(ValueError):
                real_input_digests(manifest, bundle / REAL_TASK)

    def test_real_snapshot_and_gold_require_matching_attestations(self):
        from akoflow.real_task import check_snapshot, validate_snapshot
        from akoflow.sql_contract import REAL_TASK

        snapshot = validate_snapshot(dict(pair_id=str(uuid4()), archive_sha256="a" * 64,
                                          source_revision="rev", restore_profile="profile",
                                          restore_log_sha256="b" * 64, cluster_id="123",
                                          server_version_num="160015", table_sha256="c" * 64))
        check_snapshot(f"jabuti_sql|pilot_reader|160015|{snapshot['table_sha256']}|t\n".encode(), snapshot)
        with self.assertRaises(ValueError):
            check_snapshot(b"jabuti_sql|postgres|160015|wrong", snapshot)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gold = root / "gold"
            gold.mkdir()
            data = b"municipio_id,quantidade_mantenedoras\n1,4\n"
            (root / f"{REAL_TASK}.csv").write_bytes(data)
            (gold / f"{REAL_TASK}.csv").write_bytes(data)
            lineage = root / "lineage.json"
            self.assertNotIn("score", pilot.real_score(root, gold, snapshot, None))
            evidence = {key: snapshot[key] for key in
                        ("archive_sha256", "source_revision", "restore_profile", "table_sha256")}
            evidence.update(task_id=REAL_TASK, gold_sha256=pilot.sha256(data))
            lineage.write_text(json.dumps(evidence))
            self.assertEqual(pilot.real_score(root, gold, snapshot, lineage)["score"], 1)
            evidence["table_sha256"] = "d" * 64
            lineage.write_text(json.dumps(evidence))
            with self.assertRaises(ValueError):
                pilot.real_score(root, gold, snapshot, lineage)

    def test_sql_generation_pins_model_and_config_path(self):
        path = "/some/runtime dir/current-fixture"
        workflow = gen.build_local_pilot("pred:trial", "eval:trial", "study", "1", "2Gi",
                                         sql_pilot=True, sql_config_path=path)
        predict, evaluate = workflow["spec"]["activities"]
        argv = shlex.split(predict["run"])
        self.assertEqual(argv[0], "JABUTI_SQL_CONFIG=" + path)
        self.assertEqual(argv[argv.index("--model") + 1], "fixture:sql")
        self.assertEqual(evaluate["run"], "python /app/evaluate_local_pilot.py --sql-pilot")
        with self.assertRaises(ValueError):
            gen.build_local_pilot("pred:trial", "eval:trial", "study", "1", "2Gi",
                                  sql_pilot=True, sql_config_path="relative")

    def test_generation_uses_native_handoff_and_two_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "workflow.yaml"
            images = ["--prediction-image", "pilot-predict:1", "--evaluation-image", "pilot-evaluate:1"]
            args = ["--local-pilot", *images, "--output_yaml", str(path)]
            self.assertEqual(gen.main(args), 0)
            workflow = _parse_yaml_with_ruby_or_fallback(str(path))
            self.assertEqual(workflow["name"], "jabuti-local-scripted-pilot")
            predict, evaluate = workflow["spec"]["activities"]
            self.assertEqual((predict["image"], evaluate["image"]), ("pilot-predict:1", "pilot-evaluate:1"))
            self.assertEqual(evaluate["dependsOn"], [predict["name"]])
            self.assertEqual(evaluate["run"], "python /app/evaluate_local_pilot.py")
            self.assertIn("--output_dir handoff/local_jabuti_000", predict["run"])
            self.assertIn("--akoflow --scripted-pilot", predict["run"])
            self.assertNotIn("gold", predict["run"])
            self.assertNotIn("/shared/", path.read_text())
            self.assertIn("retained/prediction/task_provenance.json", evaluate["expectedOutputs"])
            for bad in (["--local-pilot"], args + ["--instances", "all"], images,
                        ["--local-pilot", "--prediction-image", "same", "--evaluation-image", "same"]):
                with self.subTest(bad=bad):
                    self.assertEqual(gen.main(bad), 1)


class PilotEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.inputs = self.root / "handoff" / pilot.TASK
        self.inputs.mkdir(parents=True)
        self.gold = self.root / "gold"
        self.gold.mkdir()
        (self.gold / f"{pilot.TASK}.csv").write_text("expected\n1\n")
        result = b"output\n1.005\n"
        self.attempt = str(uuid4())
        prompt = "Synthetic pilot prompt"
        self.manifest_digest = pilot.sha256(b"synthetic manifest")
        self.activity_id = f"pilot:attempt-{self.attempt}"
        self.input_id = f"pilot:input-{self.manifest_digest}"
        self.answer_id = f"pilot:answer-{self.attempt}"
        self.metrics = dict(task_id=pilot.TASK, instance_id=pilot.TASK, attempt_id=self.attempt,
                            model="fixture:pilot", mode=pilot.MODE, provider="scripted", exit_code=0,
                            has_result_csv=True, finished=True, done=True, step_count=1,
                            csv_sha256=pilot.sha256(result), start_time="2026-01-01T00:00:00+00:00",
                            end_time="2026-01-01T00:00:01+00:00")
        self.provenance = {
            "prefix": {"pilot": "urn:jabuti:pilot:"},
            "activity": {self.activity_id: {"prov:startTime": self.metrics["start_time"],
                                            "prov:endTime": self.metrics["end_time"],
                                            "pilot:mode": pilot.MODE, "pilot:task": pilot.TASK,
                                            "pilot:model": "fixture:pilot", "pilot:provider": "scripted"}},
            "entity": {self.input_id: {"pilot:sha256": self.manifest_digest},
                       self.answer_id: {"pilot:sha256": pilot.sha256(result)}},
            "used": {"_:i": {"prov:activity": self.activity_id, "prov:entity": self.input_id}},
            "wasGeneratedBy": {"_:a": {"prov:activity": self.activity_id, "prov:entity": self.answer_id}},
        }
        self.contents = {
            "result.csv": result,
            "metrics.json": json.dumps(self.metrics).encode(),
            "trajectory.json": json.dumps({"system_message": prompt, "trajectory": [{"action": "Terminate"}]}).encode(),
            "task_provenance.json": json.dumps(self.provenance).encode(),
        }
        self.receipt = dict(task_id=pilot.TASK, attempt_id=self.attempt, mode=pilot.MODE, outcome="completed",
                            manifest_sha256=self.manifest_digest, resource_sha256={"README.md": pilot.sha256(b"resource")},
                            prompt_sha256=pilot.sha256(prompt.encode()))

    def publish(self):
        self.receipt["files"] = {name: pilot.sha256(data) for name, data in self.contents.items()}
        for name, data in self.contents.items():
            (self.inputs / name).write_bytes(data)
        (self.inputs / "receipt.json").write_text(json.dumps(self.receipt))

    def test_sql_evaluator_requires_matching_query_and_scenario(self):
        from akoflow.sql_contract import SQL_QUERY

        self.publish()
        with self.assertRaises(ValueError):
            pilot.evaluate(self.root, self.gold, sql_pilot=True)
        sql_fields = {"scenario": "postgresql-readonly", "query_sha256": hashlib.sha256(
            SQL_QUERY.encode()).hexdigest(), "selected_answer": "chosen.csv"}
        self.metrics.update(sql_fields, model="fixture:sql")
        self.receipt.update(sql_fields)
        self.provenance["activity"][self.activity_id]["pilot:model"] = "fixture:sql"
        self.contents["metrics.json"] = json.dumps(self.metrics).encode()
        self.contents["task_provenance.json"] = json.dumps(self.provenance).encode()
        self.receipt["query_sha256"] = "0" * 64
        self.publish()
        with self.assertRaises(ValueError):
            pilot.evaluate(self.root, self.gold, sql_pilot=True)
        self.receipt.update(sql_fields)
        self.publish()
        self.assertEqual(pilot.evaluate(self.root, self.gold, sql_pilot=True)["scenario"],
                         "postgresql-readonly")

    def test_scores_with_canonical_tolerance_and_retains_exact_prediction(self):
        self.publish()
        score = pilot.evaluate(self.root, self.gold)
        self.assertEqual((score["score"], score["attempt_id"]), (1, self.attempt))
        archive = self.root / "retained"
        self.assertEqual(score, json.loads((archive / "score.json").read_text()))
        for path in self.inputs.iterdir():
            self.assertEqual(path.read_bytes(), (archive / "prediction" / path.name).read_bytes())
        with self.assertRaises(FileExistsError):
            pilot.evaluate(self.root, self.gold)

    def test_valid_wrong_prediction_scores_zero(self):
        self.publish()
        (self.gold / f"{pilot.TASK}.csv").write_text("expected\n8\n")
        self.assertEqual(pilot.evaluate(self.root, self.gold)["score"], 0)

    def test_rejects_receipted_provenance_from_another_attempt_or_entity(self):
        variants = (
            {"activity": {"pilot:foreign-attempt": self.provenance["activity"][self.activity_id]}},
            {"entity": {self.input_id: {"pilot:sha256": self.manifest_digest},
                        self.answer_id: {"pilot:sha256": self.manifest_digest}}},
            {"used": {}},
            {"wasGeneratedBy": {"_:wrong": {"prov:activity": self.activity_id, "prov:entity": self.input_id}}},
        )
        for change in variants:
            with self.subTest(section=next(iter(change))):
                self.contents["task_provenance.json"] = json.dumps({**self.provenance, **change}).encode()
                self.publish()
                with self.assertRaises(ValueError):
                    pilot.evaluate(self.root, self.gold)
        self.assertFalse((self.root / "retained").exists())

    def test_rejects_receipted_prompt_mismatch(self):
        self.receipt["prompt_sha256"] = pilot.sha256(b"unrelated prompt")
        self.publish()
        with self.assertRaises(ValueError):
            pilot.evaluate(self.root, self.gold)

    def test_dry_partial_and_foreign_handoffs_are_rejected(self):
        for field, value in (("mode", "dry-run"), ("outcome", "partial"), ("task_id", "foreign-task"),
                             ("attempt_id", str(uuid4()))):
            with self.subTest(field=field):
                original = self.receipt[field]
                self.receipt[field] = value
                self.publish()
                with self.assertRaises(ValueError):
                    pilot.evaluate(self.root, self.gold)
                self.receipt[field] = original
        self.assertFalse((self.root / "retained").exists())

    def test_rejects_stale_missing_linked_and_corrupt_files(self):
        self.publish()
        (self.inputs / "result.csv").write_text("other\n2\n")
        with self.assertRaises(ValueError):
            pilot.evaluate(self.root, self.gold)
        self.publish()
        (self.inputs / "metrics.json").unlink()
        with self.assertRaises(ValueError):
            pilot.evaluate(self.root, self.gold)
        (self.inputs / "metrics.json").symlink_to(self.inputs / "trajectory.json")
        with self.assertRaises(ValueError):
            pilot.evaluate(self.root, self.gold)
        (self.inputs / "metrics.json").unlink()
        self.publish()
        (self.inputs.parent / "foreign").mkdir()
        with self.assertRaises(ValueError):
            pilot.evaluate(self.root, self.gold)
        self.assertFalse((self.root / "retained").exists())


if __name__ == "__main__":
    unittest.main()
