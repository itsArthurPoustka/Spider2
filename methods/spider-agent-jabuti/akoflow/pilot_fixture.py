"""Deterministic responses for the local parity test. No provider calls or gold reads."""


def scripted_provider(payload, *, task_id=None):
    history = sum(message["role"] == "assistant" for message in payload["messages"])
    if payload["model"] in ("fixture:sql", "fixture:sql-cohort", "fixture:sql-real"):
        from akoflow.sql_contract import REAL_COMMAND, REAL_MODEL, SQL_COMMAND
        command = REAL_COMMAND if payload["model"] == REAL_MODEL else SQL_COMMAND
        action = command.replace('"', '\\"')
        subject = "the municipality counts" if payload["model"] == REAL_MODEL else "the fixture inventory"
        calculation = f'Thought: Query {subject}.\nAction: Bash(code="{action}")'
    else:
        calculation = """Thought: Read the inputs and write the selected answer.
Action: Bash(code="read -r a b < README.md && printf 'value\\n%d\\n' $((a * b)) > chosen.csv")"""
    responses = (
        """Thought: Save the provisional table.
Action: Bash(code="printf 'value\\n0\\n' > result.csv")""",
        calculation,
        """Thought: Submit the computed file.
Action: Terminate(output="chosen.csv")""",
    )
    if task_id is not None:
        # Make the otherwise identical SQL result distinguishable by producer.
        marker = rf"""Thought: Mark this synthetic task's result.
Action: Bash(code="printf 'jabuti_fixture,pilot_reader,{task_id},0\n' >> chosen.csv")"""
        responses = (*responses[:-1], marker, responses[-1])
    if history >= len(responses):
        raise RuntimeError("Unexpected extra model request in scripted pilot")
    return True, responses[history]
