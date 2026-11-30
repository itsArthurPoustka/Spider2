# Verify the frozen gold and score an existing submission

Run this after prediction, in a trusted evaluator environment with the method dependencies and the qualified disposable restore. The prediction process must have finished before the evaluator reads the reference SQL. The historical [verification record](task016-evaluator-verification.json) includes the archive, table, reference SQL, scorer, submission and gold digests.

1. Follow the [live runbook](local-live-runbook.md) through restore qualification. Compare the archive digest, restore profile and task-table fingerprint with the prediction receipt. Fresh restores have different cluster IDs. Archive the evaluator snapshot alongside the prediction receipt.
2. Verify the retained submission against the native producer, successor input and retention manifests as described in the [API guide](akoflow-api.md). Set `RETAINED_PREDICTION` to the directory containing that receipt and its files. Use a reader credential for this disposable restore. Set `PGHOST`, `PGPORT`, `PGUSER`, `PGPASSWORD` and `PGDATABASE` in the evaluator's process environment. Keep the password out of shell history and logs.
3. From `methods/spider-agent-jabuti`, run the following with the project Python environment. It creates a fresh evaluator directory, regenerates gold there and requires exact byte equality with the frozen file before scoring.

```sh
python - <<'PY'
import hashlib, json, os, tempfile
from pathlib import Path
from evaluate_jabuti import evaluate_single_instance, generate_gold_from_postgres

task = "local_jabuti_016"
src = Path(os.environ["RETAINED_PREDICTION"])
receipt = json.loads((src / "receipt.json").read_text())
answer = (src / "result.csv").read_bytes()
assert receipt["task_id"] == task and receipt["answer_kind"] == "file"
assert hashlib.sha256(answer).hexdigest() == receipt["files"]["result.csv"]
row, = (r for r in map(json.loads, Path("examples/jabuti.jsonl").read_text().splitlines())
        if r["instance_id"] == task)
work = Path(tempfile.mkdtemp(prefix="jabuti-evaluator-"))
print("Evaluator evidence directory", work)
generated = work / "regenerated"
generate_gold_from_postgres([row], str(generated), os.environ["PGHOST"],
                            int(os.environ["PGPORT"]), os.environ["PGUSER"],
                            os.environ["PGPASSWORD"], os.environ["PGDATABASE"])
name = task + ".csv"
gold = Path("evaluation/gold")
assert (generated / name).read_bytes() == (gold / name).read_bytes(), "Gold mismatch"
submission = work / "submission"
submission.mkdir()
(submission / name).write_bytes(answer)
result = evaluate_single_instance(task, str(submission), str(gold))
(work / "comparison.json").write_text(json.dumps(result, indent=2))
print(result)
PY
```

A genuine result mismatch is a scored outcome. Missing evidence, a database error or a different regenerated gold file needs investigation. Preserve the checked-in gold and the evaluator directory. Remove the disposable database and credential files once evidence has been retained.
