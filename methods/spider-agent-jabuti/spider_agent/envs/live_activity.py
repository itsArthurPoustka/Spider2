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
    def __init__(self):
        super().__init__()
        self.sql_history = []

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
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(
                [sys.executable, "-I", str(launcher)], input=json.dumps(command[2]).encode(),
                stdout=output, stderr=subprocess.STDOUT, env={"JABUTI_SQL_CONFIG": os.environ["JABUTI_SQL_CONFIG"]},
                timeout=15, check=False,
            )
            output.seek(0)
            observation = output.read(128 * 1024)
        self.sql_history.append(dict(record, exit_code=result.returncode))
        return result.returncode, observation


class LiveActivityEnvironment(ActivityEnvironment):
    def __init__(self, task_config, task_source_dir):
        super().__init__(task_config, task_source_dir, real_task=True)
        from spider_agent.controllers.python import PythonController
        self.shell = LiveShell()
        self.controller = PythonController(self.shell, self.work_dir, mnt_dir=self.mnt_dir)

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
