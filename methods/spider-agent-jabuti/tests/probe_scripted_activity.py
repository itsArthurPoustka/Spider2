"""Run on stdin inside a fresh pilot prediction container to check the tool boundary."""
import os
from pathlib import Path
import shlex
import sys
import tempfile

sys.path.insert(0, "/app")
from spider_agent.envs.activity import ActivityEnvironment


def main():
    assert not Path("/app/pilot-gold").exists()
    assert not Path("/app/evaluation/gold").exists()
    assert not Path("/var/run/docker.sock").exists()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        current = root / "runs/probe/predict"
        current.mkdir(parents=True)
        os.chdir(current)
        markers = (current / "private-receipt", current.parent / "sibling/result.csv",
                   root / "evaluator/gold.csv", root / "runs/earlier-attempt/result.csv")
        for marker in markers:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("synthetic-marker")
        os.environ["PILOT_CREDENTIAL_SENTINEL"] = "fixture-secret"
        from akoflow.sql_contract import REAL_COMMAND, REAL_TASK, SQL_COMMAND

        real = sys.argv[1:] == ["--real-task"]
        sql_pilot = real or sys.argv[1:] == ["--sql-pilot"]
        task = REAL_TASK if real else "local_jabuti_000"
        if real:
            assert {path.name for path in Path("/app/pilot-input").iterdir()} == {
                REAL_TASK, "tasks.jsonl", "bundle.json"
            }
            assert "gold_sql" not in Path("/app/pilot-input/tasks.jsonl").read_text()
        environment = ActivityEnvironment({"type": "PostgreSQL"}, f"/app/pilot-input/{task}",
                                          sql_pilot=sql_pilot, real_task=real)
        try:
            def shell(command):
                return environment.shell.exec_run(["bash", "-c", command], "/workspace")

            for marker in markers:
                path = shlex.quote(str(marker))
                status, output = shell(f"[[ ! -r {path} && ! -w {path} ]]")
                assert status == 0, (marker, output)
            status, output = shell(
                "[[ $EUID == 62037 && -z ${PILOT_CREDENTIAL_SENTINEL+x} "
                "&& ! -e /proc/1/environ && -r README.md ]]")
            assert status == 0, output
            if real:
                status, output = shell("[[ -r ddl.sql && -r dicionario_dados_Jabuti.pdf ]]")
                assert status == 0, output
            status, output = shell("exec 3<>/dev/tcp/127.0.0.1/1")
            assert status != 0 and b"Operation not permitted" in output, (status, output)
            if sql_pilot:
                command = REAL_COMMAND if real else SQL_COMMAND
                # Both edits must go through ordinary, socket-denied Bash.
                for edit in (command.replace("psql ", "psql -h 127.0.0.1 -p 1 ", 1),
                             command.replace("SELECT ", "SELECT DISTINCT ", 1)):
                    status, output = shell(edit)
                    assert status != 0 and b"Operation not permitted" in output, (status, output)
                    assert not environment.shell.sql_completed
        finally:
            environment.close()
            os.chdir("/")
    print("PASS: approved input visible; evaluator, sibling and controller markers, credentials and socket access isolated")


if __name__ == "__main__":
    main()
