# Step 2 · One real JABUTI task through standalone Spider and AkôFlow

**Design for Sol.** Run `local_jabuti_016` once through each local path with one frozen scripted provider. Give AkôFlow two activities, `predict → evaluate`, using its existing workspace and predecessor transfer. Standalone remains the independent reference. This tests whether moving Spider execution into an AkôFlow activity preserves a real task's inputs, actions, submission and score. It yields no model accuracy or inference-latency estimate.

## Why this task and what is already established

The Portuguese question asks for municipalities with more than one mantenedora, sorted by count descending and municipality ID ascending. It exercises real grouping, filtering, ordering and CSV export on one table, with an explicit tie-break and no dependency on the optional stock load. The DDL declares both IDs. The task directory has a README, DDL and dictionary PDF. The manifest also contains `gold_sql`. [Task](../../methods/spider-agent-jabuti/examples/local_jabuti_016/README.md) · [Schema](../../methods/spider-agent-jabuti/examples/local_jabuti_016/ddl.sql#L376)

The local SQL pilot already demonstrated the real Spider loop, a restricted psql invocation, selected-file parity and a native receipt transfer. Step 1 demonstrated overlapping private workspaces, preserved earlier attempts, a fresh retry ID and rejection of missing or swapped outputs. Reuse those mechanisms. Their scores were for synthetic data. [SQL pilot and run ID](sql-pilot.md) · [Three-task evidence and run IDs](cohort-step-1.md)

## The change Sol owns

Paths below are relative to `methods/spider-agent-jabuti/`. Add one opt-in real-task case to the pilot. Keep the ordinary benchmark entry points and historical fixture contracts intact.

| Files to change | Smallest useful change |
| --- | --- |
| `akoflow/sql_contract.py`, `akoflow/pilot_fixture.py` | Define one named case with the task ID, reader/database, fixed psql argv and the three responses below. Both transports import the same case. The launcher selects it from trusted configuration and matches the complete command. |
| `akoflow/run_pilot_reference.py` | Parameterize the hardcoded fixture inputs, role/database, task result path and evaluator gold path for this case. Use the existing standalone `run.test`, real Docker-backed `Spider_Agent_Env`, submission extractor and JABUTI scorer. Assign a fresh reference attempt ID. |
| `akoflow/pilot_runner.py`, `spider_agent/envs/activity.py`, `spider_agent/envs/pilot_shell.py` | Bind the case to one sanitized task record and the three exact regular resource files. Verify their digests in both paths. Pass the case to the existing fixed-query launcher. Reuse private scratch, selected-file collection and atomic receipt publication. |
| `akoflow/generate_akoflow_workflow.py`, `akoflow/pilot_images/Dockerfile` and its `.dockerignore` | Extend `build_local_pilot` with one explicit case. Stage a trusted projection of manifest row 016 using the existing prediction-field allowlist. Use those same staged bytes for standalone. Build the prediction target without inherited fixture inputs, sibling tasks, full roster or gold. Package only 016 gold for evaluation. |
| `evaluate_local_pilot.py`, `tests/test_local_pilot_workflow.py`, `tests/probe_scripted_activity.py` | Validate the expected real task, query, resources, receipt and completed file selection. Apply the existing JABUTI `evaluate_single_instance` to the verified submission and return its result. Add focused case, isolation and tamper checks. |

**Freeze the actions before scoring.** (1) Bash writes the existing provisional zero CSV to `result.csv`. (2) Bash runs the fixed `psql -X -w --csv -v ON_ERROR_STOP=1` invocation as the reader on `jabuti_sql`, redirecting stdout to `chosen.csv`. (3) `Terminate(output="chosen.csv")`. Use the following SELECT derived from the question and public DDL. Keep the SQL output free of synthetic task markers. Both paths must use the original PostgreSQL prompt, exact question, persona and agent settings. The README and prompt mention `postgres`; preserve their bytes and explicitly select the restricted login in the scripted action. [Standalone defaults](../../methods/spider-agent-jabuti/run.py#L254) · [Script](../../methods/spider-agent-jabuti/akoflow/pilot_fixture.py) · [Activity dispatcher](../../methods/spider-agent-jabuti/spider_agent/envs/activity.py#L23)

```sql
SELECT municipio_id, COUNT(*) AS quantidade_mantenedoras
FROM public.mantenedora
WHERE municipio_id IS NOT NULL
GROUP BY municipio_id
HAVING COUNT(*) > 1
ORDER BY quantidade_mantenedoras DESC, municipio_id ASC
```

## Database and research-owner decision

Use one isolated, quiescent local restore for both paths. An entire production database need not be converted to read-only. The prior preflight observed passwordless `postgres` access and two superuser logins. A client read-only setting is reversible. On the isolated restore, use authenticated non-superuser access with SELECT on the required table, schema USAGE and database CONNECT. Deny role escalation, writes, CREATE and TEMP including inherited/PUBLIC grants. Keep the administrative login and the research server unreachable with agent credentials. Test authentication and effective privileges from each transport's route in separate preflight probes. Keep credentials out of receipts, trajectories and exports. [Observed permissions](sql-pilot-preflight.md)

**Owner decision, only if lineage is missing:** designate the authoritative dump revision, restore profile and gold for this experiment. The recorded archive digest identifies archive bytes. Existing gold has no established restore lineage. Prefer the archived benchmark version if its provenance can be verified. Otherwise obtain approval for a disposable restore and evaluator-only verification of the frozen gold against the designated data. A discrepancy goes back to the owner before adopting a new version of gold. Preserve the original. Sol owns routing, IDs, SQL, packaging and tests. [Archive digest and loader distinction](benchmark.md#inputs-and-selection)

## Observable acceptance gates, in order

1. **Inputs and isolation.** Existing pilot tests and new case tests pass. Inspect both actual prediction tool filesystems and mounts. Each workspace starts with only 016's three approved resources. Its controller gets one sanitized record. Sibling, evaluator/gold, full manifest, Docker socket and earlier-attempt witnesses are inaccessible to the tool. Unexpected fields, resources or symlinks fail closed. Verify modified SQL or destination cannot obtain network access through AkôFlow's shell. No host `/shared/output` or nested Docker is required.
2. **Snapshot and authority.** Retain dump SHA-256, source revision, restore options/log, PostgreSQL version, database and cluster ID. Independently checksum the task-relevant table's ordered input columns before and after the pair. Bind both observed routes to that restore and login. Wrong-password and privileged-login attempts must fail. A write probe on the disposable copy inside a rolled-back, explicitly read-write transaction must receive a server permission denial. Identity drift, timeout or failed isolation blocks qualification.
3. **Execution and selection.** Fresh standalone and real Desktop runs produce identical system prompt, initial question, ordered parsed actions, observations, termination selection and extracted CSV bytes. Check that the provisional CSV differs, standalone `result.json` selects `chosen.csv`, and AkôFlow's receipt names that file with kind `file`. The published `result.csv` must hash to the selected file on both paths. Missing selection or swapped payload fails before score publication. [Extractor](../../methods/spider-agent-jabuti/get_jabuti_submission_data.py#L128) · [Collector](../../methods/spider-agent-jabuti/akoflow/pilot_runner.py#L74)
4. **Scoring and evidence.** Require exactly task 016, one complete submission per path, identical versioned gold and a canonical score of 1/1 on each. The scorer ignores ordering, so retain the independent byte comparison and verify the requested sort order. Equal outputs with a genuine gold mismatch establish execution parity only. Missing/unverified gold, SQL/transport failure or a bad receipt is an unqualified trial, never a benchmark miss. [Scorer](../../methods/spider-agent-jabuti/evaluate_jabuti.py#L225)
5. **Reconstruction.** Export logs to fresh run directories. Link pair ID, path, task ID and distinct attempt UUIDs to source revision/dirty diff, image IDs, bundle/script/query/parameter hashes, snapshot attestation, selected name/digest, trajectory, metrics and evaluator/gold digest. Join the AkôFlow receipt hash to native run/activity/attempt, producer manifest, evaluator input and retained output. Rehash after native input pruning. Report mismatches individually. Preserve earlier evidence on failure.

**Design inspection.** Read-only commands included `rg -n` over the two runners, generator, tool launcher, selector and evaluator, inspection of manifest row 016's public fields and task directory, and `shasum -a 256 evaluation/gold/local_jabuti_016.csv`. The observed gold file digest was `04b4a026e88ae943c88a4da0338116f05da90cc75f699debdac9d39b7a6f133d`. Its contents and reference SQL were not used to design the actions. Step 2 execution, snapshot qualification and gold agreement remain pending. No database changes, cloud execution or model calls are part of this design review.
