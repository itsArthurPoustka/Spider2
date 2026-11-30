"""Replay a native export and reject one-field identity changes with identical bytes."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from akoflow.verify_real_pair import verify_native


class NativeIdentityTest(unittest.TestCase):
    def test_exported_attempt_identity(self):
        archive = Path(__file__).resolve().parents[3] / "docs/recovery/sql-pilot-evidence.zip"
        with tempfile.TemporaryDirectory() as directory, ZipFile(archive) as evidence:
            for name in evidence.namelist():
                if name.startswith("retained/"):
                    evidence.extract(name, directory)
            native = json.loads(evidence.read("engine/result.json"))
            retained = Path(directory) / "retained"
            task = "local_jabuti_000"
            result = verify_native(native, retained, task)
            self.assertEqual(result["run_id"], "jabuti-local-sql-pilot-qa8zgh7x-r1")
            for role in ("predict", "evaluate"):
                for section, fields in (
                    ("handle", ("runId", "activityId", "id")),
                    ("attempt", ("executionRunId", "activityId", "id", "attempt")),
                    ("artifacts", ("runId", "activityId", "attempt")),
                ):
                    for field in fields:
                        with self.subTest(role=role, section=section, field=field):
                            changed = copy.deepcopy(native)
                            group = "activityAttempts" if section == "attempt" else "handles"
                            record = next(item for item in changed[group]
                                          if item["activityId"].endswith("-" + role))
                            if section == "artifacts":
                                record = record["artifacts"]
                            record[field] = 2 if field == "attempt" else "unrelated"
                            with self.assertRaises(ValueError):
                                verify_native(changed, retained, task)
