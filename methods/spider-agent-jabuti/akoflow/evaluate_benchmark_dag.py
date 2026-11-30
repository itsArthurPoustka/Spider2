"""Validate, score, and atomically retain a multi-task AkôFlow benchmark DAG."""

import argparse
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID

try:
    import evaluate_jabuti
except ImportError:
    _ROOT = Path(__file__).resolve().parents[1]
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    import evaluate_jabuti


SCHEMA_VERSION = "jabuti-benchmark-v1"
ARTIFACT_FILES = frozenset({
    "result.csv",
    "metrics.json",
    "trajectory.json",
    "sql_history.json",
    "task_provenance.json",
})
HANDOFF_FILES = ARTIFACT_FILES | {"receipt.json"}
VALID_MODES = frozenset({"benchmark-live", "benchmark-scripted"})
VALID_OUTCOMES = frozenset({"completed", "benchmark_failure"})
VALID_RESTORE_PROFILES = frozenset({"core14", "full15"})
SNAPSHOT_FIELDS = frozenset({
    "pair_id",
    "archive_sha256",
    "source_revision",
    "restore_profile",
    "restore_log_sha256",
    "cluster_id",
    "server_version_num",
    "schema_fingerprint",
})
COHORT_SNAPSHOT_KEYS = (
    "cluster_id",
    "server_version_num",
    "restore_profile",
    "schema_fingerprint",
    "archive_sha256",
)
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_hex64(value: Any) -> bool:
    return isinstance(value, str) and bool(HEX64_RE.fullmatch(value))


def _validate_uuid4(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"invalid {label}: expected UUIDv4 string")
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise ValueError(f"invalid {label}: {exc}") from exc
    if parsed.version != 4 or str(parsed) != value:
        raise ValueError(f"invalid {label}: expected canonical UUIDv4")
    return value


def _require_real_dir_entries(directory: Path, expected: set[str], label: str) -> None:
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError(f"missing or symlinked {label} directory: {directory}")
    actual = {entry.name for entry in directory.iterdir()}
    if actual != expected:
        missing = sorted(expected - actual)
        unexpected = sorted(actual - expected)
        raise ValueError(
            f"{label} directory {directory} entry mismatch: "
            f"missing={missing}, unexpected={unexpected}"
        )


def _validate_snapshot(snapshot: Any) -> Dict[str, str]:
    if not isinstance(snapshot, dict) or set(snapshot.keys()) != SNAPSHOT_FIELDS:
        raise ValueError("invalid snapshot inventory")
    for field, value in snapshot.items():
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"empty snapshot field '{field}'")
    _validate_uuid4(snapshot["pair_id"], "snapshot.pair_id")
    for field in ("archive_sha256", "restore_log_sha256", "schema_fingerprint"):
        if not _is_hex64(snapshot[field]):
            raise ValueError(f"invalid snapshot digest '{field}'")
    for field in ("cluster_id", "server_version_num"):
        if not snapshot[field].isascii() or not snapshot[field].isdecimal():
            raise ValueError(f"invalid numeric snapshot field '{field}'")
    if snapshot["restore_profile"] not in VALID_RESTORE_PROFILES:
        raise ValueError(f"invalid snapshot restore_profile '{snapshot['restore_profile']}'")
    return snapshot


def _load_jabuti_metadata(
    jabuti_jsonl: Path,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[Any, set[str]]]:
    if not jabuti_jsonl.is_file():
        raise FileNotFoundError(f"jabuti_jsonl not found: {jabuti_jsonl}")
    task_meta: Dict[str, Dict[str, Any]] = {}
    parent_members: Dict[Any, set[str]] = defaultdict(set)
    with jabuti_jsonl.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            record = json.loads(stripped)
            tid = str(record.get("instance_id") or record.get("id"))
            parent_id = record.get("parent_id")
            task_meta[tid] = {
                "difficulty": record.get("difficulty", "unknown"),
                "persona": record.get("persona", "unknown"),
                "parent_id": parent_id,
            }
            if parent_id is not None:
                parent_members[parent_id].add(tid)
    return task_meta, parent_members


def _load_roster(roster_path: Optional[Path]) -> Optional[Dict[str, Any]]:
    if roster_path is None or not roster_path.exists():
        return None
    if roster_path.is_symlink() or not roster_path.is_file():
        raise ValueError(f"invalid roster file: {roster_path}")
    roster = json.loads(roster_path.read_text(encoding="utf-8"))
    if (
        not isinstance(roster, dict)
        or roster.get("schema_version") != SCHEMA_VERSION
        or not isinstance(roster.get("bundles"), dict)
    ):
        raise ValueError("invalid roster schema")
    return roster


def _validate_provenance(
    prov: Any,
    attempt_id: str,
    manifest_sha256: str,
    result_csv_sha256: str,
) -> None:
    if not isinstance(prov, dict):
        raise ValueError("task_provenance.json must be a JSON object")
    if prov.get("prefix", {}).get("jabuti") != "urn:jabuti:benchmark:":
        raise ValueError("task_provenance.json missing 'jabuti' namespace prefix")

    activity_id = f"jabuti:attempt-{attempt_id}"
    input_id = f"jabuti:input-{manifest_sha256}"
    answer_id = f"jabuti:answer-{attempt_id}"

    activities = prov.get("activity")
    if not isinstance(activities, dict) or not isinstance(activities.get(activity_id), dict):
        raise ValueError(f"task_provenance.json missing activity '{activity_id}'")

    entities = prov.get("entity")
    if not isinstance(entities, dict):
        raise ValueError("task_provenance.json missing entity map")
    input_entity = entities.get(input_id)
    answer_entity = entities.get(answer_id)
    if not isinstance(input_entity, dict) or input_entity.get("jabuti:sha256") != manifest_sha256:
        raise ValueError(f"task_provenance.json input entity mismatch for '{input_id}'")
    if not isinstance(answer_entity, dict) or answer_entity.get("jabuti:sha256") != result_csv_sha256:
        raise ValueError(f"task_provenance.json answer entity mismatch for '{answer_id}'")

    used = prov.get("used")
    expected_used = {"prov:activity": activity_id, "prov:entity": input_id}
    if not isinstance(used, dict) or expected_used not in used.values():
        raise ValueError("task_provenance.json missing 'used' relation linking attempt and input")

    generated = prov.get("wasGeneratedBy")
    expected_gen = {"prov:activity": activity_id, "prov:entity": answer_id}
    if not isinstance(generated, dict) or expected_gen not in generated.values():
        raise ValueError("task_provenance.json missing 'wasGeneratedBy' relation linking attempt and answer")


def _read_and_validate_task(
    task_id: str,
    handoff_dir: Path,
    seen_attempts: set[str],
    roster: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, bytes], Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    task_dir = handoff_dir / task_id
    _require_real_dir_entries(task_dir, HANDOFF_FILES, f"task handoff ({task_id})")

    contents: Dict[str, bytes] = {}
    for entry in task_dir.iterdir():
        if entry.is_symlink() or not entry.is_file():
            raise ValueError(f"invalid non-regular artifact in {task_id}: {entry.name}")
        contents[entry.name] = entry.read_bytes()

    receipt = json.loads(contents["receipt.json"].decode("utf-8"))
    if not isinstance(receipt, dict):
        raise ValueError(f"{task_id}: receipt.json must be a JSON object")
    if receipt.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"{task_id}: unexpected receipt schema_version '{receipt.get('schema_version')}'")
    if receipt.get("task_id") != task_id:
        raise ValueError(f"{task_id}: receipt task_id '{receipt.get('task_id')}' does not match '{task_id}'")
    attempt_id = _validate_uuid4(receipt.get("attempt_id"), f"{task_id}.receipt.attempt_id")
    if attempt_id in seen_attempts:
        raise ValueError(f"duplicate attempt_id detected across cohort: {attempt_id}")
    seen_attempts.add(attempt_id)

    if receipt.get("mode") not in VALID_MODES:
        raise ValueError(f"{task_id}: invalid receipt mode '{receipt.get('mode')}'")
    if receipt.get("outcome") not in VALID_OUTCOMES:
        raise ValueError(f"{task_id}: invalid receipt outcome '{receipt.get('outcome')}'")
    if receipt.get("snapshot_checks") != ["before", "after"]:
        raise ValueError(f"{task_id}: snapshot_checks must be ['before', 'after']")

    manifest_sha = receipt.get("manifest_sha256")
    prompt_sha = receipt.get("prompt_sha256")
    resources = receipt.get("resource_sha256")
    if not _is_hex64(manifest_sha) or not _is_hex64(prompt_sha):
        raise ValueError(f"{task_id}: invalid manifest_sha256 or prompt_sha256 in receipt")
    if not isinstance(resources, dict) or not resources or not all(_is_hex64(v) for v in resources.values()):
        raise ValueError(f"{task_id}: invalid resource_sha256 map in receipt")

    recorded_files = receipt.get("files")
    actual_digests = {name: _sha256(contents[name]) for name in ARTIFACT_FILES}
    if not isinstance(recorded_files, dict) or recorded_files != actual_digests:
        raise ValueError(f"{task_id}: receipt file inventory or SHA-256 mismatch")

    snapshot = _validate_snapshot(receipt.get("snapshot"))

    if roster is not None:
        bundle = roster["bundles"].get(task_id)
        if not isinstance(bundle, dict):
            raise ValueError(f"{task_id}: missing from roster bundles")
        if bundle.get("manifest_sha256") != manifest_sha or bundle.get("resource_sha256") != resources:
            raise ValueError(f"{task_id}: receipt input digests differ from frozen roster")

    metrics = json.loads(contents["metrics.json"].decode("utf-8"))
    if not isinstance(metrics, dict):
        raise ValueError(f"{task_id}: metrics.json must be a JSON object")
    if (
        metrics.get("task_id") != task_id
        or metrics.get("attempt_id") != attempt_id
        or metrics.get("outcome") != receipt["outcome"]
        or metrics.get("csv_sha256") != actual_digests["result.csv"]
        or metrics.get("snapshot") != snapshot
    ):
        raise ValueError(f"{task_id}: metrics.json disagrees with receipt.json")

    trajectory = json.loads(contents["trajectory.json"].decode("utf-8"))
    if not isinstance(trajectory, dict) or not isinstance(trajectory.get("trajectory"), list):
        raise ValueError(f"{task_id}: trajectory.json must contain a trajectory list")
    system_message = trajectory.get("system_message")
    if not isinstance(system_message, str) or not system_message:
        raise ValueError(f"{task_id}: trajectory.json missing system_message")
    if _sha256(system_message.encode("utf-8")) != prompt_sha:
        raise ValueError(f"{task_id}: trajectory system_message SHA-256 differs from receipt prompt_sha256")

    sql_history = json.loads(contents["sql_history.json"].decode("utf-8"))
    if not isinstance(sql_history, list):
        raise ValueError(f"{task_id}: sql_history.json must be a JSON list")

    provenance = json.loads(contents["task_provenance.json"].decode("utf-8"))
    _validate_provenance(provenance, attempt_id, manifest_sha, actual_digests["result.csv"])

    return contents, receipt, metrics, trajectory


def _score_task(
    task_id: str,
    contents: Dict[str, bytes],
    receipt: Dict[str, Any],
    gold_dir: Path,
    scratch_root: Path,
) -> Tuple[int, Optional[str], Optional[str]]:
    gold_path = gold_dir / f"{task_id}.csv"
    gold_sha = _sha256(gold_path.read_bytes()) if gold_path.is_file() else None
    if receipt["outcome"] == "benchmark_failure":
        return 0, f"benchmark_failure:{receipt.get('failure_reason')}", gold_sha

    if not gold_path.is_file():
        raise ValueError(f"Gold file not found for completed task '{task_id}': {gold_path}")

    with tempfile.TemporaryDirectory(dir=scratch_root) as temp_sub_dir:
        (Path(temp_sub_dir) / f"{task_id}.csv").write_bytes(contents["result.csv"])
        comparison = evaluate_jabuti.evaluate_single_instance(task_id, temp_sub_dir, str(gold_dir))
    if comparison["error_info"] and comparison["error_info"].startswith(("Gold file not found", "Failed to read gold CSV")):
        raise ValueError(f"Canonical evaluator failed on gold for {task_id}: {comparison['error_info']}")
    return int(comparison["score"]), comparison["error_info"], gold_sha


def _build_strata(
    task_entries: List[Dict[str, Any]],
    task_meta: Dict[str, Dict[str, Any]],
    parent_members: Dict[Any, set[str]],
    expected_set: set[str],
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    by_diff_raw: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_persona_raw: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_parent_raw: Dict[Any, List[Dict[str, Any]]] = defaultdict(list)

    for entry in task_entries:
        meta = task_meta.get(entry["task_id"], {})
        by_diff_raw[meta.get("difficulty", "unknown")].append(entry)
        by_persona_raw[meta.get("persona", "unknown")].append(entry)
        parent_id = meta.get("parent_id")
        if parent_id is not None:
            by_parent_raw[parent_id].append(entry)

    def summarize(items: List[Dict[str, Any]]) -> Dict[str, Any]:
        planned = len(items)
        completed = sum(1 for item in items if item["outcome"] == "completed")
        failed = planned - completed
        correct = sum(item["score"] for item in items)
        return {
            "planned": planned,
            "completed": completed,
            "benchmark_failed": failed,
            "correct": correct,
            "accuracy": correct / planned if planned else 0.0,
        }

    by_difficulty = {diff: summarize(items) for diff, items in sorted(by_diff_raw.items())}
    by_persona = {persona: summarize(items) for persona, items in sorted(by_persona_raw.items())}

    by_parent_id: Dict[str, Any] = {}
    complete_groups = 0
    complete_fully_correct = 0
    complete_partially_correct = 0

    for parent_id in sorted(by_parent_raw.keys(), key=lambda x: str(x)):
        items = by_parent_raw[parent_id]
        canonical_members = parent_members.get(parent_id, set())
        complete_group = (
            len(canonical_members) == 3
            and canonical_members.issubset(expected_set)
            and len({task_meta[m]["persona"] for m in canonical_members}) == 3
        )
        all_correct = all(item["score"] == 1 for item in items)
        any_correct = any(item["score"] == 1 for item in items)
        by_parent_id[str(parent_id)] = {
            "task_ids": [item["task_id"] for item in items],
            "planned": len(items),
            "completed": sum(1 for item in items if item["outcome"] == "completed"),
            "correct": sum(item["score"] for item in items),
            "all_correct": all_correct,
            "any_correct": any_correct,
            "complete_group": complete_group,
        }
        if complete_group:
            complete_groups += 1
            if all_correct:
                complete_fully_correct += 1
            if any_correct:
                complete_partially_correct += 1

    complete_group_consistency = {
        "complete_groups": complete_groups,
        "fully_correct": complete_fully_correct,
        "partially_correct": complete_partially_correct,
        "consistency_rate": (complete_fully_correct / complete_groups) if complete_groups > 0 else None,
    }
    return by_difficulty, by_persona, by_parent_id, complete_group_consistency


def evaluate_dag(
    workspace: Path,
    expected_tasks: List[str],
    gold_dir: Path,
    jabuti_jsonl: Path,
    roster_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Verify handoffs, score all planned tasks without denominator censoring, and retain atomically."""
    if not expected_tasks or any(not isinstance(t, str) or not t.strip() for t in expected_tasks):
        raise ValueError("expected_tasks must be a non-empty list of task IDs")
    if len(set(expected_tasks)) != len(expected_tasks):
        raise ValueError("expected_tasks contains duplicate task IDs")

    workspace = Path(workspace)
    gold_dir = Path(gold_dir)
    jabuti_jsonl = Path(jabuti_jsonl)
    destination = workspace / "retained"
    if os.path.lexists(destination):
        raise FileExistsError(f"retained evaluation already exists at {destination}")

    handoff_dir = workspace / "handoff"
    expected_set = set(expected_tasks)
    _require_real_dir_entries(handoff_dir, expected_set, "handoff")

    task_meta, parent_members = _load_jabuti_metadata(jabuti_jsonl)
    roster = _load_roster(Path(roster_path) if roster_path is not None else None)

    seen_attempts: set[str] = set()
    cohort_snapshot: Optional[Dict[str, str]] = None
    cohort_snapshot_key: Optional[Dict[str, str]] = None
    staged_payloads: Dict[str, Dict[str, bytes]] = {}
    task_entries: List[Dict[str, Any]] = []

    with tempfile.TemporaryDirectory(dir=workspace) as scratch:
        scratch_path = Path(scratch)
        for task_id in expected_tasks:
            contents, receipt, metrics, trajectory = _read_and_validate_task(
                task_id, handoff_dir, seen_attempts, roster
            )
            snapshot = receipt["snapshot"]
            snap_key = {k: snapshot[k] for k in COHORT_SNAPSHOT_KEYS}
            if cohort_snapshot_key is None:
                cohort_snapshot_key = snap_key
                cohort_snapshot = snapshot
            elif snap_key != cohort_snapshot_key:
                raise ValueError(
                    f"{task_id}: snapshot mismatch across cohort: {snap_key} != {cohort_snapshot_key}"
                )

            score, error_info, gold_sha = _score_task(
                task_id, contents, receipt, gold_dir, scratch_path
            )
            staged_payloads[task_id] = contents

            steps = metrics.get("steps")
            if steps is None:
                steps = metrics.get("step_count", len(trajectory["trajectory"]))

            task_entries.append({
                "task_id": task_id,
                "attempt_id": receipt["attempt_id"],
                "outcome": receipt["outcome"],
                "score": score,
                "error_info": error_info,
                "prediction_sha256": receipt["files"]["result.csv"],
                "receipt_sha256": _sha256(contents["receipt.json"]),
                "gold_sha256": gold_sha,
                "selected_answer": receipt.get("selected_answer"),
                "answer_kind": receipt.get("answer_kind"),
                "steps": steps,
                "t_llm_ms": metrics.get("t_llm_ms"),
                "t_tool_actions_ms": metrics.get("t_tool_actions_ms"),
                "total_tokens": metrics.get("total_tokens"),
            })

        planned = len(expected_tasks)
        completed = sum(1 for item in task_entries if item["outcome"] == "completed")
        benchmark_failed = sum(1 for item in task_entries if item["outcome"] == "benchmark_failure")
        correct = sum(item["score"] for item in task_entries)
        by_difficulty, by_persona, by_parent_id, complete_group_consistency = _build_strata(
            task_entries, task_meta, parent_members, expected_set
        )
        scorer_sha256 = _sha256(Path(evaluate_jabuti.__file__).read_bytes())

        report = {
            "schema_version": SCHEMA_VERSION,
            "planned": planned,
            "completed": completed,
            "benchmark_failed": benchmark_failed,
            "correct": correct,
            "accuracy": correct / planned,
            "by_difficulty": by_difficulty,
            "by_persona": by_persona,
            "by_parent_id": by_parent_id,
            "complete_group_consistency": complete_group_consistency,
            "scorer_sha256": scorer_sha256,
            "snapshot": cohort_snapshot,
            "tasks": task_entries,
        }

        staging = scratch_path / "retained"
        staging.mkdir()
        (staging / "evaluation_report.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        for task_id, contents in staged_payloads.items():
            dest_task_dir = staging / task_id
            dest_task_dir.mkdir()
            for filename, payload in contents.items():
                (dest_task_dir / filename).write_bytes(payload)

        if os.path.lexists(destination):
            raise FileExistsError(f"retained evaluation already exists at {destination}")
        staging.rename(destination)

    return report


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--expected_tasks",
        required=True,
        help="Comma-separated list of expected task IDs.",
    )
    parser.add_argument("--workspace", type=Path, default=Path("."))
    parser.add_argument("--gold_dir", type=Path, default=Path("/app/evaluation/gold"))
    parser.add_argument("--jabuti_jsonl", type=Path, default=Path("/app/examples/jabuti.jsonl"))
    parser.add_argument("--roster", type=Path, default=Path("/app/benchmark-input/roster.json"))
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    expected_tasks = [part.strip() for part in args.expected_tasks.split(",") if part.strip()]
    report = evaluate_dag(
        workspace=args.workspace,
        expected_tasks=expected_tasks,
        gold_dir=args.gold_dir,
        jabuti_jsonl=args.jabuti_jsonl,
        roster_path=args.roster,
    )
    print(json.dumps({
        "schema_version": report["schema_version"],
        "planned": report["planned"],
        "completed": report["completed"],
        "benchmark_failed": report["benchmark_failed"],
        "correct": report["correct"],
        "accuracy": report["accuracy"],
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
