# JABUTI-SQL, Spider Agent and AkôFlow recovery review

## Current operator guides and results

**Verified parallel pipeline (30 November 2026).** The recovery architecture has been implemented, tested (108 unit tests), and verified end-to-end on AkôFlow Desktop `v1.0.36` on Apple Silicon across commits `f9ca98da`..`7b968d04`:
- **One-command runner**: Start with [`methods/spider-agent-jabuti/README.md`](../../methods/spider-agent-jabuti/README.md) and [`methods/spider-agent-jabuti/akoflow/README_AKOFLOW.md`](../../methods/spider-agent-jabuti/akoflow/README_AKOFLOW.md) to run `run_akoflow_benchmark.py` with cloud LLMs (`gemini`, `groq`, `openai`, `deepseek`, `openrouter`, `together`, `openai_compatible`), local `ollama`, or `scripted-sql`.
- **Full technical & paper reference**: See [System state and paper guide](system-state-and-paper-guide.md) for the complete architecture, sandbox vs. standalone comparison, threats to validity, 4-layer provenance inventory, and retrieval guide.
- **Verified live parallel run**: `gemini-3.1-flash-lite` on `local_jabuti_000..005` (`W=3`, `jabuti-gemini31fl-parallel6-e7916fb72f6f-r1`) completed 6/6 tasks, scored 4/6 canonically, achieved 2.11x parallel speedup, and ingested cleanly into SQLite (`provenance.db`); archived under `methods/spider-agent-jabuti/output/akoflow-gemini-3.1-flash-lite/`.
- **Verified single-task Ollama run**: Local `qwen2.5-coder:32b` on `local_jabuti_016` scored 1/1 against independently reproduced gold ([reader-scope retry](live-32b-task016-reader-retry.md) · [evaluator record](task016-evaluator-verification.json)).

Low-level Desktop API details remain in the [AkôFlow Desktop API guide](akoflow-api.md), and the earlier single-task Ollama runbook is preserved in [local-live-runbook.md](local-live-runbook.md). The historical recovery sequence and pre-implementation defect investigations are preserved below.

**Concurrency gate.** Three local SQL predictions ran concurrently. The interrupted cohort produced no score, and a fresh retry preserved the original evidence. [Run IDs and assertions](cohort-step-1.md)

**SQL pilot update, 29 November 2026.** The real local DAG and standalone reference passed the same read-only PostgreSQL fixture. [SQL results and evidence](sql-pilot.md)

**Pilot update, 28 November 2026.** The approved one-task local implementation passed a real Spider-to-evaluator DAG and standalone parity check. The architecture review below records the pre-pilot findings. [One-task results and reproduction](one-task-pilot.md)

**Decision requested:** approve a deterministic pilot of one AkôFlow-managed prediction container per task, with an isolated tool process, native workspace transfer and a separate evaluator. Start on a single Linux execution host with a verified per-activity mount. Qualify Apple Silicon through an isolated Linux environment or an existing Kubernetes backend with exclusive activity claims. Keep the existing batch runner, extractor and comparator as the scientific reference. **Implementation and benchmark execution are awaiting approval.**

Two independent failures explain why an infrastructure repair alone would be insufficient. The workflow assumes a container can pass its own paths, service names and Docker authority to a sibling. The actual runtime resolves them in different namespaces. Separately, the application assumes files under a model/task directory identify a completed prediction. Two concurrent attempts disproved that assumption. Fixing Docker alone would leave scores and provenance unreliable. [Container evidence](infrastructure.md) · [Two-writer replay](race-replay.md)

## Confirmed defects by severity

Severity reflects impact on scientific claims or ability to run the integrated system. The last column distinguishes an observed failure from a mechanism established in source.

| Rank | Defect and impact | Evidence |
| --- | --- | --- |
| 1 · Critical | Attempt identity is absent from the output contract. Writers erase or reuse each other's files, and a valid hash can attest the wrong producer. | **Reproduced.** Two processes both returned 0. The final CSV was B's, the metrics and trajectory A's. A dry prediction or bare CSV also satisfied the real-run skip. [Integrity](scientific-integrity.md) · [Runnable replay](race-replay.md) |
| 2 · Critical | Atomic answer selection and directory-based eligibility can change a score or its denominator. | **Reproduced.** For identical agent output, batch extraction chose the declared file and scored 1; atomic chose the provisional CSV and scored 0. A three-task fixture with one unfinished prediction scored 1/1 and reported a fully correct group. [Benchmark evidence and scorer replay](benchmark.md) |
| 3 · Critical | Input staging can expose evaluator data and sibling tasks. The cached prediction-controller image also contains gold. A direct switch to stock Desktop activity Bash would expose a whole workspace volume. | **Reproduced with a synthetic missing task bundle**; image inventory and release mount code independently verified. Historical model access to gold is unproved. Shared DB trust and explicit privileged login are additional isolation defects in the configured design. [Scientific integrity](scientific-integrity.md) · [Ownership map](as-is.md) |
| 4 · High | The outer controller asks the Docker daemon to bind a path owned by the controller's namespace. The colon workaround changes it to an outer-private temporary path. Stock activity launch also lacks a child Docker socket and uses a cwd different from the installed scripts. | **Historical probe and present reproduction.** The strict sibling bind failed with Docker exit 125. The cached image had the script at `/app` and no socket in a fresh activity-like namespace. [Infrastructure](infrastructure.md) |
| 5 · High | DB and LLM preflight assume the wrong DNS and loopback context. A healthy host or tool sandbox does not establish the controller's connectivity. | **Reproduced.** DB DNS failed on the default bridge and succeeded on `spider-net`. Runner loopback refused the LLM catalog request, whereas the Desktop host route returned 200 and the configured tag. [Infrastructure](infrastructure.md) |
| 6 · High | Global output paths bypass native observation/transfer. The deployment guide and verifier assume a different engine interface. Missing engine linkage allows a plausible local verification report without any workflow evidence. | **Source and live reads.** Release transfers complete predecessor workspaces, checks observed outputs and can prune inherited data. Current definitions lack output declarations. Legacy workflows endpoint returned 404. Active instance had zero workflow definitions and one interactive session. Verifier matched a task name appearing in an error message. [AkôFlow](akoflow.md) · [Instance observations](observations.md) |
| 7 · High | Step exhaustion, provider outage, process interruption and other failures are conflated. A failed activity can cancel peers and prevent evaluation, while the runner can return success on stale output. | **Mocked failures and release source.** Eight unsuccessful provider calls at a one-step budget, zero recorded steps. Signal cleanup returned 0 with a double. Release propagates a failed handle. A constructor failure can also leave a sibling without an owning caller. [Integrity](scientific-integrity.md) · [Failure propagation](akoflow.md) |
| 8 · High | Dataset, effective model and attempt provenance are insufficient to compare experiments. The fast restore omits stock data; default identifiers can collapse distinct attempts in PROV and SQLite. Selection ranges and custom manifest handling differ across runners. | **Source, fixtures and historical inventory.** 72 examined PROV files lacked a dump digest. A model-family match selected the wrong variant's digest. For `0-3`, batch and generator select different IDs. [Dataset and selection](benchmark.md) · [Provenance](scientific-integrity.md) |
| 9 · High for performance claims | Timers label Bash/tool elapsed time as DB time. Provider retries, token estimates, batch/atomic measurement boundaries and summed task durations can distort comparisons. | **Reproduced.** A 50 ms `pwd` counted as 50 ms DB time. The verifier accepted 10 ms of component times inside a 1 ms total. [Telemetry evidence](scientific-integrity.md) |

## Unconfirmed hypotheses and open evidence

- **The first failure of a particular historical workflow is unknown.** The earlier Docker log records a mount probe. Neither the inspected engine history nor the batch/atomic result directories supply a matching JABUTI workflow run ID. A preserved run export with per-activity events and handles would establish the failing boundary.
- **Historical gold use, DB mutation or a wrong restore are unproved.** The exposure paths and missing digests are real. They do not identify what a historical model saw or what data a particular server contained. Establish custody from snapshot manifests, trusted DB privileges, gold-generation records and per-attempt inventories.
- **Remote Linux and AMD64 equivalence remain untested.** Local binaries and cached images are ARM64. Verify the remote image digests, tool behavior, mount sources, route to each service and effective limits before claiming portability. No inference was requested during the read-only connectivity checks.
- **Native end-to-end transfer, retry retention, cancellation cleanup and Kubernetes isolation are unverified for this workload.** Source establishes capabilities. A deterministic real-mode DAG, failure injection, archive retrieval and independent hash verification on the selected provider are required.

## Report guide

| Deliverable | Report |
| --- | --- |
| As-is architecture, execution sequence diagram, filesystem/container ownership map | [Current execution](as-is.md) |
| Independent A and B investigations, commands and source references | [Container infrastructure](infrastructure.md) · [AkôFlow release contract](akoflow.md) |
| Independent C and D investigations, experimental equivalence and failure reproductions | [Benchmark](benchmark.md) · [Scientific integrity](scientific-integrity.md) · [Concurrency replay](race-replay.md) |
| Observed versions, local tests and historical result inventory | [Coordinator evidence](observations.md) |
| Alternatives, Kubernetes trade-offs and recommended target | [Recovery architecture](architecture.md) |
| Dependency-ordered implementation, ownership, approval and rollback | [Implementation and rollback](approval.md) |
| Explicit pass/fail criteria and remaining verification | [Eight-stage acceptance matrix](acceptance.md) |

**Current qualification.** All 17 existing unit tests passed in an isolated temporary working directory. Running the two documented diagnostic scripts reproduced the mixed-writer output and the inflated 1/1 score. No production implementation, new workflow registration, remote deployment, real-model prediction or full benchmark was undertaken. Historical results are preserved. Production qualification requires the later gates in the acceptance matrix.

For a trusted post-run score, follow the [task 016 evaluator procedure](evaluator-task016.md).
