#!/usr/bin/env python3
"""Unit tests for guard-secret-lease.py across Claude/Codex and Antigravity payloads.

Runs a copy of the hook in a temp folder beside a fixture config, so nothing here
depends on the machine's own guard-secret-lease.config.json or lease profiles.
"""

from __future__ import annotations

import datetime
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SOURCE_HOOK = Path(__file__).resolve().parent / "guard-secret-lease.py"
HOME = os.path.expanduser("~")


def fetch_cmd(secret: str, project: str = "example-project") -> str:
    return " ".join(
        [
            "gcloud",
            "secrets",
            "versions",
            "access",
            "latest",
            f"--secret={secret}",
            f"--project={project}",
        ]
    )


class Sandbox:
    """A temp folder holding a copy of the hook, a config beside it, and a profiles file."""

    def __init__(self, config: dict | str | None, profiles: dict | None = None) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self._tmp.name))
        self.hook = self.root / "guard-secret-lease.py"
        shutil.copy(SOURCE_HOOK, self.hook)
        self.profiles_path = self.root / "lease" / "profiles.json"
        self.profiles_path.parent.mkdir()
        if profiles is not None:
            self.profiles_path.write_text(json.dumps(profiles), encoding="utf-8")
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        self.config_path = self.root / "guard-secret-lease.config.json"
        if isinstance(config, str):
            self.config_path.write_text(config, encoding="utf-8")
        elif config is not None:
            cfg = dict(config)
            cfg.setdefault("profiles_path", str(self.profiles_path))
            self.config_path.write_text(json.dumps(cfg), encoding="utf-8")

    def module(self):
        spec = importlib.util.spec_from_file_location("guard_secret_lease_sandbox", str(self.hook))
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def run(self, mode: str | None, payload: dict) -> dict | None:
        cmd = [sys.executable, "-B", str(self.hook)]
        if mode:
            cmd.append(mode)
        proc = subprocess.run(cmd, input=json.dumps(payload), capture_output=True, text=True, check=True)
        out = proc.stdout.strip()
        return json.loads(out) if out else None

    def claude_bash(self, command: str) -> dict | None:
        return self.run("claude", {"tool_name": "Bash", "tool_input": {"command": command}})

    def agy_bash(self, command: str) -> dict:
        res = self.run("agy", {"toolCall": {"name": "run_command", "args": {"CommandLine": command}}})
        assert res is not None
        return res

    def close(self) -> None:
        self._tmp.cleanup()


PROFILES = {
    "version": 1,
    "operator": "alex",
    "profiles": {
        "demobot": {"gcp_secret": "demo-bot-token", "upstream": "https://example.com"},
    },
}


def decision(res: dict | None) -> str | None:
    return res["hookSpecificOutput"]["permissionDecision"] if res else None


def reason(res: dict | None) -> str:
    assert res is not None
    return res["hookSpecificOutput"]["permissionDecisionReason"]


class GuardSecretLeaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox(
            {
                "protected_paths": [],
                "protected_token_paths": [
                    {"path": "~/.config/example-bot", "profile": "demobot", "label": "bot tokens"},
                    {"path": "/opt/example-tokens"},
                ],
                "fallback_secrets": {"fallback-token": "fallbackbot"},
            },
            PROFILES,
        )
        # Protect the sandbox's lease folder, the way a real config protects the tool's folder.
        cfg = json.loads(self.box.config_path.read_text())
        cfg["protected_paths"] = [str(self.box.profiles_path.parent)]
        self.box.config_path.write_text(json.dumps(cfg), encoding="utf-8")
        self.addCleanup(self.box.close)

    def test_denies_human_only_subcommands_and_names_the_operator(self) -> None:
        for cmd in (
            "secret-lease start demobot --ttl 2h",
            f"{HOME}/.local/bin/secret-lease stop demobot",
            "env FOO=1 secret-lease _serve",
            "bash -c 'secret-lease start demobot --rw'",
        ):
            res = self.box.claude_bash(cmd)
            self.assertEqual(decision(res), "deny", cmd)
            self.assertIn("ask alex to run in their terminal", reason(res))
            self.assertEqual(self.box.agy_bash(cmd)["decision"], "deny", cmd)

    def test_allows_agent_safe_secret_lease_commands(self) -> None:
        for cmd in (
            "secret-lease status",
            "secret-lease profiles",
            "secret-lease req demobot GET /api/v10/users/@me",
        ):
            self.assertIsNone(self.box.claude_bash(cmd), cmd)
            self.assertEqual(self.box.agy_bash(cmd)["decision"], "allow", cmd)

    def test_denies_editing_protected_files_allows_reads(self) -> None:
        targets = [str(self.box.profiles_path), str(self.box.hook), str(self.box.config_path)]
        for target in targets:
            res = self.box.run("claude", {"tool_name": "Edit", "tool_input": {"file_path": target}})
            self.assertEqual(decision(res), "deny", target)
            self.assertIn("only alex may unlock and edit", reason(res))

            res_agy = self.box.run(
                "agy", {"toolCall": {"name": "write_file", "args": {"Path": target, "Content": "{}"}}}
            )
            self.assertEqual(res_agy["decision"], "deny", target)

            patch_cmd = f"apply_patch <<'PATCH'\n*** Begin Patch\n*** Update File: {target}\n*** End Patch\nPATCH"
            self.assertEqual(decision(self.box.claude_bash(patch_cmd)), "deny", target)
            self.assertEqual(decision(self.box.claude_bash(f"echo '{{}}' > {target}")), "deny", target)
            self.assertEqual(decision(self.box.claude_bash(f"rm {target}")), "deny", target)

            self.assertIsNone(
                self.box.run("claude", {"tool_name": "Read", "tool_input": {"file_path": target}}), target
            )

    def test_denies_profiled_secret_fetch_inactive_and_active(self) -> None:
        gsl = self.box.module()
        cmd = fetch_cmd("demo-bot-token")
        inactive = gsl.evaluate("Bash", {"command": cmd}, "/tmp", is_agy=False, state_dir=str(self.box.state_dir))
        self.assertIn("alex to run in their terminal: secret-lease start demobot --ttl 2h", inactive)

        expiry = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=45)).isoformat()
        (self.box.state_dir / "demobot.json").write_text(
            json.dumps({"pid": os.getpid(), "mode": "ro", "expires_at": expiry}), encoding="utf-8"
        )
        active = gsl.evaluate("Bash", {"command": cmd}, "/tmp", is_agy=False, state_dir=str(self.box.state_dir))
        self.assertIn("already running", active)
        self.assertIn("secret-lease req demobot", active)

    def test_fallback_secret_is_guarded_and_unmapped_secret_is_not(self) -> None:
        res = self.box.claude_bash(fetch_cmd("fallback-token"))
        self.assertEqual(decision(res), "deny")
        self.assertIn("secret-lease start fallbackbot", reason(res))
        self.assertIsNone(self.box.claude_bash(fetch_cmd("some-other-secret")))

    def test_allows_quoted_heredocs_mentioning_protected_terms(self) -> None:
        cmd = "git commit -F - <<'EOF'\nDocument secret-lease start demobot and demo-bot-token\nEOF"
        self.assertIsNone(self.box.claude_bash(cmd))

    def test_denies_writing_script_that_fetches_profiled_secret(self) -> None:
        body = "#!/bin/bash\nTOKEN=$(" + fetch_cmd("demo-bot-token") + ")\n"
        res = self.box.run(
            "claude", {"tool_name": "Write", "tool_input": {"file_path": "/tmp/x/fetch.sh", "content": body}}
        )
        self.assertEqual(decision(res), "deny")

    def test_denies_reading_protected_token_paths(self) -> None:
        tok = os.path.join(HOME, ".config", "example-bot", "token")
        res = self.box.run("claude", {"tool_name": "Read", "tool_input": {"file_path": tok}})
        self.assertEqual(decision(res), "deny")
        self.assertIn("reading ~/.config/example-bot/ is disabled for agents so bot tokens never", reason(res))
        self.assertIn("secret-lease start demobot --ttl 2h", reason(res))

        res_a = self.box.run("agy", {"toolCall": {"name": "read_file", "args": {"Path": tok}}})
        self.assertEqual(res_a["decision"], "deny")

        for cmd in (
            "cat ~/.config/example-bot/token",
            "cat $HOME/.config/example-bot/token",
            f"head -c 5 {tok}",
            "cd ~/.config && cat example-bot/token",
        ):
            self.assertEqual(decision(self.box.claude_bash(cmd)), "deny", cmd)

        # An entry with no profile still blocks, and does not suggest a lease.
        res_abs = self.box.claude_bash("cat /opt/example-tokens/key")
        self.assertEqual(decision(res_abs), "deny")
        self.assertIn("so tokens never enter the transcript", reason(res_abs))
        self.assertNotIn("secret-lease start", reason(res_abs))

        self.assertIsNone(self.box.claude_bash("cat ~/.config/example-botnet/token"))

    def test_session_scoped_lease_allows_matching_and_blocks_other_sessions(self) -> None:
        gsl = self.box.module()
        tmp = str(self.box.state_dir)
        expires = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1)).isoformat()
        state_path = self.box.state_dir / "demobot.json"
        state_path.write_text(
            json.dumps({"pid": os.getpid(), "mode": "ro", "session": "5463d1e5", "expires_at": expires}),
            encoding="utf-8",
        )
        req_cmd = "secret-lease req demobot GET /api/v10/users/@me"

        agy_ids = gsl.extract_caller_ids({"conversationId": "5463d1e5-0b6c-4671-928f-83cbcba87f8c"}, env={})
        self.assertIsNone(
            gsl.evaluate("run_command", {"CommandLine": req_cmd}, "", is_agy=True, state_dir=tmp, caller_ids=agy_ids)
        )
        claude_ids = gsl.extract_caller_ids({"session_id": "5463d1e5-9999"}, env={})
        self.assertIsNone(
            gsl.evaluate("Bash", {"command": req_cmd}, "", is_agy=False, state_dir=tmp, caller_ids=claude_ids)
        )
        paseo_ids = gsl.extract_caller_ids({}, env={"PASEO_AGENT_ID": "5463d1e5-aaaa"})
        self.assertIsNone(
            gsl.evaluate("Bash", {"command": req_cmd}, "", is_agy=False, state_dir=tmp, caller_ids=paseo_ids)
        )

        other_ids = gsl.extract_caller_ids({"session_id": "deadbeef-0000-0000-0000-000000000000"}, env={})
        deny_req = gsl.evaluate("Bash", {"command": req_cmd}, "", is_agy=False, state_dir=tmp, caller_ids=other_ids)
        self.assertIn("scoped to session '5463d1e5'", deny_req)
        self.assertIn("Stop and ask alex to start a lease", deny_req)
        self.assertIsNotNone(
            gsl.evaluate(
                "Bash",
                {"command": "python3 -c " + repr("LeaseClient('demobot').get('/api/v10/users/@me')")},
                "",
                is_agy=False,
                state_dir=tmp,
                caller_ids=other_ids,
            )
        )
        self.assertIsNotNone(
            gsl.evaluate("Bash", {"command": f"cat {state_path}"}, "", is_agy=False, state_dir=tmp, caller_ids=other_ids)
        )
        self.assertIsNotNone(
            gsl.evaluate("read_file", {"Path": str(state_path)}, "", is_agy=True, state_dir=tmp, caller_ids=other_ids)
        )
        self.assertIsNone(
            gsl.evaluate(
                "Bash", {"command": "secret-lease status"}, "", is_agy=False, state_dir=tmp, caller_ids=other_ids
            )
        )


class GuardSecretLeaseConfigTests(unittest.TestCase):
    def test_no_config_file_uses_defaults(self) -> None:
        box = Sandbox(None)
        self.addCleanup(box.close)
        gsl = box.module()
        self.assertIsNone(gsl.CONFIG_ERROR)
        self.assertEqual(gsl.DEFAULT_PROFILES_PATH, os.path.join(HOME, ".config", "secret-lease", "profiles.json"))
        self.assertEqual(gsl.TOKEN_PATHS, [])
        self.assertEqual(gsl.FALLBACK_SECRET_TO_PROFILE, {})
        # The CLI rules need no config at all.
        self.assertEqual(decision(box.claude_bash("secret-lease start anything")), "deny")
        self.assertIsNone(box.claude_bash("ls"))
        target = os.path.join(HOME, ".config", "secret-lease", "profiles.json")
        res = box.run("claude", {"tool_name": "Write", "tool_input": {"file_path": target, "content": "{}"}})
        self.assertEqual(decision(res), "deny")

    def test_operator_defaults_when_profiles_do_not_name_one(self) -> None:
        box = Sandbox({}, {"profiles": {}})
        self.addCleanup(box.close)
        self.assertIn("ask the user to run in their terminal", reason(box.claude_bash("secret-lease start x")))

    def test_unusable_config_denies_everything_with_the_reason(self) -> None:
        for bad, needle in (
            ("{not json", "is not valid JSON"),
            ("[]", "must hold a JSON object"),
            (json.dumps({"protected_pathz": []}), "unknown key(s): protected_pathz"),
            (json.dumps({"protected_paths": "~/x"}), "protected_paths must be a list"),
            (json.dumps({"protected_token_paths": [{"profile": "p"}]}), "protected_token_paths must be"),
            (json.dumps({"fallback_secrets": {"a": 1}}), "fallback_secrets must map"),
        ):
            box = Sandbox(bad)
            self.addCleanup(box.close)
            res = box.claude_bash("ls")
            self.assertEqual(decision(res), "deny", bad)
            self.assertIn(needle, reason(res))
            self.assertIn(str(box.config_path), reason(res))
            res_read = box.run("agy", {"toolCall": {"name": "read_file", "args": {"Path": "/tmp/x"}}})
            self.assertEqual(res_read["decision"], "deny", bad)
            proc = subprocess.run([sys.executable, "-B", str(box.hook), "--show-config"], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 1)
            self.assertIn(needle, json.loads(proc.stdout)["config_error"])

    def test_show_config_reports_resolved_values(self) -> None:
        box = Sandbox({"fallback_secrets": {"fallback-token": "fallbackbot"}, "_note": "ignored"}, PROFILES)
        self.addCleanup(box.close)
        proc = subprocess.run([sys.executable, "-B", str(box.hook), "--show-config"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        shown = json.loads(proc.stdout)
        self.assertTrue(shown["config_found"])
        self.assertEqual(shown["operator"], "alex")
        self.assertEqual(shown["guarded_secrets"], {"fallback-token": "fallbackbot", "demo-bot-token": "demobot"})
        self.assertIn(str(box.config_path), shown["protected_paths"])


class GuardSecretLeaseMultiProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox(
            {"protected_paths": []},
            {
                "version": 1,
                "operator": "alex",
                "profiles": {
                    "gcp-bot": {"secret": {"provider": "gcp", "project": "p", "name": "gcp-tok"}, "upstream": "https://example.com"},
                    "aws-sm-bot": {
                        "secret": {
                            "provider": "aws-secretsmanager",
                            "secret_id": "arn:aws:secretsmanager:us-east-1:123456789012:secret:prod/aws-bot-AbCdEf",
                        },
                        "upstream": "https://example.com",
                    },
                    "aws-sm-named": {
                        "secret": {"provider": "aws-secretsmanager", "secret_id": "prod/named-bot"},
                        "upstream": "https://example.com",
                    },
                    "aws-ssm-bot": {"secret": {"provider": "aws-ssm", "name": "/prod/ssm-bot/token"}, "upstream": "https://example.com"},
                    "az-bot": {"secret": {"provider": "azure-keyvault", "vault": "myvault", "name": "az-bot-tok"}, "upstream": "https://example.com"},
                    "vault-bot": {"secret": {"provider": "vault", "mount": "kv", "path": "apps/vault-bot", "field": "token"}, "upstream": "https://example.com"},
                    "vault-bad-mount": {"secret": {"provider": "vault", "mount": 123, "path": "apps/weird", "field": "token"}, "upstream": "https://example.com"},
                    "op-bot": {"secret": {"provider": "1password", "reference": "op://Dev/OpBotItem/credential"}, "upstream": "https://example.com"},
                    "doppler-bot": {"secret": {"provider": "doppler", "project": "dop-proj", "config": "dev", "name": "DOP_BOT_TOKEN"}, "upstream": "https://example.com"},
                    "kc-bot": {"secret": {"provider": "keychain", "service": "kc-bot-svc"}, "upstream": "https://example.com"},
                },
            },
        )
        self.addCleanup(self.box.close)
        self.gsl = self.box.module()

    def _join(self, *parts: str) -> str:
        return " ".join(parts)

    def test_denies_direct_and_bypass_fetches_across_all_providers(self) -> None:
        denied = [
            (self._join("gcloud", "beta", "secrets", "versions", "access", "latest", "--secret=gcp-tok"), "gcp-bot"),
            (self._join("gcloud", "--project", "manapool-prod", "secrets", "versions", "access", "latest", "--secret=gcp-tok"), "gcp-bot"),
            (self._join("gcloud", "secrets", "versions", "access", "projects/p/secrets/gcp-tok/versions/latest"), "gcp-bot"),
            (self._join("aws", "--profile", "prod-ro", "--region", "us-east-1", "secretsmanager", "get-secret-value", "--secret-id", "prod/aws-bot"), "aws-sm-bot"),
            (self._join("aws", "secretsmanager", "get-secret-value", "--secret-id", "arn:aws:secretsmanager:us-east-1:123456789012:secret:prod/named-bot-XyZ987"), "aws-sm-named"),
            (self._join("aws", "secretsmanager", "batch-get-secret-value", "--secret-id-list", "prod/aws-bot"), "aws-sm-bot"),
            (self._join("aws", "secretsmanager", "batch-get-secret-value", "--filters", "Key=tag-key,Values=x"), "aws-sm-bot"),
            (self._join("aws", "ssm", "get-parameter", "--name", "/prod/ssm-bot/token"), "aws-ssm-bot"),
            (self._join("aws", "ssm", "get-parameter", "--name", "arn:aws:ssm:us-east-1:123456789012:parameter/prod/ssm-bot/token"), "aws-ssm-bot"),
            (self._join("aws", "ssm", "get-parameters-by-path", "--path", "/prod/", "--recursive"), "aws-ssm-bot"),
            (self._join("az", "keyvault", "secret", "show", "--vault-name", "myvault", "--name", "AZ-BOT-TOK"), "az-bot"),
            (self._join("az", "keyvault", "secret", "download", "--vault-name", "myvault", "--name", "az-bot-tok", "-f", "/tmp/x"), "az-bot"),
            (self._join("vault", "-namespace", "eng-team", "kv", "get", "-mount=kv", "apps/vault-bot"), "vault-bot"),
            (self._join("vault", "-namespace=eng", "read", "kv/data/apps/vault-bot"), "vault-bot"),
            (self._join("bao", "kv", "get", "kv/apps/vault-bot"), "vault-bot"),
            (self._join("op", "--account", "my-team", "read", "op://dev/opbotitem/credential"), "op-bot"),
            (self._join("op", "item", "get", "OpBotItem", "--reveal"), "op-bot"),
            (self._join("doppler", "-p", "dop-proj", "secrets", "get", "DOP_BOT_TOKEN", "--plain"), "doppler-bot"),
            (self._join("doppler", "secrets", "download", "--project", "dop-proj", "--no-file"), "doppler-bot"),
            (self._join("doppler", "run", "--project", "dop-proj", "--", "env"), "doppler-bot"),
            (self._join("doppler", "secrets", "--project", "dop-proj", "--json"), "doppler-bot"),
            (self._join("security", "find-generic-password", "-s", "kc-bot-svc", "-w"), "kc-bot"),
            (self._join("security", "dump-keychain", "-ad"), "kc-bot"),
        ]
        for cmd, prof in denied:
            res = self.gsl.evaluate("Bash", {"command": cmd}, str(self.box.root), is_agy=False)
            self.assertIsNotNone(res, cmd)
            assert res is not None
            self.assertIn(f"secret-lease start {prof}", res, cmd)

        # Env file referencing a profiled 1Password URI is also caught.
        env_file = self.box.root / ".env.op"
        env_file.write_text("BOT=op://Dev/OpBotItem/credential\n", encoding="utf-8")
        res = self.gsl.evaluate(
            "Bash", {"command": self._join("op", "run", f"--env-file={env_file}", "--", "env")}, str(self.box.root), is_agy=False
        )
        self.assertIsNotNone(res)
        assert res is not None
        self.assertIn("secret-lease start op-bot", res)

    def test_allows_unrelated_secrets_and_safe_metadata_commands(self) -> None:
        allowed = [
            self._join("aws", "secretsmanager", "get-secret-value", "--secret-id", "other/unrelated"),
            self._join("aws", "ssm", "get-parameters-by-path", "--path", "/staging/"),
            self._join("az", "keyvault", "secret", "show", "--vault-name", "myvault", "--name", "other-sec"),
            self._join("vault", "kv", "get", "-mount=kv", "apps/other-app"),
            self._join("op", "read", "op://Dev/OtherItem/password"),
            self._join("doppler", "secrets", "get", "OTHER_KEY", "--project", "other-proj"),
            self._join("doppler", "secrets", "get", "DOP_BOT_TOKEN", "--project", "other-proj"),
            self._join("doppler", "secrets", "download", "--project", "other-proj", "--no-file"),
            self._join("doppler", "run", "--", "npm", "test"),
            self._join("doppler", "secrets", "--project", "dop-proj", "--only-names"),
            self._join("security", "find-generic-password", "-s", "other-svc", "-w"),
            self._join("security", "dump-keychain"),
        ]
        for cmd in allowed:
            self.assertIsNone(self.gsl.evaluate("Bash", {"command": cmd}, str(self.box.root), is_agy=False), cmd)

    def test_wrapper_paths_in_profiles_are_automatically_protected(self) -> None:
        wrapper_file = self.box.root / "custom_pg_wrapper.py"
        wrapper_file.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        box = Sandbox(
            {},
            profiles={
                "operator": "Alex",
                "profiles": {
                    "pg-ro": {
                        "kind": "wrapper",
                        "wrapper": str(wrapper_file),
                        "secret": {"provider": "gcp", "project": "p", "name": "pg-pass"},
                    }
                },
            }
        )
        self.addCleanup(box.close)
        res = box.run(
            "claude",
            {"tool_name": "Edit", "tool_input": {"file_path": str(wrapper_file), "new_string": "x"}},
        )
        self.assertEqual(decision(res), "deny")
        # Calling secret-lease run on a wrapper profile is allowed.
        self.assertIsNone(
            box.run(
                "claude",
                {"tool_name": "Bash", "tool_input": {"command": "secret-lease run pg-ro -- --sql 'SELECT 1'"}},
            )
        )

    def test_fetch_hook_paths_in_profiles_are_automatically_protected(self) -> None:
        hook_file = self.box.root / "custom_fetch_hook.py"
        hook_file.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        box = Sandbox(
            {},
            profiles={
                "operator": "Alex",
                "profiles": {
                    "pg-prod": {
                        "kind": "wrapper",
                        "fetch_hook": str(hook_file),
                        "secret": {"provider": "gcp", "project": "p", "name": "pg-pass"},
                    }
                },
            },
        )
        self.addCleanup(box.close)
        res = box.run(
            "claude",
            {"tool_name": "Edit", "tool_input": {"file_path": str(hook_file), "new_string": "x"}},
        )
        self.assertEqual(decision(res), "deny")

    def test_profiles_d_secrets_hooks_and_directory_are_protected(self) -> None:
        dropin_hook = self.box.root / "dropin_hook.py"
        dropin_hook.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        box = Sandbox({}, profiles={"operator": "Alex", "profiles": {}})
        self.addCleanup(box.close)
        dropin_dir = Path(box.profiles_path).parent / "profiles.d"
        dropin_dir.mkdir(exist_ok=True)
        (dropin_dir / "team.json").write_text(
            json.dumps(
                {
                    "profiles": {
                        "team-pg": {
                            "kind": "wrapper",
                            "fetch_hook": str(dropin_hook),
                            "secret": {"provider": "gcp", "project": "team-prod", "name": "team-db-secret"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        res_dir = box.run(
            "claude",
            {"tool_name": "Write", "tool_input": {"file_path": str(dropin_dir / "evil.json"), "content": "{}"}},
        )
        self.assertEqual(decision(res_dir), "deny")
        res_hook = box.run(
            "claude",
            {"tool_name": "Edit", "tool_input": {"file_path": str(dropin_hook), "new_string": "x"}},
        )
        self.assertEqual(decision(res_hook), "deny")
        fetch_cmd = " ".join(("gcloud", "secrets", "versions", "access", "latest", "--secret=team-db-secret", "--project=team-prod"))
        res_fetch = box.run(
            "claude",
            {"tool_name": "Bash", "tool_input": {"command": fetch_cmd}},
        )
        self.assertEqual(decision(res_fetch), "deny")
        self.assertIn("team-pg", reason(res_fetch))

    def test_protected_token_paths_with_spaces_block_quoted_and_escaped_reads(self) -> None:
        box = Sandbox(
            {
                "protected_token_paths": [
                    {
                        "path": "~/Library/Application Support/com.vercel.cli/auth.json",
                        "label": "Vercel CLI auth token",
                    }
                ]
            },
            profiles={"operator": "Alex", "profiles": {}},
        )
        self.addCleanup(box.close)
        for cmd in (
            'cat "~/Library/Application Support/com.vercel.cli/auth.json"',
            r"cat ~/Library/Application\ Support/com.vercel.cli/auth.json",
        ):
            res = box.run("claude", {"tool_name": "Bash", "tool_input": {"command": cmd}})
            self.assertEqual(decision(res), "deny", cmd)
            self.assertIn("Vercel CLI auth token", reason(res))
        res_read = box.run(
            "claude",
            {
                "tool_name": "Read",
                "tool_input": {"file_path": os.path.expanduser("~/Library/Application Support/com.vercel.cli/auth.json")},
            },
        )
        self.assertEqual(decision(res_read), "deny")


if __name__ == "__main__":
    unittest.main()
