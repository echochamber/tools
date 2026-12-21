#!/usr/bin/env python3
"""Unit tests for wrappers/postgres.py using a stub psql binary."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

WRAPPER = Path(__file__).resolve().parent / "postgres.py"


class PostgresWrapperTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.stub_psql = self.root / "stub_psql"
        self.stub_psql.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "if '--csv' in sys.argv:\n"
            "    print('id,name')\n"
            "    print('1,alice')\n"
            "    print('2,bob')\n"
            "else:\n"
            "    dump = {\n"
            "        'argv': sys.argv[1:],\n"
            "        'PGHOST': os.environ.get('PGHOST'),\n"
            "        'PGPORT': os.environ.get('PGPORT'),\n"
            "        'PGDATABASE': os.environ.get('PGDATABASE'),\n"
            "        'PGUSER': os.environ.get('PGUSER'),\n"
            "        'PGPASSWORD': os.environ.get('PGPASSWORD'),\n"
            "        'PGSSLMODE': os.environ.get('PGSSLMODE'),\n"
            "        'PGOPTIONS': os.environ.get('PGOPTIONS'),\n"
            "        'PSQLRC': os.environ.get('PSQLRC'),\n"
            "    }\n"
            "    print(json.dumps(dump))\n",
            encoding="utf-8",
        )
        self.stub_psql.chmod(0o755)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run(
        self,
        args: list[str],
        *,
        mode: str = "ro",
        cfg: dict | None = None,
        extra_env: dict[str, str] | None = None,
        stdin: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        base_cfg = {
            "psql_bin": str(self.stub_psql),
            "host": "db.example.internal",
            "port": 5432,
            "dbname": "appdb",
            "user": "readonly_user",
        }
        if cfg:
            base_cfg.update(cfg)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "SECRET_LEASE_MODE": mode,
            "SECRET_LEASE_CONFIG_JSON": json.dumps(base_cfg),
            "PGPASSWORD": "super-secret-db-password",
            "PSQLRC": "/tmp/should-be-stripped",
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(WRAPPER), *args],
            input=stdin,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_ro_sets_read_only_pgoptions_and_strips_psqlrc(self) -> None:
        proc = self._run(["--sql", "SELECT 1"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertIn("default_transaction_read_only=on", data["PGOPTIONS"])
        self.assertIn("statement_timeout=30000", data["PGOPTIONS"])
        self.assertEqual(data["PGHOST"], "db.example.internal")
        self.assertEqual(data["PGPASSWORD"], "super-secret-db-password")
        self.assertEqual(data["PGSSLMODE"], "require")
        self.assertIsNone(data["PSQLRC"])
        self.assertIn("-X", data["argv"])
        self.assertIn("--no-psqlrc", data["argv"])

    def test_database_url_parsed_into_pg_env_not_argv(self) -> None:
        dsn = "postgres://admin_u:p%40ssword@pg.host:6543/mydb?sslmode=verify-full"
        proc = self._run(
            ["--sql", "SELECT 1"],
            cfg={"host": "", "user": "", "dbname": "", "port": ""},
            extra_env={"PGPASSWORD": "", "DATABASE_URL": dsn},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["PGHOST"], "pg.host")
        self.assertEqual(data["PGPORT"], "6543")
        self.assertEqual(data["PGDATABASE"], "mydb")
        self.assertEqual(data["PGUSER"], "admin_u")
        self.assertEqual(data["PGPASSWORD"], "p@ssword")
        self.assertEqual(data["PGSSLMODE"], "verify-full")
        self.assertNotIn("p@ssword", " ".join(data["argv"]))

    def test_json_output_converts_csv_rows(self) -> None:
        proc = self._run(["--json", "--sql", "SELECT id, name FROM users"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = json.loads(proc.stdout)
        self.assertEqual(rows, [{"id": "1", "name": "alice"}, {"id": "2", "name": "bob"}])

    def test_blocks_psql_backslash_escapes_even_in_rw_mode(self) -> None:
        for bad in ("\\! env", "  \\i /etc/passwd", "/* comment */ \\! id", "COPY t TO PROGRAM 'id'"):
            proc = self._run(["--sql", bad], mode="rw")
            self.assertNotEqual(proc.returncode, 0, bad)

    def test_blocks_ro_override_statements_and_allows_rw_mode(self) -> None:
        for bad in (
            "SET default_transaction_read_only = off; DROP TABLE x;",
            "SET TRANSACTION READ WRITE; DELETE FROM x;",
            "SELECT pg_terminate_backend(123);",
        ):
            proc = self._run(["--sql", bad], mode="ro")
            self.assertNotEqual(proc.returncode, 0, bad)
            self.assertIn("read-only lease", proc.stderr)

        proc_rw = self._run(["--sql", "SELECT pg_terminate_backend(123);"], mode="rw")
        self.assertEqual(proc_rw.returncode, 0, proc_rw.stderr)
        data = json.loads(proc_rw.stdout)
        self.assertNotIn("default_transaction_read_only=on", data["PGOPTIONS"])


if __name__ == "__main__":
    unittest.main()
