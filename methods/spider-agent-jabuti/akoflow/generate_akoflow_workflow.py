#!/usr/bin/env python3
"""
generate_akoflow_workflow.py — AkôFlow Workflow DAG Generator for JABUTI-SQL
=============================================================================

Reads the JABUTI-SQL benchmark tasks from `examples/jabuti.jsonl` and generates
a clean, valid AkôFlow workflow specification YAML file modeling the benchmark
sweep as a parallel fan-out / fan-in DAG:

    preflight-check
          │
          ├──► task-local_jabuti_000 ──┐
          ├──► task-local_jabuti_001 ──┤
          │            ...             ├──► evaluation
          └──► task-local_jabuti_068 ──┘

Usage:
    # Full 69-task benchmark workflow:
    python methods/spider-agent-jabuti/generate_akoflow_workflow.py \
        --model qwen2.5-coder:32b \
        --instances all \
        --output_yaml methods/spider-agent-jabuti/akoflow/workflow_jabuti.yaml

    # 3-instance smoke test workflow:
    python methods/spider-agent-jabuti/generate_akoflow_workflow.py \
        --model qwen2.5-coder:32b \
        --instances 0,1,2 \
        --output_yaml akoflow/workflow_smoke.yaml
"""

import argparse
import shlex
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(SCRIPT_DIR) if os.path.basename(SCRIPT_DIR) == "akoflow" else SCRIPT_DIR
DEFAULT_OUTPUT_YAML = os.path.join(SCRIPT_DIR if os.path.basename(SCRIPT_DIR) == "akoflow" else os.path.join(SCRIPT_DIR, "akoflow"), "workflow_jabuti.yaml")

if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from spider_agent.agent.decoding_config import (
    DEFAULT_MAX_TOKENS_PARAM,
    UNSET,
    VALID_MAX_TOKENS_PARAMS,
    format_cli_optional_value,
    parse_optional_max_tokens,
    parse_optional_temperature,
    parse_optional_top_p,
    resolve_decoding_config,
    validate_max_tokens_param,
)
ALLOWED_BENCHMARK_PROVIDERS = frozenset(
    {"scripted-sql", "ollama", "groq", "openai", "openai_compatible", "openrouter", "together", "deepseek", "gemini"}
)
_STOCK_RELATIONS = ("instituicao_estoca_produto", "mv_estoque_mais_recente")


def _is_stock_task(task: Dict[str, Any]) -> bool:
    gold_sql = str(task.get("gold_sql") or "").lower()
    return any(rel in gold_sql for rel in _STOCK_RELATIONS)


def sanitize_model_name(model: str) -> str:
    """
    Sanitizes an LLM model identifier into a valid AkôFlow workflow name suffix.
    Example: 'qwen2.5-coder:32b' -> 'qwen2.5-coder-32b'
    """
    base = str(model).strip().split("/")[-1]
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]", "-", base)
    cleaned = re.sub(r"-+", "-", cleaned)
    cleaned = cleaned.strip("-._")
    return cleaned or "default-model"


def resolve_jsonl_path(jsonl_path: str) -> str:
    """
    Resolves the path to `examples/jabuti.jsonl` whether invoked from the
    repository root, from `methods/spider-agent-jabuti/`, or from `akoflow/`.
    """
    candidates = [
        jsonl_path,
        os.path.join(SCRIPT_DIR, jsonl_path),
        os.path.join(BASE_DIR, jsonl_path),
        os.path.join(BASE_DIR, "examples", os.path.basename(jsonl_path)),
        os.path.join(SCRIPT_DIR, "examples", os.path.basename(jsonl_path)),
        os.path.join(
            os.getcwd(), "methods", "spider-agent-jabuti", jsonl_path.lstrip("./")
        ),
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)
    raise FileNotFoundError(
        f"Could not find JABUTI benchmark JSONL file at '{jsonl_path}'. "
        f"Searched: {candidates}"
    )


def load_jabuti_tasks(jsonl_path: str) -> List[Dict[str, Any]]:
    """Loads all task records from `jabuti.jsonl`."""
    resolved_path = resolve_jsonl_path(jsonl_path)
    tasks: List[Dict[str, Any]] = []
    with open(resolved_path, "r", encoding="utf-8") as f:
        for line_num, line in enumerate(f, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Malformed JSON on line {line_num} of '{resolved_path}': {exc}"
                ) from exc
            instance_id = record.get("instance_id") or record.get("id")
            if not instance_id:
                raise ValueError(
                    f"Missing 'instance_id' on line {line_num} of '{resolved_path}'"
                )
            tasks.append(record)
    return tasks


def filter_tasks(
    tasks: List[Dict[str, Any]], instances_spec: str
) -> List[Dict[str, Any]]:
    """
    Filters the task list according to `--instances`:
      - 'all': returns all tasks in order.
      - 'core14': returns tasks whose gold_sql does not reference stock tables.
      - Comma-separated indices or IDs (e.g. '0,1,2', '0-5', 'local_jabuti_000'):
        returns the matching tasks in the requested order without duplicates.
    """
    if instances_spec is None:
        return list(tasks)
    spec = str(instances_spec).strip()
    if spec.lower() == "all":
        return list(tasks)
    if spec.lower() == "core14":
        return [t for t in tasks if not _is_stock_task(t)]
    if not spec:
        raise ValueError("Empty --instances specification; use 'all' or a comma-separated list of instances")

    by_id: Dict[str, Dict[str, Any]] = {
        str(t.get("instance_id") or t.get("id")): t for t in tasks
    }

    selected: List[Dict[str, Any]] = []
    seen_ids = set()

    for raw_part in spec.split(","):
        part = raw_part.strip()
        if not part:
            continue

        # Handle numeric range like "0-5"
        range_match = re.match(r"^(\d+)-(\d+)$", part)
        if range_match:
            start_idx = int(range_match.group(1))
            end_idx = int(range_match.group(2))
            if start_idx > end_idx:
                raise ValueError(f"Invalid instance range '{part}' (start > end)")
            indices = list(range(start_idx, end_idx + 1))
            for idx in indices:
                candidate_id = f"local_jabuti_{idx:03d}"
                if candidate_id in by_id:
                    task = by_id[candidate_id]
                elif 0 <= idx < len(tasks):
                    task = tasks[idx]
                else:
                    raise ValueError(
                        f"Instance index {idx} out of range (total tasks: {len(tasks)})"
                    )
                tid = str(task.get("instance_id") or task.get("id"))
                if tid not in seen_ids:
                    selected.append(task)
                    seen_ids.add(tid)
            continue

        # Handle single integer index like "0", "1", "2"
        if part.isdigit():
            idx = int(part)
            candidate_id = f"local_jabuti_{idx:03d}"
            if candidate_id in by_id:
                task = by_id[candidate_id]
            elif 0 <= idx < len(tasks):
                task = tasks[idx]
            else:
                raise ValueError(
                    f"Instance index {idx} not found in benchmark (total tasks: {len(tasks)})"
                )
            tid = str(task.get("instance_id") or task.get("id"))
            if tid not in seen_ids:
                selected.append(task)
                seen_ids.add(tid)
            continue

        # Handle explicit instance_id like "local_jabuti_000" or "task-local_jabuti_000"
        normalized_id = part[len("task-") :] if part.startswith("task-") else part
        if normalized_id not in by_id:
            raise ValueError(
                f"Task instance '{part}' not found in benchmark JSONL"
            )
        if normalized_id not in seen_ids:
            selected.append(by_id[normalized_id])
            seen_ids.add(normalized_id)

    if not selected:
        raise ValueError(f"No tasks matched --instances='{instances_spec}'")

    return selected


def build_workflow_dict(
    tasks: List[Dict[str, Any]],
    model: str = "qwen2.5-coder:32b",
    namespace: str = "escience-jabuti",
    image: str = "spider-agent-runner:latest",
    cpu_limit: str = "1",
    memory_limit: str = "2Gi",
    shared_output_root: str = "/shared/output",
) -> Dict[str, Any]:
    """
    Constructs the AkôFlow workflow dictionary conforming to the AkôFlow
    Workflow schema (`name`, `spec.namespace`, `spec.image`, `spec.activities`).
    """
    model_name_slug = sanitize_model_name(model)
    workflow_name = f"jabuti-sql-benchmark-{model_name_slug}"
    output_base = f"{shared_output_root.rstrip('/')}/{model}"

    activities: List[Dict[str, Any]] = []

    # Activity 0: preflight-check (verifies PostgreSQL connectivity and LLM endpoint availability)
    preflight_cmd = (
        "pg_isready -h ${JABUTI_PG_HOST:-jabuti-postgres} -p ${JABUTI_PG_PORT:-5432} "
        "-U postgres -d jabuti_sql && "
        "curl -sf ${LLM_BASE_URL:-http://localhost:11434/v1}/models > /dev/null"
    )
    activities.append(
        {
            "name": "preflight-check",
            "cpuLimit": str(cpu_limit),
            "memoryLimit": str(memory_limit),
            "run": preflight_cmd,
        }
    )

    # Activities 1..N: Fan-out of benchmark task instances
    task_activity_names: List[str] = []
    for task in tasks:
        task_id = str(task.get("instance_id") or task.get("id"))
        activity_name = f"task-{task_id}"
        task_activity_names.append(activity_name)

        task_run_cmd = (
            f"python run_single_task.py "
            f"--task_id {task_id} "
            f"--model {model} "
            f"--output_dir {output_base}/{task_id}"
        )
        activities.append(
            {
                "name": activity_name,
                "dependsOn": ["preflight-check"],
                "cpuLimit": str(cpu_limit),
                "memoryLimit": str(memory_limit),
                "run": task_run_cmd,
            }
        )

    # Final Activity: evaluation (fan-in across all task activities)
    eval_run_cmd = (
        f"python evaluate_jabuti.py "
        f"--result_dir {output_base} "
        f"--gold_dir evaluation/gold "
        f"--jabuti_jsonl examples/jabuti.jsonl"
    )
    activities.append(
        {
            "name": "evaluation",
            "dependsOn": list(task_activity_names),
            "cpuLimit": str(cpu_limit),
            "memoryLimit": str(memory_limit),
            "run": eval_run_cmd,
        }
    )

    return {
        "name": workflow_name,
        "spec": {
            "namespace": namespace,
            "image": image,
            "activities": activities,
        },
    }


def build_local_pilot(prediction_image, evaluation_image, namespace, cpu_limit, memory_limit, *,
                      sql_pilot=False, sql_config_path=None, real_task=False):
    """Use the two separately built images with one deterministic pilot instance."""
    if not prediction_image or not evaluation_image or prediction_image == evaluation_image:
        raise ValueError("the local pilot requires distinct --prediction-image and --evaluation-image")
    if any(any(c.isspace() for c in image) for image in (prediction_image, evaluation_image)):
        raise ValueError("image references may not contain whitespace")
    task_id = "local_jabuti_000"
    if real_task:
        if __package__ or __name__ != "__main__":
            from akoflow.sql_contract import REAL_MODEL, REAL_TASK
        else:
            from sql_contract import REAL_MODEL, REAL_TASK
        task_id = REAL_TASK
        if not sql_config_path:
            raise ValueError("the real task requires a trusted SQL configuration")
    output = f"handoff/{task_id}"
    limits = {"cpuLimit": str(cpu_limit), "memoryLimit": str(memory_limit)}
    prefix = ""
    if sql_config_path is not None:
        if not (sql_pilot or real_task) or not os.path.isabs(sql_config_path) or any(ord(c) < 32 for c in sql_config_path):
            raise ValueError("SQL connection configuration requires an absolute path in SQL pilot mode")
        prefix = "JABUTI_SQL_CONFIG=" + shlex.quote(sql_config_path) + " "
    model = REAL_MODEL if real_task else "fixture:sql" if sql_pilot else "fixture:pilot"
    predict = {
        "name": "predict",
        "image": prediction_image,
        **limits,
        "run": (
            f"{prefix}python /app/run_single_task.py --akoflow --scripted-pilot "
            f"--task_id {task_id} --test_path /app/pilot-input/tasks.jsonl "
            f"--task_dir /app/pilot-input/{task_id} --model {model} "
            f"--output_dir {output}"
        ),
        "expectedOutputs": [f"{output}/receipt.json"],
    }
    evaluate = {
        "name": "evaluate",
        "image": evaluation_image,
        **limits,
        "dependsOn": ["predict"],
        "run": "python /app/evaluate_local_pilot.py" + (" --real-task" if real_task else " --sql-pilot" if sql_pilot else ""),
        "expectedOutputs": [
            "retained/score.json",
            *[f"retained/prediction/{name}" for name in
              ("receipt.json", "result.csv", "trajectory.json", "metrics.json", "task_provenance.json")],
        ],
    }
    return {
        "name": ("jabuti-local-real-task" if real_task else
                 "jabuti-local-sql-pilot" if sql_pilot else "jabuti-local-scripted-pilot"),
        "spec": {"namespace": namespace, "activities": [predict, evaluate]},
    }


def build_benchmark_dag(
    tasks: List[Any],
    prediction_image: str,
    evaluation_image: str,
    sql_config_path: str,
    model: str,
    provider: str = "groq",
    base_url: Optional[str] = None,
    namespace: str = "escience-jabuti",
    cpu_limit: str = "1",
    memory_limit: str = "512Mi",
    eval_memory_limit: str = "1Gi",
    max_steps: int = 20,
    wall_seconds: int = 600,
    statement_timeout_ms: int = 30000,
    workflow_name: Optional[str] = None,
    psql_timeout_s: Optional[int] = None,
    temperature: Any = UNSET,
    top_p: Any = UNSET,
    max_tokens: Any = UNSET,
    max_tokens_param: Any = UNSET,
) -> Dict[str, Any]:
    """Build a parallel fan-out/fan-in benchmark DAG with separate prediction and evaluation images."""
    if not tasks:
        raise ValueError("tasks must be non-empty")
    if not prediction_image or not evaluation_image or prediction_image == evaluation_image:
        raise ValueError("benchmark DAG requires distinct --prediction-image and --evaluation-image")
    if any(any(c.isspace() for c in img) for img in (prediction_image, evaluation_image)):
        raise ValueError("image references may not contain whitespace")
    if (
        not sql_config_path
        or not isinstance(sql_config_path, str)
        or not os.path.isabs(sql_config_path)
        or any(ord(c) < 32 for c in sql_config_path)
    ):
        raise ValueError("sql_config_path must be an absolute path without control characters")
    if not isinstance(model, str) or not model.strip() or any(ord(c) < 32 for c in model):
        raise ValueError("model must be a non-empty string without control characters")
    if provider not in ALLOWED_BENCHMARK_PROVIDERS:
        raise ValueError(
            f"unsupported provider '{provider}'; expected one of {sorted(ALLOWED_BENCHMARK_PROVIDERS)}"
        )
    if base_url is not None and (
        not isinstance(base_url, str) or not base_url.strip() or any(ord(c) < 32 for c in base_url)
    ):
        raise ValueError("base_url must be a non-empty string without control characters")
    if max_steps <= 0 or wall_seconds <= 0 or statement_timeout_ms <= 0:
        raise ValueError("max_steps, wall_seconds, and statement_timeout_ms must be positive")
    if psql_timeout_s is not None and (isinstance(psql_timeout_s, bool) or psql_timeout_s <= 0):
        raise ValueError("psql_timeout_s must be positive")
    resolved_temp = parse_optional_temperature(temperature) if temperature is not UNSET else UNSET
    resolved_top_p = parse_optional_top_p(top_p) if top_p is not UNSET else UNSET
    resolved_max_tokens = parse_optional_max_tokens(max_tokens) if max_tokens is not UNSET else UNSET
    resolved_max_tokens_param = (
        validate_max_tokens_param(max_tokens_param) if max_tokens_param is not UNSET else UNSET
    )

    task_ids: List[str] = []
    seen_ids = set()
    for task in tasks:
        tid = str(task.get("instance_id") or task.get("id")) if isinstance(task, dict) else str(task)
        if not tid or any(c.isspace() or ord(c) < 32 for c in tid) or "," in tid:
            raise ValueError(f"invalid task_id '{tid}'")
        if tid in seen_ids:
            raise ValueError(f"duplicate task_id '{tid}'")
        seen_ids.add(tid)
        task_ids.append(tid)

    activities: List[Dict[str, Any]] = []
    for tid in task_ids:
        cmd_parts = [
            "python", "-u", "-m", "akoflow.benchmark_task",
            "--task_id", tid,
            "--model", model,
            "--provider", provider,
        ]
        if base_url is not None:
            cmd_parts.extend(["--base_url", base_url])
        cmd_parts.extend([
            "--max_steps", str(int(max_steps)),
            "--wall_seconds", str(int(wall_seconds)),
            "--statement_timeout_ms", str(int(statement_timeout_ms)),
        ])
        if psql_timeout_s is not None:
            cmd_parts.extend(["--psql_timeout_s", str(int(psql_timeout_s))])
        if temperature is not UNSET:
            cmd_parts.extend(["--temperature", format_cli_optional_value(resolved_temp)])
        if top_p is not UNSET:
            cmd_parts.extend(["--top_p", format_cli_optional_value(resolved_top_p)])
        if max_tokens is not UNSET:
            cmd_parts.extend(["--max_tokens", format_cli_optional_value(resolved_max_tokens)])
        if max_tokens_param is not UNSET and resolved_max_tokens_param != DEFAULT_MAX_TOKENS_PARAM:
            cmd_parts.extend(["--max_tokens_param", resolved_max_tokens_param])
        activities.append({
            "name": f"predict-{tid}",
            "image": prediction_image,
            "cpuLimit": str(cpu_limit),
            "memoryLimit": str(memory_limit),
            "expectedOutputs": [f"handoff/{tid}/receipt.json"],
            "run": f"JABUTI_SQL_CONFIG={shlex.quote(sql_config_path)} {shlex.join(cmd_parts)}",
        })

    activities.append({
        "name": "evaluate",
        "image": evaluation_image,
        "dependsOn": [f"predict-{tid}" for tid in task_ids],
        "cpuLimit": "1",
        "memoryLimit": str(eval_memory_limit),
        "run": f"python -u -m akoflow.evaluate_benchmark_dag --expected_tasks {','.join(task_ids)}",
        "expectedOutputs": [
            "retained/evaluation_report.json",
            *[f"retained/{tid}/receipt.json" for tid in task_ids],
        ],
    })

    return {
        "name": workflow_name or f"jabuti-benchmark-{sanitize_model_name(model)}",
        "spec": {"namespace": namespace, "activities": activities},
    }


def _yaml_scalar(value: str, force_quote: bool = False) -> str:
    """Formats a scalar string safely for YAML 1.2 serialization."""
    s = str(value)
    needs_quotes = (
        force_quote
        or s == ""
        or s.isdigit()
        or s.lower() in {"true", "false", "null", "yes", "no", "on", "off", "~"}
        or any(ch in s for ch in [":", "#", "{", "}", "[", "]", ",", "&", "*", "?", "|", ">", "'", '"', "%", "@", "`"])
        or s != s.strip()
    )
    if needs_quotes:
        escaped = (
            s.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t")
        )
        return f'"{escaped}"'
    return s


def dump_workflow_yaml(workflow: Dict[str, Any]) -> str:
    """
    Serializes the AkôFlow workflow dictionary into a clean, deterministic
    YAML 1.2 document. Explicitly quotes resource limit strings (e.g. "1", "2Gi")
    so strict YAML/JSON decoders preserve string types.
    """
    spec = workflow["spec"]
    lines: List[str] = [
        f"name: {_yaml_scalar(workflow['name'])}",
        "spec:",
        f"  namespace: {_yaml_scalar(spec['namespace'])}",
    ]
    if "image" in spec:
        lines.append(f"  image: {_yaml_scalar(spec['image'])}")
    lines.append("  activities:")

    for activity in spec["activities"]:
        lines.append(f"    - name: {_yaml_scalar(activity['name'])}")
        if "dependsOn" in activity and activity["dependsOn"]:
            deps = activity["dependsOn"]
            if len(deps) == 1:
                lines.append(f"      dependsOn: [{_yaml_scalar(deps[0])}]")
            else:
                lines.append("      dependsOn:")
                for dep in deps:
                    lines.append(f"        - {_yaml_scalar(dep)}")
        if "cpuLimit" in activity:
            lines.append(
                f"      cpuLimit: {_yaml_scalar(activity['cpuLimit'], force_quote=True)}"
            )
        if "memoryLimit" in activity:
            lines.append(
                f"      memoryLimit: {_yaml_scalar(activity['memoryLimit'], force_quote=True)}"
            )
        if "image" in activity:
            lines.append(f"      image: {_yaml_scalar(activity['image'])}")
        if "expectedOutputs" in activity:
            lines.append("      expectedOutputs:")
            lines.extend(f"        - {_yaml_scalar(name)}" for name in activity["expectedOutputs"])
        if "run" in activity:
            lines.append(f"      run: {_yaml_scalar(activity['run'])}")

    return "\n".join(lines) + "\n"


def generate_workflow_file(
    model: str = "qwen2.5-coder:32b",
    instances: str = "all",
    output_yaml: str = DEFAULT_OUTPUT_YAML,
    jabuti_jsonl: str = "examples/jabuti.jsonl",
    namespace: str = "escience-jabuti",
    image: str = "spider-agent-runner:latest",
    cpu_limit: str = "1",
    memory_limit: str = "2Gi",
    shared_output_root: str = "/shared/output",
) -> Dict[str, Any]:
    """
    Loads tasks from `jabuti.jsonl`, filters by `instances`, builds the AkôFlow
    workflow definition, and writes the YAML file to `output_yaml`.
    """
    all_tasks = load_jabuti_tasks(jabuti_jsonl)
    selected_tasks = filter_tasks(all_tasks, instances)

    workflow = build_workflow_dict(
        tasks=selected_tasks,
        model=model,
        namespace=namespace,
        image=image,
        cpu_limit=cpu_limit,
        memory_limit=memory_limit,
        shared_output_root=shared_output_root,
    )

    write_workflow_yaml(workflow, output_yaml)
    return workflow


def write_workflow_yaml(workflow, output_yaml):
    yaml_content = dump_workflow_yaml(workflow)
    output_path = os.path.abspath(output_yaml)
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(yaml_content)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate an AkôFlow workflow YAML specification for the JABUTI-SQL benchmark."
    )
    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help="Target LLM model name (default: qwen2.5-coder:32b).",
    )
    parser.add_argument(
        "--instances",
        type=str,
        default=None,
        help="Filter subset of instances (e.g. '0,1,2' for smoke test or 'all' for full suite).",
    )
    parser.add_argument(
        "--output_yaml",
        type=str,
        default=None,
        help="Destination path for generated AkôFlow YAML file.",
    )
    parser.add_argument(
        "--jabuti_jsonl",
        type=str,
        default=None,
        help="Path to examples/jabuti.jsonl (default: examples/jabuti.jsonl).",
    )
    parser.add_argument(
        "--namespace",
        type=str,
        default="escience-jabuti",
        help="AkôFlow workflow namespace (default: escience-jabuti).",
    )
    parser.add_argument(
        "--image",
        type=str,
        default=None,
        help="Base container image for runner activities (default: spider-agent-runner:latest).",
    )
    parser.add_argument(
        "--cpu_limit",
        type=str,
        default="1",
        help="CPU limit per task activity (default: '1').",
    )
    parser.add_argument(
        "--memory_limit",
        type=str,
        default=None,
        help="Memory limit per task activity (default: '2Gi', or '512Mi' with --benchmark-dag).",
    )
    pilots = parser.add_mutually_exclusive_group()
    pilots.add_argument("--local-sql-pilot", action="store_true", help="Generate the SELECT-only fixture pilot.")
    pilots.add_argument("--local-real-task", action="store_true", help="Generate the one real JABUTI parity task.")
    pilots.add_argument("--benchmark-dag", action="store_true", help="Generate the parallel multi-task benchmark DAG.")
    parser.add_argument("--sql-config-path", help="Runtime path of the trusted SQL connection settings.")
    pilots.add_argument("--local-pilot", action="store_true", help="Generate the single scripted local pilot.")
    parser.add_argument("--prediction-image", help="Local pilot or benchmark prediction image, built without gold.")
    parser.add_argument("--evaluation-image", help="Local pilot or benchmark evaluator image with gold.")
    parser.add_argument("--provider", type=str, default=None, help="LLM provider for --benchmark-dag (default: groq).")
    parser.add_argument("--base-url", type=str, default=None, help="Optional base URL for --benchmark-dag provider.")
    parser.add_argument("--max-steps", type=int, default=None, help="Max ReAct steps per task for --benchmark-dag (default: 20).")
    parser.add_argument("--wall-seconds", type=int, default=None, help="Per-task wall-clock timeout in seconds for --benchmark-dag (default: 600).")
    parser.add_argument("--statement-timeout-ms", type=int, default=None, help="PostgreSQL statement_timeout in ms for --benchmark-dag (default: 30000).")
    parser.add_argument("--psql-timeout-s", type=int, default=None, help="Subprocess timeout in seconds for psql queries in --benchmark-dag (default: 45).")
    parser.add_argument("--workflow-name", type=str, default=None, help="Custom workflow name for --benchmark-dag.")
    parser.add_argument(
        "--temperature",
        type=str,
        default=None,
        help="Sampling temperature in [0.0, 2.0], or 'none' to omit from API request (--benchmark-dag only; default: 0.5).",
    )
    parser.add_argument(
        "--top-p",
        type=str,
        default=None,
        help="Nucleus sampling top_p in (0.0, 1.0], or 'none' to omit from API request (--benchmark-dag only; default: 0.9).",
    )
    parser.add_argument(
        "--max-tokens",
        type=str,
        default=None,
        help="Max output tokens (>= 1), or 'none' to omit from API request (--benchmark-dag only; default: 2500).",
    )
    parser.add_argument(
        "--max-tokens-param",
        type=str,
        choices=sorted(VALID_MAX_TOKENS_PARAMS),
        default=None,
        help="JSON field name for output token limit (--benchmark-dag only; default: max_tokens).",
    )
    parser.add_argument(
        "--model-config",
        type=str,
        default=None,
        help="Optional YAML/JSON model decoding config file (--benchmark-dag only; CLI flags override file values).",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    try:
        benchmark_only_flags = (
            args.provider,
            args.base_url,
            args.max_steps,
            args.wall_seconds,
            args.statement_timeout_ms,
            args.psql_timeout_s,
            args.workflow_name,
            args.temperature,
            args.top_p,
            args.max_tokens,
            args.max_tokens_param,
            args.model_config,
        )
        if not args.benchmark_dag and any(v is not None for v in benchmark_only_flags):
            raise ValueError(
                "--provider, --base-url, --max-steps, --wall-seconds, "
                "--statement-timeout-ms, --psql-timeout-s, --workflow-name, "
                "--temperature, --top-p, --max-tokens, --max-tokens-param, "
                "and --model-config require --benchmark-dag"
            )
        if args.sql_config_path is not None and not (
            args.local_sql_pilot or args.local_real_task or args.benchmark_dag
        ):
            raise ValueError("--sql-config-path requires --local-sql-pilot, --local-real-task, or --benchmark-dag")
        if args.benchmark_dag:
            if args.image is not None:
                raise ValueError("--image cannot be used with --benchmark-dag; specify --prediction-image and --evaluation-image")
            all_tasks = load_jabuti_tasks("examples/jabuti.jsonl" if args.jabuti_jsonl is None else args.jabuti_jsonl)
            selected_tasks = filter_tasks(all_tasks, "all" if args.instances is None else args.instances)
            provider = "groq" if args.provider is None else args.provider
            decoding_kwargs: Dict[str, Any] = {}
            if any(
                v is not None
                for v in (
                    args.temperature,
                    args.top_p,
                    args.max_tokens,
                    args.max_tokens_param,
                    args.model_config,
                )
            ):
                resolved_decoding, decoding_sources = resolve_decoding_config(
                    provider=provider,
                    model=args.model or "",
                    cli_temperature=UNSET if args.temperature is None else args.temperature,
                    cli_top_p=UNSET if args.top_p is None else args.top_p,
                    cli_max_tokens=UNSET if args.max_tokens is None else args.max_tokens,
                    cli_max_tokens_param=UNSET if args.max_tokens_param is None else args.max_tokens_param,
                    config_path=args.model_config,
                )
                decoding_kwargs = {
                    "temperature": (
                        resolved_decoding.temperature
                        if decoding_sources["temperature"] != "default"
                        else UNSET
                    ),
                    "top_p": (
                        resolved_decoding.top_p
                        if decoding_sources["top_p"] != "default"
                        else UNSET
                    ),
                    "max_tokens": (
                        resolved_decoding.max_tokens
                        if decoding_sources["max_tokens"] != "default"
                        else UNSET
                    ),
                    "max_tokens_param": (
                        resolved_decoding.max_tokens_param
                        if decoding_sources["max_tokens_param"] != "default"
                        else UNSET
                    ),
                }
            workflow = build_benchmark_dag(
                tasks=selected_tasks,
                prediction_image=args.prediction_image,
                evaluation_image=args.evaluation_image,
                sql_config_path=args.sql_config_path,
                model=args.model,
                provider=provider,
                base_url=args.base_url,
                namespace=args.namespace,
                cpu_limit=args.cpu_limit,
                memory_limit="512Mi" if args.memory_limit is None else args.memory_limit,
                max_steps=20 if args.max_steps is None else args.max_steps,
                wall_seconds=600 if args.wall_seconds is None else args.wall_seconds,
                statement_timeout_ms=30000 if args.statement_timeout_ms is None else args.statement_timeout_ms,
                workflow_name=args.workflow_name,
                psql_timeout_s=args.psql_timeout_s,
                **decoding_kwargs,
            )
            output = args.output_yaml or os.path.join(SCRIPT_DIR, "workflow_benchmark_dag.yaml")
            write_workflow_yaml(workflow, output)
            task_count = len(selected_tasks)
        elif args.local_pilot or args.local_sql_pilot or args.local_real_task:
            if any(value is not None for value in (args.instances, args.model, args.jabuti_jsonl, args.image)):
                raise ValueError("the scripted pilot fixes its task, model, inputs and image roles")
            memory_limit = "2Gi" if args.memory_limit is None else args.memory_limit
            workflow = build_local_pilot(args.prediction_image, args.evaluation_image, args.namespace,
                                         args.cpu_limit, memory_limit, sql_pilot=args.local_sql_pilot,
                                         sql_config_path=args.sql_config_path, real_task=args.local_real_task)
            filename = "workflow_local_sql_pilot.yaml" if args.local_sql_pilot else "workflow_local_pilot.yaml"
            if args.local_real_task:
                filename = "workflow_local_real_task.yaml"
            output = args.output_yaml or os.path.join(SCRIPT_DIR, filename)
            write_workflow_yaml(workflow, output)
            task_count = 1
        else:
            if args.prediction_image is not None or args.evaluation_image is not None:
                raise ValueError("--prediction-image and --evaluation-image require --local-pilot")
            output = args.output_yaml or DEFAULT_OUTPUT_YAML
            workflow = generate_workflow_file(
                model="qwen2.5-coder:32b" if args.model is None else args.model,
                instances="all" if args.instances is None else args.instances,
                output_yaml=output,
                jabuti_jsonl="examples/jabuti.jsonl" if args.jabuti_jsonl is None else args.jabuti_jsonl,
                namespace=args.namespace,
                image="spider-agent-runner:latest" if args.image is None else args.image,
                cpu_limit=args.cpu_limit,
                memory_limit="2Gi" if args.memory_limit is None else args.memory_limit,
            )
            task_count = len(workflow["spec"]["activities"]) - 2
    except Exception as exc:
        print(f"ERROR: Failed to generate AkôFlow workflow YAML: {exc}", file=sys.stderr)
        return 1

    total_activities = len(workflow["spec"]["activities"])
    print(
        f"Generated AkôFlow workflow '{workflow['name']}' "
        f"({task_count} task activities, {total_activities} total activities) -> {output}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

