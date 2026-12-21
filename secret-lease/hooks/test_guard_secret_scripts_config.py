#!/usr/bin/env python3
"""Tests for guard-secret-scripts.py's config file: custom folders, extra patterns, bad config.

Runs a copy of the hook in a temp folder beside a fixture config, so nothing here
depends on the machine's own guard-secret-scripts.config.json. The default
behavior is covered by test_guard_secret_scripts.py. Secret-fetching commands
are assembled from parts so this file is not itself treated as a secret script.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SOURCE_HOOK = Path(__file__).resolve().parent / "guard-secret-scripts.py"
FETCH = " ".join(["gcloud", "secrets", "versions", "access", "latest", "--secret=db-pw"])
CUSTOM_FETCH = " ".join(["acme-vault", "reveal", "db-pw"])


class Sandbox:
    def __init__(self, config: dict | str | None) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self._tmp.name))
        self.hook = self.root / "guard-secret-scripts.py"
        shutil.copy(SOURCE_HOOK, self.hook)
        self.config_path = self.root / "guard-secret-scripts.config.json"
        if isinstance(config, str):
            self.config_path.write_text(config, encoding="utf-8")
        elif config is not None:
            self.config_path.write_text(json.dumps(config), encoding="utf-8")

    def run(self, mode: str, payload: dict) -> dict | None:
        proc = subprocess.run(
            [sys.executable, "-B", str(self.hook), mode],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=True,
        )
        out = proc.stdout.strip()
        return json.loads(out) if out else None

    def write(self, path: str, content: str) -> dict | None:
        return self.run("claude", {"tool_name": "Write", "tool_input": {"file_path": path, "content": content}})

    def bash(self, command: str) -> dict | None:
        return self.run("claude", {"tool_name": "Bash", "tool_input": {"command": command}})

    def close(self) -> None:
        self._tmp.cleanup()


def decision(res: dict | None) -> str | None:
    return res["hookSpecificOutput"]["permissionDecision"] if res else None


def reason(res: dict | None) -> str:
    assert res is not None
    return res["hookSpecificOutput"]["permissionDecisionReason"]


class GuardSecretScriptsConfigTests(unittest.TestCase):
    def test_no_config_file_uses_default_folders(self) -> None:
        box = Sandbox(None)
        self.addCleanup(box.close)
        res = box.write("/tmp/elsewhere/fetch.sh", f"PW=$({FETCH})\n")
        self.assertEqual(decision(res), "deny")
        self.assertIn(
            "only in ~/.local/share/secret-scripts/ (persistent) or ~/.cache/secret-scripts/ (ephemeral) so they",
            reason(res),
        )
        self.assertIsNone(box.write("~/.cache/secret-scripts/fetch.sh", f"PW=$({FETCH})\n"))

    def test_custom_sanctioned_dirs_replace_the_defaults(self) -> None:
        box = Sandbox({"sanctioned_dirs": ["~/.local/share/custom-secrets", {"path": "~/secret-bin/", "note": "kept"}]})
        self.addCleanup(box.close)
        body = f"PW=$({FETCH})\n"
        self.assertIsNone(box.write("~/.local/share/custom-secrets/fetch.sh", body))
        self.assertIsNone(box.write(os.path.expanduser("~/secret-bin/fetch.sh"), body))

        res = box.write("~/.cache/secret-scripts/fetch.sh", body)
        self.assertEqual(decision(res), "deny")
        self.assertIn("only in ~/.local/share/custom-secrets/ or ~/secret-bin/ (kept) so they", reason(res))

        res_redirect = box.bash(f"echo '{FETCH}' > ~/.cache/secret-scripts/fetch.sh")
        self.assertEqual(decision(res_redirect), "deny")
        self.assertIn("only in ~/.local/share/custom-secrets/ or ~/secret-bin/.", reason(res_redirect))

        self.assertEqual(decision(box.bash("bash ~/.local/share/custom-secrets/fetch.sh")), "ask")
        self.assertIsNone(box.bash("bash ~/.cache/secret-scripts/missing.sh"))

    def test_denies_group_or_world_writable_sanctioned_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sanctioned = Path(td) / "unsafe-secrets"
            sanctioned.mkdir(mode=0o700)
            os.chmod(sanctioned, 0o777)
            box = Sandbox({"sanctioned_dirs": [str(sanctioned)]})
            self.addCleanup(box.close)
            body = f"PW=$({FETCH})\n"

            res_w = box.write(str(sanctioned / "fetch.sh"), body)
            self.assertEqual(decision(res_w), "deny")
            self.assertIn("group- or world-writable", reason(res_w))
            self.assertIn("chmod 700", reason(res_w))

            res_r = box.bash(f"echo '{FETCH}' > {sanctioned / 'fetch.sh'}")
            self.assertEqual(decision(res_r), "deny")
            self.assertIn("group- or world-writable", reason(res_r))

            res_x = box.bash(f"bash {sanctioned / 'fetch.sh'}")
            self.assertEqual(decision(res_x), "deny")
            self.assertIn("group- or world-writable", reason(res_x))

            os.chmod(sanctioned, 0o700)
            self.assertIsNone(box.write(str(sanctioned / "fetch.sh"), body))
            self.assertEqual(decision(box.bash(f"bash {sanctioned / 'fetch.sh'}")), "ask")

    def test_extra_fetch_patterns_add_to_the_built_in_ones(self) -> None:
        box = Sandbox({"extra_fetch_patterns": [{"label": "Acme Vault", "regex": r"\bacme-vault\s+reveal\b"}]})
        self.addCleanup(box.close)
        res = box.bash(CUSTOM_FETCH)
        self.assertEqual(decision(res), "ask")
        self.assertIn("Acme Vault", reason(res))
        self.assertEqual(decision(box.bash(FETCH)), "ask")
        self.assertEqual(decision(box.write("/tmp/elsewhere/x.sh", CUSTOM_FETCH + "\n")), "deny")

        plain = Sandbox(None)
        self.addCleanup(plain.close)
        self.assertIsNone(plain.bash(CUSTOM_FETCH))

    def test_editing_the_hook_or_its_config_asks(self) -> None:
        box = Sandbox({})
        self.addCleanup(box.close)
        for target in (box.hook, box.config_path):
            res = box.run("claude", {"tool_name": "Edit", "tool_input": {"file_path": str(target), "new_string": "x"}})
            self.assertEqual(decision(res), "ask", str(target))

    def test_unusable_config_denies_writes_and_shell_with_the_reason(self) -> None:
        for bad, needle in (
            ("{not json", "is not valid JSON"),
            (json.dumps({"sanctioned_dirz": []}), "unknown key(s): sanctioned_dirz"),
            (json.dumps({"sanctioned_dirs": []}), "sanctioned_dirs must be a non-empty list"),
            (json.dumps({"extra_fetch_patterns": [{"label": "x", "regex": "("}]}), "bad regex for 'x'"),
        ):
            box = Sandbox(bad)
            self.addCleanup(box.close)
            res = box.bash("ls")
            self.assertEqual(decision(res), "deny", bad)
            self.assertIn(needle, reason(res))
            res_agy = box.run("agy", {"toolCall": {"name": "write_file", "args": {"Path": "/tmp/x", "Content": "x"}}})
            self.assertEqual(res_agy["decision"], "deny", bad)
            self.assertIsNone(box.run("claude", {"tool_name": "Read", "tool_input": {"file_path": "/tmp/x"}}))
            proc = subprocess.run([sys.executable, "-B", str(box.hook), "--show-config"], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 1)

    def test_show_config(self) -> None:
        box = Sandbox({"sanctioned_dirs": ["/tmp/agent-secrets"], "_note": "ignored"})
        self.addCleanup(box.close)
        proc = subprocess.run([sys.executable, "-B", str(box.hook), "--show-config"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        shown = json.loads(proc.stdout)
        self.assertTrue(shown["config_found"])
        self.assertEqual(shown["redirect_text"], "/tmp/agent-secrets/")
        self.assertIn("/tmp/agent-secrets", shown["sanctioned_dirs"])


if __name__ == "__main__":
    unittest.main()
