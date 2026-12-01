# Spider-Agent-JABUTI

An autonomous text-to-SQL agent framework adapted from Spider 2.0 to evaluate Large Language Models on the **JABUTI-SQL** Brazilian healthcare PostgreSQL benchmark, orchestrated as a parallel scientific workflow in **AkôFlow**.

---

## Overview

**JABUTI-SQL** contains **69** natural-language tasks in Brazilian Portuguese asked across three distinct personas (`Cidadã Leiga`, `Analista de Dados em Saúde`, and `Médico Gestor Hospitalar`) over a real-world Brazilian healthcare PostgreSQL schema (15 base tables + materialized views).

**Spider-Agent-JABUTI** runs each benchmark task inside an AkôFlow-scheduled container with:
- **Strict isolation**: Each prediction task gets its own private workspace, a sandboxed tool process, and a read-only PostgreSQL role (`pilot_reader`). Gold answers are never present in the prediction image.
- **No Docker socket or `/shared/output`**: AkôFlow Desktop (`v1.0.36`) schedules prediction containers directly and transfers completed artifacts natively to a separate evaluator container.
- **Parallel execution**: Up to `W` concurrent prediction lanes (typically `W = 3–6` locally) feeding into a single canonical scoring fan-in activity.
- **Full scientific provenance**: Every run exports per-task receipts, decomposed latencies (`t_llm_ms`, `t_db_ms`), ReAct trajectories, AkôFlow engine provenance, canonical scores, and a queryable SQLite database (`provenance.db`).

---

## Quickstart (Verified AkôFlow Pipeline)

### 1. Prerequisites

- **Docker Desktop** running (tested on macOS Apple Silicon; Docker VM with ~8 GiB RAM).
- **AkôFlow Desktop** (`akoflow/daemon:v1.0.36`, default container name `akoflow-desktop-akoflow-1`) running.
- **Python 3.10+** environment at `./spider-env` (from the repository root) with dependencies from `requirements.txt`.
- **Base Docker images** cached locally (`python:3.11-slim` and `postgres:16-alpine`).
- **LLM credentials** exported in your shell (for cloud providers) or a local Ollama server.

> **Never pass raw API keys on the command line.** Export your key in an environment variable (e.g. `GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENAI_API_KEY`). The runner copies only the referenced secret into a `root:root 0400` config inside the AkôFlow daemon and removes it automatically in its `finally` teardown block.

### 2. Run a Benchmark with One Command (`run_akoflow_benchmark.py`)

Run from the **repository root**:

```bash
# 1. Zero-token end-to-end verification (6 tasks, 3 concurrent lanes)
./spider-env/bin/python methods/spider-agent-jabuti/run_akoflow_benchmark.py \
  --provider scripted-sql \
  --model fixture:benchmark-sql \
  --instances 0-5 \
  --concurrency 3 \
  --output methods/spider-agent-jabuti/output/smoke-scripted-6

# 2. Live 6-task parallel run with Gemini (3 concurrent lanes)
export GEMINI_API_KEY="your-key-here"
./spider-env/bin/python methods/spider-agent-jabuti/run_akoflow_benchmark.py \
  --provider gemini \
  --model gemini-3.1-flash-lite \
  --instances 0-5 \
  --concurrency 3 \
  --output methods/spider-agent-jabuti/output/gemini-3.1-flash-lite-6tasks

# 3. Full core14 sweep (all 54 non-stock tasks, 4 concurrent lanes)
./spider-env/bin/python methods/spider-agent-jabuti/run_akoflow_benchmark.py \
  --provider gemini \
  --model gemini-3.1-flash-lite \
  --instances core14 \
  --profile core14 \
  --concurrency 4 \
  --output methods/spider-agent-jabuti/output/gemini-3.1-flash-lite-core14

# 4. Full 69-task sweep including the 15 stock tasks (requires --profile full15)
./spider-env/bin/python methods/spider-agent-jabuti/run_akoflow_benchmark.py \
  --provider gemini \
  --model gemini-3.1-flash-lite \
  --instances all \
  --profile full15 \
  --concurrency 4 \
  --keep-db \
  --output methods/spider-agent-jabuti/output/gemini-3.1-flash-lite-full69
```

**Reusing a restored database across multiple models (`--keep-db` / `--reuse-db`):**
When benchmarking several models on `full15` (whose 135M-row stock table takes longer to restore), pass `--keep-db` on the first run. It writes `<output>/operator-metadata/db-state.json`, which subsequent runs can reuse:
```bash
./spider-env/bin/python methods/spider-agent-jabuti/run_akoflow_benchmark.py \
  --provider groq \
  --model llama-3.3-70b-versatile \
  --instances all \
  --profile full15 \
  --concurrency 4 \
  --reuse-db methods/spider-agent-jabuti/output/gemini-3.1-flash-lite-full69/operator-metadata/db-state.json \
  --output methods/spider-agent-jabuti/output/llama-3.3-70b-full69
```
*(Remember to remove the kept disposable Postgres container and network when your sweep is finished.)*

### 3. What `run_akoflow_benchmark.py` Does Automatically

1. **Validates inputs & task profile**: Refuses to run any of the 15 stock tasks (`009–011`, `024–026`, `030–035`, `066–068`) against `--profile core14` so you never get silent empty-table false negatives.
2. **Builds isolated Docker images** (cached by content):
   - `benchmark-prediction` target (contains `spider_agent` + stripped task prompts, **zero gold files**).
   - `benchmark-evaluation` target (contains canonical evaluator + frozen gold CSVs).
3. **Provisions a disposable tuned PostgreSQL 16 database** (`akoflow/operator/restore.py`): Loads `core14` (~15 s) or `full15`, creates the read-only `pilot_reader` role with `statement_timeout`, and runs `ANALYZE`.
4. **Runs security & concurrency probes** (`akoflow/operator/probes.py`): Verifies 16 route/auth/write/timeout assertions plus a `W=6` concurrent read-only query probe, then installs the `root:root 0400` connection config into the AkôFlow daemon.
5. **Generates & submits the parallel DAG** (`akoflow/generate_akoflow_workflow.py --benchmark-dag` + `akoflow/submit_benchmark.py`): Schedules `predict-<task_id>` activities across `W` concurrent lanes (`512Mi` per container) and fans them into `evaluate-benchmark`.
6. **Exports evidence & ingests SQLite provenance**: Saves the native AkôFlow export, `attestation.json`, `evaluation_report.json`, and ingests everything into `<output>/provenance.db` (unless `--no-ingest` is passed).
7. **Cleans up**: Tears down the disposable database container, bridge network, and daemon config in a `finally` block (unless `--keep-db` is set).

---

## Supported Providers & Model Configuration

| `--provider` | Default Host Env Var | Default Endpoint | Notes |
| --- | --- | --- | --- |
| `gemini` | `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) | `https://generativelanguage.googleapis.com/v1beta/openai/chat/completions` | First-class support; handles list-wrapped error bodies and HTTP 429 backoff. |
| `groq` | `GROQ_API_KEY` | `https://api.groq.com/openai/v1/chat/completions` | OpenAI-compatible; subject to per-minute TPM limits. |
| `openai` | `OPENAI_API_KEY` | `https://api.openai.com/v1/chat/completions` | Standard OpenAI chat completions. |
| `deepseek` | `DEEPSEEK_API_KEY` | `https://api.deepseek.com/chat/completions` | OpenAI-compatible. |
| `openrouter` | `OPENROUTER_API_KEY` | `https://openrouter.ai/api/v1/chat/completions` | OpenAI-compatible. |
| `together` | `TOGETHER_API_KEY` | `https://api.together.xyz/v1/chat/completions` | OpenAI-compatible. |
| `ollama` | *(none required)* | `http://host.docker.internal:11434/v1/chat/completions` | Local inference; memory-bound on Apple Silicon for 32B models. |
| `openai_compatible` | `OPENAI_API_KEY` (or `--api-key-env`) | *(must pass `--base-url`)* | vLLM, LiteLLM, or any custom OpenAI-compatible server. |
| `scripted-sql` | *(none)* | *(offline deterministic fixture)* | Zero-token E2E verification of the full AkôFlow + Postgres + evaluator stack. |

Key CLI options for `run_akoflow_benchmark.py`:
- `--instances`: `'core14'` (54 non-stock tasks), `'all'` (69 tasks), ranges (`'0-5'`), comma-separated indices (`'0,1,2,16'`), or task IDs (`'local_jabuti_016'`).
- `--profile`: `core14` (default) or `full15`.
- `--concurrency`: Maximum concurrent prediction lanes (default: `4`; recommended `3–6` locally).
- `--max-steps`: Max ReAct steps per task (default: `20`).
- `--wall-seconds`: Per-task wall-clock limit in seconds (default: `600`).
- `--statement-timeout-ms` / `--psql-timeout-s`: Defaults to `30000` ms / `45` s on `core14`, and `60000` ms / `75` s on `full15`.
- `--base-url` / `--api-key-env`: Override endpoint URL or host env var name.
- Optional decoding flags (omitting them preserves the exact existing defaults):
  - `--temperature`: Sampling temperature in `[0.0, 2.0]`, or `none` to omit from the API request (default: `0.5`).
  - `--top-p`: Nucleus sampling `top_p` in `(0.0, 1.0]`, or `none` to omit from the API request (default: `0.9`).
  - `--max-tokens`: Maximum output tokens (`>= 1`), or `none` to omit from the API request (default: `2500`).
  - `--max-tokens-param`: Output token limit JSON field name: `max_tokens` (default) or `max_completion_tokens` (for OpenAI reasoning models such as `o1`, `o3`, `o4-mini`, `gpt-5`).
  - `--model-config`: Optional YAML/JSON file mapping model keys (e.g. `provider/model`) and `defaults` to decoding parameters (`CLI flags > model entry > config defaults > built-in defaults`; see [`configs/model_params.example.yaml`](./configs/model_params.example.yaml)).

### Configuring Decoding Parameters (`temperature`, `top_p`, `max_tokens`)

Existing commands that omit decoding flags continue to use the exact built-in defaults (`temperature=0.5`, `top_p=0.9`, `max_tokens=2500`, `max_tokens_param=max_tokens`) with zero extra setup. Passing `none` on the CLI (or `null` in a YAML/JSON `--model-config` file) omits that key from the outbound API payload rather than sending `null`.

```bash
# 1. Deterministic run with a higher output token budget (Gemini)
./spider-env/bin/python methods/spider-agent-jabuti/run_akoflow_benchmark.py \
  --provider gemini \
  --model gemini-3.1-flash-lite \
  --temperature 0.0 \
  --max-tokens 8192 \
  --instances 0-5 \
  --concurrency 3 \
  --output methods/spider-agent-jabuti/output/gemini-temp0-8k

# 2. OpenAI reasoning model (omits temperature/top_p and uses max_completion_tokens)
./spider-env/bin/python methods/spider-agent-jabuti/run_akoflow_benchmark.py \
  --provider openai \
  --model o3-mini \
  --temperature none \
  --top-p none \
  --max-tokens 8192 \
  --max-tokens-param max_completion_tokens \
  --instances 0-5 \
  --concurrency 3 \
  --output methods/spider-agent-jabuti/output/o3-mini-6tasks

# 3. Models forbidding both temperature and top_p (e.g. Claude via OpenRouter)
./spider-env/bin/python methods/spider-agent-jabuti/run_akoflow_benchmark.py \
  --provider openrouter \
  --model anthropic/claude-sonnet-4 \
  --temperature 0.2 \
  --top-p none \
  --instances 0-5 \
  --concurrency 3 \
  --output methods/spider-agent-jabuti/output/claude-sonnet-4-6tasks

# 4. Reusable multi-model config with an ad-hoc CLI override (CLI > model entry > defaults)
./spider-env/bin/python methods/spider-agent-jabuti/run_akoflow_benchmark.py \
  --provider openai \
  --model o3-mini \
  --model-config methods/spider-agent-jabuti/configs/model_params.example.yaml \
  --max-tokens 16384 \
  --instances 0-5 \
  --concurrency 3 \
  --output methods/spider-agent-jabuti/output/o3-mini-16k
```

For reproducibility, the resolved decoding parameters and their resolution sources (`cli`, `model-config:<matched_key>`, `model-config:defaults`, or `default`) are recorded in each task's `receipt.json["parameters"]`, `task_provenance.json`, and `<output>/operator-metadata/decoding-config.json`. The starter file [`configs/model_params.example.yaml`](./configs/model_params.example.yaml) includes example entries for both `gemini/gemini-3.1-flash-lite` and `gemini/gemini-3.5-flash-lite`, as well as `openai/o3-mini`, `openrouter/anthropic/claude-sonnet-4`, `groq/llama-3.3-70b-versatile`, and `ollama/qwen2.5-coder:32b`.

---

## Data Profiles (`core14` vs. `full15`)

The 69 JABUTI-SQL tasks partition cleanly into two database profiles:

| Profile | Tables Loaded | Tasks Covered | Typical Restore Time |
| --- | --- | --- | --- |
| `core14` (default) | 14 core tables (~1.22M rows, ~420 MB; stock table empty) | **54 tasks** (`--instances core14`) | ~15 seconds |
| `full15` | All 15 tables + `mv_estoque_mais_recente` (135M+ stock rows, ~27 GB with indexes) | **All 69 tasks** (`--instances all`), including the 15 stock tasks (`009–011`, `024–026`, `030–035`, `066–068`) | Several minutes (amortize with `--keep-db` / `--reuse-db`) |

---

## Understanding the Output & Provenance

Every `run_akoflow_benchmark.py` run writes a self-contained export directory at `--output`:

```text
<output>/
├── attestation.json                   # Cohort verification, concurrency metrics, image/schema fingerprints
├── provenance.db                      # Queryable SQLite database (auto-ingested)
├── operator-metadata/                 # Non-secret restore, probe & decoding-config.json metadata
├── run-metadata.json                  # AkôFlow run metadata
└── activities/
    ├── <prefix>-predict-local-jabuti-000/
    │   └── workspace/
    │       ├── receipt.json           # Outcome, answer selection, latencies, tokens, SHA-256 digests
    │       ├── result.csv             # Submitted prediction CSV
    │       ├── trajectory.json        # Full step-by-step ReAct trace
    │       └── spider/result.json     # Spider-compatible result record
    └── <prefix>-evaluate-benchmark/
        └── workspace/
            └── evaluation_report.json # Canonical accuracy, per-difficulty, per-persona & 3-persona consistency
```

### Querying Results with SQLite (`provenance/`)

`provenance.db` is created automatically at the end of each run (or manually via `provenance/ingest_provenance_sqlite.py`). Query it with the 18-query analytical catalog:

```bash
# List all 18 pre-packaged queries
./spider-env/bin/python methods/spider-agent-jabuti/provenance/provenance_queries.py --list

# Run all queries against a run's provenance.db
./spider-env/bin/python methods/spider-agent-jabuti/provenance/provenance_queries.py \
  --db_path methods/spider-agent-jabuti/output/my-gemini-run/provenance.db \
  --run-all

# Export a full Markdown analytical report
./spider-env/bin/python methods/spider-agent-jabuti/provenance/provenance_queries.py \
  --db_path methods/spider-agent-jabuti/output/my-gemini-run/provenance.db \
  --export-markdown methods/spider-agent-jabuti/output/my-gemini-run/analysis_report.md
```

To compare multiple models side-by-side in one SQLite database, ingest each export directory with the same `--db_path`:
```bash
./spider-env/bin/python methods/spider-agent-jabuti/provenance/ingest_provenance_sqlite.py \
  --results_dir methods/spider-agent-jabuti/output/my-gemini-run \
  --db_path methods/spider-agent-jabuti/output/comparison.db
```

See [`provenance/README.md`](./provenance/README.md) for the full schema, views, and query catalog.

---

## Evaluation Metrics & Sandbox Behavior

### Canonical Evaluation Metrics
Scored by `akoflow/evaluate_benchmark_dag.py` using `evaluate_jabuti.compare_pandas_table` (denominator-preserving across all scheduled tasks):
1. **Overall Accuracy**: Fraction of scheduled tasks matching frozen gold CSVs within `1e-2` numerical tolerance.
2. **Stratified by Difficulty**: Accuracy across `simple`, `medium`, and `hard`.
3. **Stratified by Persona**: `Cidadã Leiga`, `Analista de Dados em Saúde`, `Médico Gestor Hospitalar`.
4. **Semantic Consistency**: Fraction of 3-persona question groups where all 3 personas are present and answered correctly.

### Sandbox & Read-Only Enforcement (Important for Paper Methodology)
The AkôFlow prediction container preserves the Spider Agent prompt (`POSTGRES_SYSTEM`), action space (`Bash`, `Terminate`, `CreateFile`, `EditFile`), and canonical scorer, while hardening execution:
- **`psql` interception (`spider_agent/envs/live_shell.py`)**: Rewrites `-U postgres` → `-U pilot_reader`, wraps queries in `BEGIN READ ONLY`, enforces `statement_timeout`, supports `--` comments and `\copy (...) TO '<file>.csv'`, and rejects write statements, multi-statements, dollar-quoting, pipes, and `psql -f`.
- **Sandboxed non-`psql` commands**: Executed inside `/opt/jabuti-tool` chroot (`UID 62037`) with `libseccomp` blocking sockets and `fork`/`clone`, exposing standard read/text utilities (`bash`, `psql`, `cat`, `ls`, `head`, `grep`, `tail`, `wc`, `cut`, `sort`) without `python3`.

See [`docs/recovery/system-state-and-paper-guide.md`](../../docs/recovery/system-state-and-paper-guide.md) for the detailed comparison with standalone Spider Agent.

---

## Sequential Batch Reference (`run.py`)

For single-machine sequential baseline runs without AkôFlow (against the standing `jabuti-postgres` container in `jabuti_db/`), `run.py` remains supported as the **scientific batch reference**:

```bash
# Start standing PostgreSQL and load core14 (or add --full)
cd methods/spider-agent-jabuti/jabuti_db && docker compose up -d && python load_dump.py --host localhost --port 5432 && cd ..

# Build legacy batch agent image and run sequential tasks
docker build -t spider_agent_jabuti-image spider_agent/images/spider_agent_jabuti-image/
python run.py --model qwen2.5-coder:32b -i 0-3 -s smoke_trio

# Extract predictions and evaluate
python get_jabuti_submission_data.py --experiment_suffix qwen2.5-coder_32b-smoke_trio --results_folder_name evaluation/predictions/smoke_trio
python evaluate_jabuti.py --result_dir evaluation/predictions/smoke_trio --gold_dir evaluation/gold --jabuti_jsonl examples/jabuti.jsonl
```

---

## Deprecated Legacy Scripts (Do Not Use for New Runs)

Earlier prototypes used **Docker-out-of-Docker (DooD)** (`/var/run/docker.sock`) and a host-mounted `/shared/output` directory. Recovery investigations proved that this path suffered from cross-namespace bind failures, concurrent writer races, gold exposure in cached images, and unattested outputs. The following artifacts are retained **only for historical reference and regression tests**:

| Legacy Artifact | Status | Replacement |
| --- | --- | --- |
| `run_single_task.py` (default DooD mode) | **Deprecated** | `run_akoflow_benchmark.py` (uses `akoflow/benchmark_task.py` inside AkôFlow containers) |
| `akoflow/generate_akoflow_workflow.py` (default mode without `--benchmark-dag`) | **Deprecated** | `akoflow/generate_akoflow_workflow.py --benchmark-dag` |
| `akoflow/workflow_jabuti.yaml` & `akoflow/workflow_smoke.yaml` | **Deprecated** | Generated dynamically per run by `run_akoflow_benchmark.py` or `--benchmark-dag` |
| `akoflow/verify_akoflow_run.py` | **Deprecated** | Native cohort attestation inside `akoflow/submit_benchmark.py` (`attestation.json`) |
| Top-level shims `generate_akoflow_workflow.py`, `ingest_provenance_sqlite.py`, `provenance_queries.py` | **Legacy shims** | Call scripts under `akoflow/` and `provenance/` directly (or use `run_akoflow_benchmark.py`) |

---

## Directory Layout

```text
methods/spider-agent-jabuti/
├── README.md                            # This guide
├── run_akoflow_benchmark.py             # Verified top-level one-command AkôFlow benchmark runner
├── requirements.txt                     # Host Python dependencies
│
├── akoflow/                             # Verified AkôFlow parallel DAG pipeline
│   ├── README_AKOFLOW.md                # Operator & architecture guide (one-command + manual steps)
│   ├── benchmark_task.py                # Containerized multi-task prediction runner (no gold)
│   ├── evaluate_benchmark_dag.py        # Isolated fan-in canonical evaluator
│   ├── generate_akoflow_workflow.py     # DAG YAML generator (--benchmark-dag)
│   ├── submit_benchmark.py              # Parallel lane scheduler, poller, exporter & attester
│   ├── operator/
│   │   ├── restore.py                   # Tuned disposable Postgres restore (core14 / full15)
│   │   └── probes.py                    # 16 security/route checks + W=6 concurrency probe
│   ├── pilot_images/Dockerfile          # Multi-stage prediction & evaluation Docker targets
│   └── [legacy: verify_akoflow_run.py, workflow_jabuti.yaml, workflow_smoke.yaml]
│
├── provenance/                          # Isolated SQLite provenance & analytics
│   ├── README.md                        # Schema, views, and query guide
│   ├── ingest_provenance_sqlite.py      # Ingests AkôFlow v1 exports & legacy runs into provenance.db
│   ├── provenance_queries.py            # 18-query analytical CLI & Python catalog
│   └── provenance_queries.sql           # Standalone SQL catalog for GUI tools
│
├── configs/                             # Optional per-model decoding parameter configs
│   └── model_params.example.yaml        # Example YAML mapping provider/model keys to decoding params
│
├── spider_agent/                        # Core Spider Agent loop, cloud LLM transport, sandboxed shell
├── tests/                               # Automated unit & integration tests
├── jabuti_db/                           # Standing PostgreSQL docker-compose & dump loader
├── examples/                            # 69 JABUTI-SQL task definitions (jabuti.jsonl + local_jabuti_000..068)
├── evaluation/                          # Frozen gold CSVs and extracted predictions
├── run.py                               # Sequential batch reference runner (non-AkôFlow)
├── evaluate_jabuti.py                   # Canonical pandas table comparator & scorer
├── setup_jabuti.py                      # Task & gold setup utility
└── get_jabuti_submission_data.py        # Prediction extractor for batch run.py
```

---

## Running the Test Suite

Run the full unit test suite from an isolated temporary working directory (so test logs do not pollute the repository):

```bash
REPO_ROOT="$(pwd)"
(cd "$(mktemp -d)" && PYTHONDONTWRITEBYTECODE=1 \
  "$REPO_ROOT/spider-env/bin/python" \
  -m unittest discover -s "$REPO_ROOT/methods/spider-agent-jabuti/tests" -v)
```
