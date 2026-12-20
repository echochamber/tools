#!/usr/bin/env python3
"""Unit tests for guard-secret-scripts.py across Claude/Codex and Antigravity payload formats."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).parent / "guard-secret-scripts.py"


def run_hook(mode: str, payload: dict) -> dict | None:
    proc = subprocess.run(
        [sys.executable, str(HOOK), mode],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )
    out = proc.stdout.strip()
    return json.loads(out) if out else None


class GuardSecretScriptsTests(unittest.TestCase):
    def test_denies_writing_secret_script_in_tmp_claude_safe(self):
        res = run_hook("claude", {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "/tmp/claude-safe/fetch.sh",
                "content": "#!/bin/bash\nPW=$(gcloud secrets versions access latest --secret=db-pw)\n",
            },
        })
        self.assertEqual(res["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_allows_writing_secret_script_in_sanctioned_dir(self):
        res = run_hook("agy", {
            "toolCall": {
                "name": "write_file",
                "args": {
                    "Path": "/tmp/claude-secrets/fetch.sh",
                    "Content": "#!/bin/bash\nPW=$(gcloud secrets versions access latest --secret=db-pw)\n",
                },
            }
        })
        self.assertEqual(res["decision"], "allow")

    def test_allows_markdown_docs_mentioning_gcloud_secrets(self):
        res = run_hook("claude", {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "/tmp/claude-safe/README.md",
                "content": "Example: `gcloud secrets versions access latest --secret=foo`\n",
            },
        })
        self.assertIsNone(res)

    def test_asks_on_executing_sanctioned_script(self):
        res = run_hook("agy", {
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "bash /tmp/claude-secrets/fetch.sh"},
            }
        })
        self.assertEqual(res["decision"], "force_ask")

    def test_asks_on_executing_leftover_temp_script_containing_secret_fetch(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "old_helper.sh"
            p.write_text("#!/bin/bash\ngcloud secrets versions access latest --secret=prod-db\n")
            res = run_hook("claude", {
                "tool_name": "Bash",
                "tool_input": {"command": f"bash {p}"},
            })
            self.assertEqual(res["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_allows_normal_script_without_secret_fetch(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "clean.sh"
            p.write_text("#!/bin/bash\necho hello\n")
            res = run_hook("agy", {
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": f"bash {p}"},
                }
            })
            self.assertEqual(res["decision"], "allow")

    def test_asks_on_inline_secret_fetch(self):
        res = run_hook("claude", {
            "tool_name": "Bash",
            "tool_input": {"command": "gcloud --project=prod secrets versions access latest --secret=api-key"},
        })
        self.assertEqual(res["hookSpecificOutput"]["permissionDecision"], "ask")


if __name__ == "__main__":
    unittest.main()
