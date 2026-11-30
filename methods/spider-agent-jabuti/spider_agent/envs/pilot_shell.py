"""Launch one offline fixture command in the pilot image's private tool filesystem."""
import ctypes
import errno
import json
import os
from pathlib import Path
import resource
import socket
import stat
import sys

TOOL_ROOT = "/opt/jabuti-tool"
TOOL_UID = 62037


def restrict_syscalls(*, fixed_query=False):
    # libseccomp resolves native architecture syscall numbers and checks the ABI.
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint,
    ]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    allow = 0x7fff0000  # SCMP_ACT_ALLOW
    deny = 0x00050000 | errno.EPERM  # SCMP_ACT_ERRNO
    policy = lib.seccomp_init(allow)
    if not policy:
        raise RuntimeError("Could not initialize offline shell policy")
    try:
        # A single shell process cannot leave a writer running after collection.
        denied = [b"socketpair", b"io_uring_setup", b"clone", b"clone3", b"vfork",
                  b"fork", b"ptrace", b"process_vm_readv", b"process_vm_writev",
                  b"pidfd_getfd", b"unshare", b"setns"]
        if not fixed_query:
            denied.append(b"socket")
        for name in denied:
            number = lib.seccomp_syscall_resolve_name(name)
            if number >= 0 and lib.seccomp_rule_add(policy, deny, number, 0) != 0:
                raise RuntimeError(f"Failed to restrict {name!r}")
        if lib.seccomp_load(policy) != 0:
            raise RuntimeError("Could not apply offline shell policy")
    finally:
        lib.seccomp_release(policy)


def connection_config():
    config_file = Path(os.environ["JABUTI_SQL_CONFIG"])
    if not config_file.is_absolute():
        raise ValueError("SQL configuration path must be absolute")
    fd = os.open(config_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as config:
        info = os.fstat(config.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o400:
            raise ValueError("Expected root-owned, 0400 SQL fixture configuration")
        values = json.load(config)
    return values


def _parse_statement_timeout_ms(statement_timeout_ms=None):
    raw = os.environ.get("JABUTI_STATEMENT_TIMEOUT_MS") if statement_timeout_ms is None else statement_timeout_ms
    if raw is None or raw == "":
        return 5000
    if isinstance(raw, bool):
        raise ValueError("statement_timeout_ms must be an integer in [1000, 120000]")
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped.isascii() or not stripped.isdecimal():
            raise ValueError("statement_timeout_ms must be an integer in [1000, 120000]")
        value = int(stripped)
    elif isinstance(raw, int):
        value = raw
    else:
        raise ValueError("statement_timeout_ms must be an integer in [1000, 120000]")
    if not 1000 <= value <= 120000:
        raise ValueError("statement_timeout_ms must be in [1000, 120000]")
    return value


def connection_env(statement_timeout_ms=None):
    values = connection_config()
    port = values["port"]
    if type(port) is not int or not 1024 <= port <= 65535 or port == 5432:
        raise ValueError("Expected the private fixture's published port")
    timeout_ms = _parse_statement_timeout_ms(statement_timeout_ms)
    # Resolve in the trusted launcher. The chroot needs no resolver config.
    address = socket.getaddrinfo(values["host"], port, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
    return {"PGHOSTADDR": address, "PGPORT": str(port), "PGPASSWORD": values["password"],
            "PGCONNECT_TIMEOUT": "5", "PGSSLMODE": "disable", "PGGSSENCMODE": "disable",
            "PGOPTIONS": f"-c default_transaction_read_only=on -c statement_timeout={timeout_ms}"}


def main(cwd, command=None):
    fixed_query = cwd in {"--fixed-query", "--real-query", "--real-snapshot", "--benchmark-snapshot"} and command is None
    export = cwd not in {"--real-snapshot", "--benchmark-snapshot"}
    child_env = {"PATH": "/bin", "HOME": "/workspace", "TMPDIR": "/tmp", "LANG": "C"}
    if fixed_query:
        # -I excludes both the caller cwd and PYTHONPATH. Load the contract only
        # from the trusted application installation, before entering the chroot.
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        if cwd == "--benchmark-snapshot":
            from akoflow.benchmark_task import BENCHMARK_SNAPSHOT_ARGS
            args = BENCHMARK_SNAPSHOT_ARGS
        else:
            from akoflow.sql_contract import PSQL_ARGS, REAL_ARGS, SNAPSHOT_ARGS
            args = {"--fixed-query": PSQL_ARGS, "--real-query": REAL_ARGS,
                    "--real-snapshot": SNAPSHOT_ARGS}[cwd]
        child_env.update(connection_env())
        cwd = "/workspace"
    # Load libraries while the trusted interpreter still has its runtime files.
    # no_new_privs persists through execve and is also required for seccomp.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_NO_NEW_PRIVS)")
    restrict_syscalls(fixed_query=fixed_query)
    os.chroot(TOOL_ROOT)
    os.chdir("/")
    os.setgroups([])
    os.setgid(TOOL_UID)
    os.setuid(TOOL_UID)
    os.chdir(cwd)
    resource.setrlimit(resource.RLIMIT_FSIZE, (1024 * 1024, 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if fixed_query and export:
        fd = os.open("chosen.csv", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.dup2(fd, 1)
        os.close(fd)
    if fixed_query:
        os.execve("/bin/psql", ["psql", *args], child_env)
    os.execve("/bin/bash", ["bash", "--noprofile", "--norc", "-c", command],
              child_env)


if __name__ == "__main__":
    main(*sys.argv[1:])
