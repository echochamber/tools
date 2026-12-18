#!/usr/bin/env python3
"""Unit tests for common.py, skill-hook.py, ship-antigravity.py, and agent-otel."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import common  # noqa: E402


def _load_module(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


skill_hook = _load_module("skill_hook", HERE / "skill-hook.py")
ship_agy = _load_module("ship_agy", HERE / "ship-antigravity.py")
agent_otel = _load_module("agent_otel", HERE / "agent-otel")


class TestCommonAndHook(unittest.TestCase):
    def test_parse_skill_path(self):
        self.assertEqual(
            common.parse_skill_path("/Users/alice/.agents/skills/my-skill/SKILL.md"),
            ("my-skill", "SKILL.md"),
        )
        self.assertEqual(
            common.parse_skill_path('"/Users/alice/.agents/skills/my-skill/references/layout.md"'),
            ("my-skill", "references/layout.md"),
        )
        self.assertIsNone(common.parse_skill_path("/Users/alice/Code/demo-app/README.md"))

    def test_detect_project_nonexistent_paths(self):
        self.assertEqual(common.detect_project("/nonexistent/Code/demo-tools"), "demo-tools")
        self.assertEqual(common.detect_project("/nonexistent/Code/demo-app/README.md"), "demo-app")
        self.assertEqual(common.detect_project('"/nonexistent/Code/demo-tools"'), "demo-tools")

    def test_extract_skill_event_ignores_empty_colon_name(self):
        self.assertIsNone(
            common.extract_skill_event(
                "Skill",
                {"skill": "plugin:"},
                session_id="s1",
                source="claude",
                ts="2026-12-04T18:00:00Z",
            )
        )

    def test_split_model_effort(self):
        self.assertEqual(common.split_model_effort("gemini-4-neon-medium"), ("gemini-4-neon", "medium"))
        self.assertEqual(common.split_model_effort("claude-sonnet-5"), ("claude-sonnet-5", None))

    def test_skill_hook_ignores_normal_read_and_fingerprints_skill_read(self):
        with tempfile.TemporaryDirectory() as td:
            skill_md = Path(td) / "skills" / "my-skill" / "SKILL.md"
            skill_md.parent.mkdir(parents=True)
            skill_md.write_text("# my-skill\nline2\n", encoding="utf-8")

            # Non-skill read -> None
            ev_none = skill_hook.build_skill_event(
                {"tool_name": "Read", "session_id": "s1", "tool_input": {"file_path": "/tmp/foo.txt"}},
                source="claude",
            )
            self.assertIsNone(ev_none)

            # Skill read -> event with SHA-256 and line count
            ev = skill_hook.build_skill_event(
                {
                    "tool_name": "Read",
                    "session_id": "s1",
                    "cwd": td,
                    "tool_input": {"file_path": str(skill_md)},
                },
                source="claude",
            )
            assert ev is not None
            self.assertEqual(ev["skill"], "my-skill")
            self.assertEqual(ev["rel_path"], "SKILL.md")
            self.assertEqual(ev["file_lines"], 2)
            self.assertEqual(len(ev["file_sha256"]), 8)


class TestAntigravityShipper(unittest.TestCase):
    def test_incremental_ship_direct(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain = root / "brain"
            sess_logs = brain / "conv-123" / ".system_generated" / "logs"
            sess_logs.mkdir(parents=True)
            skill_md = root / "skills" / "my-skill" / "SKILL.md"
            skill_md.parent.mkdir(parents=True)
            skill_md.write_text("v1 content\n", encoding="utf-8")

            tp = sess_logs / "transcript.jsonl"
            line1 = {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-04T18:00:00Z",
                "step_index": 1,
                "model": "gemini-4-neon-medium",
                "input_tokens": 10000,
                "cache_read_tokens": 8000,
                "output_tokens": 300,
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": json.dumps(str(skill_md))}},
                ],
            }
            tp.write_text(json.dumps(line1) + "\n", encoding="utf-8")

            state = root / "agy-state.json"
            events = root / "events.jsonl"
            st1 = ship_agy.ship_transcripts(brain_dir=brain, state_path=state, events_path=events, direct=True)
            self.assertEqual(st1["files_shipped"], 1)
            self.assertEqual(st1["records_shipped"], 3)  # api_request + tool_result + skill_event

            # Second run with no new lines ships nothing
            st2 = ship_agy.ship_transcripts(brain_dir=brain, state_path=state, events_path=events, direct=True)
            self.assertEqual(st2["records_shipped"], 0)

            rows = [json.loads(l) for l in events.read_text(encoding="utf-8").splitlines()]
            kinds = [r["kind"] for r in rows]
            self.assertEqual(kinds, ["api_request", "tool_result", "skill_event"])
            self.assertEqual(rows[0]["model"], "gemini-4-neon")
            self.assertEqual(rows[0]["effort"], "medium")
            self.assertEqual(rows[2]["skill"], "my-skill")
            self.assertIsNotNone(rows[2]["file_sha256"])


class TestAgentOtelCLI(unittest.TestCase):
    def test_index_attribution_compare_and_backfill(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            events_path = root / "events.jsonl"
            db_path = root / "telemetry.sqlite"

            sample_events = [
                # Run 1 (v1, before 2026-12-04): my-skill SKILL.md + references/heavy.md
                {
                    "ts": "2026-12-01T10:00:00Z",
                    "source": "claude",
                    "kind": "skill_event",
                    "session": "sess-old",
                    "skill": "my-skill",
                    "rel_path": "SKILL.md",
                    "tool_name": "Skill",
                    "file_sha256": "aaaa1111",
                    "file_bytes": 8000,
                    "file_lines": 200,
                    "project": "demo-app",
                },
                {
                    "ts": "2026-12-01T10:00:05Z",
                    "source": "claude",
                    "kind": "api_request",
                    "session": "sess-old",
                    "request_id": "r1",
                    "model": "claude-sonnet-5",
                    "effort": "high",
                    "query_source": "repl_main_thread",
                    "tokens": {"input": 500, "cache_write": 9000, "cache_read": 20000, "output": 800},
                    "cost_usd": 0.12,
                },
                {
                    "ts": "2026-12-01T10:00:10Z",
                    "source": "claude",
                    "kind": "skill_event",
                    "session": "sess-old",
                    "skill": "my-skill",
                    "rel_path": "references/heavy.md",
                    "tool_name": "Read",
                    "file_sha256": "bbbb2222",
                    "file_bytes": 4000,
                    "file_lines": 100,
                    "project": "demo-app",
                },
                {
                    "ts": "2026-12-01T10:06:30Z",  # >300s gap -> idle bust
                    "source": "claude",
                    "kind": "api_request",
                    "session": "sess-old",
                    "request_id": "r2",
                    "model": "claude-sonnet-5",
                    "effort": "high",
                    "query_source": "repl_main_thread",
                    "tokens": {"input": 200, "cache_write": 4000, "cache_read": 25000, "output": 600},
                    "cost_usd": 0.08,
                },
                # Run 2 (v2, after 2026-12-04): restructured slim SKILL.md only
                {
                    "ts": "2026-12-04T15:00:00Z",
                    "source": "claude",
                    "kind": "skill_event",
                    "session": "sess-new",
                    "skill": "my-skill",
                    "rel_path": "SKILL.md",
                    "tool_name": "Skill",
                    "file_sha256": "cccc3333",
                    "file_bytes": 2500,
                    "file_lines": 60,
                    "project": "demo-app",
                },
                {
                    "ts": "2026-12-04T15:00:04Z",
                    "source": "claude",
                    "kind": "api_request",
                    "session": "sess-new",
                    "request_id": "r3",
                    "model": "claude-sonnet-5",
                    "effort": "high",
                    "query_source": "repl_main_thread",
                    "tokens": {"input": 300, "cache_write": 2500, "cache_read": 20000, "output": 500},
                    "cost_usd": 0.05,
                },
            ]
            events_path.write_text("\n".join(json.dumps(e) for e in sample_events) + "\n", encoding="utf-8")

            conn = agent_otel.open_db(db_path)
            try:
                n = agent_otel.ingest_events(conn, events_path)
                self.assertEqual(n, 6)

                runs = agent_otel.build_skill_windows(conn)
                self.assertEqual(len(runs), 2)
                old = next(r for r in runs if r["session_id"] == "sess-old")
                new = next(r for r in runs if r["session_id"] == "sess-new")
                self.assertEqual(old["turns"], 2)
                self.assertEqual(old["idle_gap_busts"], 1)
                self.assertEqual(old["version"], "aaaa1111")
                self.assertEqual(old["files"], ["SKILL.md", "references/heavy.md"])
                self.assertEqual(new["turns"], 1)
                self.assertEqual(new["version"], "cccc3333")
                self.assertEqual(new["files"], ["SKILL.md"])
            finally:
                conn.close()

            # Test CLI outputs
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = agent_otel.main(
                    ["--events", str(events_path), "--db", str(db_path), "skills", "--files", "--since", "30d"]
                )
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("my-skill", out)
            self.assertIn("references/heavy.md", out)
            self.assertIn("reach=  50%", out)

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = agent_otel.main(
                    ["--events", str(events_path), "--db", str(db_path), "compare", "--skill", "my-skill", "--by-version"]
                )
            self.assertEqual(rc2, 0)
            out2 = buf2.getvalue()
            self.assertIn("aaaa1111", out2)
            self.assertIn("cccc3333", out2)

            # Test Claude transcript backfill: streaming chunk dedupe + idempotency with conn
            proj_dir = root / "claude_projects" / "-Users-alice-Code-scratch"
            proj_dir.mkdir(parents=True)
            tr = proj_dir / "sess-bf.jsonl"
            tr_lines = [
                {
                    "type": "assistant",
                    "timestamp": "2026-12-04T19:00:00Z",
                    "cwd": "/Users/alice/Code/demo-tools",
                    "requestId": "req_bf1",
                    "message": {
                        "model": "claude-sonnet-5",
                        "usage": {
                            "input_tokens": 100,
                            "cache_creation_input_tokens": 1500,
                            "cache_read_input_tokens": 10000,
                            "output_tokens": 1,
                        },
                        "content": [],
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-04T19:00:01Z",
                    "cwd": "/Users/alice/Code/demo-tools",
                    "requestId": "req_bf1",
                    "message": {
                        "model": "claude-sonnet-5",
                        "usage": {
                            "input_tokens": 100,
                            "cache_creation_input_tokens": 1500,
                            "cache_read_input_tokens": 10000,
                            "output_tokens": 250,
                        },
                        "content": [
                            {"type": "tool_use", "name": "Skill", "input": {"skill": "my-skill"}},
                        ],
                    },
                },
            ]
            tr.write_text("\n".join(json.dumps(x) for x in tr_lines) + "\n", encoding="utf-8")
            conn2 = agent_otel.open_db(db_path)
            try:
                bf_stats = agent_otel.backfill_claude_transcripts(
                    events_path=events_path, projects_dir=root / "claude_projects", conn=conn2
                )
                self.assertEqual(bf_stats["api_requests"], 1)
                self.assertEqual(bf_stats["skill_events"], 1)

                agent_otel.ingest_events(conn2, events_path)
                row = conn2.execute(
                    "SELECT output_tokens FROM api_requests WHERE session_id = 'sess-bf' AND request_id = 'req_bf1'"
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row["output_tokens"], 250)

                # Re-running backfill with an indexed conn emits nothing duplicate
                bf_stats2 = agent_otel.backfill_claude_transcripts(
                    events_path=events_path, projects_dir=root / "claude_projects", conn=conn2
                )
                self.assertEqual(bf_stats2["api_requests"], 0)
                self.assertEqual(bf_stats2["skill_events"], 0)
            finally:
                conn2.close()


if __name__ == "__main__":
    unittest.main()
