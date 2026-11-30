# Step 2 implementation and verification

The opt-in case runs `local_jabuti_016` through the standalone Spider batch runner and the AkôFlow `predict → evaluate` DAG. Both use the same script, selected-file contract and staged task inputs. The pair verifier compares prompts, actions, observations, selected CSV bytes and row order. It also checks the receipt against the producer manifest, evaluator input snapshot and retained output manifest. [Design](step-2-real-task-parity.md) · [Standalone](../../methods/spider-agent-jabuti/akoflow/run_pilot_reference.py) · [Pair verifier](../../methods/spider-agent-jabuti/akoflow/verify_real_pair.py)

| Gate | Observed result |
| --- | --- |
| Unit tests | All 30 passed with `python -B -m unittest discover -s tests`. The added tests cover script parsing, staging and unexpected resources, the snapshot/permission fingerprint and gold-lineage gating. |
| Packaging and isolation | Both Docker targets built from cached ARM64 bases with `--network=none --pull=false`. The prediction container exposed the approved resources to the restricted tool, kept evaluator, sibling, prior-attempt and controller files outside the tool filesystem, and denied general network access. A changed query or destination did not trigger the fixed SQL launch. |
| Evaluation and native evidence | The isolated evaluation image returned `gold_lineage_unverified` and emitted no numeric score with an empty lineage file. The new native manifest verifier accepted all retained files from the established SQL pilot run `jabuti-local-sql-pilot-qa8zgh7x-r1`. |
| Real-task execution and score | Pending. Docker inventory showed the historical research database as the only running PostgreSQL instance. The archive and gold digests match the design brief, but the gold's restore lineage is still unknown. No Step 2 run IDs or real-task scores exist. |

Full unit, build and container check logs are under `methods/spider-agent-jabuti/logs/step-2-verification/`. The isolated restore must qualify both routes before proceeding. The active historical server's trust authentication and superuser logins were observed in the earlier preflight. [Preflight](sql-pilot-preflight.md)

## Run after approval for a disposable restore

From the method directory, with the method's Python environment active, stage the task from the benchmark manifest and authoritative dictionary. Use a clean build context and a fresh run namespace.

```sh
stage=akoflow/pilot_images/real-input
python -B -m akoflow.real_task examples/jabuti.jsonl "$dictionary_pdf" "$stage"
printf '{}\n' > "$stage/gold-lineage.json"
docker build --network=none --pull=false --target real-prediction -t "$prediction_image" -f akoflow/pilot_images/Dockerfile .
docker build --network=none --pull=false --target real-evaluation -t "$evaluation_image" -f akoflow/pilot_images/Dockerfile .
docker run --rm -i --pull=never --network=none --security-opt=no-new-privileges "$prediction_image" python - --real-task < tests/probe_scripted_activity.py
```

Use the owner-designated archive and restore profile. Keep the restore on a dedicated private network and publish an ephemeral loopback port for the Desktop route. Verify positive SCRAM authentication from both routes, rejection of the wrong password and privileged logins, and a server permission denial for a write probe in a rolled-back explicitly read-write transaction. The reader needs SELECT on `public.mantenedora` and must lack role memberships, CREATE, TEMP and writes. Check that both routes reach the same isolated cluster. Save sanitized configuration, grants, fingerprints and preflight logs. Use the fixed `SNAPSHOT_QUERY` to obtain the SHA-256 of the ordered task input columns. Its output includes the observed database, role, server version and an effective-privileges check. Both transports check these values before and after the scripted measurement. The restore operator records the cluster system ID separately. [SQL and snapshot query](../../methods/spider-agent-jabuti/akoflow/sql_contract.py)

Write a snapshot JSON with string fields `pair_id` (fresh UUIDv4), `archive_sha256`, `source_revision`, `restore_profile`, `restore_log_sha256`, `cluster_id`, `server_version_num`, and `table_sha256`. The AkôFlow prediction configuration includes this object as `snapshot`, plus string fields `host`, `password`, and integer `port`. Put it at a root-owned 0400 engine-visible path outside each activity workspace. Supply the standalone reader password through its process environment. For an owner-verified score, replace the evaluator's empty lineage file before the evaluator build with the approved `task_id`, `gold_sha256`, `archive_sha256`, `source_revision`, `restore_profile` and `table_sha256` and pass the same file to the standalone scorer. Scope approval to the disposable database. Preserve the original gold and restore evidence.

```sh
python -B -m akoflow.run_pilot_reference --real-task --network "$private_network" \
  --pg-host "$database_service" --bundle "$stage" --snapshot "$snapshot_json" \
  --gold-directory evaluation/gold --gold-lineage "$stage/gold-lineage.json" "$reference_dir"
python -B -m akoflow.generate_akoflow_workflow --local-real-task \
  --sql-config-path "$engine_config_path" --prediction-image "$prediction_image" \
  --evaluation-image "$evaluation_image" --output_yaml "$workflow_yaml"
```

Submit the generated definition with both activities on the local resource. The previous SQL evidence includes an example plan and native run export. Export the completed native API record and retained directory after input pruning, then compare them with the standalone run. Save the verification output beside the definition, plan, full logs, source revision and dirty diff, image IDs, preflight and restore attestation. [SQL pilot evidence](sql-pilot.md)

```sh
python -B -m akoflow.verify_real_pair "$reference_dir" "$retained_dir" "$native_run_json"
```

**Pass criteria.** The pair verification reports `execution_parity: true` with two distinct application attempts, the native run and attempt identities, and matching handoff digests. A scientifically qualified score also requires `benchmark_qualified: true`. The verifier reports false when both paths agree on a genuine gold mismatch or both lack verified lineage. A bad receipt, SQL failure, lost transfer, range or ordering error, or snapshot drift fails qualification. The untested risks are the real PostgreSQL routes and grants, timing under the existing statement budget, and the returned rows' agreement with versioned gold.
