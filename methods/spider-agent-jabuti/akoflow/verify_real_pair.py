"""Compare an exported AkôFlow Step 2 run with the independent batch reference."""
import argparse
import csv
import json
from pathlib import Path

from akoflow.real_task import digest
from akoflow.sql_contract import REAL_MODEL, REAL_TASK
from evaluate_local_pilot import FILES, same_entries


def verify_native(native, retained, task):
    run = native["run"]
    if (run["mode"], run["status"]) != ("real", "completed"):
        raise ValueError("expected a completed real AkôFlow run")
    handles = {}
    for role in ("predict", "evaluate"):
        handle, = (item for item in native["handles"] if item["activityId"].endswith("-" + role))
        attempt, = (item for item in native["activityAttempts"]
                    if item["activityId"] == handle["activityId"] and item["status"] == "completed")
        artifacts = handle["artifacts"]
        if (handle["runId"] != run["id"] or attempt["executionRunId"] != run["id"]
                or artifacts["runId"] != run["id"] or artifacts["activityId"] != handle["activityId"]
                or handle["id"] != attempt["id"] or artifacts["attempt"] != attempt["attempt"]
                or handle["status"] != "completed" or handle["exitCode"] != 0):
            raise ValueError(f"{role} artifact inventory disagrees with the native attempt")
        handles[role] = (handle, attempt, artifacts)
    producer, _, published = handles["predict"]
    consumer, _, consumed = handles["evaluate"]
    outputs = {item["path"]: item["checksum"] for item in published["files"]}
    inputs = {item["path"]: item["checksum"] for item in consumed["initialSnapshot"]}
    archived = {item["path"]: item["checksum"] for item in consumed["files"]}
    prediction = retained / "prediction"
    same_entries(prediction, FILES | {"receipt.json"})
    for path in prediction.iterdir():
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"invalid retained file: {path.name}")
        handoff_path = f"handoff/{task}/{path.name}"
        sha = f"sha256:{digest(path)}"
        if (outputs.get(handoff_path), inputs.get(handoff_path),
                archived.get(f"retained/prediction/{path.name}")) != (sha, sha, sha):
            raise ValueError(f"native manifest differs for {path.name}")
    if archived.get("retained/score.json") != f"sha256:{digest(retained / 'score.json')}":
        raise ValueError("native manifest differs for the retained score")
    return {"run_id": run["id"], "producer_activity": producer["activityId"],
            "producer_attempt": published["attempt"], "producer_container": producer["externalId"],
            "evaluator_activity": consumer["activityId"], "evaluator_attempt": consumed["attempt"]}


def verify(reference, retained, native):
    baseline = json.loads((reference / "reference.json").read_text())
    prediction = retained / "prediction"
    receipt_file = prediction / "receipt.json"
    candidate = json.loads(receipt_file.read_text())
    score = json.loads((retained / "score.json").read_text())
    for key in ("task_id", "snapshot", "manifest_sha256", "resource_sha256", "script_sha256",
                "contract_sha256", "prompt_sha256", "query_sha256", "parameters", "answer_kind"):
        if baseline[key] != candidate[key]:
            raise ValueError(f"parity failed for {key}")
    if baseline["attempt_id"] == candidate["attempt_id"]:
        raise ValueError("the paths share an application attempt ID")
    if set(candidate["files"]) != FILES:
        raise ValueError("unexpected retained receipt inventory")
    for name, sha in candidate["files"].items():
        if digest(prediction / name) != sha:
            raise ValueError(f"retained artifact changed: {name}")
    if (score["receipt_sha256"] != digest(receipt_file)
            or score["attempt_id"] != candidate["attempt_id"]
            or score["snapshot"] != candidate["snapshot"]):
        raise ValueError("score does not identify the retained prediction")
    source = reference / "output" / (
        REAL_MODEL.replace(":", "_") + "-reference-" + baseline["attempt_id"].replace("-", "")
    ) / REAL_TASK
    standalone = json.loads((source / "spider/result.json").read_text())
    workflow = json.loads((prediction / "trajectory.json").read_text())
    for field in ("Task", "system_message", "trajectory"):
        if standalone[field] != workflow[field]:
            raise ValueError(f"parity failed for {field}")
    if (len(workflow["trajectory"]) != 3
            or candidate["selected_answer"].removeprefix("/workspace/") != baseline["selected_answer"]
            or baseline["selected_answer"] != "chosen.csv"):
        raise ValueError("unexpected action count or selected answer")
    answer = prediction / "result.csv"
    hashes = {digest(answer), digest(reference / "submission" / f"{REAL_TASK}.csv"),
              baseline["prediction_sha256"], score["prediction_sha256"]}
    if len(hashes) != 1:
        raise ValueError("selected submissions differ")
    with answer.open(newline="") as stream:
        rows = csv.reader(stream)
        if next(rows, None) != ["municipio_id", "quantidade_mantenedoras"]:
            raise ValueError("unexpected selected CSV schema")
        values = [(int(municipality), int(count)) for municipality, count in rows]
    if (not values or any(count <= 1 for _, count in values)
            or len(set(municipality for municipality, _ in values)) != len(values)
            or values != sorted(values, key=lambda pair: (-pair[1], pair[0]))):
        raise ValueError("selected CSV fails grouping or requested ordering checks")
    if any(score.get(key) != baseline["score"].get(key) for key in
           ("status", "score", "planned", "scored", "gold_sha256", "scorer_sha256")):
        raise ValueError("evaluator results differ")
    qualified = (score["status"], score.get("score"), score.get("planned"), score.get("scored")) == (
        "scored", 1, 1, 1
    )
    return {**verify_native(native, retained, REAL_TASK), "execution_parity": True,
            "benchmark_qualified": qualified,
            "reference_attempt": baseline["attempt_id"], "akoflow_attempt": candidate["attempt_id"],
            "pair_id": candidate["snapshot"]["pair_id"], "gold_status": score["status"],
            "receipt_sha256": score["receipt_sha256"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("retained", type=Path)
    parser.add_argument("native_run", type=Path, help="Exported AkôFlow run API record")
    args = parser.parse_args()
    native = json.loads(args.native_run.read_text())
    print(json.dumps(verify(args.reference, args.retained, native), indent=2))
