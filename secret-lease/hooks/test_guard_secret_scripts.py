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
                    "Path": "~/.cache/secret-scripts/fetch.sh",
                    "Content": "#!/bin/bash\nPW=$(gcloud secrets versions access latest --secret=db-pw)\n",
                },
            }
        })
        self.assertEqual(res["decision"], "allow")

    def test_denies_writing_secret_script_in_tmp_claude_secrets(self):
        res = run_hook("claude", {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "/tmp/claude-secrets/fetch.sh",
                "content": "#!/bin/bash\nPW=$(gcloud secrets versions access latest --secret=db-pw)\n",
            },
        })
        self.assertEqual(res["hookSpecificOutput"]["permissionDecision"], "deny")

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
                "args": {"CommandLine": "bash ~/.cache/secret-scripts/fetch.sh"},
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

    def test_asks_across_all_built_in_secret_managers(self):
        positives = [
            " ".join(["gcloud", "beta", "secrets", "versions", "access", "latest", "--secret=x"]),
            " ".join(["gcloud", "--project", "manapool-prod", "secrets", "versions", "access", "latest", "--secret=x"]),
            " ".join(["aws", "--profile", "prod-ro", "--region", "us-east-1", "secretsmanager", "get-secret-value", "--secret-id", "x"]),
            " ".join(["aws", "secretsmanager", "batch-get-secret-value", "--secret-id-list", "x"]),
            " ".join(["aws", "ssm", "get-parameters-by-path", "--path", "/p", "--with-decryption"]),
            " ".join(["aws", "ssm", "get-parameter", "--name", "/p", "\\\n", "--with-decryption"]),
            " ".join(["az", "keyvault", "secret", "show", "--vault-name", "v", "--name", "s"]),
            " ".join(["az", "keyvault", "secret", "download", "--vault-name", "v", "--name", "s", "-f", "out"]),
            " ".join(["vault", "-namespace", "eng-team", "kv", "get", "-mount=secret", "foo"]),
            " ".join(["vault", "read", "secret/data/foo"]),
            " ".join(["vault", "unwrap", "hvs.tok"]),
            " ".join(["bao", "kv", "get", "secret/foo"]),
            " ".join(["op", "--account", "my-team", "read", "op://v/i/f"]),
            " ".join(["/opt/homebrew/bin/op", "--account", "my-team", "item", "get", "Item"]),
            " ".join(["op", "document", "get", "Doc"]),
            " ".join(["op", "inject", "-i", "a.tpl"]),
            " ".join(["op", "run", "--", "env"]),
            " ".join(["op", "environment", "secret", "get", "FOO"]),
            " ".join(["doppler", "-p", "my-proj", "secrets", "get", "FOO", "--plain"]),
            " ".join(["doppler", "secrets", "download", "--no-file"]),
            " ".join(["doppler", "secrets", "substitute", "a.tpl"]),
            " ".join(["doppler", "run", "--", "env"]),
            " ".join(["doppler", "secrets", "--project", "p", "--json"]),
            " ".join(["security", "find-generic-password", "-s", "svc", "-w"]),
            " ".join(["security", "find-internet-password", "-s", "host", "-w"]),
            " ".join(["security", "dump-keychain", "-ad"]),
        ]
        for cmd in positives:
            res = run_hook("claude", {"tool_name": "Bash", "tool_input": {"command": cmd}})
            self.assertIsNotNone(res, cmd)
            self.assertEqual(res["hookSpecificOutput"]["permissionDecision"], "ask", cmd)

    def test_no_false_positives_on_safe_commands_and_linear_regex_time(self):
        import time

        negatives = [
            "echo 'my vault can read files'",
            "python3 -c 'op = 1; read = 2'",
            "stop read foo",
            " ".join(["doppler", "secrets", "--only-names"]),
            " ".join(["doppler", "secrets", "--help"]),
            " ".join(["doppler", "secrets", "set", "FOO=bar"]),
            " ".join(["doppler", "projects"]),
            " ".join(["security", "dump-keychain"]),
            " ".join(["aws", "ssm", "get-parameter", "--name", "/public/config"]),
            " ".join(["az", "keyvault", "secret", "list", "--vault-name", "v"]),
            " ".join(["vault", "status"]),
        ]
        for cmd in negatives:
            res = run_hook("claude", {"tool_name": "Bash", "tool_input": {"command": cmd}})
            self.assertIsNone(res, cmd)

        stress = "aws " + " ".join(f"--flag{i} val{i}" for i in range(60)) + " s3 ls"
        t0 = time.monotonic()
        self.assertIsNone(run_hook("claude", {"tool_name": "Bash", "tool_input": {"command": stress}}))
        self.assertLess(time.monotonic() - t0, 1.0)


if __name__ == "__main__":
    unittest.main()
