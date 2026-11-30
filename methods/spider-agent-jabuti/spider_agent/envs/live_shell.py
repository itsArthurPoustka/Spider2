"""Run one independently parsed, destination-pinned psql command for the local smoke test."""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shlex
import sys


def parse_psql(command):
    """Return a fixed-destination argv. Shell metacharacters never reach a shell here."""
    tokens = shlex.split(command)
    if not tokens or tokens[0] != "psql":
        raise ValueError("expected a single psql invocation")
    args, statement, output, requested = [], None, None, None
    it = iter(tokens[1:])

    def argument():
        value = next(it, None)
        if value is None:
            raise ValueError("missing psql argument")
        return value

    for token in it:
        if token in ("-c", "--command") and statement is None:
            statement = argument().strip().removesuffix(";").strip()
        elif token == "-U" and requested is None:
            requested = argument()
            if requested not in ("postgres", "pilot_reader"):
                raise ValueError("unexpected requested role")
        elif token == "-d":
            if argument() != "jabuti_sql":
                raise ValueError("only jabuti_sql is available")
        elif token in ("-A", "-t", "-At", "-tA", "--csv", "-q"):
            args.append(token)
        elif token == "-F":
            separator = argument()
            if separator not in (",", "|", "\t"):
                raise ValueError("unsupported column separator")
            args.extend([token, separator])
        elif token in (">", "-o") and output is None:
            output = argument().removeprefix("/workspace/")
            if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,100}\.csv", output):
                raise ValueError("output must be a workspace CSV filename")
        elif token not in ("jabuti_sql", "-X", "-w"):
            raise ValueError("unsupported psql option or shell operator")
    if not statement:
        raise ValueError("use psql -c with a single query")
    meta = re.fullmatch(r"\\(?:dt|d|dn)\+?(?:\s+(?:public\.)?[A-Za-z_][A-Za-z0-9_]*)?", statement)
    if not meta:
        if (";" in statement or "\\" in statement or "--" in statement or "/*" in statement
                or not re.match(r"^(SELECT\b|WITH\b|COPY\s*\(\s*(?:SELECT|WITH)\b)", statement, re.I)
                or re.search(r"\b(?:PROGRAM|INSERT|DELETE|UPDATE|TRUNCATE|MERGE|SET_CONFIG)\b", statement, re.I)):
            raise ValueError("use a single read-only SELECT, WITH or COPY query")
        if statement.upper().startswith("COPY") and not re.search(r"\)\s+TO\s+STDOUT\b", statement, re.I):
            raise ValueError("COPY must use TO STDOUT")
    argv = ["psql", "-X", "-w", "-v", "ON_ERROR_STOP=1", "-P", "pager=off",
            "-U", "pilot_reader", "-d", "jabuti_sql", *args, "-q", "-c", "BEGIN READ ONLY", "-c", statement]
    return argv, output, {"requested_login": requested, "effective_login": "pilot_reader",
                          "sql_sha256": hashlib.sha256(statement.encode()).hexdigest(), "output": output}


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from spider_agent.envs.pilot_shell import TOOL_ROOT, TOOL_UID, connection_env, restrict_syscalls

    argv, output, _ = parse_psql(json.load(sys.stdin))
    child_env = connection_env()
    child_env.update(PATH="/bin", HOME="/workspace", LANG="C")
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "no_new_privs")
    restrict_syscalls(fixed_query=True)
    os.chroot(TOOL_ROOT)
    os.chdir("/")
    os.setgroups([])
    os.setgid(TOOL_UID)
    os.setuid(TOOL_UID)
    os.chdir("/workspace")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (1024 * 1024, 1024 * 1024))
    if output:
        # Trial-private answer files can be corrected on a later agent step.
        # The parent validates all entries after execution. No hard-link syscall
        # is exposed in the task's tool image.
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        import stat
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != TOOL_UID:
            raise ValueError("not a private answer file")
        os.ftruncate(fd, 0)
        os.dup2(fd, 1)
        os.close(fd)
    os.execve("/bin/psql", argv, child_env)


if __name__ == "__main__":
    main()
