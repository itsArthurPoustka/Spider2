"""Submit, monitor, export, and attest a parallel benchmark DAG via the AkôFlow Desktop API."""

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
import uuid

import yaml


MEMORY_UNITS = {
    "": 1,
    "b": 1,
    "k": 1000,
    "m": 1000 ** 2,
    "g": 1000 ** 3,
    "t": 1000 ** 4,
    "ki": 1024,
    "mi": 1024 ** 2,
    "gi": 1024 ** 3,
    "ti": 1024 ** 4,
}
MEMORY_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]*)\s*$")
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "canceled"})


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def parse_memory_bytes(mem_str: str) -> int:
    """Parse Kubernetes/Docker memory strings (e.g. '512Mi', '1Gi', '1024M') into bytes."""
    if not isinstance(mem_str, str):
        raise ValueError(f"invalid memory limit: {mem_str!r}")
    match = MEMORY_RE.fullmatch(mem_str)
    if not match:
        raise ValueError(f"invalid memory limit format: {mem_str!r}")
    amount = float(match.group(1))
    unit = match.group(2).lower()
    if unit not in MEMORY_UNITS:
        raise ValueError(f"unsupported memory unit '{match.group(2)}' in {mem_str!r}")
    total = int(amount * MEMORY_UNITS[unit])
    if total <= 0:
        raise ValueError(f"memory limit must be positive: {mem_str!r}")
    return total


def build_parallel_plan(
    spec: Dict[str, Any],
    version: Dict[str, Any],
    resource: Dict[str, Any],
    scope: Dict[str, Any],
    top: Dict[str, Any],
    plan_id: str,
    concurrency: int,
    deadline_seconds: int = 3600,
) -> Dict[str, Any]:
    """Build a multi-lane manual AkôFlow schedule plan bounded by CPU and memory capacity."""
    if isinstance(concurrency, bool) or not isinstance(concurrency, int):
        raise ValueError(f"concurrency must be an integer, got {concurrency!r}")
    cpu_cap = int(resource.get("cpuCapacity") or resource.get("cpuCores") or 1)
    if concurrency < 1 or concurrency > cpu_cap:
        raise ValueError(
            f"concurrency {concurrency} out of range for resource CPU capacity {cpu_cap}"
        )
    if "memoryBytes" not in resource or int(resource["memoryBytes"]) <= 0:
        raise ValueError("resource must expose positive memoryBytes")
    resource_mem_bytes = int(resource["memoryBytes"])

    spec_activities = spec.get("spec", {}).get("activities", [])
    if not spec_activities:
        raise ValueError("workflow spec contains no activities")
    version_by_name = {act["name"]: act for act in version.get("activities", [])}
    missing = [act["name"] for act in spec_activities if act["name"] not in version_by_name]
    if missing:
        raise ValueError(f"imported workflow version missing activities: {missing}")

    producers = [act for act in spec_activities if not act.get("dependsOn")]
    consumers = [act for act in spec_activities if act.get("dependsOn")]
    if not producers:
        raise ValueError("workflow spec must contain at least one producer activity")

    max_producer_mem_bytes = max(
        parse_memory_bytes(str(act.get("memoryLimit", "512Mi"))) for act in producers
    )
    active_lanes = min(concurrency, len(producers))
    worst_case_mem = active_lanes * max_producer_mem_bytes
    if worst_case_mem > resource_mem_bytes:
        raise ValueError(
            f"worst-case concurrent memory {worst_case_mem} bytes "
            f"({active_lanes} * {max_producer_mem_bytes}) exceeds resource memoryBytes "
            f"{resource_mem_bytes}"
        )
    for consumer in consumers:
        consumer_mem = parse_memory_bytes(str(consumer.get("memoryLimit", "1Gi")))
        if consumer_mem > resource_mem_bytes:
            raise ValueError(
                f"consumer '{consumer['name']}' memory {consumer_mem} bytes exceeds "
                f"resource memoryBytes {resource_mem_bytes}"
            )

    assignments: List[Dict[str, Any]] = []
    for idx, prod in enumerate(producers):
        wave = idx // concurrency
        assignments.append({
            "id": f"{plan_id}-{idx}",
            "planId": plan_id,
            "activityId": version_by_name[prod["name"]]["id"],
            "resourceId": resource["id"],
            "coreId": f"core-{idx % concurrency}",
            "orderOnResource": wave,
            "priority": idx,
            "predictedReadyAt": 0,
            "predictedStartAt": wave * 60,
            "predictedFinishAt": (wave + 1) * 60,
            "predictedRuntimeSeconds": 60,
        })

    max_producer_wave = (len(producers) - 1) // concurrency
    eval_wave = max_producer_wave + 1
    for offset, cons in enumerate(consumers):
        assignments.append({
            "id": f"{plan_id}-{len(producers) + offset}",
            "planId": plan_id,
            "activityId": version_by_name[cons["name"]]["id"],
            "resourceId": resource["id"],
            "coreId": "core-0",
            "orderOnResource": eval_wave + offset,
            "priority": len(producers) + offset,
            "predictedReadyAt": 0,
            "predictedStartAt": eval_wave * 60 + offset * 5,
            "predictedFinishAt": eval_wave * 60 + (offset + 1) * 5,
            "predictedRuntimeSeconds": 5,
        })

    makespan = eval_wave * 60 + (len(consumers) * 5 if consumers else 0)
    return {
        "id": plan_id,
        "workflowVersionId": version["id"],
        "executionScopeId": scope["id"],
        "networkTopologyId": top["id"],
        "source": "manual",
        "algorithm": "manual",
        "deadlineSeconds": int(deadline_seconds),
        "budget": 0,
        "assignments": assignments,
        "predicted": {
            "makespanSeconds": makespan,
            "feasible": True,
        },
    }


def _to_epoch_seconds(value: Any) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    raise ValueError(f"unsupported timestamp value: {value!r}")


def _validate_handle_and_attempt(
    native_run: Dict[str, Any],
    run_id: str,
    suffixes: Tuple[str, ...],
    role: str,
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    handles = [
        h for h in native_run.get("handles", [])
        if any(str(h.get("activityId", "")).endswith(suffix) for suffix in suffixes)
    ]
    if len(handles) != 1:
        raise ValueError(
            f"expected exactly 1 handle ending with {suffixes!r} ({role}), found {len(handles)}"
        )
    handle = handles[0]

    attempts = [
        a for a in native_run.get("activityAttempts", [])
        if a.get("activityId") == handle.get("activityId") and a.get("status") == "completed"
    ]
    if len(attempts) != 1:
        raise ValueError(
            f"expected exactly 1 completed attempt for '{handle.get('activityId')}' ({role}), "
            f"found {len(attempts)}"
        )
    attempt = attempts[0]
    artifacts = handle.get("artifacts") or {}
    if (
        handle.get("runId") != run_id
        or attempt.get("executionRunId") != run_id
        or artifacts.get("runId") != run_id
        or artifacts.get("activityId") != handle.get("activityId")
        or handle.get("id") != attempt.get("id")
        or artifacts.get("attempt") != attempt.get("attempt")
        or handle.get("status") != "completed"
        or handle.get("exitCode") != 0
    ):
        raise ValueError(f"{role} artifact inventory disagrees with native attempt identity/status")
    return handle, attempt, artifacts


def _compute_concurrency_metrics(attempts: List[Dict[str, Any]]) -> Dict[str, float | int]:
    intervals: List[Tuple[float, float]] = []
    events: List[Tuple[float, int]] = []
    for att in attempts:
        start = _to_epoch_seconds(att["startedAt"])
        finish = _to_epoch_seconds(att["finishedAt"])
        if finish < start:
            raise ValueError(f"invalid attempt interval: {start} > {finish}")
        intervals.append((start, finish))
        events.append((start, 1))
        events.append((finish, -1))

    # Process finishes (-1) before starts (+1) at identical timestamps so sequential tasks do not overlap.
    events.sort(key=lambda item: (item[0], item[1]))
    active = 0
    max_concurrency = 0
    overlap_seconds = 0.0
    prev_t: Optional[float] = None
    for timestamp, delta in events:
        if prev_t is not None and active >= 2:
            overlap_seconds += timestamp - prev_t
        active += delta
        if active > max_concurrency:
            max_concurrency = active
        prev_t = timestamp

    sum_runtime = sum(end - start for start, end in intervals)
    makespan = max(end for _, end in intervals) - min(start for start, _ in intervals)
    speedup = (sum_runtime / makespan) if makespan > 0 else 1.0
    return {
        "max_observed_concurrency": max_concurrency,
        "overlap_seconds": overlap_seconds,
        "sum_producer_runtime_s": sum_runtime,
        "producer_makespan_s": makespan,
        "parallel_speedup": speedup,
    }


def verify_native_cohort(
    native_run: Dict[str, Any],
    retained_dir: Path,
    expected_tasks: List[str],
) -> Dict[str, Any]:
    """Cross-verify native AkôFlow run manifests against retained benchmark artifacts."""
    if not expected_tasks or len(set(expected_tasks)) != len(expected_tasks):
        raise ValueError("expected_tasks must be non-empty and unique")
    retained_dir = Path(retained_dir)
    if retained_dir.is_symlink() or not retained_dir.is_dir():
        raise ValueError(f"missing or symlinked retained directory: {retained_dir}")

    run = native_run.get("run") or {}
    if run.get("status") != "completed":
        raise ValueError(f"expected completed native run, got status={run.get('status')!r}")
    run_id = run["id"]

    eval_handle, eval_attempt, eval_artifacts = _validate_handle_and_attempt(
        native_run, run_id, ("-evaluate",), "evaluate"
    )
    eval_inputs = {item["path"]: item["checksum"] for item in eval_artifacts.get("initialSnapshot", [])}
    eval_files = {item["path"]: item["checksum"] for item in eval_artifacts.get("files", [])}

    report_path = retained_dir / "evaluation_report.json"
    if report_path.is_symlink() or not report_path.is_file():
        raise ValueError(f"missing or invalid evaluation_report.json at {report_path}")
    eval_report_sha = _sha256(report_path)
    if eval_files.get("retained/evaluation_report.json") != f"sha256:{eval_report_sha}":
        raise ValueError("native manifest differs for retained/evaluation_report.json")

    task_records: Dict[str, Dict[str, Any]] = {}
    producer_attempts: List[Dict[str, Any]] = []
    for task_id in expected_tasks:
        suffixes = tuple(dict.fromkeys((f"-predict-{task_id.replace('_', '-')}", f"-predict-{task_id}")))
        prod_handle, prod_attempt, prod_artifacts = _validate_handle_and_attempt(
            native_run, run_id, suffixes, f"predict-{task_id}"
        )
        producer_attempts.append(prod_attempt)
        prod_outputs = {item["path"]: item["checksum"] for item in prod_artifacts.get("files", [])}

        task_dir = retained_dir / task_id
        if task_dir.is_symlink() or not task_dir.is_dir():
            raise ValueError(f"missing or symlinked retained task dir: {task_dir}")
        receipt_path = task_dir / "receipt.json"
        csv_path = task_dir / "result.csv"
        for artifact in (receipt_path, csv_path):
            if artifact.is_symlink() or not artifact.is_file():
                raise ValueError(f"invalid retained artifact: {artifact}")

        receipt_sha = _sha256(receipt_path)
        csv_sha = _sha256(csv_path)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if receipt.get("task_id") != task_id:
            raise ValueError(f"retained receipt task_id mismatch for {task_id}")
        if receipt.get("files", {}).get("result.csv") != csv_sha:
            raise ValueError(f"retained receipt result.csv digest mismatch for {task_id}")

        for rel_name, digest in (("receipt.json", receipt_sha), ("result.csv", csv_sha)):
            expected_checksum = f"sha256:{digest}"
            handoff_rel = f"handoff/{task_id}/{rel_name}"
            retained_rel = f"retained/{task_id}/{rel_name}"
            if (
                prod_outputs.get(handoff_rel) != expected_checksum
                or eval_inputs.get(handoff_rel) != expected_checksum
                or eval_files.get(retained_rel) != expected_checksum
            ):
                raise ValueError(f"native manifest checksum mismatch for {task_id}/{rel_name}")

        task_records[task_id] = {
            "activity_id": prod_handle["activityId"],
            "attempt": prod_attempt["attempt"],
            "container_id": prod_handle.get("externalId"),
            "application_attempt_id": receipt.get("attempt_id"),
            "receipt_sha256": receipt_sha,
            "result_csv_sha256": csv_sha,
            "started_at": prod_attempt.get("startedAt"),
            "finished_at": prod_attempt.get("finishedAt"),
        }

    concurrency = _compute_concurrency_metrics(producer_attempts)
    return {
        "run_id": run_id,
        "plan_id": run.get("schedulePlanId"),
        "expected_tasks": list(expected_tasks),
        "evaluator": {
            "activity_id": eval_handle["activityId"],
            "attempt": eval_attempt["attempt"],
            "container_id": eval_handle.get("externalId"),
        },
        "evaluation_report_sha256": eval_report_sha,
        "tasks": task_records,
        "concurrency": concurrency,
    }


def _discover_port(daemon: str) -> int:
    proc = subprocess.run(
        ["docker", "port", daemon, "18080/tcp"],
        capture_output=True,
        text=True,
        check=True,
    )
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.startswith("127.0.0.1:"):
            return int(line.rsplit(":", 1)[-1])
        if ":" in line:
            return int(line.rsplit(":", 1)[-1])
    raise RuntimeError(f"could not determine AkôFlow API port from 'docker port {daemon} 18080/tcp'")


def _read_api_token() -> str:
    token_path = Path(
        os.environ.get(
            "AKO_TOKEN_FILE",
            str(Path.home() / "Library" / "Application Support" / "Akoflow Desktop" / "runtime" / "api-token"),
        )
    )
    if not token_path.is_file():
        raise FileNotFoundError(f"AkôFlow API token file not found: {token_path}")
    token = token_path.read_text(encoding="utf-8").strip()
    if not token:
        raise ValueError(f"AkôFlow API token file is empty: {token_path}")
    return token


def _choose_one(items: List[Dict[str, Any]], explicit_id: Optional[str], label: str) -> Dict[str, Any]:
    candidates = [item for item in items if not explicit_id or item["id"] == explicit_id]
    if len(candidates) != 1:
        raise ValueError(f"Select {label} from {[item['id'] for item in items]}")
    return candidates[0]


def _make_api_client(port: int, token: str):
    opener = build_opener(ProxyHandler({}), _NoRedirect())

    def api(path: str, body: Optional[Dict[str, Any]] = None) -> Any:
        request = Request(
            f"http://127.0.0.1:{port}/akoflow-api/{path}",
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with opener.open(request, timeout=30) as response:
                return json.load(response)
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"AkôFlow API {path} returned HTTP {exc.code}: {detail}") from exc

    return api


def _save_json(export_dir: Path, name: str, payload: Any) -> Any:
    (export_dir / f"{name}.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return payload


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workflow", type=Path, required=True, help="Generated AkôFlow workflow YAML path.")
    parser.add_argument("--concurrency", type=int, default=4, help="Max concurrent producer lanes (default: 4).")
    parser.add_argument("--export_dir", type=Path, required=True, help="Fresh directory to export run evidence.")
    parser.add_argument("--daemon", type=str, default="akoflow-desktop-akoflow-1", help="AkôFlow Desktop container name.")
    parser.add_argument("--deadline", type=int, default=3600, help="Schedule plan deadline in seconds (default: 3600).")
    parser.add_argument("--poll_interval", type=float, default=3.0, help="Polling interval in seconds (default: 3.0).")
    parser.add_argument("--resource_id", type=str, default=None, help="Optional AkôFlow resource ID override.")
    parser.add_argument("--scope_id", type=str, default=None, help="Optional AkôFlow execution scope ID override.")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    try:
        if args.export_dir.exists() or args.export_dir.is_symlink():
            raise FileExistsError(f"export_dir already exists: {args.export_dir}")
        if not args.workflow.is_file():
            raise FileNotFoundError(f"workflow YAML not found: {args.workflow}")

        spec = yaml.safe_load(args.workflow.read_text(encoding="utf-8"))
        activities = spec.get("spec", {}).get("activities", [])
        producers = [act for act in activities if not act.get("dependsOn")]
        if not producers or any(not str(act["name"]).startswith("predict-") for act in producers):
            raise ValueError("expected producer activities named 'predict-<task_id>'")
        expected_tasks = [str(act["name"]).removeprefix("predict-") for act in producers]

        port = _discover_port(args.daemon)
        token = _read_api_token()
        api = _make_api_client(port, token)

        suffix = uuid.uuid4().hex[:12]
        spec["name"] = f"{spec['name']}-{suffix}"
        run_id = f"{spec['name']}-r1"
        plan_id = f"{spec['name']}-plan"

        envs = api("environments/")
        local_resources = [
            r for env in envs for r in env.get("resources", [])
            if r.get("schedulable") and r.get("type") == "local_machine"
        ]
        resource = _choose_one(local_resources, args.resource_id or os.getenv("AKO_RESOURCE_ID"), "resource_id")
        env = next(e for e in envs if resource in e.get("resources", []))
        scopes = [
            s for s in api("execution-scopes/")
            if resource["environmentVersionId"] in s.get("environmentVersionIds", [])
        ]
        scope = _choose_one(scopes, args.scope_id or os.getenv("AKO_SCOPE_ID"), "scope_id")
        top = next(t for t in api("network-topologies/") if t["id"] == scope["networkTopologyId"])

        args.export_dir.mkdir(parents=True)
        _save_json(args.export_dir, "ids", {"runId": run_id, "planId": plan_id})
        _save_json(args.export_dir, "spec", spec)

        definition = _save_json(args.export_dir, "definition", api("workflow-definitions/import/", spec))
        version = definition["version"]

        plan_payload = build_parallel_plan(
            spec, version, resource, scope, top, plan_id,
            concurrency=args.concurrency, deadline_seconds=args.deadline,
        )
        plan = _save_json(args.export_dir, "plan", api("schedule-plans/import/", {"plan": plan_payload}))

        run_payload = {
            "id": run_id,
            "schedulePlanId": plan_id,
            "mode": "real",
            "kind": "workflow",
            "workflowId": definition["id"],
            "workflowVersionId": version["id"],
            "workflowName": spec["name"],
        }
        _save_json(
            args.export_dir,
            "job",
            api(
                "execution-runs/",
                {
                    "run": run_payload,
                    "plan": plan,
                    "workflow": version,
                    "resources": [resource],
                    "executionScope": scope,
                    "networkTopology": top,
                    "runtimes": env["runtimes"],
                    "runtimeBindings": env["resourceRuntimeBindings"],
                },
            ),
        )

        print(f"Submitted run {run_id} (concurrency={args.concurrency}) -> {args.export_dir}", flush=True)
        while True:
            result = _save_json(args.export_dir, "result", api(f"execution-runs/{run_id}/"))
            status = result.get("run", {}).get("status")
            if status in TERMINAL_STATUSES:
                break
            time.sleep(args.poll_interval)

        if status != "completed":
            print(f"ERROR: Run {run_id} finished with terminal status '{status}'", file=sys.stderr)
            return 1

        eval_handle = next(
            h for h in result.get("handles", [])
            if str(h.get("activityId", "")).endswith("-evaluate")
        )
        eval_root = eval_handle["artifacts"]["root"]
        subprocess.run(
            ["docker", "cp", f"{args.daemon}:{eval_root}/retained", str(args.export_dir)],
            check=True,
        )

        attestation = verify_native_cohort(result, args.export_dir / "retained", expected_tasks)
        _save_json(args.export_dir, "attestation", attestation)
        conc = attestation["concurrency"]
        print(
            f"Completed {run_id}: tasks={len(expected_tasks)} "
            f"max_concurrency={conc['max_observed_concurrency']} "
            f"overlap_s={conc['overlap_seconds']:.2f} "
            f"speedup={conc['parallel_speedup']:.2f}x",
            flush=True,
        )
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
