"""Stage and validate the immutable inputs for the one real-task pilot."""
import argparse
import hashlib
import json
import re
import shutil
from pathlib import Path
from uuid import UUID

from akoflow.sql_contract import REAL_DATABASE, REAL_READER, REAL_RESOURCES, REAL_TASK


PREDICTION_FIELDS = {
    "instance_id", "question", "type", "db", "persona", "persona_description",
    "parent_id", "difficulty",
}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def real_input_digests(manifest, resources):
    if (manifest.is_symlink() or not manifest.is_file() or resources.is_symlink()
            or not resources.is_dir() or resources.name != REAL_TASK):
        raise ValueError("expected standalone real-task manifest and resources")
    records = [json.loads(line) for line in manifest.read_text().splitlines() if line.strip()]
    if len(records) != 1 or not isinstance(records[0], dict):
        raise ValueError("expected one real-task manifest record")
    record = records[0]
    if (record.keys() - PREDICTION_FIELDS or record.get("instance_id") != REAL_TASK
            or record.get("db") != REAL_DATABASE or record.get("type") != "PostgreSQL"
            or not isinstance(record.get("question"), str) or not record["question"].strip()):
        raise ValueError("invalid real-task prediction record")
    entries = list(resources.iterdir())
    if ({file.name for file in entries} != REAL_RESOURCES
            or any(file.is_symlink() or not file.is_file() for file in entries)):
        raise ValueError("invalid real-task resource inventory")
    return {"manifest_sha256": digest(manifest),
            "resource_sha256": {file.name: digest(file) for file in entries}}


def validate_snapshot(snapshot):
    fields = {"pair_id", "archive_sha256", "source_revision", "restore_profile",
              "restore_log_sha256", "cluster_id", "server_version_num", "table_sha256"}
    if not isinstance(snapshot, dict) or snapshot.keys() != fields:
        raise ValueError("invalid restore attestation inventory")
    if any(not isinstance(value, str) or not value.strip() for value in snapshot.values()):
        raise ValueError("empty restore attestation field")
    if UUID(snapshot["pair_id"]).version != 4:
        raise ValueError("expected a fresh pair UUID")
    for field in ("archive_sha256", "restore_log_sha256", "table_sha256"):
        if not re.fullmatch("[0-9a-f]{64}", snapshot[field]):
            raise ValueError(f"invalid attested digest for {field}")
    for field in ("cluster_id", "server_version_num"):
        if not snapshot[field].isascii() or not snapshot[field].isdecimal():
            raise ValueError(f"invalid attested {field}")
    return snapshot


def check_snapshot(observation, snapshot):
    expected = "|".join((REAL_DATABASE, REAL_READER, snapshot["server_version_num"],
                         snapshot["table_sha256"], "t"))
    if observation.decode("utf-8").strip() != expected:
        raise ValueError("PostgreSQL route, role, version, task input fingerprint or privileges differs from the attestation")


def script_digests():
    root = Path(__file__).resolve().parent
    return {"script_sha256": digest(root / "pilot_fixture.py"),
            "contract_sha256": digest(root / "sql_contract.py")}


def stage(source, dictionary, output):
    records = [json.loads(line) for line in source.read_text().splitlines() if line.strip()]
    matches = [record for record in records if record.get("instance_id") == REAL_TASK]
    if len(matches) != 1:
        raise ValueError("source must contain exactly one row for the designated task")
    resources = output / REAL_TASK
    resources.mkdir(parents=True)
    manifest = output / "tasks.jsonl"
    safe = {key: value for key, value in matches[0].items() if key in PREDICTION_FIELDS}
    manifest.write_text(json.dumps(safe, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    for name in sorted(REAL_RESOURCES):
        original = dictionary if name.endswith(".pdf") else source.parent / REAL_TASK / name
        if original.is_symlink() or not original.is_file():
            raise ValueError(f"missing regular task resource {original}")
        shutil.copyfile(original, resources / name)
    inputs = real_input_digests(manifest, resources)
    (output / "bundle.json").write_text(json.dumps(inputs, sort_keys=True) + "\n")
    return inputs


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("dictionary", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("provide a fresh staging directory")
    print(json.dumps(stage(args.source, args.dictionary, args.output), sort_keys=True))
