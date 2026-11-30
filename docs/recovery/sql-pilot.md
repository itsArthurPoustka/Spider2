# Local SQL pilot passed

On 29 November 2026, standalone Spider and AkôFlow Desktop both ran the same scripted PostgreSQL task against the same disposable database. Real workflow run `jabuti-local-sql-pilot-qa8zgh7x-r1` completed two activities on their first attempts. Both executions selected `chosen.csv` over a provisional CSV, produced identical prompts and three-step trajectories, and scored 1/1 with the repository's comparator. The query ran in the tool filesystem under the tool UID. No prediction activity launched another container or used a macOS shared output path. [Evidence archive](sql-pilot-evidence.zip)

| Check | Observed result |
| --- | --- |
| Database and identity | Fresh PostgreSQL 16 instance, cluster identifier `7713562543587569705`. The CSV identifies database `jabuti_fixture` and role `pilot_reader` for both rows, `bolt,4` and `nut,7`, in that order. The seed SHA-256 is recorded in the attestation. |
| Server-enforced permissions | SCRAM rejected a wrong password. The role had SELECT, lacked INSERT, schema CREATE and database TEMP. An attempted INSERT inside an explicitly read-write transaction received permission denied. |
| Tool boundary | Actual SQL prediction image passed sibling, controller, credential, gold-marker and socket checks. Changing the destination or SQL text left the command in the socket-denied shell and returned EPERM. The exact command launched the pinned argv directly as psql inside the chroot after dropping privilege. The configuration supplied the single intended destination. This is an application-enforced fixed invocation, not a kernel destination firewall. |
| Selection and evidence | Matching CSV SHA-256 `a8b53e6f0431bcea7eb1d063c186b8bea474f123a683dd38533eef1eb8234ba1`. The native handoff transferred 8,996 bytes. The receipt and four prediction files matched across native producer manifest, evaluator input and retained archive. Receipt SHA-256 `444b670c638c899167118c340d1fe0e2e2eedf9b4c8ff07a318dfe851a319e4c` links native attempt 1 to application attempt `befdea30-cc38-4007-87b9-c85ff2c60245`. |
| Regression and cleanup | All 27 method unit tests passed. The exported records were checked for the generated reader password before publication. The disposable database used tmpfs and was stopped and removed, its network removed, both credential files removed, and the native run and exported results preserved. |

## Reproduce the trial

Use a fresh private Docker network, ephemeral loopback-published database port, fresh experiment IDs and random credentials. Start the cached PostgreSQL 16 Alpine image with SCRAM for host and local authentication, create database `jabuti_fixture`, then apply the seed as the disposable administrator with the psql variable `reader_secret`. Keep the research DB off this network. Check role grants and wrong-password rejection before starting the agent. The standalone tool uses the fixture container's service name and port 5432. The Desktop activity resolves the Desktop host route and uses the ephemeral published port. [Seed](../../methods/spider-agent-jabuti/akoflow/pilot_images/sql-fixture/seed.sql) · [Fixed SQL and flags](../../methods/spider-agent-jabuti/akoflow/sql_contract.py)

From the method directory, with the repository Python environment selected, the trial used these entry points. Substitute fresh names and the configuration location for a rerun.

```sh
docker build --network=none --pull=false --target sql-prediction -t "$predict_image" -f akoflow/pilot_images/Dockerfile .
docker build --network=none --pull=false --target sql-evaluation -t "$eval_image" -f akoflow/pilot_images/Dockerfile .
docker run --rm -i --pull=never --security-opt=no-new-privileges "$predict_image" python - --sql-pilot < tests/probe_scripted_activity.py
python -B akoflow/run_pilot_reference.py --sql-pilot --network "$fixture_network" --pg-host "$fixture_service" "$fresh_reference_directory"
python -B akoflow/generate_akoflow_workflow.py --local-sql-pilot --sql-config-path "$config_path" --prediction-image "$predict_image" --evaluation-image "$eval_image" --output_yaml "$workflow_yaml"
```

Supply the disposable reader password to the standalone harness via its process environment. For the tested Desktop profile the trusted controller reads a root-owned 0400 JSON file with host, port and password from the engine workspace volume **outside** the run tree. Only the path appears in the definition. This protects the credential from the restricted tool user. Another root activity mounting the same Desktop volume could read it while present, so this profile assumes a single trusted local user and trusted activity images. A multi-tenant backend needs per-activity secret delivery.

Import the generated workflow definition into the local instance, select the local execution resource for both activities and submit a real run. The archive includes the actual definition, plan, engine response, baseline prediction, retained artifacts and attestation. Verify the files after inherited input pruning before removing the test fixture. [Tool launcher](../../methods/spider-agent-jabuti/spider_agent/envs/pilot_shell.py) · [Evaluator](../../methods/spider-agent-jabuti/evaluate_local_pilot.py)

## Scope

This establishes one fixed read-only SQL invocation, file selection, evaluation and provenance parity on local ARM64 Desktop. It does not qualify arbitrary model-generated SQL, concurrent tasks, real JABUTI data or remote execution. The standard workflow generator still uses its prior execution architecture. The SQL variant is opt-in. The next local gate is concurrent predictions followed by an interrupted producer, checking that attempts cannot mix and an incomplete cohort cannot receive a complete score.
