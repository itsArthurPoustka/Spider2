# One-task Spider pilot on AkôFlow Desktop

**Passed on 28 November 2026, São Paulo time.** The local AkôFlow instance completed real workflow run `jabuti-local-scripted-pilot-wfdcd6gr-r1`. The standalone batch runner and the workflow selected `chosen.csv` and scored 1/1 on the same synthetic task. Their system prompt, question and three trajectory entries matched exactly. This result qualifies the selected-file handoff for this fixture. [Workflow, native execution record, retained files, standalone submission and checksum attestation](one-task-pilot-evidence.zip)

| Check | Observation |
| --- | --- |
| Same measurement | Both paths ran the real PromptAgent loop with the same scripted responses and sampling/step defaults. The first command wrote a provisional zero to `result.csv`. The second multiplied the two integers from the task README and wrote 42 to `chosen.csv`. The final action selected that file. The standalone submission extractor and the pilot both produced the same nine CSV bytes with SHA-256 `e642f71729782d3a01113233973eacdad72f4ddf49d5e9b9535c28ae82fceef5`. |
| Container ownership | AkôFlow launched one prediction and one evaluation container. Each completed on native attempt 1 with exit 0. Inside prediction, Spider used an offline Bash process running as UID 62037 in a private filesystem. No Spider-created sibling or Docker socket was needed. The independent standalone reference did launch its usual Docker tool container, on the offline network. |
| Handoff and retention | The prediction activity wrote `handoff/local_jabuti_000/`. AkôFlow transferred five files totalling 8,379 bytes. After it released prediction scratch and pruned inherited data from evaluation, the six newly written files under `retained/` were retrieved. Independent hashing matched the prediction manifest, evaluation input manifest and retained output manifest. |
| Provenance | Application attempt `37fd545d-ae9b-47b2-9f90-02b74221e0d4` maps to the native prediction activity through receipt SHA-256 `e9a1d85a0d144d174803ed131ea27dc3250d454af2c497f6949ab78cba455c22`. The archive includes both image observations, plan, container handles, engine attempt records, payloads and a post-run attestation. The attestation is a checksum association, unsigned. |
| Isolation | A disposable container using the same prediction image confirmed the approved README was readable. The tool could neither read nor write synthetic sibling, controller-evidence and evaluator markers. Controller credential environment, procfs and Docker socket were unavailable. Opening a socket returned EPERM. A separate isolation check also ran in the actual prediction activity at startup. |
| Regression tests | All 24 method unit tests passed. Tests cover the old workflow shape, the opt-in workflow, score retention and rejection of missing files, stale results, incorrect hashes and provenance from another attempt. |

## Run the fixture again

Use the method directory as the Docker build context. The Dockerfile-specific ignore file restricts inputs. The prediction target copies only Python dependencies from the cached runner and loads the synthetic question and README. The evaluator target receives the synthetic gold CSV. The following commands assume the Python environments and Docker images already used in this checkout. Choose fresh image tags and a fresh output location for each independent trial.

```sh
# From the repository root
repo=$PWD
py="$repo/spider-env/bin/python"
trial=$(mktemp -d)
cd methods/spider-agent-jabuti
docker build --pull=false --network=none --target prediction -t jabuti-pilot-predict:trial -f akoflow/pilot_images/Dockerfile .
docker build --pull=false --network=none --target evaluation -t jabuti-pilot-eval:trial -f akoflow/pilot_images/Dockerfile .
docker run --rm -i --pull=never --network=none --security-opt=no-new-privileges jabuti-pilot-predict:trial python - < tests/probe_scripted_activity.py
"$py" -B akoflow/run_pilot_reference.py "$trial/reference"
"$py" -B akoflow/generate_akoflow_workflow.py --local-pilot --prediction-image jabuti-pilot-predict:trial --evaluation-image jabuti-pilot-eval:trial --output_yaml "$trial/workflow.yaml"
```

The observed run used the Desktop API's workflow-definition import, local schedule-plan import, real execution submission and run detail endpoints. The archive includes the submitted definition and schedule. On the same instance, an identical definition can be reused. For a rerun, select or create a plan matching the intended images and definition, submit with a fresh run ID, and export that run's evidence. The reference used the batch runner, original file-selection extractor and canonical evaluator. The AkôFlow evaluator used the canonical table comparator on the single explicitly identified task. [Generator](../../methods/spider-agent-jabuti/akoflow/generate_akoflow_workflow.py) · [Pilot runner](../../methods/spider-agent-jabuti/akoflow/pilot_runner.py) · [Tool boundary](../../methods/spider-agent-jabuti/spider_agent/envs/activity.py) · [Reference invocation](../../methods/spider-agent-jabuti/akoflow/run_pilot_reference.py) · [Evaluator](../../methods/spider-agent-jabuti/evaluate_local_pilot.py)

## Limits and rollback

The approved pilot is opt-in through `--local-pilot`. The ordinary generator still emits the previous shared-output architecture. The fixture uses a PostgreSQL-type Spider prompt with offline Bash builtins. It exercises selected-file execution and collection. Live `psql`, CreateFile/EditFile, live LLMs, concurrency, recovery and remote execution require separate qualification. The tool image contains only Bash and its runtime libraries inside the private root and disallows new processes and network sockets. Connecting a live service requires a different, separately tested policy. The pilot rejects a missing selected CSV, while the standalone extractor can encode a missing filename as a literal. The standalone scorer also reports one complete persona group for this single-item fixture. Only the per-task score was used in the comparison.

Keep standalone as the reference and retain this pilot run and all earlier results. The next useful acceptance case is one deterministic, read-only SQL task against an identified test database, with a narrowly allowed tool-to-database route and preserved isolation. Multi-task scheduling and cloud qualification follow that test.
