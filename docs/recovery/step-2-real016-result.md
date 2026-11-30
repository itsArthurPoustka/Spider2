# Step 2 · Local execution parity passed

Standalone Spider and AkôFlow Desktop executed the same three scripted actions for real task `local_jabuti_016`. The retained submission contains 952 municipalities. The verifier checked unique municipality IDs, counts above one, descending counts and ascending tie-breaks. Gold lineage is unverified. No numeric benchmark score was issued. [Logs, receipts, manifests, verifier and artifacts](step-2-real016-evidence.zip)

| Identity | Observed value |
| --- | --- |
| Pair | `d998d81e-b4ec-45f5-b2b9-08d1f339f988` |
| Standalone application attempt | `2673dd94-606a-48ad-9101-0d922d5b856b` |
| AkôFlow run | `jabuti-local-real-task-ab9lszrk-r1` |
| AkôFlow application attempt | `32e8acdb-a608-438b-afd4-26b6dde4d6b7` |
| Native attempts | Predict 1, evaluate 1 |
| Selected CSV SHA-256 | `e836f058fe98a26aefc358c622950f65f6fc2f047cd0ae2beeb1d246c8222234` |
| Prediction receipt SHA-256 | `33c759c65385cf8f4e2ba3accd4f5653d833a10ea413db60d24fa8a26f7e721e` |

The restore used the loader's 14-table list and a fresh SCRAM-authenticated cluster. The archive was mounted read-only. The task table contained 7,390 rows and the optional stock table contained zero. Both routes matched the attested input fingerprint and reader identity. Each rejected a wrong password, rejected the reader password for the administrator login, and denied an UPDATE in an explicitly read-write transaction.

The reference extractor submitted Spider's selected `chosen.csv`, whose digest differed from the provisional file. The native evaluator received identical bytes. Pair verification compared manifest and resource digests, snapshot, script, parameters, prompt, question and three-step trajectory. Producer, evaluator input and retained manifests matched every prediction artifact. The score record links to the retained receipt. The earlier synthetic control and its altered identity tests are recorded in the archive's verification-source directory.

The archived restore.py and trial.py record the local commands, including pg_restore, the two preflights, run_pilot_reference and workspace configuration. dispatch.py records the AkôFlow import and run requests. After exporting the evaluator workspace with docker cp, the command python -B -m akoflow.verify_real_pair reference retained result.json produced verification.json. The disposable database, its volume and network, and the temporary credential files were removed after export.

This result covers one fixed script on local Docker and AkôFlow. It establishes execution parity independently of gold correctness. It leaves live-agent behavior, remote execution and general benchmark accuracy open.
