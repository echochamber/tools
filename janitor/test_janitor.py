"""Unit tests for janitor."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import janitor

JANITOR_DIR = Path(__file__).resolve().parent
FIXED_NOW = 1_700_000_000.0
DAY = 86_400


def _touch(path: Path, age_days: float, size: int = 16, now: float = FIXED_NOW) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    mtime = now - age_days * DAY
    os.utime(path, (mtime, mtime))
    return path


def _clean_env(**overrides: str) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("JANITOR_RULES", None)
    env.pop("XDG_CONFIG_HOME", None)
    env.update(overrides)
    return env


class TestConfigResolutionAndCli(unittest.TestCase):
    def test_rules_precedence_and_no_script_dir_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            xdg_dir = root / "xdg"
            default_rules = fake_home / ".config" / "janitor" / "rules.json"
            xdg_rules = xdg_dir / "janitor" / "rules.json"
            env_rules = root / "env-rules.json"
            cli_rules = root / "cli-rules.json"

            with mock.patch.dict(os.environ, _clean_env(HOME=str(fake_home)), clear=True):
                self.assertEqual(janitor.default_rules_path(), default_rules)

            with mock.patch.dict(
                os.environ,
                _clean_env(HOME=str(fake_home), XDG_CONFIG_HOME=str(xdg_dir)),
                clear=True,
            ):
                self.assertEqual(janitor.default_rules_path(), xdg_rules)

            with mock.patch.dict(
                os.environ,
                _clean_env(
                    HOME=str(fake_home),
                    XDG_CONFIG_HOME=str(xdg_dir),
                    JANITOR_RULES=str(env_rules),
                ),
                clear=True,
            ):
                self.assertEqual(janitor.default_rules_path(), env_rules)

            # Empty HOME/.config must fail with exit 2 rather than falling back to script dir.
            app_dir = root / "app"
            app_dir.mkdir()
            (app_dir / "janitor.py").write_text(
                (JANITOR_DIR / "janitor.py").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            (app_dir / "rules.json").write_text("[]", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(app_dir / "janitor.py")],
                env=_clean_env(HOME=str(fake_home)),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("janitor:", proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)

            # XDG_CONFIG_HOME rules are picked up automatically when present.
            target_dir = root / "target"
            target_dir.mkdir()
            _touch(target_dir / "old.log", age_days=10)
            xdg_rules.parent.mkdir(parents=True)
            xdg_rules.write_text(
                json.dumps([{"name": "xdg-rule", "path": str(target_dir), "max_age_days": 5}]),
                encoding="utf-8",
            )
            proc_xdg = subprocess.run(
                [sys.executable, str(JANITOR_DIR / "janitor.py"), "--dry-run"],
                env=_clean_env(HOME=str(fake_home), XDG_CONFIG_HOME=str(xdg_dir)),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_xdg.returncode, 0)
            self.assertIn("DRY-RUN xdg-rule:", proc_xdg.stdout)

            # JANITOR_RULES overrides XDG_CONFIG_HOME.
            env_rules.write_text("[]", encoding="utf-8")
            proc_env = subprocess.run(
                [sys.executable, str(JANITOR_DIR / "janitor.py")],
                env=_clean_env(
                    HOME=str(fake_home),
                    XDG_CONFIG_HOME=str(xdg_dir),
                    JANITOR_RULES=str(env_rules),
                ),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_env.returncode, 0)
            self.assertIn("No rules configured", proc_env.stdout)

            # --rules overrides JANITOR_RULES.
            cli_rules.write_text(
                json.dumps([{"name": "cli-rule", "path": str(target_dir), "max_age_days": 5}]),
                encoding="utf-8",
            )
            proc_cli = subprocess.run(
                [sys.executable, str(JANITOR_DIR / "janitor.py"), "--rules", str(cli_rules), "--dry-run"],
                env=_clean_env(
                    HOME=str(fake_home),
                    XDG_CONFIG_HOME=str(xdg_dir),
                    JANITOR_RULES=str(env_rules),
                ),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_cli.returncode, 0)
            self.assertIn("DRY-RUN cli-rule:", proc_cli.stdout)

    def test_empty_rules_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules_file = Path(tmp) / "rules.json"
            rules_file.write_text("[]\n", encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = janitor.main(["--rules", str(rules_file)])
            self.assertEqual(rc, 0)
            self.assertIn("No rules configured", out.getvalue())
            self.assertEqual(err.getvalue(), "")

    def test_missing_or_invalid_rules_exits_two_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "missing.json"
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = janitor.main(["--rules", str(missing)])
            self.assertEqual(rc, 2)
            self.assertTrue(err.getvalue().startswith("janitor:"))
            self.assertNotIn("Traceback", err.getvalue())

            bad_json = root / "bad.json"
            bad_json.write_text("{not valid json", encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = janitor.main(["--rules", str(bad_json)])
            self.assertEqual(rc, 2)
            self.assertIn("janitor:", err.getvalue())
            self.assertNotIn("Traceback", err.getvalue())

            nan_json = root / "nan.json"
            nan_json.write_text('[{"name": "a", "path": "/tmp/a", "max_age_days": NaN}]', encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = janitor.main(["--rules", str(nan_json)])
            self.assertEqual(rc, 2)
            self.assertIn("janitor:", err.getvalue())
            self.assertNotIn("Traceback", err.getvalue())

    def test_example_rules_validates(self) -> None:
        example_path = JANITOR_DIR / "rules.example.json"
        rules = janitor.load_rules(example_path)
        self.assertEqual(len(rules), 2)
        self.assertTrue(all(r["enabled"] for r in rules))
        self.assertTrue(any(r["exclude"] for r in rules))


class TestSchemaValidation(unittest.TestCase):
    def test_valid_defaults_and_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = janitor.validate_rules([
                {
                    "name": "basic",
                    "path": tmp,
                    "max_age_days": 7,
                    "match": ["*.PNG", "*.Tmp"],
                    "exclude": ["Keep.PNG"],
                }
            ])
            self.assertEqual(rules[0]["match"], ["*.png", "*.tmp"])
            self.assertEqual(rules[0]["exclude"], ["keep.png"])
            self.assertFalse(rules[0]["recursive"])
            self.assertTrue(rules[0]["enabled"])

            defaults = janitor.validate_rules([
                {"name": "defaults", "path": tmp, "max_age_days": 1.5}
            ])
            self.assertEqual(defaults[0]["match"], ["*"])
            self.assertEqual(defaults[0]["exclude"], [])
            self.assertFalse(defaults[0]["recursive"])
            self.assertTrue(defaults[0]["enabled"])

    def test_rejects_bad_types_and_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_cases: list[object] = [
                {},
                "not-a-list",
                ["not-a-dict"],
                [{"name": "a", "path": tmp}],
                [{"name": "a", "path": tmp, "max_age_days": 5, "extra": 1}],
                [{"name": "", "path": tmp, "max_age_days": 5}],
                [{"name": "   ", "path": tmp, "max_age_days": 5}],
                [{"name": 123, "path": tmp, "max_age_days": 5}],
                [
                    {"name": "dup", "path": tmp, "max_age_days": 5},
                    {"name": "dup", "path": tmp, "max_age_days": 5},
                ],
                [{"name": "a", "path": "", "max_age_days": 5}],
                [{"name": "a", "path": "relative/path", "max_age_days": 5}],
                [{"name": "a", "path": "./relative", "max_age_days": 5}],
                [{"name": "a", "path": "~nonexistent_janitor_user_xyz/cache", "max_age_days": 5}],
                [{"name": "a", "path": f"{tmp}\0bad", "max_age_days": 5}],
                [{"name": "a", "path": tmp, "max_age_days": True}],
                [{"name": "a", "path": tmp, "max_age_days": False}],
                [{"name": "a", "path": tmp, "max_age_days": 0}],
                [{"name": "a", "path": tmp, "max_age_days": 0.5}],
                [{"name": "a", "path": tmp, "max_age_days": -1}],
                [{"name": "a", "path": tmp, "max_age_days": float("nan")}],
                [{"name": "a", "path": tmp, "max_age_days": float("inf")}],
                [{"name": "a", "path": tmp, "max_age_days": "7"}],
                [{"name": "a", "path": tmp, "max_age_days": 5, "match": "*.log"}],
                [{"name": "a", "path": tmp, "max_age_days": 5, "match": []}],
                [{"name": "a", "path": tmp, "max_age_days": 5, "match": [""]}],
                [{"name": "a", "path": tmp, "max_age_days": 5, "match": ["sub/*.log"]}],
                [{"name": "a", "path": tmp, "max_age_days": 5, "match": ["a\0b"]}],
                [{"name": "a", "path": tmp, "max_age_days": 5, "exclude": "*.lock"}],
                [{"name": "a", "path": tmp, "max_age_days": 5, "exclude": [""]}],
                [{"name": "a", "path": tmp, "max_age_days": 5, "exclude": ["dir/file"]}],
                [{"name": "a", "path": tmp, "max_age_days": 5, "exclude": ["a\0b"]}],
                [{"name": "a", "path": tmp, "max_age_days": 5, "recursive": 1}],
                [{"name": "a", "path": tmp, "max_age_days": 5, "enabled": "true"}],
                [{"name": "a", "path": tmp, "max_age_days": 5, "why": 42}],
            ]
            for payload in bad_cases:
                with self.subTest(payload=payload):
                    with self.assertRaises(ValueError):
                        janitor.validate_rules(payload)

    def test_rejects_protected_roots_and_allows_valid_subpaths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            sibling_work = Path(tmp) / "work"
            sibling_work.mkdir()

            with mock.patch.dict(os.environ, _clean_env(HOME=str(fake_home)), clear=True):
                protected = [
                    "/",
                    "//",
                    "~",
                    "~/",
                    str(fake_home),
                    str(fake_home.resolve()),
                    str(tmp),
                    "~/Library",
                    "~/Library/",
                    "/Users",
                    "/home",
                    "/Applications",
                    "/Library",
                    "/System",
                    "/System/",
                    "/System/Library",
                    "/System/Volumes",
                    "/System/Volumes/Preboot",
                    "/Volumes",
                    "/bin",
                    "/dev",
                    "/etc",
                    "/opt",
                    "/private",
                    "/private/etc",
                    "/private/var",
                    "/private/var/",
                    "/sbin",
                    "/usr",
                    "/var",
                    "/var/",
                ]
                for p in protected:
                    with self.subTest(protected=p):
                        with self.assertRaises(ValueError):
                            janitor.validate_rules([{"name": "p", "path": p, "max_age_days": 1}])

                allowed = [
                    str(sibling_work),
                    "~/Library/Logs/example-app",
                    "~/.cache/example-app/renders",
                    "/System/Volumes/Data/tmp/example-cache",
                ]
                for p in allowed:
                    with self.subTest(allowed=p):
                        rules = janitor.validate_rules([{"name": "ok", "path": p, "max_age_days": 1}])
                        self.assertEqual(rules[0]["path"], p)

    def test_temporary_directory_is_allowed_under_real_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = janitor.validate_rules([{"name": "tmpdir", "path": tmp, "max_age_days": 1}])
            self.assertEqual(rules[0]["path"], tmp)


class TestPruningAndSafety(unittest.TestCase):
    def test_age_cutoff_and_mtime_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_file = _touch(root / "old.dat", age_days=14.1, size=100)
            boundary_file = _touch(root / "boundary.dat", age_days=14.0, size=100)
            fresh_file = _touch(root / "fresh.dat", age_days=13.9, size=100)
            # Newer atime must not prevent deletion when mtime is past cutoff.
            atime_updated = _touch(root / "read-recently.dat", age_days=20.0, size=50)
            os.utime(atime_updated, (FIXED_NOW, FIXED_NOW - 20 * DAY))

            rule = {"name": "age-test", "path": str(root), "max_age_days": 14}
            res = janitor.run_rule(rule, dry_run=False, now=FIXED_NOW)

            self.assertEqual(res.scanned, 4)
            self.assertEqual(res.deleted, 2)
            self.assertEqual(res.freed, 150)
            self.assertEqual(res.errors, 0)
            self.assertFalse(res.skipped)
            self.assertFalse(old_file.exists())
            self.assertFalse(atime_updated.exists())
            self.assertTrue(boundary_file.exists())
            self.assertTrue(fresh_file.exists())

    def test_dry_run_and_verbose_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "cache"
            old_a = _touch(target / "a.png", age_days=20, size=1024 * 1024)
            _touch(target / "new.png", age_days=1, size=1024)
            rules_file = root / "rules.json"
            rules_file.write_text(
                json.dumps([{"name": "renders", "path": str(target), "max_age_days": 7}]),
                encoding="utf-8",
            )

            with mock.patch("janitor.time.time", return_value=FIXED_NOW):
                out_dry, err_dry = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out_dry), contextlib.redirect_stderr(err_dry):
                    rc_dry = janitor.main(["--rules", str(rules_file), "--dry-run", "-v"])

            self.assertEqual(rc_dry, 0)
            self.assertEqual(err_dry.getvalue(), "")
            self.assertIn("DRY-RUN renders: scanned=2 would_delete=1 would_free=1.0 MiB", out_dry.getvalue())
            self.assertIn(str(old_a), out_dry.getvalue())
            self.assertTrue(old_a.exists())

            with mock.patch("janitor.time.time", return_value=FIXED_NOW):
                out_run, err_run = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out_run), contextlib.redirect_stderr(err_run):
                    rc_run = janitor.main(["--rules", str(rules_file), "--verbose"])

            self.assertEqual(rc_run, 0)
            self.assertEqual(err_run.getvalue(), "")
            self.assertIn("PRUNED renders: scanned=2 deleted=1 freed=1.0 MiB", out_run.getvalue())
            self.assertIn(str(old_a), out_run.getvalue())
            self.assertFalse(old_a.exists())

    def test_match_exclude_recursive_bundle_skip_and_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d1 = root / "logs"
            d2 = root / "other"

            old_log = _touch(d1 / "app.LOG", age_days=10)
            kept_current = _touch(d1 / "current.log", age_days=10)
            kept_lock = _touch(d1 / "worker.LOCK", age_days=10)
            kept_txt = _touch(d1 / "notes.txt", age_days=10)
            nested_log = _touch(d1 / "2026" / "old.log", age_days=10)

            bundle_files = []
            for ext in janitor.BUNDLE_EXTENSIONS + (".APP",):
                bundle_files.append(_touch(d1 / f"Sample{ext}" / "Contents" / "old.log", age_days=30))

            # Directories or symlinks matching *.log are never deleted.
            dir_named_log = d1 / "folder.log"
            dir_named_log.mkdir()
            other_old = _touch(d2 / "old.tmp", age_days=10)

            rules_file = root / "rules.json"
            rules_file.write_text(
                json.dumps([
                    {
                        "name": "app-logs",
                        "path": str(d1),
                        "recursive": True,
                        "match": ["*.log"],
                        "exclude": ["Current.log", "*.lock"],
                        "max_age_days": 5,
                    },
                    {
                        "name": "other-tmp",
                        "path": str(d2),
                        "max_age_days": 5,
                    },
                    {
                        "name": "disabled-rule",
                        "path": str(d2),
                        "max_age_days": 1,
                        "enabled": False,
                    },
                ]),
                encoding="utf-8",
            )

            # Unknown --only exits 2.
            err_only = io.StringIO()
            with contextlib.redirect_stderr(err_only):
                rc_bad = janitor.main(["--rules", str(rules_file), "--only", "missing-rule"])
            self.assertEqual(rc_bad, 2)
            self.assertIn("janitor:", err_only.getvalue())

            with mock.patch("janitor.time.time", return_value=FIXED_NOW):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = janitor.main(["--rules", str(rules_file), "--only", "app-logs"])

            self.assertEqual(rc, 0)
            self.assertFalse(old_log.exists())
            self.assertFalse(nested_log.exists())
            self.assertTrue(kept_current.exists())
            self.assertTrue(kept_lock.exists())
            self.assertTrue(kept_txt.exists())
            self.assertTrue(dir_named_log.is_dir())
            self.assertTrue(other_old.exists())
            for bf in bundle_files:
                self.assertTrue(bf.exists(), f"bundle file deleted: {bf}")

            # Non-recursive leaves nested files untouched; disabled rule deletes nothing.
            _touch(d2 / "sub" / "nested.tmp", age_days=10)
            rules_file.write_text(
                json.dumps([
                    {"name": "disabled-rule", "path": str(d2), "max_age_days": 1, "enabled": False},
                    {"name": "flat-tmp", "path": str(d2), "recursive": False, "max_age_days": 5},
                ]),
                encoding="utf-8",
            )
            with mock.patch("janitor.time.time", return_value=FIXED_NOW):
                out2 = io.StringIO()
                with contextlib.redirect_stdout(out2):
                    rc2 = janitor.main(["--rules", str(rules_file)])
            self.assertEqual(rc2, 0)
            self.assertIn("DISABLED disabled-rule", out2.getvalue())
            self.assertFalse(other_old.exists())
            self.assertTrue((d2 / "sub" / "nested.tmp").exists())

    def test_symlink_refusal_root_trailing_slash_and_nested(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_target = root / "real-target"
            victim = _touch(real_target / "old.txt", age_days=30)

            root_link = root / "root-link"
            os.symlink(real_target, root_link)
            broken_link = root / "broken-link"
            os.symlink(root / "does-not-exist", broken_link)

            walk_dir = root / "walk"
            walk_dir.mkdir()
            nested_file_link = walk_dir / "file-link.txt"
            os.symlink(victim, nested_file_link)
            nested_dir_link = walk_dir / "dir-link"
            os.symlink(real_target, nested_dir_link)

            rules_file = root / "rules.json"
            rules_file.write_text(
                json.dumps([
                    {"name": "slash-link", "path": f"{root_link}/", "max_age_days": 1},
                    {"name": "broken-link", "path": str(broken_link), "max_age_days": 1},
                ]),
                encoding="utf-8",
            )

            with mock.patch("janitor.time.time", return_value=FIXED_NOW):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    rc = janitor.main(["--rules", str(rules_file)])
            self.assertEqual(rc, 1)
            self.assertIn("FAILED slash-link:", err.getvalue())
            self.assertIn("FAILED broken-link:", err.getvalue())
            self.assertTrue(victim.exists())

            # Nested symlinks must neither be deleted nor followed.
            res = janitor.run_rule(
                {"name": "nested", "path": str(walk_dir), "recursive": True, "max_age_days": 1},
                dry_run=False,
                now=FIXED_NOW,
            )
            self.assertEqual(res.errors, 0)
            self.assertEqual(res.deleted, 0)
            self.assertTrue(nested_file_link.is_symlink())
            self.assertTrue(nested_dir_link.is_symlink())
            self.assertTrue(victim.exists())

    def test_missing_dir_vs_file_root_vs_partial_permission_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_dir = root / "does-not-exist"
            regular_file = root / "not-a-dir"
            regular_file.write_text("hello", encoding="utf-8")

            res_missing = janitor.run_rule(
                {"name": "missing", "path": str(missing_dir), "max_age_days": 5},
                dry_run=False,
                now=FIXED_NOW,
            )
            self.assertTrue(res_missing.skipped)
            self.assertEqual(res_missing.errors, 0)

            err_file = io.StringIO()
            with contextlib.redirect_stderr(err_file):
                res_file = janitor.run_rule(
                    {"name": "file-root", "path": str(regular_file), "max_age_days": 5},
                    dry_run=False,
                    now=FIXED_NOW,
                )
            self.assertFalse(res_file.skipped)
            self.assertEqual(res_file.errors, 1)

            rules_file = root / "rules.json"
            rules_file.write_text(
                json.dumps([{"name": "missing", "path": str(missing_dir), "max_age_days": 5}]),
                encoding="utf-8",
            )
            out_skip = io.StringIO()
            with contextlib.redirect_stdout(out_skip):
                rc_skip = janitor.main(["--rules", str(rules_file)])
            self.assertEqual(rc_skip, 0)
            self.assertIn("SKIPPED missing:", out_skip.getvalue())

            # Partial permission error inside a subdirectory continues deleting sibling files.
            if os.geteuid() != 0:
                partial_root = root / "partial"
                good_file = _touch(partial_root / "good" / "old.txt", age_days=20)
                locked_dir = partial_root / "locked"
                _touch(locked_dir / "secret.txt", age_days=20)
                os.chmod(locked_dir, 0o000)
                self.addCleanup(lambda d=locked_dir: os.chmod(d, 0o755) if d.exists() else None)

                ro_dir = partial_root / "readonly"
                ro_file = _touch(ro_dir / "stuck.txt", age_days=20)
                os.chmod(ro_dir, 0o555)
                self.addCleanup(lambda d=ro_dir: os.chmod(d, 0o755) if d.exists() else None)

                rules_file.write_text(
                    json.dumps([
                        {
                            "name": "partial",
                            "path": str(partial_root),
                            "recursive": True,
                            "max_age_days": 5,
                        }
                    ]),
                    encoding="utf-8",
                )
                with mock.patch("janitor.time.time", return_value=FIXED_NOW):
                    out_p, err_p = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(out_p), contextlib.redirect_stderr(err_p):
                        rc_p = janitor.main(["--rules", str(rules_file)])
                self.assertEqual(rc_p, 1)
                self.assertIn("FAILED partial:", err_p.getvalue())
                self.assertIn("errors=2", err_p.getvalue())
                self.assertFalse(good_file.exists())
                self.assertTrue(ro_file.exists())

    def test_vanished_file_during_unlink_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vanished = _touch(root / "vanished.txt", age_days=20)
            kept_delete = _touch(root / "delete-me.txt", age_days=20)
            real_unlink = os.unlink

            def flaky_unlink(path: str, *args, **kwargs):
                if path == vanished.name:
                    real_unlink(vanished)
                    raise FileNotFoundError(path)
                return real_unlink(path, *args, **kwargs)

            err = io.StringIO()
            with mock.patch("janitor.os.unlink", side_effect=flaky_unlink), contextlib.redirect_stderr(err):
                res = janitor.run_rule(
                    {"name": "race", "path": str(root), "max_age_days": 5},
                    dry_run=False,
                    now=FIXED_NOW,
                )
            self.assertEqual(res.errors, 0)
            self.assertEqual(res.deleted, 1)
            self.assertEqual(err.getvalue(), "")
            self.assertFalse(kept_delete.exists())


if __name__ == "__main__":
    unittest.main()
