"""An isolated task environment for one local, unscored PostgreSQL smoke test."""
import json
import os
import re
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile

from spider_agent.envs.activity import ActivityEnvironment, ActivityShell
from spider_agent.envs.live_shell import parse_psql


class LiveShell(ActivityShell):
    def __init__(self, *, psql_timeout_s=15, statement_timeout_ms=5000):
        super().__init__()
        self.sql_history = []
        self.psql_timeout_s = psql_timeout_s
        self.statement_timeout_ms = statement_timeout_ms

    def exec_run(self, command, workdir):
        if (self.closed or command[:2] != ["bash", "-c"] or len(command) != 3
                or not command[2].lstrip().startswith("psql")):
            return super().exec_run(command, workdir)
        if workdir != "/workspace":
            return 1, b"SQL is available in /workspace only."
        try:
            _, _, record = parse_psql(command[2])
        except ValueError as exc:
            return 1, str(exc).encode()
        launcher = Path(__file__).with_name("live_shell.py")
        launch_env = {
            "JABUTI_SQL_CONFIG": os.environ["JABUTI_SQL_CONFIG"],
            "JABUTI_STATEMENT_TIMEOUT_MS": str(self.statement_timeout_ms),
        }
        with tempfile.TemporaryFile() as output:
            try:
                result = subprocess.run(
                    [sys.executable, "-I", str(launcher)], input=json.dumps(command[2]).encode(),
                    stdout=output, stderr=subprocess.STDOUT, env=launch_env,
                    timeout=self.psql_timeout_s, check=False,
                )
            except subprocess.TimeoutExpired:
                self.sql_history.append(dict(record, exit_code=124))
                return 124, f"SQL command timed out after {self.psql_timeout_s}s.".encode()
            output.seek(0)
            observation = output.read(128 * 1024)
        self.sql_history.append(dict(record, exit_code=result.returncode))
        return result.returncode, observation


class LiveActivityEnvironment(ActivityEnvironment):
    def __init__(self, task_config, task_source_dir, *, psql_timeout_s=15,
                 statement_timeout_ms=5000, allow_any_task=False):
        if not allow_any_task and task_config.get("instance_id") != "local_jabuti_016":
            raise ValueError("LiveActivityEnvironment requires allow_any_task=True for non-pilot tasks")
        self.allow_any_task = allow_any_task
        super().__init__(task_config, task_source_dir, real_task=True)
        from spider_agent.controllers.python import PythonController
        self.shell = LiveShell(psql_timeout_s=psql_timeout_s,
                               statement_timeout_ms=statement_timeout_ms)
        self.controller = PythonController(self.shell, self.work_dir, mnt_dir=self.mnt_dir)

    def check_benchmark_snapshot(self, snapshot):
        from akoflow.benchmark_task import check_benchmark_snapshot

        launcher = Path(__file__).with_name("pilot_shell.py")
        launch_env = {
            "JABUTI_SQL_CONFIG": os.environ["JABUTI_SQL_CONFIG"],
            "JABUTI_STATEMENT_TIMEOUT_MS": str(self.shell.statement_timeout_ms),
        }
        result = subprocess.run(
            [sys.executable, "-I", str(launcher), "--benchmark-snapshot"],
            stdin=subprocess.DEVNULL, capture_output=True,
            timeout=self.shell.psql_timeout_s, check=True, env=launch_env,
        )
        check_benchmark_snapshot(result.stdout, snapshot)

    def step(self, action):
        from spider_agent.agent.action import CreateFile, EditFile
        if isinstance(action, (CreateFile, EditFile)):
            name = (action.filepath or "").removeprefix("/workspace/")
            if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,100}", name):
                return "Use a plain filename in /workspace.", False
            if name in self.init_files_hash or name in {"ddl.sql", "README.md", "dicionario_dados_Jabuti.pdf"}:
                return "Task input resources are read-only.", False
            predicate = "! -e" if isinstance(action, CreateFile) else "-f"
            code = f"[[ {predicate} {name} ]] && printf '%s' {shlex.quote(action.code)} > {name}"
            status, error = self.shell.exec_run(["bash", "-c", code], "/workspace")
            if status:
                return error.decode(errors="replace") or "File action precondition failed.", False
            return f"File {name} written successfully.", False
        return super().step(action)
