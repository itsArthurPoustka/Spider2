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


CSV_OUTPUT_RE = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,100}\.csv")
DOLLAR_QUOTE_RE = re.compile(r"\$[A-Za-z_0-9]*\$")
FORBIDDEN_SQL_RE = re.compile(
    r"\b(?:PROGRAM|INSERT|DELETE|UPDATE|TRUNCATE|MERGE|SET_CONFIG|ALTER|DROP|CREATE|GRANT|REVOKE|SET)\b",
    re.I,
)
ALLOWED_COPY_OPTIONS = frozenset({
    "CSV",
    "CSV HEADER",
    "CSV, HEADER",
    "CSV, HEADER TRUE",
    "FORMAT CSV",
    "FORMAT CSV, HEADER",
    "FORMAT CSV, HEADER TRUE",
    "FORMAT 'CSV'",
    "FORMAT 'CSV', HEADER",
    "FORMAT 'CSV', HEADER TRUE",
})


def _strip_sql_line_comments(sql):
    """Strip `-- ...` SQL line comments outside quoted literals/identifiers and reject dollar-quoting."""
    out = []
    in_single = False
    in_double = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if in_single:
            out.append(ch)
            if ch == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
        elif in_double:
            out.append(ch)
            if ch == '"':
                if i + 1 < n and sql[i + 1] == '"':
                    out.append('"')
                    i += 2
                    continue
                in_double = False
            i += 1
        else:
            if ch == "'":
                in_single = True
                out.append(ch)
                i += 1
            elif ch == '"':
                in_double = True
                out.append(ch)
                i += 1
            elif ch == "-" and i + 1 < n and sql[i + 1] == "-":
                i += 2
                while i < n and sql[i] != "\n":
                    i += 1
            elif ch == "$" and DOLLAR_QUOTE_RE.match(sql, i):
                raise ValueError("dollar-quoted strings are not allowed")
            else:
                out.append(ch)
                i += 1
    if in_single or in_double:
        raise ValueError("unclosed SQL string literal or quoted identifier")
    return "".join(out)


def _mask_sql_literals_and_identifiers(sql):
    """Replace '...' string literals and "..." identifiers with empty quotes for keyword scanning."""
    out = []
    in_single = False
    in_double = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
                out.append("'")
            i += 1
        elif in_double:
            if ch == '"':
                if i + 1 < n and sql[i + 1] == '"':
                    i += 2
                    continue
                in_double = False
                out.append('"')
            i += 1
        else:
            out.append(ch)
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            i += 1
    if in_single or in_double:
        raise ValueError("unclosed SQL string literal or quoted identifier")
    return "".join(out)


def _find_matching_paren(sql, open_idx):
    """Find matching ')' for '(' at open_idx, respecting '...' and "..." quoting."""
    depth = 0
    in_single = False
    in_double = False
    i = open_idx
    n = len(sql)
    while i < n:
        ch = sql[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
        elif in_double:
            if ch == '"':
                if i + 1 < n and sql[i + 1] == '"':
                    i += 2
                    continue
                in_double = False
        else:
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return i
        i += 1
    raise ValueError("unbalanced parentheses in SQL")


def _validate_output_filename(raw_path):
    name = raw_path.removeprefix("/workspace/")
    if not CSV_OUTPUT_RE.fullmatch(name):
        raise ValueError("output must be a workspace CSV filename")
    return name


def _validate_readonly_query(statement, *, allow_copy=False):
    if not statement:
        raise ValueError("use a single read-only SELECT, WITH or COPY query")
    masked = _mask_sql_literals_and_identifiers(statement)
    start_pattern = r"^(SELECT\b|WITH\b|COPY\s*\(\s*(?:SELECT|WITH)\b)" if allow_copy else r"^(SELECT\b|WITH\b)"
    if (";" in masked or "\\" in statement or "/*" in statement
            or DOLLAR_QUOTE_RE.search(masked)
            or not re.match(start_pattern, statement, re.I)
            or FORBIDDEN_SQL_RE.search(masked)):
        raise ValueError("use a single read-only SELECT, WITH or COPY query")
    if allow_copy and statement.upper().startswith("COPY"):
        open_idx = statement.find("(")
        if open_idx < 0:
            raise ValueError("COPY must wrap a parenthesized SELECT or WITH query")
        close_idx = _find_matching_paren(statement, open_idx)
        inner_query = statement[open_idx + 1:close_idx].strip().removesuffix(";").strip()
        _validate_readonly_query(inner_query, allow_copy=False)
        masked_tail = _mask_sql_literals_and_identifiers(statement[close_idx + 1:])
        if not re.match(r"^\s*TO\s+STDOUT\b", masked_tail, re.I):
            raise ValueError("COPY must use TO STDOUT")


def _parse_backslash_copy(statement, existing_output):
    match = re.match(r"^\\copy\b(.*)$", statement, re.I | re.S)
    if not match:
        return None
    if existing_output is not None:
        raise ValueError("cannot combine \\copy output file with redirection")
    rest = match.group(1).lstrip()
    if not rest.startswith("("):
        raise ValueError("\\copy requires a parenthesized SELECT or WITH query")
    close_idx = _find_matching_paren(rest, 0)
    inner_query = rest[1:close_idx].strip().removesuffix(";").strip()
    _validate_readonly_query(inner_query, allow_copy=False)
    tail = rest[close_idx + 1:].strip()
    to_match = re.match(r"^TO\s+(.+)$", tail, re.I | re.S)
    if not to_match:
        raise ValueError("\\copy only supports TO <workspace_csv_file>")
    after_to = to_match.group(1).lstrip()
    if after_to.startswith("'"):
        target_match = re.match(r"^'([^'\s]+)'(.*)$", after_to, re.S)
    else:
        target_match = re.match(r"^(\S+)(.*)$", after_to, re.S)
    if not target_match:
        raise ValueError("output must be a workspace CSV filename")
    target = _validate_output_filename(target_match.group(1))
    opts = target_match.group(2).strip()
    opts = re.sub(r"^WITH\s+", "", opts, flags=re.I).strip()
    if opts.startswith("(") and opts.endswith(")"):
        opts = opts[1:-1].strip()
    normalized_opts = re.sub(r"\s*,\s*", ", ", re.sub(r"\s+", " ", opts).upper())
    if normalized_opts not in ALLOWED_COPY_OPTIONS:
        raise ValueError("unsupported \\copy CSV options")
    return f"COPY ({inner_query}) TO STDOUT WITH CSV HEADER", target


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
            statement = argument()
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
            output = _validate_output_filename(argument())
        elif token not in ("jabuti_sql", "-X", "-w"):
            raise ValueError("unsupported psql option or shell operator")
    if statement is None:
        raise ValueError("use psql -c with a single query")
    statement = _strip_sql_line_comments(statement).strip().removesuffix(";").strip()
    if not statement:
        raise ValueError("use psql -c with a single query")
    meta = re.fullmatch(r"\\(?:dt|d|dn)\+?(?:\s+(?:public\.)?[A-Za-z_][A-Za-z0-9_]*)?", statement)
    if not meta:
        parsed_copy = _parse_backslash_copy(statement, output)
        if parsed_copy is not None:
            statement, output = parsed_copy
        else:
            _validate_readonly_query(statement, allow_copy=True)
    argv = ["psql", "-X", "-w", "-v", "ON_ERROR_STOP=1", "-P", "pager=off",
            "-U", "pilot_reader", "-d", "jabuti_sql", *args, "-q", "-c", "BEGIN READ ONLY", "-c", statement]
    return argv, output, {"requested_login": requested, "effective_login": "pilot_reader",
                          "sql_sha256": hashlib.sha256(statement.encode()).hexdigest(), "output": output}


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from spider_agent.envs.pilot_shell import TOOL_ROOT, TOOL_UID, connection_env, restrict_syscalls

    argv, output, _ = parse_psql(json.load(sys.stdin))
    child_env = connection_env(os.environ.get("JABUTI_STATEMENT_TIMEOUT_MS"))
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
