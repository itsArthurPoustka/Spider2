# AkôFlow Execution & Operator Guide for JABUTI-SQL

This guide documents the **verified AkôFlow-native parallel pipeline** for running the **JABUTI-SQL** benchmark with **Spider Agent** on **AkôFlow Desktop (`v1.0.36`)**.

> **Important:** This pipeline does **not** use Docker-out-of-Docker (`/var/run/docker.sock`) or a shared host directory (`/shared/output`). Each prediction task runs in its own AkôFlow-managed container with a private workspace, and AkôFlow natively transfers completed artifacts to a separate evaluator container. Legacy DooD scripts are marked deprecated at the bottom of this document.

---

## 1. Architecture Overview

```text
                       ┌──────────────────────────────────────────┐
                       │    Disposable PostgreSQL 16 Container    │
                       │  (tuned, read-only role: pilot_reader)   │
                       └────────────────────▲─────────────────────┘
                                            │ SQL (BEGIN READ ONLY + statement_timeout)
         ┌──────────────────────────────────┼──────────────────────────────────┐
         │                                  │                                  │
┌────────┴─────────────────┐  ┌─────────────┴────────────┐  ┌──────────────────┴───────┐
│ predict-local_jabuti_000 │  │ predict-local_jabuti_001 │  │ predict-local_jabuti_N   │
│  (benchmark-prediction)  │  │  (benchmark-prediction)  │  │  (benchmark-prediction)  │
│  - No gold files         │  │  - No gold files         │  │  - No gold files         │
│  - Sandboxed chroot tool │  │  - Sandboxed chroot tool │  │  - Sandboxed chroot tool │
│  - 512Mi memory limit    │  │  - 512Mi memory limit    │  │  - 512Mi memory limit    │
└────────┬─────────────────┘  └─────────────┬────────────┘  └──────────────────┬───────┘
         │  (AkôFlow native workspace transfer: receipt.json + result.csv)     │
         └──────────────────────────────────┼──────────────────────────────────┘
                                            ▼
                       ┌──────────────────────────────────────────┐
                       │           evaluate-benchmark             │
                       │         (benchmark-evaluation)           │
                       │   - Canonical pandas table comparator    │
                       │   - Frozen gold CSVs (isolated image)    │
                       │   - Writes evaluation_report.json        │
                       └────────────────────┬─────────────────────┘
                                            ▼
                       ┌──────────────────────────────────────────┐
                       │   Export + Attestation + provenance.db   │
                       └──────────────────────────────────────────┘
```

### Core Guarantees
- **Gold isolation**: Prediction containers run from the `benchmark-prediction` Docker target (`pilot_images/Dockerfile`), which strips `gold_sql` and never includes `evaluation/gold/`. Only the separate `benchmark-evaluation` image contains gold CSVs.
- **Database isolation**: Prediction containers connect as `pilot_reader` (read-only role with `statement_timeout`) against a disposable PostgreSQL container restored specifically for the run. Your standing `jabuti-postgres` database is never touched.
- **Secret isolation**: Cloud LLM API keys are never written to workflow YAMLs, container images, or export folders. They are injected into a `root:root 0400` config inside the AkôFlow daemon container and deleted during teardown.
- **Strict outcome separation**:
  - `completed` / `benchmark_failure` (e.g., max steps reached, no valid CSV): writes `receipt.json` and exits `0` so peer lanes and the final evaluator still run with a full denominator.
  - `infrastructure_failure` (e.g., DB unreachable, HTTP 401/403, exhausted 429 retries): writes `failure.json` and exits `1` so AkôFlow records a real infrastructure failure rather than a silent 0% score.

---

## 2. Recommended Path: One-Command Execution

For almost all experiments, use the top-level orchestrator `methods/spider-agent-jabuti/run_akoflow_benchmark.py` from the repository root:

```bash
export GEMINI_API_KEY="your-key-here"

# 6-task parallel run (W=3) on core14
./spider-env/bin/python methods/spider-agent-jabuti/run_akoflow_benchmark.py \
  --provider gemini \
  --model gemini-3.1-flash-lite \
  --instances 0-5 \
  --concurrency 3 \
  --output methods/spider-agent-jabuti/output/gemini-parallel6

# 54-task core14 sweep (W=4)
./spider-env/bin/python methods/spider-agent-jabuti/run_akoflow_benchmark.py \
  --provider gemini \
  --model gemini-3.1-flash-lite \
  --instances core14 \
  --profile core14 \
  --concurrency 4 \
  --output methods/spider-agent-jabuti/output/gemini-core14

# 69-task full15 sweep (includes the 15 stock tasks; keeps DB for reuse across models)
./spider-env/bin/python methods/spider-agent-jabuti/run_akoflow_benchmark.py \
  --provider gemini \
  --model gemini-3.1-flash-lite \
  --instances all \
  --profile full15 \
  --concurrency 4 \
  --keep-db \
  --output methods/spider-agent-jabuti/output/gemini-full69
```

`run_akoflow_benchmark.py` runs every stage below automatically—including stock-task profile validation, cached image builds, Postgres restore, 16-check security + concurrency probes, DAG submission, native export, attestation, SQLite ingestion (`provenance.db`), and `try/finally` teardown.

**Optional decoding parameters (`--temperature`, `--top-p`, `--max-tokens`, `--max-tokens-param`, `--model-config`):**
Omitting these flags preserves the built-in defaults (`temperature=0.5`, `top_p=0.9`, `max_tokens=2500`, `max_tokens_param=max_tokens`). Pass `none` to omit a field from the outbound API payload, or load per-model presets from a YAML/JSON file (`CLI flags > model entry > config defaults > built-in defaults`). Combine with `--reuse-db` to sweep decoding settings or models against an already-restored Postgres instance without rebuilding images or restoring the database:

```bash
# Sweep an OpenAI reasoning model against a kept DB (omits temperature/top_p)
./spider-env/bin/python methods/spider-agent-jabuti/run_akoflow_benchmark.py \
  --provider openai \
  --model o3-mini \
  --temperature none \
  --top-p none \
  --max-tokens 8192 \
  --max-tokens-param max_completion_tokens \
  --instances all \
  --profile full15 \
  --concurrency 4 \
  --reuse-db methods/spider-agent-jabuti/output/gemini-full69/db-state.json \
  --output methods/spider-agent-jabuti/output/o3-mini-full69

# Reuse a shared per-model config with an ad-hoc temperature override
./spider-env/bin/python methods/spider-agent-jabuti/run_akoflow_benchmark.py \
  --provider groq \
  --model llama-3.3-70b-versatile \
  --model-config methods/spider-agent-jabuti/configs/model_params.example.yaml \
  --temperature 0.0 \
  --instances all \
  --profile full15 \
  --concurrency 4 \
  --reuse-db methods/spider-agent-jabuti/output/gemini-full69/db-state.json \
  --output methods/spider-agent-jabuti/output/llama-3.3-70b-temp0-full69
```

---

## 3. Manual Step-by-Step Operator Path

Use the manual stages below when debugging an individual stage, inspecting generated YAMLs, or integrating with a custom orchestration wrapper. Run all commands from the **repository root**.

### Step 1: Build Isolated Prediction & Evaluation Images

```bash
docker build --target benchmark-prediction \
  -t jabuti-benchmark-prediction:local \
  -f methods/spider-agent-jabuti/akoflow/pilot_images/Dockerfile .

docker build --target benchmark-evaluation \
  -t jabuti-benchmark-evaluation:local \
  -f methods/spider-agent-jabuti/akoflow/pilot_images/Dockerfile .
```

### Step 2: Provision Disposable Tuned PostgreSQL (`operator/restore.py`)

```bash
export GEMINI_API_KEY="your-key-here"

./spider-env/bin/python methods/spider-agent-jabuti/akoflow/operator/restore.py \
  --profile core14 \
  --mode benchmark \
  --shm-size 512m \
  --statement-timeout 30s \
  --llm-api-key-env GEMINI_API_KEY
```
- Use `--profile full15 --statement-timeout 60s` when running any of the 15 stock tasks (`009–011`, `024–026`, `030–035`, `066–068`).
- `restore.py` starts a disposable `postgres:16-alpine` container (`shared_buffers=512MB`, `work_mem=16MB`, `max_connections=100`, `max_parallel_workers=4`, `max_parallel_workers_per_gather=1`), runs `ANALYZE`, provisions `pilot_reader`, and writes connection metadata + `schema_fingerprint`.

### Step 3: Run Security & Concurrency Probes (`operator/probes.py`)

```bash
./spider-env/bin/python methods/spider-agent-jabuti/akoflow/operator/probes.py \
  --concurrency 6
```
This runs 16 route/auth/write/timeout assertions across both network routes plus a 6-way concurrent read-only query probe, then installs the `root:root 0400` connection config inside the AkôFlow daemon container (`akoflow-desktop-akoflow-1`).

### Step 4: Generate the Parallel Benchmark DAG (`generate_akoflow_workflow.py --benchmark-dag`)

```bash
./spider-env/bin/python methods/spider-agent-jabuti/akoflow/generate_akoflow_workflow.py \
  --benchmark-dag \
  --provider gemini \
  --model gemini-3.1-flash-lite \
  --instances 0-5 \
  --prediction-image jabuti-benchmark-prediction:local \
  --evaluation-image jabuti-benchmark-evaluation:local \
  --sql-config-path /etc/akoflow/jabuti-benchmark-connection.json \
  --output_yaml /tmp/jabuti-benchmark-dag.yaml
```
*(Match `--sql-config-path` to the daemon config path printed by `probes.py`. Default per-container memory limit with `--benchmark-dag` is `512Mi`. `generate_akoflow_workflow.py --benchmark-dag` also accepts the same optional `--temperature`, `--top-p`, `--max-tokens`, `--max-tokens-param`, and `--model-config` flags and bakes the resolved decoding values directly into the generated workflow YAML.)*

### Step 5: Submit, Schedule, Export & Attest (`submit_benchmark.py`)

```bash
./spider-env/bin/python methods/spider-agent-jabuti/akoflow/submit_benchmark.py \
  --workflow /tmp/jabuti-benchmark-dag.yaml \
  --concurrency 3 \
  --export_dir methods/spider-agent-jabuti/output/manual-gemini-6 \
  --deadline 3600
```
`submit_benchmark.py`:
- Validates that `concurrency * container_memory_limit` fits within AkôFlow Desktop's allocatable memory.
- Assigns prediction activities round-robin across `core-0 .. core-(W-1)` lanes, followed by the fan-in `evaluate-benchmark` activity.
- Polls AkôFlow Desktop until completion, exports the full native run archive, and writes `attestation.json` (including `max_observed_concurrency`, `overlap_seconds`, `producer_makespan_sec`, and `parallel_speedup`).

### Step 6: Ingest into SQLite Provenance Store

```bash
./spider-env/bin/python methods/spider-agent-jabuti/provenance/ingest_provenance_sqlite.py \
  --results_dir methods/spider-agent-jabuti/output/manual-gemini-6
```

### Step 7: Tear Down Disposable Resources

When finished (if you ran manually rather than via `run_akoflow_benchmark.py`), remove the disposable Postgres container, its Docker bridge network, and the `0400` config file inside the AkôFlow daemon container.

---

## 4. Concurrency & Resource Sizing

Measured on macOS Apple Silicon (Docker Desktop VM: 7.75 GiB RAM; AkôFlow Desktop allocatable pool: 12 cores, **5.42 GiB** RAM):
- **Per-container memory**: Prediction containers peak around ~135 MiB live; `--benchmark-dag` defaults to `memoryLimit: "512Mi"`, allowing up to `W = 10` concurrent containers locally (the legacy `2Gi` limit capped concurrency at `W = 2`).
- **Recommended local concurrency**:
  - **`W = 3–4`** for smoke tests and medium sweeps.
  - **`W = 4–6`** for 54-task (`core14`) or 69-task (`full15`) sweeps.
- **Primary bottleneck**: Cloud LLM provider rate limits (RPM / TPM), not PostgreSQL (observed DB duty cycle is ~0.5%–2% of wall time). If a provider returns HTTP 429, `models.py` performs `Retry-After`-aware jittered backoff automatically, or you can reduce `--concurrency`.
- **Remote Linux / AMD64**: Current verified runs were executed locally on Apple Silicon ARM64. Remote Linux execution has not yet been qualified end-to-end.

---

## 5. Troubleshooting

| Symptom | Likely Cause & Fix |
| --- | --- |
| Runner refuses `core14` with stock-task error | You selected one of the 15 stock tasks (`009–011`, `024–026`, `030–035`, `066–068`) with `--profile core14`. Either use `--instances core14` (54 tasks) or switch to `--profile full15`. |
| AkôFlow daemon unreachable / auth error | Verify `docker ps` shows `akoflow-desktop-akoflow-1` healthy. Pass `--daemon <name>` if your container has a different name. |
| Memory budget rejected by `submit_benchmark.py` | `concurrency * memoryLimit` exceeds AkôFlow Desktop's allocatable memory (~5.42 GiB). Lower `--concurrency` or keep the `512Mi` default. |
| Repeated HTTP 429 rate-limit errors | Provider TPM/RPM quota saturated. Lower `--concurrency` (e.g. from `6` to `3`). |
| HTTP 401 / 402 / 403 / 404 from LLM provider | Check your exported API key env var, billing/quota status, and exact `--model` identifier for that provider. |
| Need low-level AkôFlow Desktop REST details | See [`docs/recovery/akoflow-api.md`](../../../docs/recovery/akoflow-api.md). |

---

## 6. Deprecated Legacy DooD / `/shared/output` Architecture

> **DEPRECATED — Do not use for new experiments.**
> The earlier design used `spider-agent-runner:latest` + `run_single_task.py` inside AkôFlow activities, mounting `/var/run/docker.sock` (Docker-out-of-Docker) and a global `/shared/output` volume (with static YAMLs `workflow_jabuti.yaml` / `workflow_smoke.yaml` and `verify_akoflow_run.py`).

Recovery investigations (documented in [`docs/recovery/README.md`](../../../docs/recovery/README.md)) confirmed multiple critical defects in that legacy path:
1. Cross-namespace sibling bind-mount failures (`docker exit 125`) and missing Docker socket in stock AkôFlow activity containers.
2. Concurrent writer races on shared `<model>/<task_id>/` paths without attempt identity.
3. Gold-data exposure in cached runner images.
4. Bypassing AkôFlow's native workspace observation and artifact transfer.

Those legacy files remain in the repository only for historical reproducibility and unit test coverage. Always use `run_akoflow_benchmark.py` (or the `--benchmark-dag` manual path in Section 3) for new runs.
