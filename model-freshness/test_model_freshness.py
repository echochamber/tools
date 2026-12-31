#!/usr/bin/env python3
"""Unit tests for model_freshness.py and hook.py."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import hook  # noqa: E402
import model_freshness as mf  # noqa: E402


SAMPLE_RECORDS = [
    {"id": "claude-opus-5-6", "provider": "claude", "legacy": False},
    {"id": "claude-opus-5-5", "provider": "claude", "legacy": True},
    {"id": "claude-opus-5", "provider": "claude", "legacy": True},
    {"id": "claude-sonnet-5-6", "provider": "claude", "legacy": False},
    {"id": "claude-sonnet-5-5", "provider": "claude", "legacy": True},
    {"id": "claude-fable-5-2", "provider": "claude", "legacy": False},
    {"id": "claude-fable-5-1", "provider": "claude", "legacy": True},
    {"id": "claude-haiku-5-5", "provider": "claude", "legacy": False},
    {"id": "claude-haiku-4-5", "provider": "claude", "legacy": True},
    {"id": "gpt-6.3-astra", "provider": "grok", "legacy": False},
    {"id": "gpt-6-astra", "provider": "grok", "legacy": False},
    {"id": "gpt-6.2-sol", "provider": "grok", "legacy": False},
    {"id": "gpt-5.6-sol", "provider": "grok", "legacy": False},
    {"id": "gpt-6-luna", "provider": "codex", "legacy": False},
    {"id": "gpt-5.5", "provider": "grok", "legacy": False},
    {"id": "gpt-5.4", "provider": "grok", "legacy": False},
    {"id": "gemini-4-neon", "provider": "antigravity", "legacy": False},
    {"id": "gemini-4-carbon", "provider": "antigravity", "legacy": False},
    {"id": "gemini-3.8-flash", "provider": "grok", "legacy": False},
    {"id": "gemini-3.1-pro", "provider": "grok", "legacy": False},
    {"id": "grok-4.7", "provider": "grok", "legacy": False},
    {"id": "grok-4.6", "provider": "grok", "legacy": False},
]


class ModelParsingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = mf.build_catalog(SAMPLE_RECORDS, ["test"])

    def test_aliases_ignored(self) -> None:
        for alias in ("opus", "sonnet", "haiku", "fable", "inherit", "default", "auto", "flash", "pro"):
            self.assertIsNone(mf.parse_model(alias), alias)
            self.assertIsNone(mf.check_model_string(alias, self.catalog), alias)

    def test_current_models_pass(self) -> None:
        for current in (
            "claude-opus-5-6",
            "claude-sonnet-5-6",
            "claude-fable-5-2",
            "claude-haiku-5-5",
            "Opus 5.6",
            "Fable 5.2",
            "gpt-6.3-astra",
            "gpt-6.2-sol",
            "gpt-6-luna",
            "gemini-4-neon",
            "gemini-4-neon-high",
            "gemini-4-carbon-high",
            "gemini-3.8-flash",
            "grok-4.7",
            "gemini-pro-orchestrator-neon",
        ):
            self.assertIsNone(mf.check_model_string(current, self.catalog), current)

    def test_outdated_models_flagged(self) -> None:
        cases = [
            ("claude-opus-5-5", "claude-opus", "claude-opus-5-6"),
            ("claude-opus-5", "claude-opus", "claude-opus-5-6"),
            ("claude-opus-4-8[1m]", "claude-opus", "claude-opus-5-6"),
            ("Opus 5.5", "claude-opus", "claude-opus-5-6"),
            ("Claude Sonnet 4.6", "claude-sonnet", "claude-sonnet-5-6"),
            ("claude-3-5-sonnet-20241022", "claude-sonnet", "claude-sonnet-5-6"),
            ("claude-haiku-4-5", "claude-haiku", "claude-haiku-5-5"),
            ("gpt-5.6-sol", "gpt-sol", "gpt-6.2-sol"),
            ("gpt-6-astra", "gpt-astra", "gpt-6.3-astra"),
            ("gpt-5.4", "gpt", "gpt-5.5"),
            ("gpt-4o", "gpt", "gpt-5.5"),
            ("gemini-3-flash-preview", "gemini-flash", "gemini-3.8-flash"),
            ("gemini-2.5-flash-lite", "gemini-flash", "gemini-3.8-flash"),
            ("gemini-2.5-pro", "gemini-pro", "gemini-3.1-pro"),
            ("grok-4.6", "grok", "grok-4.7"),
            ("claude/claude-opus-5-5", "claude-opus", "claude-opus-5-6"),
        ]
        for raw, fam, expected_latest in cases:
            res = mf.check_model_string(raw, self.catalog)
            self.assertIsNotNone(res, f"Expected outdated: {raw}")
            assert res is not None
            is_old, got_fam, got_latest, _ = res
            self.assertTrue(is_old)
            self.assertEqual(got_fam, fam, raw)
            self.assertEqual(got_latest, expected_latest, raw)

    def test_inline_ignore_and_code_history_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "script.py"
            p.write_text(
                "\n".join(
                    [
                        "# UPDATED: 2026-12-06 by Claude Code (Opus 5.5)",
                        'FALLBACK = "claude-haiku-4-5"  # model-freshness-ignore',
                        'ACTIVE = "claude-opus-5-5"',
                    ]
                ),
                encoding="utf-8",
            )
            findings = mf.scan_text_file("skill", p, self.catalog)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].matched, "claude-opus-5-5")
            self.assertEqual(findings[0].line, 3)


class DiscoveryAndHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.home = Path(self.td.name) / "home"
        self.ws = self.home / "Code" / "myproj"
        self.ws.mkdir(parents=True)
        (self.ws / ".git").mkdir()

        # Write cached catalog and isolated state path
        self.cache_file = Path(self.td.name) / "catalog.json"
        self.state_file = Path(self.td.name) / "state.json"
        self.catalog = mf.build_catalog(SAMPLE_RECORDS, ["test"])
        self.cache_file.write_text(json.dumps(self.catalog), encoding="utf-8")

        self.old_env = {k: os.environ.get(k) for k in ("MODEL_FRESHNESS_CACHE", "MODEL_FRESHNESS_STATE")}
        os.environ["MODEL_FRESHNESS_CACHE"] = str(self.cache_file)
        os.environ["MODEL_FRESHNESS_STATE"] = str(self.state_file)

    def tearDown(self) -> None:
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.td.cleanup()

    def test_excludes_builtin_and_third_party_skills(self) -> None:
        # User-maintained skill (included)
        my_skill = self.home / ".agents" / "skills" / "my-skill"
        my_skill.mkdir(parents=True)
        (my_skill / "SKILL.md").write_text("Use gpt-5.6-sol for tasks.\n", encoding="utf-8")

        # Paseo-managed skill (excluded)
        paseo_skill = self.home / ".agents" / "skills" / "paseo"
        paseo_skill.mkdir(parents=True)
        (paseo_skill / ".paseo-managed-files.json").write_text("{}", encoding="utf-8")
        (paseo_skill / "SKILL.md").write_text("Use gpt-5.4.\n", encoding="utf-8")

        # Third-party npx skill in .skill-lock.json (excluded)
        tp_skill = self.home / ".agents" / "skills" / "svix-webhooks"
        tp_skill.mkdir(parents=True)
        (tp_skill / "SKILL.md").write_text("Use claude-opus-4-6.\n", encoding="utf-8")
        (self.home / ".agents" / ".skill-lock.json").write_text(
            json.dumps({"skills": {"svix-webhooks": {"source": "svix/ai"}}}),
            encoding="utf-8",
        )

        # Third-party AGY plugin (excluded)
        tp_plugin = self.home / ".gemini" / "config" / "plugins" / "ponytail" / "skills" / "p"
        tp_plugin.mkdir(parents=True)
        (tp_plugin / "SKILL.md").write_text("Use claude-opus-4-5.\n", encoding="utf-8")

        # Owned AGY plugin (included via git remote)
        owned_plugin = self.home / ".gemini" / "config" / "plugins" / "mp-skills"
        (owned_plugin / ".git").mkdir(parents=True)
        (owned_plugin / ".git" / "config").write_text(
            "[remote \"origin\"]\n\turl = https://github.com/manapoolinc/mp-skills.git\n",
            encoding="utf-8",
        )
        (owned_plugin / "skills" / "x").mkdir(parents=True)
        (owned_plugin / "skills" / "x" / "SKILL.md").write_text("Use claude-opus-5-5.\n", encoding="utf-8")

        # Session-loaded project CLAUDE.md (included)
        (self.ws / "CLAUDE.md").write_text("Prefer claude-sonnet-5-5.\n", encoding="utf-8")

        # Paseo profile (included)
        paseo_dir = self.home / ".paseo"
        paseo_dir.mkdir(parents=True)
        (paseo_dir / "config.json").write_text(
            json.dumps({"daemon": {"agentProfiles": [{"name": "old", "model": "claude-opus-5-5"}]}}),
            encoding="utf-8",
        )

        findings, _ = mf.scan_workspace([str(self.ws)], catalog=self.catalog, home=self.home)
        paths = {Path(f.path).resolve() for f in findings}
        self.assertIn((my_skill / "SKILL.md").resolve(), paths)
        self.assertIn((owned_plugin / "skills" / "x" / "SKILL.md").resolve(), paths)
        self.assertIn((self.ws / "CLAUDE.md").resolve(), paths)
        self.assertIn((paseo_dir / "config.json").resolve(), paths)
        self.assertNotIn((paseo_skill / "SKILL.md").resolve(), paths)
        self.assertNotIn((tp_skill / "SKILL.md").resolve(), paths)
        self.assertNotIn((tp_plugin / "SKILL.md").resolve(), paths)

    def test_cooldown_dedup(self) -> None:
        fp1 = "abc123"
        self.assertTrue(mf.should_notify_user("/repo/a", fp1, cooldown_hours=24))
        self.assertFalse(mf.should_notify_user("/repo/a", fp1, cooldown_hours=24))
        # Changed fingerprint notifies immediately
        self.assertTrue(mf.should_notify_user("/repo/a", "def456", cooldown_hours=24))

    def test_pretool_claude_and_agy_subagent_checks(self) -> None:
        # Claude Agent with outdated model -> ask
        buf = io.StringIO()
        with redirect_stdout(buf):
            hook.handle_claude_pretool(
                {"tool_name": "Agent", "tool_input": {"model": "claude-opus-5-5"}, "cwd": str(self.ws)}
            )
        out = json.loads(buf.getvalue())
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertIn("claude-opus-5-6", out["hookSpecificOutput"]["permissionDecisionReason"])

        # Claude Agent with alias -> silent allow
        buf = io.StringIO()
        with redirect_stdout(buf):
            hook.handle_claude_pretool(
                {"tool_name": "Agent", "tool_input": {"model": "opus"}, "cwd": str(self.ws)}
            )
        self.assertEqual(buf.getvalue().strip(), "")

        # AGY invoke_subagent with outdated model -> ask
        buf = io.StringIO()
        with redirect_stdout(buf):
            hook.handle_agy_pretool(
                {"toolCall": {"name": "invoke_subagent", "args": {"Model": "claude-opus-5-5"}}}
            )
        out = json.loads(buf.getvalue())
        self.assertEqual(out["decision"], "ask")

        # AGY Paseo create_agent with outdated provider/model -> ask
        buf = io.StringIO()
        with redirect_stdout(buf):
            hook.handle_agy_pretool(
                {
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": "paseo",
                            "ToolName": "create_agent",
                            "Arguments": {"provider": "claude/claude-opus-5-5"},
                        },
                    }
                }
            )
        out = json.loads(buf.getvalue())
        self.assertEqual(out["decision"], "ask")

        # AGY Paseo create_agent with current model -> allow
        buf = io.StringIO()
        with redirect_stdout(buf):
            hook.handle_agy_pretool(
                {
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": "paseo",
                            "ToolName": "create_agent",
                            "Arguments": {"provider": "claude/claude-opus-5-6"},
                        },
                    }
                }
            )
        out = json.loads(buf.getvalue())
        self.assertEqual(out["decision"], "allow")


class RepoAndPublicCatalogTests(unittest.TestCase):
    def test_timestamp_oddball_grok_420_does_not_outrank_grok_47(self) -> None:
        records = [
            {"id": "x-ai/grok-4.7", "provider": "openrouter", "legacy": False, "created": 1790007541},
            {"id": "x-ai/grok-4.6", "provider": "openrouter", "legacy": False, "created": 1786548957},
            {"id": "x-ai/grok-4.20", "provider": "openrouter", "legacy": False, "created": 1774979019},
            {"id": "anthropic/claude-opus-5.6", "provider": "openrouter", "legacy": False, "created": 1797877359},
        ]
        cat = mf.build_catalog(records, ["openrouter"])
        self.assertEqual(cat["latest"]["grok"]["id"], "grok-4.7")
        self.assertEqual(cat["latest"]["claude-opus"]["id"], "claude-opus-5-6")
        # grok-4.7 must NOT be flagged; grok-4.20 and grok-4.6 MUST be flagged
        self.assertIsNone(mf.check_model_string("grok-4.7", cat))
        self.assertIsNotNone(mf.check_model_string("grok-4.6", cat))
        self.assertIsNotNone(mf.check_model_string("grok-4.20", cat))

    def test_repo_mode_full_and_pr_diff_only(self) -> None:
        import subprocess

        catalog = mf.build_catalog(SAMPLE_RECORDS, ["test"])
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)

            # Base commit already has one pre-existing stale model in CLAUDE.md
            (repo / "CLAUDE.md").write_text("Old line: claude-opus-5-5\n", encoding="utf-8")
            (repo / ".claude" / "skills" / "demo").mkdir(parents=True)
            (repo / ".claude" / "skills" / "demo" / "SKILL.md").write_text(
                "Current: claude-opus-5-6\n", encoding="utf-8"
            )
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True)
            base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

            # New PR commit adds a stale model in SKILL.md without touching CLAUDE.md's old line
            (repo / ".claude" / "skills" / "demo" / "SKILL.md").write_text(
                "Current: claude-opus-5-6\nNew stale: gpt-5.6-sol\n", encoding="utf-8"
            )
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "pr"], check=True)

            # Full repo scan finds BOTH CLAUDE.md and SKILL.md
            full_findings, _ = mf.scan_repo(repo, catalog=catalog)
            self.assertEqual({f.path for f in full_findings}, {"CLAUDE.md", ".claude/skills/demo/SKILL.md"})

            # PR diff scan finds ONLY the newly added line in SKILL.md
            diff_findings, _ = mf.scan_repo(repo, diff_base=base_sha, catalog=catalog)
            self.assertEqual(len(diff_findings), 1)
            self.assertEqual(diff_findings[0].path, ".claude/skills/demo/SKILL.md")
            self.assertEqual(diff_findings[0].line, 2)
            self.assertEqual(diff_findings[0].matched, "gpt-5.6-sol")

    def test_repo_config_ignore_models_and_github_output(self) -> None:
        catalog = mf.build_catalog(SAMPLE_RECORDS, ["test"])
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "AGENTS.md").write_text(
                "Use gemini-3-flash-preview and claude-opus-5-5.\n", encoding="utf-8"
            )
            (repo / ".model-freshness.json").write_text(
                json.dumps({"ignore_models": ["gemini-3-flash-preview"]}), encoding="utf-8"
            )
            findings, _ = mf.scan_repo(repo, catalog=catalog)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].matched, "claude-opus-5-5")

            buf = io.StringIO()
            with redirect_stdout(buf):
                mf._emit_github_annotations(findings, "warning")
            self.assertIn("::warning file=AGENTS.md,line=1", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
