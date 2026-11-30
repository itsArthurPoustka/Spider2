"""Spider environment for the one-task, offline AkôFlow parity pilot."""
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

from spider_agent.agent.action import Bash, Terminate
from spider_agent.controllers.python import PythonController
from spider_agent.envs.pilot_shell import TOOL_ROOT, TOOL_UID
from spider_agent.envs.spider_agent import Spider_Agent_Env


class ActivityShell:
    """Supply the exec_run operation used by Spider's Bash controller."""
    def __init__(self, *, sql_pilot=False, real_task=False):
        self.closed = False
        self.sql_pilot = sql_pilot
        self.real_task = real_task
        self.sql_completed = False

    def exec_run(self, command, workdir):
        if self.closed or command[:2] != ["bash", "-c"] or len(command) != 3:
            raise RuntimeError("Invalid offline shell invocation")
        launcher = Path(__file__).with_name("pilot_shell.py")
        argv = [sys.executable, "-I", str(launcher), workdir, command[2]]
        launch_env = {}
        fixed_query = False
        if self.sql_pilot:
            from akoflow.sql_contract import REAL_COMMAND, SQL_COMMAND
            fixed_query = command[2] == (REAL_COMMAND if self.real_task else SQL_COMMAND)
        if fixed_query:
            if self.sql_completed or workdir != "/workspace":
                raise ValueError("SQL fixture requires one query from the initial tool directory")
            argv = [sys.executable, "-I", str(launcher), "--real-query" if self.real_task else "--fixed-query"]
            launch_env["JABUTI_SQL_CONFIG"] = os.environ["JABUTI_SQL_CONFIG"]
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                env=launch_env, timeout=30, check=False,
            )
            output.seek(0)
            observation = output.read(128 * 1024)
            if fixed_query:
                if result.returncode:
                    raise RuntimeError(f"Fixed SQL query failed (exit {result.returncode}): {observation!r}")
                self.sql_completed = True
            return result.returncode, observation


class ActivityEnvironment(Spider_Agent_Env):
    """Use the engine-managed container and preserve Spider's action dispatch."""

    def __init__(self, task_config, task_source_dir, *, sql_pilot=False, real_task=False):
        self.task_config = task_config
        self.mnt_dir = str(Path(TOOL_ROOT) / "workspace")
        self.work_dir = "/workspace"
        self.post_process_func = []
        self.shell = ActivityShell(sql_pilot=sql_pilot, real_task=real_task)
        scratch = Path(self.mnt_dir)
        if os.getuid() != 0 or not scratch.is_dir() or any(scratch.iterdir()):
            raise RuntimeError("Pilot needs a fresh tool root inside its dedicated image")
        source = Path(task_source_dir)
        allowed = {"README.md"}
        if real_task:
            from akoflow.sql_contract import REAL_RESOURCES
            allowed = REAL_RESOURCES
        if {item.name for item in source.iterdir()} != allowed:
            raise ValueError("Unexpected pilot resource inventory")
        for item in source.iterdir():
            if item.name not in allowed or item.is_symlink() or not item.is_file():
                raise ValueError(f"Unexpected pilot input: {item.name}")
            shutil.copyfile(item, scratch / item.name)
        if not (scratch / "README.md").is_file():
            raise ValueError("Missing pilot task README")
        os.chown(scratch, TOOL_UID, TOOL_UID)
        # PythonController normally discovers the tool root from Docker inspect.
        self.controller = PythonController(self.shell, self.work_dir, mnt_dir=self.mnt_dir)
        self.init_files_hash = self._get_env_files_hash()
        with tempfile.NamedTemporaryFile() as witness:
            # An actual controller-owned file, the task source, and the engine
            # workspace must all disappear in the shell's filesystem view.
            paths = (witness.name, str(source.resolve()), str(Path.cwd()),
                     "/app", "/proc/1/environ", "/var/run/docker.sock")
            probe = " && ".join(f"[[ ! -e {shlex.quote(p)} ]]" for p in paths)
            status, output = self.shell.exec_run(
                ["bash", "-c", f"[[ $EUID == {TOOL_UID} ]] && {probe}"], "/workspace")
            if status:
                raise RuntimeError(f"Tool isolation preflight failed: {output!r}")

    def check_real_snapshot(self, snapshot):
        from akoflow.real_task import check_snapshot

        launcher = Path(__file__).with_name("pilot_shell.py")
        result = subprocess.run(
            [sys.executable, "-I", str(launcher), "--real-snapshot"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=True,
            env={"JABUTI_SQL_CONFIG": os.environ["JABUTI_SQL_CONFIG"]},
        )
        check_snapshot(result.stdout, snapshot)

    def step(self, action):
        if not isinstance(action, (Bash, Terminate)):
            raise ValueError("The offline pilot accepts Bash and Terminate only")
        return super().step(action)

    def post_process(self):
        if self.shell.sql_pilot and not self.shell.sql_completed:
            raise RuntimeError("No successful fixed SQL invocation in this attempt")
        for item in Path(self.mnt_dir).iterdir():
            if item.is_symlink() or not item.is_file() or item.stat().st_nlink != 1:
                raise ValueError(f"Invalid pilot workspace entry: {item.name}")
        return super().post_process()

    def close(self):
        self.shell.closed = True
