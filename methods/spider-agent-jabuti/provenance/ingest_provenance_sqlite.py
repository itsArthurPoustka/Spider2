#!/usr/bin/env python3
"""
ingest_provenance_sqlite.py — Ingest W3C PROV-JSON & ReAct Traces into SQLite
=============================================================================

PURPOSE:
--------
Scans benchmark run outputs, parses:
  1. `task_provenance.json` (W3C PROV-JSON scientific lineage graph)
  2. `metrics.json` (Decomposed latencies, tokens, export tool syntax)
  3. `evaluation_report.json` (Ground truth evaluation scores)
  4. `spider/result.json` (Step-by-step ReAct thought/action/observation trajectory)

And ingests them into a self-contained, queryable SQLite database (`provenance.db`).

KEY FEATURES:
-------------
- Self-contained: Built entirely with Python's standard `sqlite3` and `json`.
- Multi-run capable: Stores a `run_id` on all tables, so multiple models
  (e.g., Qwen, Mistral, DeepSeek) can be queried and compared in a single database.
- Rich views: Includes pre-configured SQL views for:
    * `v_persona_summary`
    * `v_difficulty_summary`
    * `v_sql_actions` (all executed SQL commands)
    * `v_failed_tasks`
- CLI interactive query mode: `--query "SELECT ..."` runs instant SQL queries.

USAGE:
------
  # Ingest a specific run into output/.../provenance.db:
  python ingest_provenance_sqlite.py --results_dir output/qwen2.5-coder_32b-full-run

  # Ingest into a shared database and run a summary query:
  python ingest_provenance_sqlite.py \\
      --results_dir output/qwen2.5-coder_32b-full-run \\
      --db_path output/benchmark_provenance.db \\
      --query "SELECT persona, COUNT(*), ROUND(AVG(is_correct)*100, 1) AS acc_pct FROM task_provenance GROUP BY persona;"
"""

import argparse
import csv
import glob
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

_METHOD_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _METHOD_ROOT not in sys.path:
    sys.path.insert(0, _METHOD_ROOT)

try:
    from spider_agent.agent.provenance import detect_export_syntax
except ImportError:
    def detect_export_syntax(
        actions: List[Any],
        target_filename: str = "result.csv",
    ) -> str:
        """Fallback export syntax classifier when spider_agent package is unavailable."""
        if not actions:
            return "NONE"
        clean_target = os.path.basename(target_filename or "result.csv") or "result.csv"
        target_pattern = re.escape(clean_target)
        for act in reversed(actions):
            if act is None:
                continue
            code_str = getattr(act, "code", None)
            if not code_str or not isinstance(code_str, str):
                act_str = str(act)
                if act_str.startswith("Bash("):
                    code_str = act_str
                else:
                    continue
            is_export = bool(
                re.search(r"(?:>>?|\|\s*tee\s+(?:-[a-zA-Z]+\s+)?)[^\n|;&]*\b" + target_pattern + r"\b", code_str)
                or re.search(r"(?:^|\s)-o\s+['\"]?[^\s'\"]*" + target_pattern + r"['\"]?", code_str)
                or re.search(r"\\o\s+['\"]?[^\s'\"]*" + target_pattern + r"['\"]?", code_str)
                or re.search(r"\b(?:\\copy|copy)\b.*?\bTO\s+['\"][^'\"]*" + target_pattern + r"['\"]", code_str, flags=re.IGNORECASE | re.DOTALL)
            )
            if not is_export:
                continue
            if re.search(r"\bCOPY\b.*?\bTO\s+STDOUT\b", code_str, flags=re.IGNORECASE | re.DOTALL):
                return "COPY_TO_STDOUT"
            if re.search(r"\\copy\b", code_str, flags=re.IGNORECASE):
                return "COPY_TO_STDOUT"
            if re.search(r"\bpsql\b", code_str, flags=re.IGNORECASE):
                return "PSQL_PLAIN"
            return "NONE"
        return "NONE"


_RUNS_V1_COLUMNS: List[Tuple[str, str]] = [
    ("schema_version", "TEXT"),
    ("max_observed_concurrency", "INTEGER"),
    ("overlap_seconds", "REAL"),
    ("producer_makespan_sec", "REAL"),
    ("parallel_speedup", "REAL"),
    ("restore_profile", "TEXT"),
    ("schema_fingerprint", "TEXT"),
]

_TASK_PROV_V1_COLUMNS: List[Tuple[str, str]] = [
    ("attempt_id", "TEXT"),
    ("outcome", "TEXT"),
    ("selected_answer", "TEXT"),
    ("answer_kind", "TEXT"),
    ("llm_retries", "INTEGER"),
    ("native_activity_id", "TEXT"),
    ("native_attempt", "INTEGER"),
    ("native_container_id", "TEXT"),
]


def _ensure_columns(
    cur: sqlite3.Cursor, table: str, columns: List[Tuple[str, str]]
) -> None:
    """Idempotently adds missing columns to an existing SQLite table."""
    cur.execute(f"PRAGMA table_info({table});")
    existing = {row[1] for row in cur.fetchall()}
    for col_name, col_type in columns:
        if col_name not in existing:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type};")


def init_database(conn: sqlite3.Connection) -> None:
    """Initializes tables, indexes, and analytical views in SQLite."""
    cur = conn.cursor()

    # 1. Runs Table
    cur.execute("""
    CREATE TABLE IF NOT EXISTS runs (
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

    # 2. Task Provenance Table
    cur.execute("""
    CREATE TABLE IF NOT EXISTS task_provenance (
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
        PRIMARY KEY (run_id, task_id),
        FOREIGN KEY (run_id) REFERENCES runs (run_id) ON DELETE CASCADE
    );
    """)

    # 3. Task Steps Table (Granular ReAct cognitive trace)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS task_steps (
        run_id TEXT,
        task_id TEXT,
        step_number INTEGER,
        thought TEXT,
        action TEXT,
        action_type TEXT,
        sql_query TEXT,
        observation TEXT,
        PRIMARY KEY (run_id, task_id, step_number),
        FOREIGN KEY (run_id, task_id) REFERENCES task_provenance (run_id, task_id) ON DELETE CASCADE
    );
    """)

    # Idempotent migrations for jabuti-benchmark-v1 columns on pre-existing DBs
    _ensure_columns(cur, "runs", _RUNS_V1_COLUMNS)
    _ensure_columns(cur, "task_provenance", _TASK_PROV_V1_COLUMNS)

    # Create Indexes for fast querying
    cur.execute("CREATE INDEX IF NOT EXISTS idx_task_prov_run_task ON task_provenance (run_id, task_id);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_task_prov_persona ON task_provenance (persona);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_task_prov_diff ON task_provenance (difficulty);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_task_prov_correct ON task_provenance (is_correct);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_task_steps_action ON task_steps (action_type);")

    # Analytical Views for Researchers
    cur.execute("""
    CREATE VIEW IF NOT EXISTS v_persona_summary AS
    SELECT 
        run_id,
        persona,
        COUNT(*) AS total_tasks,
        SUM(CASE WHEN is_correct = 1 THEN 1 ELSE 0 END) AS correct_tasks,
        ROUND(AVG(is_correct) * 100, 2) AS accuracy_pct,
        ROUND(AVG(t_llm_ms) / 1000.0, 2) AS avg_llm_sec,
        ROUND(AVG(t_db_ms) / 1000.0, 3) AS avg_db_sec,
        ROUND(AVG(step_count), 2) AS avg_steps,
        SUM(tokens_total) AS total_tokens
    FROM task_provenance
    GROUP BY run_id, persona;
    """)

    cur.execute("""
    CREATE VIEW IF NOT EXISTS v_difficulty_summary AS
    SELECT 
        run_id,
        difficulty,
        COUNT(*) AS total_tasks,
        SUM(CASE WHEN is_correct = 1 THEN 1 ELSE 0 END) AS correct_tasks,
        ROUND(AVG(is_correct) * 100, 2) AS accuracy_pct,
        ROUND(AVG(t_llm_ms) / 1000.0, 2) AS avg_llm_sec,
        ROUND(AVG(step_count), 2) AS avg_steps
    FROM task_provenance
    GROUP BY run_id, difficulty;
    """)

    cur.execute("""
    CREATE VIEW IF NOT EXISTS v_sql_actions AS
    SELECT 
        run_id,
        task_id,
        step_number,
        thought,
        sql_query,
        action
    FROM task_steps
    WHERE sql_query IS NOT NULL AND sql_query != '';
    """)

    conn.commit()


def extract_sql_from_action(action_str: str) -> Optional[str]:
    """Extracts SQL command if action is Bash running psql."""
    if not action_str or "psql" not in action_str:
        return None
    # Handle escaped quotes (e.g. \"...\" in JSON) as well as unescaped ("..." or '...')
    m_esc = re.search(r'-c\s*\\([\"\'])(.*?)\\\1', action_str, re.DOTALL)
    if m_esc:
        return m_esc.group(2).strip()
    m = re.search(r'-c\s*([\"\'])(.*?)\1', action_str, re.DOTALL)
    if m:
        return m.group(2).strip()
    return None


def _first_not_none(*values: Any, default: Any = None) -> Any:
    """Returns the first value that is not None, preserving falsy 0/0.0/False values."""
    for val in values:
        if val is not None:
            return val
    return default


def _read_json_dict(path: Optional[str]) -> Dict[str, Any]:
    """Reads a JSON file expecting a dict; returns {} on missing or invalid JSON."""
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"[WARN] Failed to parse {path}: {e}", file=sys.stderr)
        return {}


def _load_jabuti_metadata(jabuti_jsonl_path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """Loads task metadata (persona, difficulty, parent_id, question) from jabuti.jsonl."""
    path = (
        os.fspath(jabuti_jsonl_path)
        if jabuti_jsonl_path is not None
        else os.path.join(_METHOD_ROOT, "examples", "jabuti.jsonl")
    )
    if not path or not os.path.isfile(path):
        return {}
    meta: Dict[str, Dict[str, Any]] = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    continue
                rec = json.loads(stripped)
                if not isinstance(rec, dict):
                    continue
                tid = rec.get("instance_id") or rec.get("id")
                if tid:
                    meta[str(tid)] = rec
    except Exception as e:
        print(f"[WARN] Failed to parse jabuti metadata {path}: {e}", file=sys.stderr)
    return meta


def _count_csv_data_rows(csv_path: str) -> Optional[int]:
    """Counts non-header CSV data rows using csv.reader (treats 'output\\n\\n' as 0)."""
    if not csv_path or not os.path.isfile(csv_path):
        return None
    try:
        with open(csv_path, "r", encoding="utf-8", errors="replace", newline="") as f:
            rows = [row for row in csv.reader(f) if row]
        if not rows:
            return 0
        return max(0, len(rows) - 1)
    except Exception as e:
        print(f"[WARN] Failed to count CSV rows in {csv_path}: {e}", file=sys.stderr)
        return None


def _resolve_export_and_task_roots(results_dir: str) -> Tuple[str, str]:
    """
    Resolves (export_root, task_root) supporting:
      1. <export>/ containing retained/ (jabuti-benchmark-v1 export root)
      2. <export>/retained/ directly (with parent attestation.json)
      3. legacy run.py results directory
    """
    retained_dir = os.path.join(results_dir, "retained")
    if os.path.isdir(retained_dir):
        has_tasks = any(
            os.path.isdir(d) for d in glob.glob(os.path.join(retained_dir, "local_jabuti_*"))
        )
        has_eval = os.path.isfile(os.path.join(retained_dir, "evaluation_report.json"))
        if has_tasks or has_eval:
            return results_dir, retained_dir

    if os.path.basename(results_dir) == "retained":
        parent_dir = os.path.dirname(results_dir)
        if os.path.isfile(os.path.join(parent_dir, "attestation.json")):
            return parent_dir, results_dir

    return results_dir, results_dir


def parse_evaluation_report(eval_path: str) -> Dict[str, Dict[str, Any]]:
    """Loads per-task results from evaluation_report.json (legacy per_task_results or v1 tasks)."""
    if not eval_path or not os.path.isfile(eval_path):
        return {}
    try:
        with open(eval_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        results: Dict[str, Dict[str, Any]] = {}
        for item in data.get("per_task_results", []):
            iid = item.get("instance_id")
            if iid:
                results[iid] = {
                    "score": item.get("score", 0),
                    "error_info": item.get("error_info"),
                    "pred_rows": item.get("pred_rows"),
                    "gold_rows": item.get("gold_rows"),
                }
        for item in data.get("tasks", []):
            tid = item.get("task_id") or item.get("instance_id")
            if tid:
                results[tid] = {
                    "score": item.get("score", 0),
                    "error_info": item.get("error_info"),
                    "pred_rows": item.get("pred_rows"),
                    "gold_rows": item.get("gold_rows"),
                    "attempt_id": item.get("attempt_id"),
                    "outcome": item.get("outcome"),
                    "selected_answer": item.get("selected_answer"),
                    "answer_kind": item.get("answer_kind"),
                    "steps": item.get("steps"),
                    "t_llm_ms": item.get("t_llm_ms"),
                    "t_tool_actions_ms": item.get("t_tool_actions_ms"),
                    "total_tokens": item.get("total_tokens"),
                    "prediction_sha256": item.get("prediction_sha256"),
                    "gold_sha256": item.get("gold_sha256"),
                }
        return results
    except Exception as e:
        print(f"[WARN] Failed to parse evaluation report {eval_path}: {e}", file=sys.stderr)
        return {}


def ingest_run(
    results_dir: str,
    db_path: str,
    run_id: Optional[str] = None,
    eval_json_path: Optional[str] = None,
    jabuti_jsonl_path: Optional[str] = None,
) -> Tuple[int, int]:
    """
    Ingests all task records from results_dir into db_path SQLite database.
    Supports both jabuti-benchmark-v1 AkôFlow exports (<export>/ or <export>/retained/)
    and legacy run.py directories.
    Returns (tasks_ingested, steps_ingested).
    """
    results_dir = os.path.abspath(os.fspath(results_dir))
    if not os.path.isdir(results_dir):
        raise ValueError(f"Results directory does not exist: {results_dir}")

    export_root, task_root = _resolve_export_and_task_roots(results_dir)

    attestation_path = os.path.join(export_root, "attestation.json")
    if not os.path.isfile(attestation_path) and task_root != export_root:
        alt_att = os.path.join(task_root, "attestation.json")
        if os.path.isfile(alt_att):
            attestation_path = alt_att
    attestation_data = _read_json_dict(attestation_path)

    resolved_run_id = (
        run_id
        or attestation_data.get("run_id")
        or os.path.basename(results_dir.rstrip("/\\"))
    )

    # Check for evaluation report
    if eval_json_path:
        eval_json_path = os.fspath(eval_json_path)
    else:
        for candidate_dir in (task_root, export_root):
            candidate_eval = os.path.join(candidate_dir, "evaluation_report.json")
            if os.path.isfile(candidate_eval):
                eval_json_path = candidate_eval
                break

    eval_scores = parse_evaluation_report(eval_json_path) if eval_json_path else {}
    eval_report_meta = _read_json_dict(eval_json_path) if eval_json_path else {}
    task_meta_map = _load_jabuti_metadata(jabuti_jsonl_path)
    gold_dir = os.path.join(_METHOD_ROOT, "evaluation", "gold")

    # Discover task folders
    task_dirs = sorted([
        d for d in glob.glob(os.path.join(task_root, "local_jabuti_*"))
        if os.path.isdir(d)
    ])
    if not task_dirs:
        raise ValueError(f"No 'local_jabuti_*' task directories found under {task_root}")

    db_path_str = os.fspath(db_path)
    os.makedirs(os.path.dirname(os.path.abspath(db_path_str)), exist_ok=True)
    conn = sqlite3.connect(db_path_str)
    init_database(conn)
    cur = conn.cursor()

    run_model = None
    run_provider = None
    total_duration_ms = 0.0
    total_llm_ms = 0.0
    total_db_ms = 0.0
    total_correct = 0
    tasks_count = 0
    total_steps_ingested = 0
    any_v1_task = False
    first_task_snapshot: Optional[Dict[str, Any]] = None

    print(f"[INFO] Ingesting run '{resolved_run_id}' ({len(task_dirs)} tasks) into {db_path_str}...")

    attestation_tasks = attestation_data.get("tasks") if isinstance(attestation_data.get("tasks"), dict) else {}
    eval_snapshot = eval_report_meta.get("snapshot") if isinstance(eval_report_meta.get("snapshot"), dict) else {}

    for tdir in task_dirs:
        tid = os.path.basename(tdir)
        prov_file = os.path.join(tdir, "task_provenance.json")
        metrics_file = os.path.join(tdir, "metrics.json")
        receipt_file = os.path.join(tdir, "receipt.json")
        v1_traj_file = os.path.join(tdir, "trajectory.json")
        spider_res_file = os.path.join(tdir, "spider", "result.json")

        prov_data = _read_json_dict(prov_file)
        metrics_data = _read_json_dict(metrics_file)
        receipt_data = _read_json_dict(receipt_file)
        trajectory_data = _read_json_dict(v1_traj_file) if os.path.isfile(v1_traj_file) else _read_json_dict(spider_res_file)

        is_v1 = (
            receipt_data.get("schema_version") == "jabuti-benchmark-v1"
            or metrics_data.get("schema_version") == "jabuti-benchmark-v1"
            or eval_report_meta.get("schema_version") == "jabuti-benchmark-v1"
            or bool(receipt_data)
        )
        if is_v1:
            any_v1_task = True

        task_snapshot = receipt_data.get("snapshot") if isinstance(receipt_data.get("snapshot"), dict) else (
            metrics_data.get("snapshot") if isinstance(metrics_data.get("snapshot"), dict) else {}
        )
        if first_task_snapshot is None and task_snapshot:
            first_task_snapshot = task_snapshot

        # Extract Fields from legacy W3C PROV entities (if present)
        entities = prov_data.get("entity", {}) if isinstance(prov_data.get("entity"), dict) else {}
        task_spec: Dict[str, Any] = {}
        db_state: Dict[str, Any] = {}
        model_ver: Dict[str, Any] = {}
        pred_out: Dict[str, Any] = {}
        metrics_ent: Dict[str, Any] = {}
        container_ent: Dict[str, Any] = {}

        for v in entities.values():
            if not isinstance(v, dict):
                continue
            ptype = v.get("prov:type")
            if ptype == "jabuti:TaskSpec":
                task_spec = v
            elif ptype == "jabuti:DatabaseState":
                db_state = v
            elif ptype == "jabuti:ModelVersion":
                model_ver = v
            elif ptype == "jabuti:PredictionOutput":
                pred_out = v
            elif ptype == "jabuti:Metrics":
                metrics_ent = v
            elif ptype == "jabuti:DockerContainer":
                container_ent = v

        task_meta = task_meta_map.get(tid, {})
        eval_item = eval_scores.get(tid, {})
        att_task = attestation_tasks.get(tid, {}) if isinstance(attestation_tasks.get(tid), dict) else {}

        persona = task_spec.get("jabuti:persona") or task_meta.get("persona")
        difficulty = task_spec.get("jabuti:difficulty") or task_meta.get("difficulty")
        raw_parent = _first_not_none(
            task_spec.get("jabuti:parent_group"),
            task_meta.get("parent_id"),
        )
        parent_group = str(raw_parent) if raw_parent is not None else None
        question = task_spec.get("jabuti:question") or task_meta.get("question") or trajectory_data.get("Task")
        prompt_hash = task_spec.get("jabuti:prompt_hash") or receipt_data.get("prompt_sha256")

        model = (
            model_ver.get("jabuti:model_id")
            or receipt_data.get("resolved_model")
            or receipt_data.get("model")
            or metrics_data.get("resolved_model")
            or metrics_data.get("model")
            or "unknown"
        )
        if not run_model and model:
            run_model = model
        model_digest = model_ver.get("jabuti:digest")
        provider = (
            model_ver.get("jabuti:provider")
            or receipt_data.get("provider")
            or metrics_data.get("provider")
            or "unknown"
        )
        if not run_provider and provider:
            run_provider = provider

        schema_sha256 = (
            db_state.get("jabuti:schema_sha256")
            or task_snapshot.get("schema_fingerprint")
            or eval_snapshot.get("schema_fingerprint")
        )

        native_activity_id = att_task.get("activity_id")
        native_attempt = att_task.get("attempt")
        native_container_id = att_task.get("container_id")
        container_name = container_ent.get("jabuti:container_name") or native_container_id

        exit_code = int(_first_not_none(
            metrics_ent.get("jabuti:exit_code"),
            metrics_data.get("exit_code"),
            default=0,
        ))
        attempt_id = (
            receipt_data.get("attempt_id")
            or metrics_data.get("attempt_id")
            or eval_item.get("attempt_id")
            or att_task.get("application_attempt_id")
        )
        outcome = (
            receipt_data.get("outcome")
            or metrics_data.get("outcome")
            or eval_item.get("outcome")
        )
        if is_v1:
            status = outcome or ("SUCCESS" if exit_code == 0 else "ERROR")
        else:
            status = "SUCCESS" if exit_code == 0 else "ERROR"

        selected_answer = (
            receipt_data.get("selected_answer")
            or metrics_data.get("selected_answer")
            or eval_item.get("selected_answer")
        )
        answer_kind = (
            receipt_data.get("answer_kind")
            or metrics_data.get("answer_kind")
            or eval_item.get("answer_kind")
        )
        llm_retries = metrics_data.get("llm_retries")

        raw_trajectory = trajectory_data.get("trajectory", [])
        trajectory = raw_trajectory if isinstance(raw_trajectory, list) else []

        step_count = int(_first_not_none(
            metrics_ent.get("jabuti:step_count"),
            metrics_data.get("step_count"),
            eval_item.get("steps"),
            len(trajectory) if trajectory else None,
            default=0,
        ))

        raw_t_tot = _first_not_none(
            metrics_ent.get("jabuti:t_total_ms"),
            metrics_data.get("t_total_ms"),
        )
        if raw_t_tot is None and metrics_data.get("elapsed_seconds") is not None:
            raw_t_tot = float(metrics_data["elapsed_seconds"]) * 1000.0
        t_tot = float(raw_t_tot) if raw_t_tot is not None else 0.0

        t_llm = float(_first_not_none(
            metrics_ent.get("jabuti:t_llm_ms"),
            metrics_data.get("t_llm_ms"),
            eval_item.get("t_llm_ms"),
            default=0.0,
        ))
        t_db = float(_first_not_none(
            metrics_ent.get("jabuti:t_db_ms"),
            metrics_data.get("t_tool_actions_ms"),
            metrics_data.get("t_db_ms"),
            eval_item.get("t_tool_actions_ms"),
            default=0.0,
        ))
        t_other = max(0.0, round(t_tot - t_llm - t_db, 2))

        total_duration_ms += t_tot
        total_llm_ms += t_llm
        total_db_ms += t_db

        tokens_p = int(_first_not_none(
            metrics_ent.get("jabuti:tokens_prompt"),
            metrics_data.get("prompt_tokens"),
            metrics_data.get("tokens_prompt"),
            default=0,
        ))
        tokens_c = int(_first_not_none(
            metrics_ent.get("jabuti:tokens_completion"),
            metrics_data.get("completion_tokens"),
            metrics_data.get("tokens_completion"),
            default=0,
        ))
        tokens_t = int(_first_not_none(
            metrics_ent.get("jabuti:tokens_total"),
            metrics_data.get("total_tokens"),
            metrics_data.get("tokens_total"),
            eval_item.get("total_tokens"),
            default=0,
        ))

        export_syntax = pred_out.get("jabuti:export_syntax") or metrics_data.get("export_syntax")
        if not export_syntax:
            actions = [step.get("action", "") for step in trajectory if isinstance(step, dict)]
            export_syntax = detect_export_syntax(actions, selected_answer or "result.csv")

        receipt_files = receipt_data.get("files") if isinstance(receipt_data.get("files"), dict) else {}
        csv_sha256 = _first_not_none(
            pred_out.get("jabuti:file_sha256"),
            receipt_files.get("result.csv"),
            metrics_data.get("csv_sha256"),
            eval_item.get("prediction_sha256"),
            att_task.get("result_csv_sha256"),
        )

        # Evaluation data
        is_correct = eval_item.get("score")
        if is_correct == 1:
            total_correct += 1
        pred_rows = _first_not_none(
            eval_item.get("pred_rows"),
            pred_out.get("jabuti:row_count"),
            metrics_data.get("csv_row_count"),
        )
        if pred_rows is None:
            pred_rows = _count_csv_data_rows(os.path.join(tdir, "result.csv"))

        gold_rows = eval_item.get("gold_rows")
        if gold_rows is None:
            gold_rows = _count_csv_data_rows(os.path.join(gold_dir, f"{tid}.csv"))

        error_info = (
            eval_item.get("error_info")
            or receipt_data.get("failure_reason")
            or metrics_data.get("failure_reason")
            or metrics_data.get("error")
        )

        # Activities
        activity_ent: Dict[str, Any] = {}
        activities = prov_data.get("activity", {}) if isinstance(prov_data.get("activity"), dict) else {}
        for av in activities.values():
            if isinstance(av, dict) and av.get("prov:type") == "jabuti:TaskExecution":
                activity_ent = av
                break
        if not activity_ent and activities:
            first_act = next(iter(activities.values()))
            if isinstance(first_act, dict):
                activity_ent = first_act
        start_time = activity_ent.get("prov:startTime") or metrics_data.get("start_time")
        end_time = activity_ent.get("prov:endTime") or metrics_data.get("end_time")

        cur.execute("""
        INSERT OR REPLACE INTO task_provenance (
            run_id, task_id, persona, difficulty, parent_group, question,
            prompt_hash, model, model_digest, provider, schema_sha256,
            container_name, exit_code, status, step_count, t_total_ms,
            t_llm_ms, t_db_ms, t_other_ms, tokens_prompt, tokens_completion,
            tokens_total, export_syntax, csv_sha256, pred_rows, gold_rows,
            is_correct, error_info, start_time, end_time, raw_prov_json,
            attempt_id, outcome, selected_answer, answer_kind, llm_retries,
            native_activity_id, native_attempt, native_container_id
        ) VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?, ?, ?
        )
        """, (
            resolved_run_id, tid, persona, difficulty, parent_group, question,
            prompt_hash, model, model_digest, provider, schema_sha256,
            container_name, exit_code, status, step_count, t_tot,
            t_llm, t_db, t_other, tokens_p, tokens_c,
            tokens_t, export_syntax, csv_sha256, pred_rows, gold_rows,
            is_correct, error_info, start_time, end_time,
            json.dumps(prov_data) if prov_data else None,
            attempt_id, outcome, selected_answer, answer_kind, llm_retries,
            native_activity_id, native_attempt, native_container_id,
        ))

        # Ingest Steps from trajectory.json (v1) or spider/result.json (legacy)
        cur.execute(
            "DELETE FROM task_steps WHERE run_id = ? AND task_id = ?;",
            (resolved_run_id, tid),
        )
        for step_idx, step in enumerate(trajectory, start=1):
            if not isinstance(step, dict):
                continue
            thought = step.get("thought", "")
            action = step.get("action", "")
            obs = step.get("observation", "")
            action_type = action.split("(")[0].strip() if action else "Unknown"
            sql_query = extract_sql_from_action(action)

            cur.execute("""
            INSERT OR REPLACE INTO task_steps (
                run_id, task_id, step_number, thought, action, action_type, sql_query, observation
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                resolved_run_id, tid, step_idx, thought, action, action_type, sql_query, obs
            ))
            total_steps_ingested += 1

        tasks_count += 1

    # Insert or replace top-level Run record
    accuracy = round(total_correct / tasks_count, 4) if tasks_count > 0 else 0.0
    avg_llm_sec = round((total_llm_ms / tasks_count) / 1000.0, 2) if tasks_count > 0 else 0.0
    avg_db_sec = round((total_db_ms / tasks_count) / 1000.0, 3) if tasks_count > 0 else 0.0
    tot_sec = round(total_duration_ms / 1000.0, 1)

    run_schema_version = eval_report_meta.get("schema_version") or (
        "jabuti-benchmark-v1" if (any_v1_task or attestation_data) else "legacy"
    )
    conc = attestation_data.get("concurrency") if isinstance(attestation_data.get("concurrency"), dict) else {}
    run_snapshot = eval_snapshot or first_task_snapshot or {}

    cur.execute("""
    INSERT OR REPLACE INTO runs (
        run_id, model, provider, total_tasks, correct_tasks, accuracy,
        total_duration_sec, avg_llm_sec, avg_db_sec, created_at,
        schema_version, max_observed_concurrency, overlap_seconds,
        producer_makespan_sec, parallel_speedup, restore_profile, schema_fingerprint
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        resolved_run_id, run_model, run_provider, tasks_count, total_correct, accuracy,
        tot_sec, avg_llm_sec, avg_db_sec, datetime.now(timezone.utc).isoformat(),
        run_schema_version,
        conc.get("max_observed_concurrency"),
        conc.get("overlap_seconds"),
        conc.get("producer_makespan_s"),
        conc.get("parallel_speedup"),
        run_snapshot.get("restore_profile"),
        run_snapshot.get("schema_fingerprint"),
    ))

    conn.commit()
    conn.close()

    print(f"[SUCCESS] Ingested {tasks_count} tasks and {total_steps_ingested} ReAct steps into '{db_path_str}'.")
    return tasks_count, total_steps_ingested


def execute_interactive_query(db_path: str, sql_query: str) -> None:
    """Runs a SQL query against the database and prints formatted table."""
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    try:
        cur.execute(sql_query)
        rows = cur.fetchall()
        cols = [d[0] for d in cur.description] if cur.description else []

        print("\n" + "=" * 80)
        print(f"QUERY: {sql_query}")
        print("=" * 80)
        if not rows:
            print("(0 rows returned)")
            return

        # Simple ascii table
        col_widths = [max(len(str(c)), max(len(str(r[i])) for r in rows)) for i, c in enumerate(cols)]
        header = " | ".join(f"{cols[i]:<{col_widths[i]}}" for i in range(len(cols)))
        sep = "-+-".join("-" * col_widths[i] for i in range(len(cols)))
        print(header)
        print(sep)
        for r in rows:
            row_str = " | ".join(f"{str(r[i]):<{col_widths[i]}}" for i in range(len(r)))
            print(row_str)
        print(f"({len(rows)} rows)\n")
    except Exception as e:
        print(f"[ERROR] Query failed: {e}", file=sys.stderr)
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(
        description="Ingest W3C PROV-JSON & ReAct Traces into SQLite"
    )
    parser.add_argument(
        "--results_dir",
        "-r",
        type=str,
        required=True,
        help="Path to results directory containing task folders (e.g. output/qwen2.5-coder_32b-full-run)",
    )
    parser.add_argument(
        "--db_path",
        "-d",
        type=str,
        default=None,
        help="Path to target SQLite database (default: <results_dir>/provenance.db)",
    )
    parser.add_argument(
        "--run_id",
        type=str,
        default=None,
        help="Identifier for this run (default: basename of results_dir)",
    )
    parser.add_argument(
        "--evaluation_json",
        "-e",
        type=str,
        default=None,
        help="Path to evaluation_report.json (default: <results_dir>/evaluation_report.json)",
    )
    parser.add_argument(
        "--jabuti_jsonl",
        type=str,
        default=None,
        help="Path to jabuti.jsonl task metadata (default: examples/jabuti.jsonl)",
    )
    parser.add_argument(
        "--query",
        "-q",
        type=str,
        default=None,
        help="Optional SQL query to execute immediately after ingestion",
    )

    args = parser.parse_args()
    db_path = args.db_path or os.path.join(args.results_dir, "provenance.db")

    ingest_run(
        results_dir=args.results_dir,
        db_path=db_path,
        run_id=args.run_id,
        eval_json_path=args.evaluation_json,
        jabuti_jsonl_path=args.jabuti_jsonl,
    )

    if args.query:
        execute_interactive_query(db_path, args.query)
    else:
        # Run a default analytical preview
        default_query = """
        SELECT 
            persona,
            COUNT(*) AS tasks,
            SUM(is_correct) AS correct,
            ROUND(AVG(is_correct)*100, 1) || '%' AS accuracy,
            ROUND(AVG(t_llm_ms)/1000.0, 1) AS avg_llm_sec,
            ROUND(AVG(step_count), 1) AS avg_steps
        FROM task_provenance
        GROUP BY persona;
        """
        execute_interactive_query(db_path, default_query)


if __name__ == "__main__":
    main()
