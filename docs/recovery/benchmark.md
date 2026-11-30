# Benchmark execution and equivalence

Investigation C, 26 November 2026. The reference for execution is the repository's JABUTI adaptation of the Spider batch runner, its submission extractor and its scorer. The separate JABUTI checkout supplies questions, reference SQL, DDL, dictionary and a PostgreSQL archive. Its tracked files contain no executable scorer. Spider2-Lite's generic evaluator can honor per-instance order settings. The JABUTI adaptation always ignores order. Substituting that generic evaluator would change the experiment. [Batch runner](../../methods/spider-agent-jabuti/run.py#L142) · [Submission extractor](../../methods/spider-agent-jabuti/get_jabuti_submission_data.py#L128) · [Adapted scoring](../../methods/spider-agent-jabuti/evaluate_jabuti.py#L278) · [Spider2-Lite evaluation](../../spider2-lite/evaluation_suite/evaluate.py#L84)

## Inputs and selection

The local JABUTI revision was `c373a15e8783307f0695143c0d9e1388eba7234c`. A read-only JSON and file-digest comparison found 69 unique, ordered IDs, matching Portuguese questions and reference SQL, 23 three-person groups, and 30 simple, 21 medium and 18 hard tasks. All source parent IDs were null. Setup infers groups by integer division of the numeric ID by three. Each staged task directory contained the README, DDL and dictionary PDF. All 69 DDLs and PDFs matched their respective source files. Group 8 (024–026) contains two distinct SQL texts after whitespace normalization and two byte-distinct reference CSVs. The adapter scored 024 and 025 equivalent in both directions on the available CSVs. That result is specific to those artifacts. [Preparation](../../methods/spider-agent-jabuti/setup_jabuti.py#L106) · [Task documentation](../../methods/spider-agent-jabuti/examples/local_jabuti_000/README.md)

| Current local input | SHA-256 |
| --- | --- |
| Source `questoes/benchmark.json` | `54c54465590b6b53d8f50a5e8c26641190b8a1f90814fa7ea2a188845402a1f2` |
| Adapted `examples/jabuti.jsonl` (contains reference SQL) | `ace532b106b7edf614d611806e6d2af2f93728db89ddc301107aa8a00f3039d1` |
| `JABUTI-SQL/jabuti_sql.dump`, 1,186,816,484 bytes, PostgreSQL custom v1.15-0 | `ccc3324edd811fe2ae3062387759ee005947f2729cbd1009177392922e8f877b` |
| Adapted `evaluate_jabuti.py` | `1cdabb65f45a8fa0f54bdf64462938a40dc35756148e986c8e5654b4934b4c39` |

The digest identifies archive bytes. It cannot establish the live restore mode or which snapshot produced an existing gold CSV. The loader defaults to 14 tables of data and makes the stock table opt-in. The older adaptation report at Spider2 HEAD describes a truncated *plain SQL* dump. Applying its missing-table conclusions to the current custom archive would require new evidence. The loader's default clean path drops the public schema. Inspecting its source sufficed here. [Loader inputs](../../methods/spider-agent-jabuti/jabuti_db/load_dump.py#L81) · [Restore options](../../methods/spider-agent-jabuti/jabuti_db/load_dump.py#L300) · [Gold generation skips existing files](../../methods/spider-agent-jabuti/evaluate_jabuti.py#L202)

Batch `-i 0-3` selects IDs 000–002. Generator `--instances 0-3` selects 000–003. A custom `--jabuti_jsonl` changes the generator's selection source, but its task commands omit that path and its evaluation command points to the default JSONL. The scoreable cohort must follow the recorded list of IDs and input digests. [Batch selection](../../methods/spider-agent-jabuti/run.py#L166) · [Generator selection](../../methods/spider-agent-jabuti/akoflow/generate_akoflow_workflow.py#L132) · [Generated commands](../../methods/spider-agent-jabuti/akoflow/generate_akoflow_workflow.py#L231)

## Agent-visible contract

| Preserve in a parity trial | Runtime mechanism that can change after parity |
| --- | --- |
| Exact Portuguese instruction, system prompt, allowed action descriptions, initial observation, parser, retries, stopping conditions, history trimming and optional planning | Batch loop or one engine invocation per task |
| Effective provider, resolved model/version, request messages, temperature, top-p, output-token limit, effective stop behavior, step and memory budgets | Service address, credential delivery and controller placement |
| Bash, Python and psql binaries and versions, per-action working directory and state, command output and error formatting, file creation/edit behavior, 200-second action timeout, 40,000-character observation boundary | Docker SDK transport, image name and mount implementation |
| Same schema, data, materialized views, locale/encoding and read-visible role behavior, same scoped task resources and output bytes | DB location, read-only replica or dedicated instance with equivalent query behavior |
| Selected answer form, batch submission rules, numeric tolerance, column matching and per-persona/difficulty/group accounting | Artifact delivery and evaluator placement |

The runner defaults include `gpt-4o`, provider `ollama`, temperature 0.5, top-p 0.9, 2,500 tokens, 20 steps, memory 25 and planning disabled. The generated workflow explicitly selects `qwen2.5-coder:32b` by default. Both runners parse a stop-token argument without forwarding it to the agent constructor. Preserve actual request payloads. The PostgreSQL prompt teaches commands explicitly naming the `postgres` user and describes the DB as local. A changed environment variable alone cannot establish a restricted DB identity for these commands. [Batch parameters](../../methods/spider-agent-jabuti/run.py#L142) · [Atomic parameters](../../methods/spider-agent-jabuti/run_single_task.py#L215) · [Prompt](../../methods/spider-agent-jabuti/spider_agent/agent/prompts.py#L223) · [Loop](../../methods/spider-agent-jabuti/spider_agent/agent/agents.py#L277) · [Environment](../../methods/spider-agent-jabuti/spider_agent/envs/spider_agent.py#L207) · [Command controller](../../methods/spider-agent-jabuti/spider_agent/controllers/python.py#L80)

## Observed diagnostics

| Command or invocation | Observation |
| --- | --- |
| `git -C JABUTI-SQL rev-parse HEAD`, `git -C JABUTI-SQL ls-files`, `file JABUTI-SQL/jabuti_sql.dump`, `shasum -a 256` on the four inputs above, `python3 -B` with `json`, `pathlib` and `hashlib` | Dataset counts, resource matches, file type and fingerprints above. |
| `diff -u methods/spider-agent-lite/run.py methods/spider-agent-jabuti/run.py`, `nl -ba` on the linked sources | Both adapted entry points construct the same PromptAgent and Spider environment. Their result handling differs. |
| Repository virtualenv Python `-B`, temporary working directory. Invoke `run.test(run.config())` and `run_single_task.execute_single_task(parse_arguments())` for the same synthetic PostgreSQL task. Replace the environment with a fixture and LLM with scripted Bash-export then Terminate. Capture requests, trajectory and bytes. | Equal requests, equal trajectory, gold sentinel absent, identical CSV bytes `n\n42\n`, both task statuses 0. A second script terminated with `result.csv` without writing it. Batch recorded exit 1 and no file. Atomic recorded exit 0 and wrote `output\r\nresult.csv\r\n`. These are outcomes of the mocked execution paths. [Batch classification](../../methods/spider-agent-jabuti/run.py#L334) · [Atomic normalization and classification](../../methods/spider-agent-jabuti/run_single_task.py#L725) |
| `spider-env/bin/python -B methods/spider-agent-jabuti/evaluate_jabuti.py --result_dir "$fixture/pred" --gold_dir "$fixture/gold" --jabuti_jsonl "$fixture/tasks.jsonl"`. Three selected IDs share a parent. Only 000 contains a prediction. Its metrics declare exit 2 and unfinished. Gold rows are (1,A),(2,B), prediction rows (1,B),(2,A). | Reproduced by C and independently by the coordinator. CLI exit 0, correct 1, total 1, fully correct groups 1/1. Discovery omitted two selected tasks, classification was never consulted, and sorting/matching each column separately accepted shuffled row associations. [Comparator](../../methods/spider-agent-jabuti/evaluate_jabuti.py#L118) · [Group calculation](../../methods/spider-agent-jabuti/evaluate_jabuti.py#L371) · [Discovery](../../methods/spider-agent-jabuti/evaluate_jabuti.py#L514) |

An independent fixture exercised batch execution **and** its submission extractor before applying the same evaluator to both paths. The mock agent wrote a provisional `result.csv`, wrote `final-choice.csv`, and explicitly returned the latter. The batch submission scored **1**. The atomic runner returned exit 0, kept the provisional CSV and scored **0**. This isolates an answer-selection difference even when both files exist. [Batch selection](../../methods/spider-agent-jabuti/get_jabuti_submission_data.py#L128) · [Atomic selection](../../methods/spider-agent-jabuti/run_single_task.py#L729)

The historical extractor supports literal answers as a separate answer type. A purported file, an actual file and a literal need distinguishable evidence even when a compatibility score is also required. The existing scorer permits independent column matches, extra prediction columns and NULL/zero equivalences under its normalization. Preserve the historical adapter score under its version and document its interpretation. A row-aware comparator would be a separately named metric with its own validation. [Extraction](../../methods/spider-agent-jabuti/get_jabuti_submission_data.py#L143) · [Comparison](../../methods/spider-agent-jabuti/evaluate_jabuti.py#L84)

**Limits and acceptance.** The scripted replay exercised Python control flow. Actual Docker tool behavior, remote Linux equivalence, DB snapshot identity and a real model remain open. Before comparison, replay scripts covering a successful export, genuine scalar, absent file, parser failure, repeated action and exhausted budget through both real tool transports. Compare request content, action/observation sequence, terminal classification, artifact bytes and legacy-scoring behavior. Require a committed roster with complete per-ID statuses, explicit incomplete groups and a separate infrastructure disposition. The absence of the sentinel in one mocked prompt leaves filesystem and DB isolation to the infrastructure tests.

## Reproduce the denominator error

Run from the repository root. The command writes only a synthetic fixture inside a temporary directory. On the inspected revision it prints exit 0, correct 1, total 1 and fully correct groups 1.

```sh
spider-env/bin/python -B - <<'PY'
import json
import subprocess
import sys
import tempfile
from pathlib import Path

scorer = Path("methods/spider-agent-jabuti/evaluate_jabuti.py").resolve()
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    pred = root / "pred"
    gold = root / "gold"
    ids = [f"local_jabuti_{i:03}" for i in range(3)]
    task = pred / ids[0]
    task.mkdir(parents=True)
    gold.mkdir()
    roster = root / "roster.jsonl"
    roster.write_text("".join(json.dumps(dict(instance_id=i, parent_id=0,
                          persona=i, difficulty="simple")) + "\n" for i in ids))
    for instance in ids:
        (gold / f"{instance}.csv").write_text("x,y\n1,A\n2,B\n")
    (task / "result.csv").write_text("x,y\n1,B\n2,A\n")
    (task / "metrics.json").write_text('{"exit_code":2,"done":false}')
    result = subprocess.run([sys.executable, "-B", str(scorer), "--result_dir", str(pred),
                             "--gold_dir", str(gold), "--jabuti_jsonl", str(roster)],
                            cwd=root, stdout=subprocess.PIPE, text=True)
    print("exit", result.returncode)
    metrics = json.loads((pred / "evaluation_report.json").read_text())["metrics"]
    print(metrics["overall"], "fully correct groups", metrics["per_parent_group"]["fully_correct"])
PY
```
