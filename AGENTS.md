# AGENTS.md

## Project context

This repository integrates the JABUTI-SQL benchmark and Spider Agent with the AkôFlow scientific workflow engine.

This is an academic research project. Scientific validity, reproducibility and architectural correctness take precedence over rapid implementation.

## Architectural invariants

- Preserve original benchmark execution and evaluation semantics.
- Maintain isolation between benchmark tasks.
- Prevent access to gold answers during prediction.
- Ensure unique execution, task and retry identities.
- Preserve provenance, telemetry and artifact integrity.
- Distinguish benchmark failures from infrastructure failures.
- Support macOS Apple Silicon and remote Linux environments.
- Avoid hardcoded host-specific paths and network addresses.

## Engineering rules

- Inspect source code before proposing changes.
- Reproduce defects before attempting fixes.
- Prefer native AkôFlow functionality over redundant infrastructure.
- Do not introduce architectural abstractions without justification.
- Do not silently change experimental parameters.
- Do not conceal failures or weaken tests.
- Do not use privileged containers or unrestricted Docker socket access as default solutions.
- Never delete existing experimental results.

## Multi-agent coordination

- Delegate independent investigations to subagents.
- Use read-only exploration during architectural investigation.
- Assign explicit file ownership during implementation.
- Use isolated Git worktrees for independent changes.
- Do not allow concurrent modifications to the same execution contract.
- Require independent review of architectural changes.

## Testing policy

Execute tests in increasing order of complexity:

1. Unit tests.
2. Infrastructure diagnostics.
3. Deterministic mock-agent execution.
4. Concurrent task execution.
5. Failure injection.
6. Workflow integration.
7. Real-model smoke tests.
8. Full benchmark execution.

Do not execute the complete benchmark without approval.

## Evidence requirements

Every investigation or implementation report must include:

- Files and source-code references.
- Commands executed.
- Observed results.
- Confirmed findings versus hypotheses.
- Remaining blockers.
- Regression risks.
- Acceptance criteria.

## Approval boundaries

Obtain explicit approval before:

- Major architectural changes.
- Remote infrastructure modifications.
- Dependency installation affecting shared environments.
- Database mutations.
- Git pushes and deployments.
- Destructive operations.

## Completion criteria

A task is not complete merely because code was modified.

Completion requires observed acceptance-test results and documentation of unresolved limitations.