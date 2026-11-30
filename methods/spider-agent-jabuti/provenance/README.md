# JABUTI-SQL Provenance & Analytical Store

This directory provides the tools to ingest, organize, and query scientific provenance, execution telemetry, and ReAct cognitive trajectories collected during JABUTI-SQL benchmark runs.

`ingest_provenance_sqlite.py` supports **both**:
1. **AkôFlow `jabuti-benchmark-v1` exports** (automatically ingested at the end of `run_akoflow_benchmark.py` into `<output>/provenance.db`).
2. **Legacy `run.py` / `run_single_task.py` result directories** (backwards-compatible).

---

## Architecture & Isolation

```text
       Experimental Target                       Metadata & Lineage Store
 ┌───────────────────────────────┐              ┌───────────────────────────────┐
 │     PostgreSQL 16 Engine      │              │       SQLite Database         │
 │   (disposable pilot_reader)   │   ISOLATED   │        (provenance.db)        │
 ├───────────────────────────────┤  ──────────► ├───────────────────────────────┤
 │ • 15 domain healthcare tables │              │ • runs                        │
 │ • Read-only query target      │              │ • task_provenance             │
 │ • Never stores telemetry      │              │ • task_steps (ReAct trace)    │
 └───────────────────────────────┘              └───────────────────────────────┘
```

> **Why Database Isolation?**  
> Provenance metadata is kept strictly separate from the `jabuti_sql` PostgreSQL instance. Storing telemetry inside `jabuti_sql` would pollute the domain schema, expose metadata tables when the agent runs `\dt`, and risk contamination from agent queries.

---

## Files in this Directory

| File | Purpose |
| :--- | :--- |
| **`ingest_provenance_sqlite.py`** | Auto-detects AkôFlow `jabuti-benchmark-v1` exports (`attestation.json`, per-activity `receipt.json`, `trajectory.json`, `evaluation_report.json`) or legacy result directories and ingests them into `provenance.db`. Applies idempotent `ALTER TABLE` migrations on existing databases. |
| **`provenance_queries.py`** | Executable catalog of 18 analytical SQL queries (CLI or importable Python library). |
| **`provenance_queries.sql`** | Standalone SQL script with all 18 queries for GUI tools (DBeaver, TablePlus, VS Code SQLite Viewer). |

---

## Quickstart

Run from the **repository root**:

### 1. Ingest a Run into SQLite

*(Note: `run_akoflow_benchmark.py` runs this step automatically unless `--no-ingest` is passed.)*

```bash
# Ingest an AkôFlow export directory into <results_dir>/provenance.db
./spider-env/bin/python methods/spider-agent-jabuti/provenance/ingest_provenance_sqlite.py \
  --results_dir methods/spider-agent-jabuti/output/akoflow-gemini-3.1-flash-lite/export-parallel6-31fl-r2

# Ingest multiple runs into one shared database for side-by-side model comparison
./spider-env/bin/python methods/spider-agent-jabuti/provenance/ingest_provenance_sqlite.py \
  --results_dir methods/spider-agent-jabuti/output/run-a \
  --db_path methods/spider-agent-jabuti/output/benchmark_comparison.db
```

### 2. Query the Catalog via CLI

```bash
# List all 18 queries
./spider-env/bin/python methods/spider-agent-jabuti/provenance/provenance_queries.py --list

# Run a specific query (e.g. semantic_consistency)
./spider-env/bin/python methods/spider-agent-jabuti/provenance/provenance_queries.py \
  --db_path methods/spider-agent-jabuti/output/my-run/provenance.db \
  --run semantic_consistency

# Execute all 18 queries and display formatted tables
./spider-env/bin/python methods/spider-agent-jabuti/provenance/provenance_queries.py \
  --db_path methods/spider-agent-jabuti/output/my-run/provenance.db \
  --run-all

# Export a complete Markdown analytical report
./spider-env/bin/python methods/spider-agent-jabuti/provenance/provenance_queries.py \
  --db_path methods/spider-agent-jabuti/output/my-run/provenance.db \
  --export-markdown methods/spider-agent-jabuti/output/my-run/analysis_report.md
```

### 3. Open in a Database GUI
Open any `provenance.db` in **DBeaver**, **TablePlus**, **DB Browser for SQLite**, or the **VS Code SQLite Viewer** extension and run queries from `provenance_queries.sql`.

---

## Database Schema & Views

### Tables
- **`runs`**: Top-level experiment record (`run_id`, `model`, `provider`, `total_tasks`, `correct_tasks`, `accuracy`, `total_duration_sec`, `avg_llm_sec`, `avg_db_sec`, `created_at`), plus AkôFlow v1 fields:
  - `schema_version`, `max_observed_concurrency`, `overlap_seconds`, `producer_makespan_sec`, `parallel_speedup`, `restore_profile`, `schema_fingerprint`.
- **`task_provenance`**: Per-task record with persona, difficulty, parent group, prompt text & hash, decomposed latencies (`t_total_ms`, `t_llm_ms`, `t_db_ms`, `t_other_ms`), token counts, `export_syntax`, `exit_code`, `is_correct`, `raw_prov_json`, plus AkôFlow v1 fields:
  - `attempt_id`, `outcome`, `selected_answer`, `answer_kind`, `llm_retries`, `native_activity_id`, `native_attempt`, `native_container_id`.
- **`task_steps`**: Full ReAct cognitive step trace (thoughts, actions, action types, parsed SQL queries, observations).

### Pre-Built Analytical Views
- **`v_persona_summary`**: Accuracy %, average LLM latency, and average ReAct steps across the 3 personas.
- **`v_difficulty_summary`**: Performance across `simple`, `medium`, and `hard` questions.
- **`v_sql_actions`**: Extracted SQL commands and queries executed by the model during the benchmark.
