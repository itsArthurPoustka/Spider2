# Read-only SQL pilot preflight

On 29 November 2026 the local AkôFlow daemon and JABUTI PostgreSQL container were running. An offline-only prediction image remains the last qualified AkôFlow profile. The following check used the standalone tool image and contacted the existing database. It did not run a Spider agent or a new workflow.

| Read-only operation | Observation |
| --- | --- |
| Docker container status and published ports | Desktop API published on loopback. The JABUTI DB published port 5432 on all host interfaces. External reachability was not tested. |
| Read PostgreSQL catalog with session read-only enabled | Database `jabuti_sql`, PostgreSQL 16.15, cluster system identifier `7696161231928676387`, primary server. The only login roles, `postgres` and `datalake_user`, both had superuser privilege. The system identifier identifies the cluster, not a particular dataset snapshot. |
| Read `pg_hba_file_rules` and test a passwordless connection from a disposable Spider tool container | The file includes a host/all/all/all trust rule. Passwordless login as postgres succeeded from the Docker network used by standalone. Client read-only session settings do not restrict another connection's authority. |

The following diagnostic returned one column named `table_name` and the ordered rows `catmat`, `endereco` and `fabricante`.

```sh
docker run --rm --pull=never --network spider-net --read-only --cap-drop=ALL \
  --security-opt=no-new-privileges --env PGOPTIONS=-cdefault_transaction_read_only=on \
  --entrypoint psql spider_agent_jabuti-image:latest -X -w --csv --set ON_ERROR_STOP=on \
  --host jabuti-postgres --username postgres --dbname jabuti_sql \
  --command "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' AND table_name IN ('catmat','endereco','fabricante') ORDER BY table_name COLLATE \"C\""
```

**Proposed scope for approval.** Use one disposable local PostgreSQL fixture shared by both reference and candidate, with deterministic seed rows, recorded seed digest, authenticated SELECT-only login, and no trust route to the research server. Add the PostgreSQL client and its libraries to a separate SQL prediction image. Run a single allowlisted psql invocation as the tool UID inside the tool filesystem with fixed endpoint, argv, query and clean environment. Keep ordinary Bash network-denied. Confirm target and role from the tool, refusal of unapproved destinations and commands, sibling/gold isolation, matching CSV bytes and score, and preserved native attempt and archive hashes. A fixed query run by the controller alone cannot satisfy the tool-context criterion. Fixture provisioning and the new tool boundary require approval. This qualifies a local SQL transport fixture only. A later benchmark run needs an identified read-only JABUTI dataset.

**Evidence and rollback.** The existing offline pilot and database were left intact. Continue to use the offline profile until the new tests pass. A disposable database and a fresh run namespace would confine rollback to the trial. [Current tool restrictions](../../methods/spider-agent-jabuti/spider_agent/envs/pilot_shell.py) · [Prediction image](../../methods/spider-agent-jabuti/akoflow/pilot_images/Dockerfile) · [Database configuration](../../methods/spider-agent-jabuti/jabuti_db/docker-compose.yml) · [Baseline](one-task-pilot.md)
