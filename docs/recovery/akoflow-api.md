# Run a local DAG through the AkôFlow Desktop API

AkôFlow Desktop v1.0.36 starts a local daemon. Keep Desktop and its Docker engine running. A Python process on the Mac can import a workflow, select a local resource, submit a real execution and export its provenance without clicking through the GUI. This guide reproduces the two-activity, sequential scheduling profile. A multi-producer cohort needs explicit lane assignments to demonstrate concurrency. [Observed cohort behavior](cohort-step-1.md)

## Prepare an offline smoke workflow

Use the deterministic arithmetic pilot first. Its two images and YAML can be generated using the build and probe commands in the one-task pilot. Provide the generated YAML path, an interpreter with PyYAML, and the Docker daemon container name for your installation. Run the following blocks in the same shell. The script creates new native workflow, plan and run records. This smoke workflow needs neither a database nor an inference service. [Build images and generate YAML](one-task-pilot.md)

```sh
docker ps --format '{{.Names}} {{.Image}} {{.Ports}}'
export AKO_DAEMON=akoflow-desktop-akoflow-1
docker port "$AKO_DAEMON" 18080/tcp
# On macOS Desktop this prints 127.0.0.1:<port>. Use that current port.
export AKO_PORT=$(docker port "$AKO_DAEMON" 18080/tcp | awk -F: '/^127\.0\.0\.1:/ {print $NF; exit}')
export AKO_TOKEN_FILE="$HOME/Library/Application Support/Akoflow Desktop/runtime/api-token"
export AKO_SPEC="$trial/workflow.yaml"  # set this to the generated file
export AKO_EXPORT=$(mktemp -d)
test -n "$AKO_PORT" && test -s "$AKO_TOKEN_FILE" && test -s "$AKO_SPEC"
```

The port and token belong to this Desktop installation. The API prefix is `/akoflow-api/`. Read the token directly from the file for each session. Keep it out of workflow specs, logs, shell arguments and version control. Scripts inside activity containers use their own network namespace; run the control client on the host. For a remote engine, obtain the deployment's authorized endpoint, transport and credentials separately.

## Import, plan, submit and poll

Run this from the host using the same interpreter selected for the benchmark. The script selects a schedulable local machine and its matching scope and topology. In a multi-environment installation set `AKO_RESOURCE_ID` and `AKO_SCOPE_ID` explicitly if discovery returns multiple matches. A failed selection prints the eligible IDs. The sequential plan estimates below are placeholders required for import. Measure performance from the actual execution.

```sh
"$py" - <<'PY'
import json, os, time, uuid
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
import yaml

out = Path(os.environ["AKO_EXPORT"])
port = int(os.environ["AKO_PORT"])
token = Path(os.environ["AKO_TOKEN_FILE"]).read_text().strip()

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None

client = build_opener(ProxyHandler({}), NoRedirect())
def api(path, body=None):
    request = Request(f"http://127.0.0.1:{port}/akoflow-api/{path}",
                      data=json.dumps(body).encode() if body is not None else None,
                      headers={"Authorization": "Bearer " + token,
                               "Content-Type": "application/json"})
    with client.open(request, timeout=20) as response:
        return json.load(response)

def save(name, data):
    (out / (name + ".json")).write_text(json.dumps(data, indent=2))
    return data

def choose(items, key):
    candidates = [x for x in items if not os.getenv(key) or x["id"] == os.environ[key]]
    if len(candidates) != 1:
        raise SystemExit(f"Select {key} from {[x['id'] for x in items]}")
    return candidates[0]

spec = yaml.safe_load(Path(os.environ["AKO_SPEC"]).read_text())
roles = [a["name"] for a in spec["spec"]["activities"]]
if roles not in (["predict", "evaluate"], ["predict", "retain"]):
    raise SystemExit("Expected a two-activity local pilot")
suffix = uuid.uuid4().hex[:12]
spec["name"] += "-" + suffix
rid, pid = spec["name"] + "-r1", spec["name"] + "-plan"
print("Export:", out, "Run:", rid, flush=True)
save("ids", {"runId": rid, "planId": pid})

envs = api("environments/")
resource = choose([r for e in envs for r in e["resources"]
                   if r.get("schedulable") and r.get("type") == "local_machine"],
                  "AKO_RESOURCE_ID")
env, = [e for e in envs if resource in e["resources"]]
scope = choose([s for s in api("execution-scopes/")
                if resource["environmentVersionId"] in s["environmentVersionIds"]],
               "AKO_SCOPE_ID")
top, = [t for t in api("network-topologies/") if t["id"] == scope["networkTopologyId"]]
definition = save("definition", api("workflow-definitions/import/", save("spec", spec)))
version = definition["version"]
by_name = {a["name"]: a for a in version["activities"]}
ordered = [by_name[a["name"]] for a in spec["spec"]["activities"]]
assignments = [dict(id=f"{pid}-{i}", planId=pid, activityId=a["id"],
                    resourceId=resource["id"], orderOnResource=i, priority=i,
                    predictedReadyAt=i, predictedStartAt=i, predictedFinishAt=i+1,
                    predictedRuntimeSeconds=1) for i, a in enumerate(ordered)]
plan = dict(id=pid, workflowVersionId=version["id"], executionScopeId=scope["id"],
            networkTopologyId=top["id"], source="manual", algorithm="manual",
            deadlineSeconds=2400 if roles[-1] == "retain" else 120, budget=0, assignments=assignments,
            predicted=dict(makespanSeconds=len(ordered), feasible=True))
plan = save("plan", api("schedule-plans/import/", {"plan": plan}))
run = dict(id=rid, schedulePlanId=pid, mode="real", kind="workflow",
           workflowId=definition["id"], workflowVersionId=version["id"],
           workflowName=spec["name"])
save("job", api("execution-runs/", dict(run=run, plan=plan, workflow=version,
     resources=[resource], executionScope=scope, networkTopology=top,
     runtimes=env["runtimes"], runtimeBindings=env["resourceRuntimeBindings"])))
while True:
    record = save("result", api(f"execution-runs/{rid}/"))
    state = record["run"]["status"]
    if state in {"completed", "failed", "cancelled", "canceled"}:
        print(rid, state)
        break
    time.sleep(3)
if state != "completed":
    raise SystemExit("Inspect result.json for failed activities, attempts and handle logs")
PY
```

## Export and verify evidence

The submission response is a job acknowledgement. Poll using the run ID you supplied. `result.json` contains `run`, `activityAttempts`, `handles`, transfer records and workspaces. Export the final activity's retained directory while its workspace is available. The native path is inside the daemon's filesystem.

```sh
root=$("$py" -c 'import json, os; from pathlib import Path; d=json.loads((Path(os.environ["AKO_EXPORT"])/"result.json").read_text()); h,=[h for h in d["handles"] if h["activityId"].endswith(("-evaluate", "-retain"))]; print(h["artifacts"]["root"])')
docker cp "$AKO_DAEMON:$root/retained" "$AKO_EXPORT/"
```

The arithmetic smoke test should produce a score of one and record selection of `chosen.csv`. Match the receipt SHA-256 and selected file bytes across producer `artifacts.files`, successor `artifacts.initialSnapshot`, and final `artifacts.files`. Confirm that run, activity and native attempt identities agree with the handle and completed attempt. Application attempt UUIDs identify the Spider invocation. Run IDs identify workflow executions. The live task-016 variant uses a `retain` successor and a separate evaluator-only check. [Offline evidence](one-task-pilot.md) · [Live evidence, including submitted plan and request-building scripts](live-32b-task016-reader-retry.zip)

## Recover an interrupted control session

- **401 or connection refused.** Check Desktop status, run `docker port` again, and reread the local token. Keep authenticated requests on the discovered loopback endpoint.
- **409 on import.** Select a fresh workflow name for a new trial, or reuse a previously exported matching workflow version. Preserve the existing run and its evidence.
- **Timeout after submission.** Use `GET execution-runs/<run-id>/` with the same authenticated client and the ID in `ids.json`. Resume polling that run before deciding whether a fresh submission is needed.
- **Producer failed or interrupted.** Inspect the handle log, attempt status and retained receipt. The tested intervention was `POST execution-runs/<run-id>/activities/<native-activity-id>/interrupt/` with JSON `{}`. Only issue it for a run you intend to interrupt. The qualified retry used a fresh run and application attempt and retained the original evidence. [Failure-injection report](cohort-step-1.md)
- **Completed workflow with an unexpected result.** Inspect the trajectory, selected answer, receipt and evaluator status. A completed native activity can retain an error message chosen by the model. Numeric benchmark qualification also depends on which gold and database snapshot were used. [Observed example](live-32b-task016.md)
