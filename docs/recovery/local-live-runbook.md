# Run one local live JABUTI task

This recipe uses task 016, the core-14 archive profile, AkôFlow Desktop v1.0.36, Docker Desktop on Apple Silicon and local Ollama with `qwen2.5-coder:32b`. The DAG predicts and retains a submission. Verified scoring is a separate evaluator operation. Allow roughly 26 GiB for model residency at the observed 32,768-token context. System-wide swap peaked near 16 GiB in the recorded run. [Observed retry](live-32b-task016-reader-retry.md) · [Evaluator record](task016-evaluator-verification.json)

If the dependency images are missing, use the tool-image and runner-image build recipes in the [method setup guide](../../methods/spider-agent-jabuti/akoflow/README_AKOFLOW.md). The Docker build below uses those cached bases.

### Prepare a private run directory

Use Bash from a checked-out commit. Activate the method's Python environment with Python 3.11+, psycopg2, pandas, PyYAML and Spider dependencies. Start Docker Desktop, AkôFlow Desktop and Ollama. The examples assume the JABUTI-SQL checkout and its archive are under the repository root. The qualified archive SHA-256 is `ccc3324edd811fe2ae3062387759ee005947f2729cbd1009177392922e8f877b`. Obtain the owner's approval before creating a database or starting inference.

```bash
set -euo pipefail
umask 077
export REPO="$(git rev-parse --show-toplevel)"
export RUN="$(mktemp -d "${TMPDIR:-/tmp}/jabuti-live.XXXXXXXX")"
export DB="jabuti-live-$(python -c 'import uuid; print(uuid.uuid4().hex[:12])')"
export IMAGE="jabuti-live016:${DB#jabuti-live-}"
export DAEMON=akoflow-desktop-akoflow-1  # confirm with docker ps
export CONFIG="/tmp/akoflow/workspace/.$DB.json"
export METHOD="$REPO/methods/spider-agent-jabuti"
docker ps --format '{{.Names}}  {{.Image}}'
docker image inspect postgres:16-alpine python:3.11 spider-agent-runner:latest spider_agent_jabuti-image:latest >/dev/null
ollama list
shasum -a 256 "$REPO/JABUTI-SQL/jabuti_sql.dump"
```

### Build the agent image and prepare the reader

The image builds from the committed method in a fresh context and includes one sanitized task. The operator scripts under `akoflow/operator/` use the paths and identifiers exported above. They create one new network and PostgreSQL instance, qualify grants against the task DDL and deliver the reader secret to a root-owned 0400 file on Desktop's engine volume. Use only a single-user Desktop instance with trusted activity images.

```bash
git -C "$REPO" archive HEAD methods/spider-agent-jabuti | tar -x -C "$RUN"
cd "$RUN/methods/spider-agent-jabuti"
python -B -m akoflow.real_task examples/jabuti.jsonl \
  "$REPO/JABUTI-SQL/docs/dicionario_dados_Jabuti.pdf" akoflow/pilot_images/real-input
docker build --network=none --pull=false --target live-prediction -t "$IMAGE" \
  -f akoflow/pilot_images/Dockerfile .
python -B akoflow/operator/restore.py > "$RUN/restore.log"
python -B akoflow/operator/probes.py
cat "$RUN/probes.log"
```

Expect positive snapshot and join checks from both routes, denied writes, and failed login with incorrect reader and administrator credentials. A partial restore or failed probe disqualifies this namespace. Keep its diagnostic logs and provision a fresh namespace after addressing the cause. Keep `private.json` and `connection.json` out of commits, logs and evidence exports.

### Test the tool and create the definition

```bash
docker run --rm -i --pull=never --security-opt=no-new-privileges \
  -e JABUTI_SQL_CONFIG=/tmp/trial-config "$IMAGE" sh -ec \
  'umask 077; cat > "$JABUTI_SQL_CONFIG"; chmod 400 "$JABUTI_SQL_CONFIG"; mkdir /tmp/trial; cd /tmp/trial; python -Bm akoflow.live_task --preflight' \
  < "$RUN/connection.json" > "$RUN/preflight.log" 2>&1
docker run --rm --pull=never "$IMAGE" python -c \
  'import json,urllib.request; print(json.dumps(next(m for m in json.load(urllib.request.urlopen("http://host.docker.internal:11434/api/tags", timeout=5))["models"] if m["name"]=="qwen2.5-coder:32b")))' > "$RUN/model.json"
python - <<'PY'
import json, os, pathlib, yaml
p = pathlib.Path(os.environ["RUN"])
digest = json.loads((p/"model.json").read_text())["digest"]
task = "local_jabuti_016"
image = os.environ["IMAGE"]
predict = dict(name="predict", image=image, cpuLimit="1", memoryLimit="2Gi",
    run=f'JABUTI_SQL_CONFIG={os.environ["CONFIG"]} OLLAMA_BASE_URL=http://host.docker.internal:11434 JABUTI_MODEL_DIGEST={digest} python -u -m akoflow.live_task',
    expectedOutputs=[f"handoff/{task}/receipt.json"])
retain = dict(name="retain", image=image, cpuLimit="1", memoryLimit="1Gi", dependsOn=["predict"],
    run=f"mkdir retained && cp -R handoff/{task} retained/prediction",
    expectedOutputs=["retained/prediction/receipt.json"])
spec = dict(name=os.environ["DB"], spec=dict(namespace="escience-jabuti", activities=[predict,retain]))
(p/"workflow.yaml").write_text(yaml.safe_dump(spec, sort_keys=False))
PY
```

Set `trial="$RUN"` and `py="$(command -v python)"` in this shell. Submit `$RUN/workflow.yaml` using the local API procedure, assign the verified local Docker resource to both activities and allow at least the live runner's 1,800-second wall budget plus scheduling time. Record the assigned run ID and watch it through a terminal state. The packaged retry's `monitor.py` samples macOS pressure, swap, Ollama residency and Docker usage when run from a private run directory containing a copy of the script. Create `monitor.stop` there after completion. [AkôFlow API guide](akoflow-api.md)

### Retain evidence and close the disposable services

From the completed native export, identify the retain handle's artifact root and copy its retained directory to the private run directory with `docker cp "$DAEMON:$RETAIN_ROOT/retained" "$RUN/retained"`. Compare each retained file's SHA-256 with the prediction manifest, successor initial snapshot and retention manifest. Check the run, activity and attempt identities, selected name, answer kind, receipt inventory, and snapshot checks. Preserve the definition, plan, native export, application UUID, manifest and model digest. A literal error message can be a completed submission. Incomplete or interrupted runs belong in the evidence with their observed failure classification. [Worked example and native manifests](live-32b-task016-reader-retry.zip)

After export, confirm that DB and CONFIG are the **fresh names created in this shell**, then remove just the disposable services and secret files:

```bash
docker exec -u 0 "$DAEMON" rm "$CONFIG"
docker stop "$DB"
docker rm -v "$DB"
docker network rm "$DB-net"
rm "$RUN/private.json" "$RUN/connection.json"
```

Keep the recorded evidence and original gold. For scoring, an evaluator must validate the selected submission checksum and gold lineage against the designated restore. The completed task-016 trial used the existing JABUTI evaluator on the retained CSV after independently reproducing its gold bytes. The live definition above produces no scientific score by itself.

[Evaluator-only verification commands](evaluator-task016.md)
