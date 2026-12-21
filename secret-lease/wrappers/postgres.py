#!/usr/bin/env python3
"""Pinned Postgres connector for `secret-lease run`.

Receives the database credential from the secret-lease daemon via environment
variable (either a full DATABASE_URL or PGPASSWORD paired with wrapper_config),
never via argv, and invokes `psql -X --no-psqlrc -v ON_ERROR_STOP=1`.

Modes (from SECRET_LEASE_MODE):
  ro (default): sets PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=..."
                and blocks psql backslash escapes and read-write override statements.
  rw:           allows writes (requires the human to start the lease with --rw),
                still blocking psql backslash escapes (`\\!`, `\\o`, `\\i`, etc.).

Usage via secret-lease:
  secret-lease run <pg-profile> -- --sql "SELECT now()"
  secret-lease run <pg-profile> -- --csv --sql "SELECT id, email FROM users LIMIT 5"
  secret-lease run <pg-profile> -- --json --sql "SELECT id, email FROM users LIMIT 5"
  secret-lease run <pg-profile> -- --file /path/to/query.sql
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any

DEFAULT_PSQL_CANDIDATES = (
    "/opt/homebrew/bin/psql",
    "/usr/local/bin/psql",
    "/usr/bin/psql",
)

# Defense-in-depth patterns blocked in read-only mode (real enforcement is a read-only DB role).
RO_FORBIDDEN_RE = re.compile(
    r"\b(?:"
    r"set\s+(?:local\s+|session\s+)?(?:default_transaction_read_only|transaction\s+read\s+write|session\s+characteristics)"
    r"|pg_terminate_backend"
    r"|pg_cancel_backend"
    r"|copy\b[^;]*\b(?:to|from)\s+program"
    r")\b",
    re.IGNORECASE | re.DOTALL,
)

# Always block COPY ... TO/FROM PROGRAM (OS command execution on DB server / client).
COPY_PROGRAM_RE = re.compile(
    r"\bcopy\b[^;]*\b(?:to|from)\s+program\b",
    re.IGNORECASE | re.DOTALL,
)


def strip_leading_sql_comments(sql: str) -> str:
    """Strip leading whitespace, `--` line comments, and `/* ... */` block comments."""
    s = sql
    while True:
        s = s.lstrip()
        if s.startswith("--"):
            nl = s.find("\n")
            s = "" if nl == -1 else s[nl + 1 :]
            continue
        if s.startswith("/*"):
            end = s.find("*/", 2)
            if end == -1:
                return ""
            s = s[end + 2 :]
            continue
        return s


def validate_sql(sql: str, *, mode: str) -> str:
    """Validate SQL before sending it to psql -c. Raises ValueError on disallowed input."""
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("SQL query is empty.")
    if "\x00" in sql:
        raise ValueError("SQL query contains NUL bytes.")
    # psql -c executes internal backslash commands (like \! sh) if the first non-whitespace char is \.
    if sql.lstrip().startswith("\\") or strip_leading_sql_comments(sql).startswith("\\"):
        raise ValueError("psql backslash meta-commands (such as \\! or \\i) are not allowed.")
    if COPY_PROGRAM_RE.search(sql):
        raise ValueError("COPY ... TO/FROM PROGRAM is not allowed.")
    if mode != "rw":
        m = RO_FORBIDDEN_RE.search(sql)
        if m:
            raise ValueError(
                f"Statement '{m.group(0)}' is blocked on a read-only lease. "
                "Start the lease with --rw if writes or admin actions are required."
            )
    return sql


def resolve_psql_bin(cfg: dict[str, Any]) -> str:
    custom = cfg.get("psql_bin")
    if custom is not None:
        if not isinstance(custom, str) or not os.path.isabs(custom) or not os.access(custom, os.X_OK):
            raise ValueError(f"configured psql_bin is not an executable absolute path: {custom!r}")
        return custom
    for cand in DEFAULT_PSQL_CANDIDATES:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    raise ValueError("psql binary not found; set wrapper_config.psql_bin in profiles.json.")


def _parse_dsn_into_pg_env(dsn: str) -> dict[str, str]:
    parsed = urllib.parse.urlsplit(dsn)
    if parsed.scheme not in ("postgres", "postgresql"):
        raise ValueError("DATABASE_URL secret must use postgres:// or postgresql:// scheme.")
    pg: dict[str, str] = {}
    if parsed.hostname:
        pg["PGHOST"] = parsed.hostname
    if parsed.port:
        pg["PGPORT"] = str(parsed.port)
    if parsed.username is not None:
        pg["PGUSER"] = urllib.parse.unquote(parsed.username)
    if parsed.password is not None:
        pg["PGPASSWORD"] = urllib.parse.unquote(parsed.password)
    dbname = parsed.path.lstrip("/")
    if dbname:
        pg["PGDATABASE"] = urllib.parse.unquote(dbname)
    q = urllib.parse.parse_qs(parsed.query)
    if q.get("sslmode"):
        pg["PGSSLMODE"] = q["sslmode"][-1]
    return pg


def build_psql_env(
    base_env: dict[str, str],
    cfg: dict[str, Any],
    *,
    mode: str,
    timeout_ms: int,
) -> dict[str, str]:
    """Build a clean psql environment passing credentials only via PG* env vars (never argv)."""
    env = {
        k: v
        for k, v in base_env.items()
        if k
        not in {
            "PGSERVICE",
            "PGSERVICEFILE",
            "PGPASSFILE",
            "PSQLRC",
            "PGOPTIONS",
            "DATABASE_URL",
            "PGPASSWORD",
            "SECRET_LEASE_SECRET",
        }
    }

    secret_env = str(cfg.get("secret_env") or "").strip()
    dsn_mode = str(cfg.get("dsn_mode") or "").strip().lower()

    raw_secret = ""
    if secret_env and base_env.get(secret_env):
        raw_secret = base_env[secret_env]
    elif base_env.get("DATABASE_URL"):
        raw_secret = base_env["DATABASE_URL"]
        if not dsn_mode:
            dsn_mode = "url"
    elif base_env.get("PGPASSWORD"):
        raw_secret = base_env["PGPASSWORD"]
        if not dsn_mode:
            dsn_mode = "password"
    elif base_env.get("SECRET_LEASE_SECRET"):
        raw_secret = base_env["SECRET_LEASE_SECRET"]

    if not raw_secret:
        raise ValueError("No database credential found in wrapper environment.")

    if dsn_mode == "url" or (not dsn_mode and raw_secret.startswith(("postgres://", "postgresql://"))):
        env.update(_parse_dsn_into_pg_env(raw_secret))
    else:
        env["PGPASSWORD"] = raw_secret

    # Apply wrapper_config connection defaults (only when not already parsed from URL or explicitly overriding).
    for cfg_key, pg_key in (
        ("host", "PGHOST"),
        ("port", "PGPORT"),
        ("dbname", "PGDATABASE"),
        ("user", "PGUSER"),
        ("sslmode", "PGSSLMODE"),
    ):
        val = cfg.get(cfg_key)
        if val is not None and str(val).strip():
            env[pg_key] = str(val).strip()

    env.setdefault("PGSSLMODE", "require")
    if "PGHOST" not in env or "PGUSER" not in env:
        raise ValueError("Postgres wrapper requires host and user (via wrapper_config or DATABASE_URL).")

    opts = [f"-c statement_timeout={timeout_ms}"]
    if mode != "rw":
        opts.insert(0, "-c default_transaction_read_only=on")
    env["PGOPTIONS"] = " ".join(opts)
    return env


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="postgres-wrapper",
        description="Run read-only or write-enabled SQL queries through secret-lease.",
    )
    src = p.add_mutually_exclusive_group()
    src.add_argument("--sql", help="SQL query string to run")
    src.add_argument("--file", help="path to a .sql file to read and run")
    fmt = p.add_mutually_exclusive_group()
    fmt.add_argument("--csv", action="store_true", help="output CSV")
    fmt.add_argument("--json", action="store_true", help="output JSON array of row objects")
    fmt.add_argument("-t", "--tuples-only", action="store_true", help="unaligned tuples-only output")
    p.add_argument("--timeout-ms", type=int, help="statement_timeout in milliseconds")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    mode = (os.environ.get("SECRET_LEASE_MODE") or "ro").strip().lower()
    raw_cfg = os.environ.get("SECRET_LEASE_CONFIG_JSON") or "{}"
    try:
        cfg = json.loads(raw_cfg)
        if not isinstance(cfg, dict):
            raise ValueError("SECRET_LEASE_CONFIG_JSON must be a JSON object")
    except ValueError as exc:
        print(f"postgres-wrapper: invalid config: {exc}", file=sys.stderr)
        return 2

    if args.sql is not None:
        sql = args.sql
    elif args.file is not None:
        try:
            sql = Path(args.file).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"postgres-wrapper: cannot read '{args.file}': {exc}", file=sys.stderr)
            return 2
    elif not sys.stdin.isatty():
        sql = sys.stdin.read()
    else:
        print("postgres-wrapper: pass --sql, --file, or pipe SQL on stdin", file=sys.stderr)
        return 2

    max_timeout_ms = int(cfg.get("statement_timeout_ms") or (30000 if mode != "rw" else 120000))
    timeout_ms = max_timeout_ms
    if args.timeout_ms is not None:
        if args.timeout_ms <= 0 or args.timeout_ms > max_timeout_ms:
            print(f"postgres-wrapper: --timeout-ms must be between 1 and {max_timeout_ms}", file=sys.stderr)
            return 2
        timeout_ms = args.timeout_ms

    try:
        clean_sql = validate_sql(sql, mode=mode)
        psql_bin = resolve_psql_bin(cfg)
        pg_env = build_psql_env(dict(os.environ), cfg, mode=mode, timeout_ms=timeout_ms)
    except ValueError as exc:
        print(f"postgres-wrapper: {exc}", file=sys.stderr)
        return 2

    cmd = [psql_bin, "-X", "--no-psqlrc", "-v", "ON_ERROR_STOP=1"]
    if args.csv or args.json:
        cmd.append("--csv")
    elif args.tuples_only:
        cmd.extend(["-A", "-t"])
    cmd.extend(["-c", clean_sql])

    proc = subprocess.run(cmd, env=pg_env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        if proc.stdout:
            sys.stdout.write(proc.stdout)
        if proc.stderr:
            sys.stderr.write(proc.stderr)
        return proc.returncode

    if args.json:
        reader = csv.DictReader(io.StringIO(proc.stdout))
        rows = list(reader)
        sys.stdout.write(json.dumps(rows, indent=2) + "\n")
    else:
        sys.stdout.write(proc.stdout)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
