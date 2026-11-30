#!/usr/bin/env python3
"""
test_ingest_provenance_sqlite.py — Unit Tests for SQLite Provenance Ingestion
"""

import json
import os
import sqlite3
import sys
import tempfile
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PARENT_DIR = os.path.dirname(SCRIPT_DIR)
for p in (PARENT_DIR, os.path.join(PARENT_DIR, "akoflow"), os.path.join(PARENT_DIR, "provenance")):
    if p not in sys.path:
        sys.path.insert(0, p)

from ingest_provenance_sqlite import (
    extract_sql_from_action,
    init_database,
    ingest_run,
    parse_evaluation_report,
)
from provenance_queries import CATALOG, run_query


def _build_synthetic_v1_export(root_dir: str) -> str:
    """Creates a synthetic jabuti-benchmark-v1 export directory under root_dir."""
    export_dir = os.path.join(root_dir, "export-v1-test")
    retained_dir = os.path.join(export_dir, "retained")
    os.makedirs(retained_dir, exist_ok=True)

    snapshot = {
        "pair_id": "11111111-1111-4111-8111-111111111111",
        "archive_sha256": "a" * 64,
        "source_revision": "deadbeef",
        "restore_profile": "core14",
        "restore_log_sha256": "b" * 64,
        "cluster_id": "7714032208612716585",
        "server_version_num": "160015",
        "schema_fingerprint": "c" * 64,
    }

    attestation = {
        "run_id": "jabuti-v1-synth-run-1",
        "plan_id": "jabuti-v1-synth-plan",
        "expected_tasks": ["local_jabuti_000", "local_jabuti_001", "local_jabuti_002"],
        "tasks": {
            "local_jabuti_000": {
                "activity_id": "act-000",
                "attempt": 1,
                "container_id": "cont-000",
                "application_attempt_id": "att-000",
                "receipt_sha256": "d" * 64,
                "result_csv_sha256": "e" * 64,
            },
            "local_jabuti_001": {
                "activity_id": "act-001",
                "attempt": 2,
                "container_id": "cont-001",
                "application_attempt_id": "att-001",
                "receipt_sha256": "f" * 64,
                "result_csv_sha256": "1" * 64,
            },
            "local_jabuti_002": {
                "activity_id": "act-002",
                "attempt": 1,
                "container_id": "cont-002",
                "application_attempt_id": "att-002",
                "receipt_sha256": "2" * 64,
                "result_csv_sha256": "3" * 64,
            },
        },
        "concurrency": {
            "max_observed_concurrency": 3,
            "overlap_seconds": 12.5,
            "sum_producer_runtime_s": 30.0,
            "producer_makespan_s": 15.0,
            "parallel_speedup": 2.0,
        },
    }
    with open(os.path.join(export_dir, "attestation.json"), "w", encoding="utf-8") as f:
        json.dump(attestation, f)

    eval_report = {
        "schema_version": "jabuti-benchmark-v1",
        "planned": 3,
        "completed": 3,
        "benchmark_failed": 1,
        "correct": 2,
        "accuracy": 2 / 3,
        "snapshot": snapshot,
        "tasks": [
            {
                "task_id": "local_jabuti_000",
                "attempt_id": "att-000",
                "outcome": "completed",
                "score": 1,
                "error_info": None,
                "prediction_sha256": "e" * 64,
                "receipt_sha256": "d" * 64,
                "gold_sha256": "9" * 64,
                "selected_answer": "result.csv",
                "answer_kind": "file",
                "steps": 2,
                "t_llm_ms": 1200.0,
                "t_tool_actions_ms": 150.0,
                "total_tokens": 300,
            },
            {
                "task_id": "local_jabuti_001",
                "attempt_id": "att-001",
                "outcome": "completed",
                "score": 1,
                "error_info": None,
                "prediction_sha256": "1" * 64,
                "receipt_sha256": "f" * 64,
                "gold_sha256": "9" * 64,
                "selected_answer": "chosen.csv",
                "answer_kind": "file",
                "steps": 3,
                "t_llm_ms": 1400.0,
                "t_tool_actions_ms": 200.0,
                "total_tokens": 450,
            },
            {
                "task_id": "local_jabuti_002",
                "attempt_id": "att-002",
                "outcome": "benchmark_failure",
                "score": 0,
                "error_info": "max_steps_or_unfinished",
                "prediction_sha256": "3" * 64,
                "receipt_sha256": "2" * 64,
                "gold_sha256": "9" * 64,
                "selected_answer": None,
                "answer_kind": "unfinished",
                "steps": 8,
                "t_llm_ms": 4500.0,
                "t_tool_actions_ms": 50.0,
                "total_tokens": 900,
            },
        ],
    }
    with open(os.path.join(retained_dir, "evaluation_report.json"), "w", encoding="utf-8") as f:
        json.dump(eval_report, f)

    task_specs = [
        (
            "local_jabuti_000",
            "att-000",
            "completed",
            None,
            0,
            "result.csv",
            "file",
            "e" * 64,
            "tipo_de_gestao,total\nM,460136\nE,11911\nD,1980\n\"\",19\n",
            [
                {
                    "observation": "ok",
                    "thought": "export csv",
                    "action": 'Bash(code="psql -U postgres jabuti_sql -c \\"COPY (SELECT 1) TO STDOUT WITH CSV HEADER\\" > result.csv")',
                },
                {
                    "observation": "done",
                    "thought": "finish",
                    "action": 'Terminate(output="result.csv")',
                },
            ],
            2.0,
            1200.0,
            150.0,
            240,
            60,
            300,
            0,
        ),
        (
            "local_jabuti_001",
            "att-001",
            "completed",
            None,
            0,
            "chosen.csv",
            "file",
            "1" * 64,
            "tipo_de_gestao,total\nM,460136\nE,11911\nD,1980\n\"\",19\n",
            [
                {
                    "observation": "provisional",
                    "thought": "placeholder",
                    "action": 'Bash(code="printf \'status\\nprovisional\\n\' > result.csv")',
                },
                {
                    "observation": "ok",
                    "thought": "export chosen.csv",
                    "action": 'Bash(code="psql -U postgres jabuti_sql -c \\"COPY (SELECT 1) TO STDOUT WITH CSV HEADER\\" > chosen.csv")',
                },
                {
                    "observation": "done",
                    "thought": "finish",
                    "action": 'Terminate(output="chosen.csv")',
                },
            ],
            2.5,
            1400.0,
            200.0,
            350,
            100,
            450,
            1,
        ),
        (
            "local_jabuti_002",
            "att-002",
            "benchmark_failure",
            "max_steps_or_unfinished",
            0,
            None,
            "unfinished",
            "3" * 64,
            "output\n\n",
            [
                {
                    "observation": "err",
                    "thought": "try psql",
                    "action": 'Bash(code="psql -U postgres jabuti_sql -c \'SELECT 1\'")',
                }
            ] * 8,
            5.0,
            4500.0,
            50.0,
            700,
            200,
            900,
            2,
        ),
    ]

    for (
        tid, attempt_id, outcome, failure_reason, exit_code, selected_answer,
        answer_kind, csv_sha, csv_body, traj_steps, elapsed_s, t_llm, t_tool,
        p_tok, c_tok, t_tok, retries,
    ) in task_specs:
        tdir = os.path.join(retained_dir, tid)
        os.makedirs(tdir, exist_ok=True)
        with open(os.path.join(tdir, "result.csv"), "w", encoding="utf-8") as f:
            f.write(csv_body)

        receipt = {
            "schema_version": "jabuti-benchmark-v1",
            "task_id": tid,
            "attempt_id": attempt_id,
            "mode": "benchmark-live",
            "model": "gemini-3.1-flash-lite",
            "resolved_model": "gemini-3.1-flash-lite",
            "provider": "gemini",
            "outcome": outcome,
            "failure_reason": failure_reason,
            "selected_answer": selected_answer,
            "answer_kind": answer_kind,
            "prompt_sha256": "p" * 64,
            "snapshot": snapshot,
            "files": {"result.csv": csv_sha},
        }
        with open(os.path.join(tdir, "receipt.json"), "w", encoding="utf-8") as f:
            json.dump(receipt, f)

        metrics = {
            "task_id": tid,
            "instance_id": tid,
            "attempt_id": attempt_id,
            "schema_version": "jabuti-benchmark-v1",
            "mode": "benchmark-live",
            "model": "gemini-3.1-flash-lite",
            "resolved_model": "gemini-3.1-flash-lite",
            "provider": "gemini",
            "outcome": outcome,
            "failure_reason": failure_reason,
            "exit_code": exit_code,
            "step_count": len(traj_steps),
            "csv_sha256": csv_sha,
            "selected_answer": selected_answer,
            "answer_kind": answer_kind,
            "start_time": "2026-11-30T18:36:42+00:00",
            "end_time": "2026-11-30T18:36:45+00:00",
            "elapsed_seconds": elapsed_s,
            "t_llm_ms": t_llm,
            "t_tool_actions_ms": t_tool,
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "total_tokens": t_tok,
            "llm_retries": retries,
            "snapshot": snapshot,
        }
        with open(os.path.join(tdir, "metrics.json"), "w", encoding="utf-8") as f:
            json.dump(metrics, f)

        with open(os.path.join(tdir, "trajectory.json"), "w", encoding="utf-8") as f:
            json.dump({"Task": f"Question for {tid}", "trajectory": traj_steps}, f)

        prov = {
            "prefix": {"jabuti": "urn:jabuti:benchmark:"},
            "activity": {
                f"jabuti:attempt-{attempt_id}": {
                    "prov:startTime": "2026-11-30T18:36:42+00:00",
                    "prov:endTime": "2026-11-30T18:36:45+00:00",
                    "jabuti:task": tid,
                }
            },
            "entity": {
                f"jabuti:answer-{attempt_id}": {"jabuti:sha256": csv_sha}
            },
        }
        with open(os.path.join(tdir, "task_provenance.json"), "w", encoding="utf-8") as f:
            json.dump(prov, f)

    return export_dir


class TestIngestProvenanceSQLite(unittest.TestCase):
    def test_extract_sql_from_action(self):
        cmd = 'Bash(code="psql -U postgres jabuti_sql -c \\"SELECT 1 FROM table\\")'
        self.assertEqual(extract_sql_from_action(cmd), "SELECT 1 FROM table")

        cmd2 = "Bash(code='psql -U postgres jabuti_sql -c \\'SELECT count(*) FROM test\\'\')"
        self.assertEqual(extract_sql_from_action(cmd2), "SELECT count(*) FROM test")

        self.assertIsNone(extract_sql_from_action('Bash(code="ls -la")'))
        self.assertIsNone(extract_sql_from_action(""))

    def test_init_database(self):
        conn = sqlite3.connect(":memory:")
        init_database(conn)
        cur = conn.cursor()

        # Check tables exist
        cur.execute("SELECT name FROM sqlite_master WHERE type='table';")
        tables = {row[0] for row in cur.fetchall()}
        self.assertIn("runs", tables)
        self.assertIn("task_provenance", tables)
        self.assertIn("task_steps", tables)

        # Check views exist
        cur.execute("SELECT name FROM sqlite_master WHERE type='view';")
        views = {row[0] for row in cur.fetchall()}
        self.assertIn("v_persona_summary", views)
        self.assertIn("v_difficulty_summary", views)
        self.assertIn("v_sql_actions", views)
        conn.close()

    def test_ingest_v1_export_and_run_all_catalog_queries(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            export_dir = _build_synthetic_v1_export(tmpdir)
            db_path = os.path.join(tmpdir, "v1_provenance.db")

            tasks_count, steps_count = ingest_run(export_dir, db_path)
            self.assertEqual(tasks_count, 3)
            self.assertEqual(steps_count, 13)

            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()

            run_row = cur.execute("SELECT * FROM runs").fetchone()
            self.assertIsNotNone(run_row)
            self.assertEqual(run_row["run_id"], "jabuti-v1-synth-run-1")
            self.assertEqual(run_row["schema_version"], "jabuti-benchmark-v1")
            self.assertEqual(run_row["total_tasks"], 3)
            self.assertEqual(run_row["correct_tasks"], 2)
            self.assertAlmostEqual(run_row["accuracy"], 0.6667, places=4)
            self.assertEqual(run_row["max_observed_concurrency"], 3)
            self.assertAlmostEqual(run_row["overlap_seconds"], 12.5)
            self.assertAlmostEqual(run_row["producer_makespan_sec"], 15.0)
            self.assertAlmostEqual(run_row["parallel_speedup"], 2.0)
            self.assertEqual(run_row["restore_profile"], "core14")
            self.assertEqual(run_row["schema_fingerprint"], "c" * 64)

            t0 = cur.execute(
                "SELECT * FROM task_provenance WHERE task_id='local_jabuti_000'"
            ).fetchone()
            self.assertEqual(t0["persona"], "Cidadã Leiga")
            self.assertEqual(t0["difficulty"], "simple")
            self.assertEqual(t0["parent_group"], "0")
            self.assertEqual(t0["export_syntax"], "COPY_TO_STDOUT")
            self.assertEqual(t0["pred_rows"], 4)
            self.assertEqual(t0["gold_rows"], 4)
            self.assertAlmostEqual(t0["t_total_ms"], 2000.0)
            self.assertAlmostEqual(t0["t_db_ms"], 150.0)
            self.assertEqual(t0["tokens_prompt"], 240)
            self.assertEqual(t0["tokens_completion"], 60)
            self.assertEqual(t0["tokens_total"], 300)
            self.assertEqual(t0["llm_retries"], 0)
            self.assertEqual(t0["native_activity_id"], "act-000")
            self.assertEqual(t0["native_attempt"], 1)
            self.assertEqual(t0["native_container_id"], "cont-000")

            t1 = cur.execute(
                "SELECT * FROM task_provenance WHERE task_id='local_jabuti_001'"
            ).fetchone()
            self.assertEqual(t1["selected_answer"], "chosen.csv")
            self.assertEqual(t1["export_syntax"], "COPY_TO_STDOUT")
            self.assertEqual(t1["llm_retries"], 1)
            self.assertEqual(t1["native_attempt"], 2)

            t2 = cur.execute(
                "SELECT * FROM task_provenance WHERE task_id='local_jabuti_002'"
            ).fetchone()
            self.assertEqual(t2["outcome"], "benchmark_failure")
            self.assertEqual(t2["status"], "benchmark_failure")
            self.assertEqual(t2["pred_rows"], 0)
            self.assertEqual(t2["is_correct"], 0)
            self.assertEqual(t2["error_info"], "max_steps_or_unfinished")
            self.assertEqual(t2["export_syntax"], "NONE")
            conn.close()

            # All 18 catalog queries must execute cleanly
            self.assertEqual(len(CATALOG), 18)
            for qid in CATALOG:
                cols, rows = run_query(db_path, qid)
                self.assertIsInstance(cols, list)
                self.assertIsInstance(rows, list)

    def test_ingest_direct_retained_resolves_parent_attestation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            export_dir = _build_synthetic_v1_export(tmpdir)
            retained_dir = os.path.join(export_dir, "retained")
            db_path = os.path.join(tmpdir, "retained_direct.db")

            tasks_count, _ = ingest_run(retained_dir, db_path)
            self.assertEqual(tasks_count, 3)

            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            run_row = conn.execute("SELECT * FROM runs").fetchone()
            self.assertEqual(run_row["run_id"], "jabuti-v1-synth-run-1")
            self.assertEqual(run_row["max_observed_concurrency"], 3)
            self.assertAlmostEqual(run_row["parallel_speedup"], 2.0)

            t0 = conn.execute(
                "SELECT native_activity_id, native_container_id FROM task_provenance WHERE task_id='local_jabuti_000'"
            ).fetchone()
            self.assertEqual(t0["native_activity_id"], "act-000")
            self.assertEqual(t0["native_container_id"], "cont-000")
            conn.close()

    def test_ingest_legacy_run_directory_regression(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            legacy_dir = os.path.join(tmpdir, "legacy-qwen-run")
            t0_dir = os.path.join(legacy_dir, "local_jabuti_000")
            spider_dir = os.path.join(t0_dir, "spider")
            os.makedirs(spider_dir, exist_ok=True)

            eval_report = {
                "per_task_results": [
                    {
                        "instance_id": "local_jabuti_000",
                        "score": 1,
                        "error_info": None,
                        "pred_rows": 4,
                        "gold_rows": 4,
                    }
                ]
            }
            with open(os.path.join(legacy_dir, "evaluation_report.json"), "w", encoding="utf-8") as f:
                json.dump(eval_report, f)

            metrics = {
                "instance_id": "local_jabuti_000",
                "model": "qwen2.5-coder:32b",
                "provider": "ollama",
                "step_count": 2,
                "exit_code": 0,
                "t_total_ms": 12000.0,
                "t_llm_ms": 10000.0,
                "t_db_ms": 500.0,
                "tokens_prompt": 400,
                "tokens_completion": 50,
                "tokens_total": 450,
                "export_syntax": "COPY_TO_STDOUT",
                "csv_row_count": 4,
                "csv_sha256": "a" * 64,
                "start_time": "2026-11-08T20:53:09+00:00",
                "end_time": "2026-11-08T20:53:21+00:00",
                "error": None,
            }
            with open(os.path.join(t0_dir, "metrics.json"), "w", encoding="utf-8") as f:
                json.dump(metrics, f)

            legacy_prov = {
                "entity": {
                    "jabuti:task:local_jabuti_000": {
                        "prov:type": "jabuti:TaskSpec",
                        "jabuti:persona": "Cidadã Leiga",
                        "jabuti:difficulty": "simple",
                        "jabuti:parent_group": "0",
                        "jabuti:question": "Legacy question?",
                        "jabuti:prompt_hash": "h" * 64,
                    },
                    "jabuti:db:jabuti_sql": {
                        "prov:type": "jabuti:DatabaseState",
                        "jabuti:schema_sha256": "s" * 64,
                    },
                    "jabuti:model:qwen": {
                        "prov:type": "jabuti:ModelVersion",
                        "jabuti:model_id": "qwen2.5-coder:32b",
                        "jabuti:digest": "sha256:modeldigest",
                        "jabuti:provider": "ollama",
                    },
                    "jabuti:container:c1": {
                        "prov:type": "jabuti:DockerContainer",
                        "jabuti:container_name": "legacy-container",
                    },
                    "jabuti:pred:1": {
                        "prov:type": "jabuti:PredictionOutput",
                        "jabuti:export_syntax": "COPY_TO_STDOUT",
                        "jabuti:file_sha256": "a" * 64,
                        "jabuti:row_count": 4,
                    },
                    "jabuti:metrics:1": {
                        "prov:type": "jabuti:Metrics",
                        "jabuti:exit_code": 0,
                        "jabuti:step_count": 2,
                        "jabuti:t_total_ms": 12000.0,
                        "jabuti:t_llm_ms": 10000.0,
                        "jabuti:t_db_ms": 500.0,
                        "jabuti:tokens_prompt": 400,
                        "jabuti:tokens_completion": 50,
                        "jabuti:tokens_total": 450,
                    },
                },
                "activity": {
                    "jabuti:activity:local_jabuti_000": {
                        "prov:type": "jabuti:TaskExecution",
                        "prov:startTime": "2026-11-08T20:53:09+00:00",
                        "prov:endTime": "2026-11-08T20:53:21+00:00",
                    }
                },
            }
            with open(os.path.join(t0_dir, "task_provenance.json"), "w", encoding="utf-8") as f:
                json.dump(legacy_prov, f)

            spider_res = {
                "trajectory": [
                    {
                        "thought": "query",
                        "action": 'Bash(code="psql -U postgres jabuti_sql -c \\"COPY (SELECT 1) TO STDOUT WITH CSV HEADER\\" > result.csv")',
                        "observation": "COPY 1",
                    },
                    {
                        "thought": "done",
                        "action": 'Terminate(output="result.csv")',
                        "observation": "Terminate",
                    },
                ]
            }
            with open(os.path.join(spider_dir, "result.json"), "w", encoding="utf-8") as f:
                json.dump(spider_res, f)

            parsed = parse_evaluation_report(os.path.join(legacy_dir, "evaluation_report.json"))
            self.assertIn("local_jabuti_000", parsed)

            db_path = os.path.join(tmpdir, "legacy.db")
            tasks_count, steps_count = ingest_run(legacy_dir, db_path)
            self.assertEqual(tasks_count, 1)
            self.assertEqual(steps_count, 2)

            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            run_row = conn.execute("SELECT * FROM runs").fetchone()
            self.assertEqual(run_row["run_id"], "legacy-qwen-run")
            self.assertEqual(run_row["schema_version"], "legacy")
            self.assertEqual(run_row["accuracy"], 1.0)

            tp = conn.execute("SELECT * FROM task_provenance").fetchone()
            self.assertEqual(tp["persona"], "Cidadã Leiga")
            self.assertEqual(tp["model_digest"], "sha256:modeldigest")
            self.assertEqual(tp["container_name"], "legacy-container")
            self.assertEqual(tp["status"], "SUCCESS")
            self.assertEqual(tp["export_syntax"], "COPY_TO_STDOUT")
            self.assertEqual(tp["pred_rows"], 4)
            self.assertEqual(tp["gold_rows"], 4)
            self.assertAlmostEqual(tp["t_other_ms"], 1500.0)
            conn.close()

    def test_idempotent_migration_on_pre_upgrade_schema(self):
        conn = sqlite3.connect(":memory:")
        cur = conn.cursor()

        # Pre-upgrade schema: runs (10 cols), task_provenance (31 cols)
        cur.execute("""
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            model TEXT,
            provider TEXT,
            total_tasks INTEGER DEFAULT 0,
            correct_tasks INTEGER DEFAULT 0,
            accuracy REAL DEFAULT 0.0,
            total_duration_sec REAL DEFAULT 0.0,
            avg_llm_sec REAL DEFAULT 0.0,
            avg_db_sec REAL DEFAULT 0.0,
            created_at TEXT
        );
        """)
        cur.execute("""
        CREATE TABLE task_provenance (
            run_id TEXT,
            task_id TEXT,
            persona TEXT,
            difficulty TEXT,
            parent_group TEXT,
            question TEXT,
            prompt_hash TEXT,
            model TEXT,
            model_digest TEXT,
            provider TEXT,
            schema_sha256 TEXT,
            container_name TEXT,
            exit_code INTEGER,
            status TEXT,
            step_count INTEGER,
            t_total_ms REAL,
            t_llm_ms REAL,
            t_db_ms REAL,
            t_other_ms REAL,
            tokens_prompt INTEGER,
            tokens_completion INTEGER,
            tokens_total INTEGER,
            export_syntax TEXT,
            csv_sha256 TEXT,
            pred_rows INTEGER,
            gold_rows INTEGER,
            is_correct INTEGER,
            error_info TEXT,
            start_time TEXT,
            end_time TEXT,
            raw_prov_json TEXT,
            PRIMARY KEY (run_id, task_id)
        );
        """)
        cur.execute(
            "INSERT INTO runs (run_id, model, provider, total_tasks, correct_tasks, accuracy) "
            "VALUES ('old_run', 'qwen', 'ollama', 1, 1, 1.0);"
        )
        cur.execute(
            "INSERT INTO task_provenance (run_id, task_id, persona, is_correct) "
            "VALUES ('old_run', 'local_jabuti_000', 'Cidadã Leiga', 1);"
        )
        conn.commit()

        runs_before = [r[1] for r in cur.execute("PRAGMA table_info(runs);").fetchall()]
        tp_before = [r[1] for r in cur.execute("PRAGMA table_info(task_provenance);").fetchall()]
        self.assertEqual(len(runs_before), 10)
        self.assertEqual(len(tp_before), 31)

        # Call init_database twice to verify idempotent ALTER TABLE migrations
        init_database(conn)
        init_database(conn)

        runs_after = {r[1] for r in cur.execute("PRAGMA table_info(runs);").fetchall()}
        tp_after = {r[1] for r in cur.execute("PRAGMA table_info(task_provenance);").fetchall()}

        expected_runs_new = {
            "schema_version",
            "max_observed_concurrency",
            "overlap_seconds",
            "producer_makespan_sec",
            "parallel_speedup",
            "restore_profile",
            "schema_fingerprint",
        }
        expected_tp_new = {
            "attempt_id",
            "outcome",
            "selected_answer",
            "answer_kind",
            "llm_retries",
            "native_activity_id",
            "native_attempt",
            "native_container_id",
        }
        self.assertEqual(len(runs_after), 17)
        self.assertTrue(expected_runs_new.issubset(runs_after))
        self.assertNotIn("snapshot_fingerprint", runs_after)

        self.assertEqual(len(tp_after), 39)
        self.assertTrue(expected_tp_new.issubset(tp_after))

        # Verify existing rows preserved
        old_run = cur.execute("SELECT model, accuracy FROM runs WHERE run_id='old_run'").fetchone()
        self.assertEqual(old_run, ("qwen", 1.0))
        old_tp = cur.execute(
            "SELECT persona, is_correct FROM task_provenance WHERE run_id='old_run' AND task_id='local_jabuti_000'"
        ).fetchone()
        self.assertEqual(old_tp, ("Cidadã Leiga", 1))
        conn.close()


if __name__ == "__main__":
    unittest.main()

