# Local AkôFlow handoff passed

On 28 November 2026 the installed AkôFlow Desktop daemon completed real workflow run `jabuti-handoff-8cwsezbu-run-1`. Both activities completed on attempt 1 with exit 0, in distinct Docker containers using the cached `python:3.11` image on Linux ARM64. The diagnostic used relative files in the engine-managed workspace. It required no macOS `/shared/output` directory, activity Docker client, PostgreSQL or model endpoint. [Submitted definition, plan and run-scoped evidence](local-handoff-2026-11-28.json)

| Acceptance check | Observed |
| --- | --- |
| Producer writes the known CSV | AkôFlow recorded a created file at `handoff/local_jabuti_000/result.csv`, 37 bytes. |
| Engine transfers it across the declared predecessor edge | Transfer record links `produce` to `verify` and reports one file, 37 bytes, incremental rsync through verified staging. The verifier's initial workspace manifest records the CSV as an input. |
| Consumer reads the expected bytes | Producer log, engine manifest, consumer checksum and independent SHA-256 of the original bytes all matched `0f0145d632c5440a693a85d8f991a17661e00ffbd1c090101aa8db7e2e2ca029`. The consumer's checksum check printed OK. |
| Final report survives cleanup | Engine released the producer workspace and pruned the inherited CSV from the final workspace. A direct read of the newly produced `verified/consumer.sha256` after completion returned the matching digest and CSV path. |

**Operations.** Discovered the loopback port with `docker port akoflow-desktop-akoflow-1 18080/tcp`. Imported the definition with authenticated `POST /akoflow-api/workflow-definitions/import/`, imported the schedule for the existing local resource with `POST /akoflow-api/schedule-plans/import/`, submitted `mode=real` to `POST /akoflow-api/execution-runs/`, then read the run by ID. Verified the native manifests and logs with Python's `hashlib.sha256` and read the retained checksum file with `docker exec ... cat`. The exact activity commands are in the saved definition. [AkôFlow source and transfer contract](akoflow.md)

**Implication for integration.** Prediction can publish task-relative outputs and evaluation can receive them through a dependency on this Desktop backend. The evaluator must produce its own retained copy of any prediction evidence required after pruning. The workflow, plan and run remain in the local instance. Spider execution, tool isolation, concurrent tasks, DB and LLM connectivity, and cloud transfer still require separate qualification. This diagnostic supports no latency claim. The engine reported a zero consumer runtime and a finish timestamp slightly earlier than its start. [Integration fix plan](integration-fix-plan.md)
