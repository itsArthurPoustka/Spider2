# Reproduce mixed attempt artifacts

This is a self-contained replay of the two-writer diagnostic in [the integrity report](scientific-integrity.md). It calls the existing atomic runner with two independent Python processes. Transport and agent output are controlled. It requires the repository's existing Python environment and writes to a newly created temporary directory. The scripted provider never contacts an LLM, Docker or a database.

From the repository root, run the following block. On the inspected revision the output is `exits 0 0`, `CSV B / metrics A / trajectory A` and `A scratch survived False`. The two providers intentionally share the same model and task ID because the generated path omits provider, run and attempt.

```sh
repo=$(pwd)
scratch=$(mktemp -d)
cd "$scratch" || exit 1
export PYTHONPATH="$repo/methods/spider-agent-jabuti"
export LLM_WEIGHTS_DIGEST=fixture PYTHONDONTWRITEBYTECODE=1
cat > replay.py <<'PY'
import json
import logging
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

TASK = "local_fixture_parallel"
DEST = Path("attempts") / TASK


def wait_for(path, timeout=15):
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError(path)
        time.sleep(0.01)


def worker(actor):
    from tests import test_provenance  # Reuse repository transport doubles.
    import run_single_task as atomic

    class Agent:
        def __init__(self, **kwargs):
            pass

        def set_env_and_task(self, env):
            pass

        def run(self):
            if actor == "A":
                (DEST / "A-scratch").write_text("A")
                Path("A-ready").touch()
                wait_for(Path("A-resume"))
            else:
                (DEST / "result.csv").write_text("writer\nB\n")
            return True, "result.csv"

        def get_trajectory(self):
            return {"trajectory": [{"response": actor}]}

    logging.disable(logging.CRITICAL)
    argv = ["runner", "--test_path", "tasks.jsonl", "--task_id", TASK,
            "--model", "same-model", "--provider", actor, "--output_dir", str(DEST)]
    env = SimpleNamespace(close=lambda: None, post_process=lambda: {})
    with (patch.object(sys, "argv", argv),
          patch.object(atomic, "PromptAgent", Agent),
          patch.object(atomic, "Spider_Agent_Env", return_value=env)):
        return atomic.execute_single_task(atomic.parse_arguments())


if len(sys.argv) > 1:
    sys.exit(worker(sys.argv[1]))

Path(TASK).mkdir()
Path("tasks.jsonl").write_text(json.dumps(dict(instance_id=TASK, type="PostgreSQL",
                                             question="Synthetic task")) + "\n")
cmd = [sys.executable, "-B", __file__]
first = subprocess.Popen(cmd + ["A"])
try:
    wait_for(Path("A-ready"))
    second = subprocess.run(cmd + ["B"], timeout=15)
finally:
    Path("A-resume").touch()
first_status = first.wait(timeout=15)
print("exits", first_status, second.returncode)
csv_writer = (DEST / "result.csv").read_text().splitlines()[1]
metrics = json.loads((DEST / "metrics.json").read_text())
trace = json.loads((DEST / "trajectory.json").read_text())
print("CSV", csv_writer, "/ metrics", metrics["provider"],
      "/ trajectory", trace["trajectory"][0]["response"])
print("A scratch survived", (DEST / "A-scratch").exists())
PY
"$repo/spider-env/bin/python" -B replay.py
```

For acceptance, retain both receipts with different native attempt identities and disjoint data, or return a validated replay receipt for the identical request. If the candidate detects this intentionally colliding destination, explicit rejection with preservation of the first attempt is a valid result. A second success attributed to another writer is a failure. [Atomic cleanup](../../methods/spider-agent-jabuti/run_single_task.py#L459) · [Publication](../../methods/spider-agent-jabuti/run_single_task.py#L793)
