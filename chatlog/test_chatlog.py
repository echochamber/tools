#!/usr/bin/env python3
"""Unit tests for chatlog discovery, role classification, FTS5 sanitization, and embedding sync."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

CHATLOG_PATH = Path(__file__).parent / "chatlog"
loader = importlib.machinery.SourceFileLoader("chatlog_mod", str(CHATLOG_PATH))
spec = importlib.util.spec_from_loader("chatlog_mod", loader)
assert spec is not None
chatlog = importlib.util.module_from_spec(spec)
loader.exec_module(chatlog)


def _create_agy_root(
    root: Path,
    summaries: list[tuple[str, str, str, str, int]],
    transcripts: dict[str, list[dict[str, object]]],
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / "conversation_summaries.db"
    c = sqlite3.connect(str(db_path))
    c.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT,
            workspace_uris TEXT,
            parent_conversation_id TEXT,
            nesting_depth INTEGER
        )
        """
    )
    c.executemany(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
        summaries,
    )
    c.commit()
    c.close()

    brain = root / "brain"
    brain.mkdir(parents=True, exist_ok=True)
    for cid, records in transcripts.items():
        logs = brain / cid / ".system_generated" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "transcript.jsonl").write_text(
            "\n".join(json.dumps(r) for r in records) + "\n",
            encoding="utf-8",
        )


class ChatlogTests(unittest.TestCase):
    def test_sanitize_fts_query_handles_hyphens_flags_and_edge_operators(self):
        self.assertEqual(chatlog.sanitize_fts_query("104291-883410"), '"104291-883410"')
        self.assertEqual(chatlog.sanitize_fts_query("--include-worktrees foo"), '"--include-worktrees" foo')
        self.assertEqual(chatlog.sanitize_fts_query("worktree OR sqlite"), "worktree OR sqlite")
        self.assertEqual(chatlog.sanitize_fts_query("and then what"), '"and" then what')
        self.assertEqual(chatlog.sanitize_fts_query("foo or"), 'foo "or"')
        self.assertEqual(chatlog.sanitize_fts_query("NOT found"), '"NOT" found')
        self.assertEqual(chatlog.sanitize_fts_query("foo AND OR bar"), 'foo "AND" "OR" bar')
        self.assertEqual(chatlog.sanitize_fts_query("AND"), '"AND"')
        self.assertEqual(chatlog.sanitize_fts_query("NEAR foo"), '"NEAR" foo')

    def test_fts5_search_executes_edge_and_hyphenated_queries(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "test.sqlite"
            conn = chatlog.open_db(db)
            conn.execute(
                "INSERT INTO turns(source, session_id, seq, ts, speaker, text) "
                "VALUES ('claude', 's1', 0, 1000, 'user', 'Check order 104291-883410 and then what was NOT found for foo or bar')"
            )
            conn.commit()
            for raw in ("104291-883410", "and then what", "foo or", "NOT found", "foo AND OR bar"):
                q = chatlog.sanitize_fts_query(raw)
                rows = conn.execute("SELECT rowid FROM turns_fts WHERE turns_fts MATCH ?", (q,)).fetchall()
                self.assertGreaterEqual(len(rows), 1, f"failed on {raw} -> {q}")
            conn.close()

    def test_iso_to_ts_normalizes_variable_fractional_seconds(self):
        ts_2 = chatlog._iso_to_ts("2026-12-08T05:42:00.12Z")
        ts_5 = chatlog._iso_to_ts("2026-12-08T05:42:00.12345Z")
        ts_9 = chatlog._iso_to_ts("2026-12-08T05:42:00.123456789+00:00")
        self.assertIsNotNone(ts_2)
        self.assertIsNotNone(ts_5)
        self.assertIsNotNone(ts_9)
        self.assertAlmostEqual(ts_2, ts_5, delta=0.01)
        self.assertAlmostEqual(ts_5, ts_9, delta=0.001)
        self.assertIsNone(chatlog._iso_to_ts(True))

    def test_claude_slice_filters_noise_preserves_prose_and_tails(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "sess.jsonl"
            records = [
                {"type": "api-request-blob", "payload": "x" * 500},
                {"parentUuid": "p1", "isSidechain": False, "attachment": {"type": "environment", "cwd": "/Users/dev/app"}},
                {"type": "user", "timestamp": "2026-11-30T10:00:00Z", "cwd": "/Users/dev/proj", "message": {"content": 'Hello world 104291-883410 with "attachment" word'}},
                {"type": "user", "timestamp": "2026-11-30T10:00:01Z", "message": {"content": [{"type": "tool_result", "content": "huge dump"}]}},
                {"type": "assistant", "timestamp": "2026-11-30T10:00:02Z", "message": {"content": [{"type": "thinking", "thinking": "secret"}, {"type": "text", "text": "Here is the answer."}]}},
            ]
            raw = "\n".join(json.dumps(r) for r in records) + "\n" + '{"type":"assistant","partial":'
            p.write_text(raw, encoding="utf-8")

            res = chatlog.parse_claude_slice((str(p), 0, 0))
            self.assertEqual(len(res["turns"]), 2)
            self.assertEqual(res["turns"][0][2], "user")
            self.assertIn("104291-883410", res["turns"][0][3])
            self.assertEqual(res["turns"][1][2], "assistant")
            self.assertEqual(res["turns"][1][3], "Here is the answer.")
            self.assertEqual(res["meta"]["cwd"], "/Users/dev/proj")

            with open(p, "a", encoding="utf-8") as f:
                f.write('false,"message":{"content":[{"type":"text","text":"Follow-up"}]}}\n')
            res2 = chatlog.parse_claude_slice((str(p), res["meta"]["new_offset"], 2))
            self.assertEqual(len(res2["turns"]), 1)
            self.assertEqual(res2["turns"][0][3], "Follow-up")

    def test_agy_step_format_keeps_user_request_and_planner_prose(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "transcript.jsonl"
            records = [
                {
                    "step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-08T05:42:00Z",
                    "content": "<USER_REQUEST>\nMake the badges calmer\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nlocal time\n</ADDITIONAL_METADATA>\n<SKILL>\nskill body\n</SKILL>",
                },
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-08T05:42:01Z",
                 "tool_calls": [{"name": "run_command", "args": {}}]},
                {"step_index": 2, "source": "MODEL", "type": "GENERIC", "content": "tool output dump"},
                {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-08T05:42:09Z",
                 "content": "Badges now use one width."},
                {"step_index": 4, "type": "SYSTEM_MESSAGE", "content": "system noise"},
            ]
            p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
            res = chatlog.parse_agy_slice((str(p), 0, 0))
            self.assertEqual(
                [(t[2], t[3]) for t in res["turns"]],
                [("user", "Make the badges calmer"), ("assistant", "Badges now use one width.")],
            )
            self.assertEqual(res["meta"]["first_prompt"], "Make the badges calmer")

    def test_agy_multi_root_discovery_merges_and_skips_symlinks(self):
        with tempfile.TemporaryDirectory() as td:
            root1 = Path(td) / "antigravity"
            root2 = Path(td) / "antigravity-cli"
            _create_agy_root(
                root1,
                summaries=[
                    ("conv-1", "Desktop session", '["file:///Users/dev/Code/app%20one"]', "", 0),
                    ("conv-sub", "Spawned helper", '["file:///Users/dev/Code/app"]', "conv-1", 1),
                ],
                transcripts={
                    "conv-1": [{"type": "USER_INPUT", "content": "<USER_REQUEST>Hi</USER_REQUEST>"}],
                    "conv-sub": [{"type": "USER_INPUT", "content": "<USER_REQUEST>Sub</USER_REQUEST>"}],
                },
            )
            _create_agy_root(
                root2,
                summaries=[
                    ("conv-2", "CLI session", '["file:///Users/dev/Code/cli-proj"]', "", 0),
                ],
                transcripts={
                    "conv-2": [{"type": "USER_INPUT", "content": "<USER_REQUEST>CLI hi</USER_REQUEST>"}],
                },
            )
            sym_target = Path(td) / "symlink_target"
            (sym_target / ".system_generated" / "logs").mkdir(parents=True)
            (sym_target / ".system_generated" / "logs" / "transcript.jsonl").write_text('{"type":"USER_INPUT","content":"x"}\n')
            os.symlink(sym_target, root2 / "brain" / "conv-sym")

            db = Path(td) / "index.sqlite"
            conn = chatlog.open_db(db)
            chatlog.sync_agy_metadata(conn, roots=(root1, root2))
            conn.commit()
            rows = {
                r["session_id"]: dict(r)
                for r in conn.execute("SELECT * FROM sessions WHERE source = 'agy'").fetchall()
            }
            conn.close()

            self.assertEqual(set(rows.keys()), {"conv-1", "conv-2", "conv-sub"})
            self.assertNotIn("conv-sym", rows)
            self.assertEqual(rows["conv-1"]["title"], "Desktop session")
            self.assertEqual(rows["conv-1"]["project"], "/Users/dev/Code/app one")
            self.assertEqual(rows["conv-1"]["role"], "interactive")
            self.assertEqual(rows["conv-2"]["title"], "CLI session")
            self.assertEqual(rows["conv-2"]["role"], "interactive")
            self.assertEqual(rows["conv-sub"]["role"], "subagent")

    def test_claude_discovery_roles_symlinks_and_post_turn_summary(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects = root / "projects"
            projects.mkdir()
            history = root / "history.jsonl"
            desktop = root / "desktop"
            desktop.mkdir()

            # 1. Non-subagent SDK/Paseo session (not in history.jsonl or Desktop) -> interactive
            app_dir = projects / "-Users-dev-Code-myapp"
            app_dir.mkdir()
            (app_dir / "sdk-sess.jsonl").write_text(
                json.dumps({"type": "user", "cwd": "/Users/dev/Code/myapp", "message": {"content": "hello"}}) + "\n",
                encoding="utf-8",
            )

            # 2. Temp-dir session (not in history.jsonl) -> bot via slug pre-classification
            tmp_dir = projects / "-private-tmp-auto-job"
            tmp_dir.mkdir()
            (tmp_dir / "bot-sess.jsonl").write_text(
                json.dumps({"type": "user", "cwd": "/private/tmp/auto-job", "message": {"content": "run"}}) + "\n",
                encoding="utf-8",
            )

            # 3. Temp-dir session that ALSO appears in history.jsonl -> still bot
            (projects / "-var-folders-ab-cd-T").mkdir()
            (projects / "-var-folders-ab-cd-T" / "var-sess.jsonl").write_text(
                json.dumps({"type": "user", "cwd": "/private/var/folders/ab/cd/T", "message": {"content": "test"}}) + "\n",
                encoding="utf-8",
            )
            history.write_text(
                json.dumps({"sessionId": "var-sess", "timestamp": "2026-12-01T00:00:00Z", "project": "/private/var/folders/ab/cd/T", "display": "temp test"}) + "\n",
                encoding="utf-8",
            )

            # 4. Desktop session with structured postTurnSummary and lead title pattern
            (app_dir / "lead-sess.jsonl").write_text(
                json.dumps({"type": "user", "cwd": "/Users/dev/Code/myapp", "message": {"content": "lead"}}) + "\n",
                encoding="utf-8",
            )
            (desktop / "local_1.json").write_text(
                json.dumps(
                    {
                        "cliSessionId": "lead-sess",
                        "title": "lead:nightly-release",
                        "cwd": "/Users/dev/Code/myapp",
                        "lastActivityAt": "2026-12-02T00:00:00Z",
                        "postTurnSummary": {
                            "status_category": "completed",
                            "status_detail": "Prepared release checklist",
                            "needs_action": "",
                        },
                    }
                ),
                encoding="utf-8",
            )
            (desktop / "local_2.json").write_text(
                json.dumps(
                    {
                        "cliSessionId": "sdk-sess",
                        "title": "Interactive check",
                        "cwd": "/Users/dev/Code/myapp",
                        "lastActivityAt": "2026-12-02T01:00:00Z",
                        "postTurnSummary": {"summary": "Verified cache invalidation"},
                    }
                ),
                encoding="utf-8",
            )

            # 5. Symlinked project dir and symlinked session file must both be skipped
            real_sym_target = root / "external_proj"
            real_sym_target.mkdir()
            (real_sym_target / "sym-dir-sess.jsonl").write_text('{"type":"user"}\n', encoding="utf-8")
            os.symlink(real_sym_target, projects / "-Users-dev-Code-worktree-link")
            sym_file_target = root / "external_file.jsonl"
            sym_file_target.write_text('{"type":"user"}\n', encoding="utf-8")
            os.symlink(sym_file_target, app_dir / "sym-file-sess.jsonl")

            cfg = {
                "embeddings": {"enabled": False, "model": chatlog.DEFAULT_EMBED_MODEL, "idle_timeout_seconds": 600},
                "bot_path_patterns": list(chatlog.DEFAULT_BOT_PATH_PATTERNS) + ["/opt/bots/"],
                "lead_title_patterns": [r"^lead:"],
            }
            conn = chatlog.open_db(root / "index.sqlite")
            chatlog.sync_claude_metadata(conn, projects_dir=projects, history_path=history, desktop_dir=desktop, cfg=cfg)
            conn.commit()
            rows = {
                r["session_id"]: dict(r)
                for r in conn.execute("SELECT * FROM sessions WHERE source = 'claude'").fetchall()
            }
            conn.close()

            self.assertEqual(set(rows.keys()), {"sdk-sess", "bot-sess", "var-sess", "lead-sess"})
            self.assertEqual(rows["sdk-sess"]["role"], "interactive")
            self.assertEqual(rows["sdk-sess"]["summary"], "Verified cache invalidation")
            self.assertEqual(rows["bot-sess"]["role"], "bot")
            self.assertEqual(rows["var-sess"]["role"], "bot")
            self.assertEqual(rows["lead-sess"]["role"], "lead")
            self.assertEqual(rows["lead-sess"]["summary"], "[completed] Prepared release checklist")

    def test_claude_role_version_migration_reclassifies_without_wiping_turns(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conn = chatlog.open_db(root / "index.sqlite")
            conn.execute(
                """
                INSERT INTO sessions(source, session_id, path, project, title, role, created_at, updated_at, transcript_exists)
                VALUES ('claude', 'old-sdk', '/nonexistent.jsonl', '/Users/dev/Code/app', 'Paseo session', 'bot', 100, 200, 1),
                       ('claude', 'old-tmp', '/nonexistent2.jsonl', '/private/tmp', 'Tmp run', 'interactive', 100, 200, 1)
                """
            )
            conn.execute(
                "INSERT INTO turns(source, session_id, seq, ts, speaker, text) VALUES ('claude', 'old-sdk', 0, 150, 'user', 'keep me')"
            )
            conn.commit()

            cfg = chatlog.load_config(root / "missing.json")
            chatlog.sync_claude_metadata(
                conn,
                projects_dir=root / "empty_projects",
                history_path=root / "missing_history.jsonl",
                desktop_dir=root / "empty_desktop",
                cfg=cfg,
            )
            conn.commit()

            roles = {
                r["session_id"]: r["role"]
                for r in conn.execute("SELECT session_id, role FROM sessions WHERE source = 'claude'").fetchall()
            }
            turns = conn.execute("SELECT text FROM turns WHERE session_id = 'old-sdk'").fetchall()
            ver = conn.execute("SELECT mtime_ns FROM file_state WHERE key = 'claude_role_version'").fetchone()
            conn.close()

            self.assertEqual(roles["old-sdk"], "interactive")
            self.assertEqual(roles["old-tmp"], "bot")
            self.assertEqual([t["text"] for t in turns], ["keep me"])
            self.assertIsNotNone(ver)
            self.assertEqual(ver["mtime_ns"], chatlog.CLAUDE_ROLE_VERSION)

    def test_codex_discovers_newest_state_db(self):
        with tempfile.TemporaryDirectory() as td:
            codex_dir = Path(td)
            for fname, sid, title, mtime in (
                ("state_4.sqlite", "old-id", "Older state DB", 1000.0),
                ("state_6.sqlite", "new-id", "Newer state DB", 2000.0),
            ):
                p = codex_dir / fname
                c = sqlite3.connect(str(p))
                c.execute(
                    """
                    CREATE TABLE threads (
                        id TEXT PRIMARY KEY, rollout_path TEXT, created_at INTEGER, updated_at INTEGER,
                        source TEXT, originator TEXT, cwd TEXT, title TEXT, first_user_message TEXT, preview TEXT
                    )
                    """
                )
                c.execute(
                    "INSERT INTO threads VALUES (?, ?, 1000, 2000, 'cli', 'codex', '/Users/dev/app', ?, 'hi', 'preview')",
                    (sid, "", title),
                )
                c.commit()
                c.close()
                os.utime(p, (mtime, mtime))

            conn = chatlog.open_db(Path(td) / "index.sqlite")
            chatlog.sync_codex_metadata(conn, codex_dir=codex_dir)
            conn.commit()
            rows = conn.execute("SELECT session_id, title FROM sessions WHERE source = 'codex'").fetchall()
            conn.close()
            self.assertEqual([(r["session_id"], r["title"]) for r in rows], [("new-id", "Newer state DB")])

    def test_config_roundtrip_permissions_env_override_and_malformed_warning(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "sub" / "config.json"
            prev = os.environ.pop("CHATLOG_EMBEDDINGS", None)
            try:
                cfg = chatlog.load_config(cfg_path)
                self.assertFalse(cfg["embeddings"]["enabled"])
                self.assertEqual(cfg["embeddings"]["idle_timeout_seconds"], 600)
                self.assertEqual(cfg["bot_path_patterns"], ["/tmp/", "/private/tmp/", "/var/folders/"])
                self.assertEqual(cfg["lead_title_patterns"], [])

                cfg["embeddings"]["enabled"] = True
                cfg["embeddings"]["idle_timeout_seconds"] = 300
                cfg["bot_path_patterns"] = ["/tmp/", "/opt/bots/"]
                cfg["lead_title_patterns"] = [r"^lead:"]
                chatlog.save_config(cfg, cfg_path)

                self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(cfg_path.parent.stat().st_mode), 0o700)

                reloaded = chatlog.load_config(cfg_path)
                self.assertTrue(reloaded["embeddings"]["enabled"])
                self.assertEqual(reloaded["embeddings"]["idle_timeout_seconds"], 300)
                self.assertEqual(reloaded["bot_path_patterns"], ["/tmp/", "/opt/bots/"])
                self.assertEqual(reloaded["lead_title_patterns"], [r"^lead:"])

                os.environ["CHATLOG_EMBEDDINGS"] = "0"
                self.assertFalse(chatlog.load_config(cfg_path)["embeddings"]["enabled"])

                cfg_path.write_text("{not valid json", encoding="utf-8")
                err = io.StringIO()
                with redirect_stderr(err):
                    fallback = chatlog.load_config(cfg_path)
                self.assertIn("warning", err.getvalue().lower())
                self.assertFalse(fallback["embeddings"]["enabled"])
            finally:
                if prev is None:
                    os.environ.pop("CHATLOG_EMBEDDINGS", None)
                else:
                    os.environ["CHATLOG_EMBEDDINGS"] = prev

    def test_cli_grep_invalid_regex_since_and_seq_output(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "index.sqlite"
            lock_path = Path(td) / "index.lock"
            conn = chatlog.open_db(db_path)
            conn.execute(
                "INSERT INTO sessions(source, session_id, project, title, role, created_at, updated_at, transcript_exists) "
                "VALUES ('claude', 'sess-1234', '/Users/dev/app', 'Search test', 'interactive', 1000, ?, 0)",
                (time.time(),),
            )
            conn.execute(
                "INSERT INTO turns(source, session_id, seq, ts, speaker, text) "
                "VALUES ('claude', 'sess-1234', 7, ?, 'assistant', 'Found target symbol ALPHA_KEY here.')",
                (time.time(),),
            )
            conn.commit()
            conn.close()

            with (
                mock.patch.object(chatlog, "DEFAULT_DB_PATH", db_path),
                mock.patch.object(chatlog, "DEFAULT_LOCK_PATH", lock_path),
                mock.patch.object(chatlog, "refresh_metadata", lambda *_a, **_kw: None),
                mock.patch.object(chatlog, "refresh_turns", lambda *_a, **_kw: (0, 0.0)),
            ):
                err = io.StringIO()
                with redirect_stderr(err):
                    rc_bad_rx = chatlog.main(["grep", "[unclosed", "--regex"])
                self.assertEqual(rc_bad_rx, 2)

                err2 = io.StringIO()
                with redirect_stderr(err2):
                    rc_bad_since = chatlog.main(["grep", "foo", "--since", "bad"])
                self.assertEqual(rc_bad_since, 2)

                out = io.StringIO()
                with redirect_stdout(out):
                    rc_ok = chatlog.main(["grep", "ALPHA_KEY", "--json"])
                self.assertEqual(rc_ok, 0)
                payload = json.loads(out.getvalue())
                self.assertEqual(payload["matches"][0]["seq"], 7)

                with mock.patch("shutil.which", return_value=None):
                    err3 = io.StringIO()
                    with redirect_stderr(err3):
                        rc_no_rg = chatlog.main(["grep", "ALPHA_KEY", "--include-tools"])
                    self.assertEqual(rc_no_rg, 1)
                    self.assertIn("rg", err3.getvalue())

    def test_cmd_show_indexes_incrementally_without_duplicating_turns(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "index.sqlite"
            lock_path = root / "index.lock"
            jsonl = root / "sess-show.jsonl"
            records = [
                {"type": "user", "timestamp": "2026-12-01T10:00:00Z", "cwd": "/Users/dev/app", "message": {"content": "First question"}},
                {"type": "assistant", "timestamp": "2026-12-01T10:00:05Z", "message": {"content": [{"type": "text", "text": "First answer"}]}},
            ]
            jsonl.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
            st = jsonl.stat()

            conn = chatlog.open_db(db_path)
            conn.execute(
                """
                INSERT INTO sessions(source, session_id, path, inode, mtime_ns, size, parsed_byte_offset,
                                     project, title, role, created_at, updated_at, transcript_exists)
                VALUES ('claude', 'sess-show-1', ?, ?, ?, ?, 0, '/Users/dev/app', 'Show test', 'interactive', 1000, 2000, 1)
                """,
                (str(jsonl), st.st_ino, st.st_mtime_ns, st.st_size),
            )
            conn.commit()
            conn.close()

            with (
                mock.patch.object(chatlog, "DEFAULT_DB_PATH", db_path),
                mock.patch.object(chatlog, "DEFAULT_LOCK_PATH", lock_path),
                mock.patch.object(chatlog, "refresh_metadata", lambda *_a, **_kw: None),
            ):
                out1 = io.StringIO()
                with redirect_stdout(out1):
                    self.assertEqual(chatlog.main(["show", "sess-show", "--json"]), 0)
                data1 = json.loads(out1.getvalue())
                self.assertEqual(data1["total_turns"], 2)

                # Calling show a second time must not duplicate already-parsed turns
                out2 = io.StringIO()
                with redirect_stdout(out2):
                    self.assertEqual(chatlog.main(["show", "sess-show", "--json"]), 0)
                data2 = json.loads(out2.getvalue())
                self.assertEqual(data2["total_turns"], 2)

    def test_start_daemon_checks_prereqs_and_fails_fast_on_early_exit(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = chatlog.load_config(root / "missing.json")
            missing_py = root / "missing-venv" / "bin" / "python"

            with mock.patch("shutil.which", return_value=None):
                with self.assertRaises(RuntimeError) as ctx:
                    chatlog._ensure_embed_venv(missing_py)
                self.assertIn("uv", str(ctx.exception))

            with mock.patch.object(chatlog, "EMBED_DAEMON_SCRIPT", root / "missing_daemon.py"):
                with self.assertRaises(RuntimeError) as ctx2:
                    chatlog._start_daemon(
                        cfg,
                        sock_path=root / "embed.sock",
                        pid_path=root / "embed.pid",
                        db_path=root / "index.sqlite",
                        embed_db_path=root / "embeddings.sqlite",
                        lock_path=root / "embed.lock",
                        log_path=root / "daemon.log",
                        venv_python=Path(sys.executable),
                    )
                self.assertIn("embed_daemon.py", str(ctx2.exception))

            # Early child exit fails fast and includes daemon.log tail
            fake_script = root / "bad_daemon.py"
            fake_script.write_text("import sys; print('boom startup trace', file=sys.stderr); sys.exit(3)\n", encoding="utf-8")
            fake_py = root / "py"
            fake_py.write_text("", encoding="utf-8")

            with (
                mock.patch.object(chatlog, "EMBED_DAEMON_SCRIPT", fake_script),
                mock.patch.object(chatlog, "_ensure_embed_venv", return_value=Path(sys.executable)),
            ):
                t0 = time.monotonic()
                with self.assertRaises(RuntimeError) as ctx3:
                    chatlog._start_daemon(
                        cfg,
                        sock_path=root / "embed.sock",
                        pid_path=root / "embed.pid",
                        db_path=root / "index.sqlite",
                        embed_db_path=root / "embeddings.sqlite",
                        lock_path=root / "embed.lock",
                        log_path=root / "daemon.log",
                        venv_python=fake_py,
                        startup_timeout=10.0,
                    )
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 3.0)
                self.assertIn("exited early", str(ctx3.exception))
                self.assertIn("boom startup trace", str(ctx3.exception))

    def test_fuse_hybrid_results_boosts_overlap_and_dedupes(self):
        vec_hits = [
            {
                "source": "claude",
                "session_id": "s1",
                "project": "~/Code/a",
                "title": "Token rotation",
                "seq_start": 4,
                "seq_end": 5,
                "ts": 2000.0,
                "user_preview": "how do we rotate tokens",
                "asst_preview": "use vault-cli",
                "score": 0.85,
            },
            {
                "source": "claude",
                "session_id": "s2",
                "project": "~/Code/b",
                "title": "Other",
                "seq_start": 0,
                "seq_end": 1,
                "ts": 1000.0,
                "user_preview": "something else",
                "asst_preview": "reply",
                "score": 0.90,
            },
        ]
        fts_hits = [
            {
                "source": "claude",
                "session_id": "s1",
                "seq": 5,
                "speaker": "assistant",
                "ts": 2000.0,
                "title": "Token rotation",
                "project": "~/Code/a",
                "snippet": "use [vault-cli]",
            }
        ]
        fused = chatlog.fuse_hybrid_results(vec_hits, fts_hits, limit=5, max_per_session=1)
        self.assertEqual(fused[0]["session_id"], "s1")
        self.assertEqual(fused[0]["matched_by"], "hybrid")
        self.assertEqual(fused[1]["session_id"], "s2")
        self.assertEqual(fused[1]["matched_by"], "vector")


class EmbeddingEngineTests(unittest.TestCase):
    def setUp(self):
        try:
            import numpy as np  # noqa: F401
        except ImportError:
            self.skipTest("numpy not installed in this python; run via ~/.cache/chatlog/embed-venv/bin/python")
        embed_path = Path(__file__).parent / "embed_daemon.py"
        eloader = importlib.machinery.SourceFileLoader("embed_daemon_mod", str(embed_path))
        espec = importlib.util.spec_from_loader("embed_daemon_mod", eloader)
        assert espec is not None
        self.ed = importlib.util.module_from_spec(espec)
        eloader.exec_module(self.ed)

    def _fake_vec(self, text: str):
        import numpy as np

        t = text.lower()
        return np.array(
            [
                1.0 if ("token" in t or "vault" in t or "rotate" in t) else 0.05,
                1.0 if ("worktree" in t or "git" in t or "prune" in t) else 0.05,
                1.0 if ("stripe" in t or "billing" in t) else 0.05,
                0.1,
            ],
            dtype=np.float32,
        )

    def test_sync_incremental_reparse_and_search(self):
        with tempfile.TemporaryDirectory() as td:
            idx_db = Path(td) / "index.sqlite"
            emb_db = Path(td) / "embeddings.sqlite"
            lock_p = Path(td) / "embed.lock"

            conn = chatlog.open_db(idx_db)
            conn.execute(
                """
                INSERT INTO sessions(source, session_id, project, title, role, created_at, updated_at, transcript_exists)
                VALUES ('claude', 's_sec', '/Users/dev/Code/sec', 'API tokens', 'interactive', 1000, 2000, 1),
                       ('agy', 's_wt', '/Users/dev/Code/wt', 'Git cleanup', 'interactive', 1000, 2500, 1)
                """
            )
            conn.execute(
                """
                INSERT INTO turns(source, session_id, seq, ts, speaker, text) VALUES
                ('claude', 's_sec', 0, 1900, 'user', 'How should agents request an HTTP token?'),
                ('claude', 's_sec', 1, 1950, 'assistant', 'Use vault-cli so raw tokens stay out of agent env.'),
                ('agy', 's_wt', 0, 2400, 'user', 'Too many stale git worktrees piling up')
                """
            )
            conn.commit()

            eng = self.ed.EmbeddingEngine(
                index_db_path=idx_db,
                embed_db_path=emb_db,
                lock_path=lock_p,
                model_name="fake-model",
                embed_passages_fn=lambda texts: [self._fake_vec(x) for x in texts],
                embed_query_fn=self._fake_vec,
            )
            res1 = eng.sync()
            self.assertEqual(res1["sessions_updated"], 2)
            self.assertEqual(res1["chunks_added"], 2)

            # Second sync with no new turns is a no-op
            res2 = eng.sync()
            self.assertEqual(res2["sessions_updated"], 0)
            self.assertEqual(res2["chunks_added"], 0)

            hits = eng.search("rotate api token credentials", top_k=5)["results"]
            self.assertEqual(hits[0]["session_id"], "s_sec")
            self.assertEqual((hits[0]["seq_start"], hits[0]["seq_end"]), (0, 1))

            # Append assistant reply to s_wt (which ended with user turn) -> re-chunks cleanly
            conn.execute(
                "INSERT INTO turns(source, session_id, seq, ts, speaker, text) "
                "VALUES ('agy', 's_wt', 1, 2600, 'assistant', 'Run git worktree prune weekly to clean stale directories.')"
            )
            conn.commit()
            res3 = eng.sync()
            self.assertEqual(res3["sessions_updated"], 1)
            self.assertEqual(res3["total_chunks"], 2)
            wt_hits = eng.search("prune worktrees", top_k=5)["results"]
            self.assertEqual(wt_hits[0]["session_id"], "s_wt")
            self.assertIn("git worktree prune", wt_hits[0]["asst_preview"])

            # Re-parse s_sec with AUTOINCREMENT higher IDs -> old chunks are replaced, not duplicated
            conn.execute("DELETE FROM turns WHERE source = 'claude' AND session_id = 's_sec'")
            conn.execute(
                """
                INSERT INTO turns(source, session_id, seq, ts, speaker, text) VALUES
                ('claude', 's_sec', 0, 1900, 'user', 'How should agents rotate API tokens?'),
                ('claude', 's_sec', 1, 1950, 'assistant', 'Rotate via vault-cli monthly.')
                """
            )
            conn.commit()
            res4 = eng.sync()
            self.assertEqual(res4["sessions_updated"], 1)
            self.assertEqual(res4["total_chunks"], 2)
            cnt_sec = eng.embed_conn.execute(
                "SELECT COUNT(*) FROM chunks WHERE source = 'claude' AND session_id = 's_sec'"
            ).fetchone()[0]
            self.assertEqual(cnt_sec, 1)

            eng.embed_conn.close()
            conn.close()

    def test_atomic_commit_prevents_partial_chunks_on_error(self):
        with tempfile.TemporaryDirectory() as td:
            idx_db = Path(td) / "index.sqlite"
            emb_db = Path(td) / "embeddings.sqlite"
            lock_p = Path(td) / "embed.lock"

            conn = chatlog.open_db(idx_db)
            conn.execute(
                "INSERT INTO sessions(source, session_id, project, title, role, created_at, updated_at, transcript_exists) "
                "VALUES ('claude', 's_fail', '/Users/dev/Code/app', 'Atomic test', 'interactive', 1000, 2000, 1)"
            )
            conn.execute(
                "INSERT INTO turns(source, session_id, seq, ts, speaker, text) VALUES "
                "('claude', 's_fail', 0, 1900, 'user', 'hello'), "
                "('claude', 's_fail', 1, 1950, 'assistant', 'world')"
            )
            conn.commit()
            conn.close()

            def failing_embed(_texts):
                raise RuntimeError("boom during embed")

            eng = self.ed.EmbeddingEngine(
                index_db_path=idx_db,
                embed_db_path=emb_db,
                lock_path=lock_p,
                model_name="fake-model",
                embed_passages_fn=failing_embed,
                embed_query_fn=self._fake_vec,
            )
            with self.assertRaises(RuntimeError):
                eng.sync()
            self.assertEqual(eng.embed_conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0], 0)
            self.assertEqual(eng.embed_conn.execute("SELECT COUNT(*) FROM embedded_sessions").fetchone()[0], 0)
            eng.embed_conn.close()

    def test_startup_dedupe_migration_cleans_legacy_duplicates(self):
        import numpy as np

        with tempfile.TemporaryDirectory() as td:
            emb_db = Path(td) / "embeddings.sqlite"
            vec_bytes = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float16).tobytes()

            # Build a legacy v1 embeddings.sqlite without chunk_idx, min_turn_id, or unique index
            c = sqlite3.connect(str(emb_db))
            c.executescript(
                """
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO meta VALUES ('model', 'fake-model'), ('chunk_version', '1');
                CREATE TABLE embedded_sessions (
                    source TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    max_turn_id INTEGER NOT NULL DEFAULT 0,
                    last_seq_start INTEGER NOT NULL DEFAULT 0,
                    ended_with_user INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (source, session_id)
                );
                CREATE TABLE chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    project TEXT NOT NULL,
                    title TEXT NOT NULL,
                    seq_start INTEGER NOT NULL,
                    seq_end INTEGER NOT NULL,
                    max_turn_id INTEGER NOT NULL,
                    ts REAL NOT NULL,
                    user_preview TEXT NOT NULL,
                    asst_preview TEXT NOT NULL,
                    vec BLOB NOT NULL
                );
                """
            )
            rows = [
                # Interrupted-commit duplicate pair + legitimate second window for (0, 1)
                ("agy", "s1", "interactive", "/Users/dev/a", "T", 0, 1, 10, 100.0, "u1", "primary reply", vec_bytes),
                ("agy", "s1", "interactive", "/Users/dev/a", "T", 0, 1, 10, 100.0, "u1", "...continuation", vec_bytes),
                ("agy", "s1", "interactive", "/Users/dev/a", "T", 0, 1, 10, 100.0, "u1", "primary reply", vec_bytes),
                ("agy", "s1", "interactive", "/Users/dev/a", "T", 0, 1, 10, 100.0, "u1", "...continuation", vec_bytes),
                # Stale max_turn_id copy alongside fresher re-parsed copy for (2, 3)
                ("agy", "s1", "interactive", "/Users/dev/a", "T", 2, 3, 12, 200.0, "u2", "old reply", vec_bytes),
                ("agy", "s1", "interactive", "/Users/dev/a", "T", 2, 3, 50, 200.0, "u2", "new reply", vec_bytes),
            ]
            c.executemany(
                "INSERT INTO chunks(source, session_id, role, project, title, seq_start, seq_end, max_turn_id, ts, user_preview, asst_preview, vec) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            c.commit()
            c.close()

            conn1 = self.ed.open_embed_db(emb_db, "fake-model")
            kept = conn1.execute(
                "SELECT seq_start, seq_end, chunk_idx, max_turn_id, asst_preview FROM chunks ORDER BY seq_start, chunk_idx"
            ).fetchall()
            self.assertEqual(len(kept), 3)
            self.assertEqual([(r["seq_start"], r["chunk_idx"], r["asst_preview"]) for r in kept], [
                (0, 0, "primary reply"),
                (0, 1, "...continuation"),
                (2, 0, "new reply"),
            ])
            conn1.close()

            # Re-opening is idempotent and preserves all 3 rows
            conn2 = self.ed.open_embed_db(emb_db, "fake-model")
            self.assertEqual(conn2.execute("SELECT COUNT(*) FROM chunks").fetchone()[0], 3)
            conn2.close()

    def test_cleanup_files_respects_pid_ownership(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sock_p = root / "embed.sock"
            pid_p = root / "embed.pid"
            sock_p.write_text("", encoding="utf-8")
            pid_p.write_text(json.dumps({"pid": os.getpid() + 99999}), encoding="utf-8")

            dummy = self.ed.EmbedUnixServer.__new__(self.ed.EmbedUnixServer)
            dummy.sock_path = sock_p
            dummy.pid_path = pid_p

            # Another process owns the pidfile -> must NOT unlink either file
            dummy.cleanup_files()
            self.assertTrue(sock_p.exists())
            self.assertTrue(pid_p.exists())

            # Current process owns the pidfile -> unlinks both
            pid_p.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
            dummy.cleanup_files()
            self.assertFalse(sock_p.exists())
            self.assertFalse(pid_p.exists())

    def test_server_active_request_blocks_idle_shutdown(self):
        dummy = self.ed.EmbedUnixServer.__new__(self.ed.EmbedUnixServer)
        dummy.idle_timeout = 5
        dummy.last_activity = time.monotonic() - 100.0
        dummy._activity_lock = threading.Lock()
        dummy._active_requests = 0

        self.assertTrue(dummy.should_idle_shutdown())
        dummy.begin_request()
        dummy.last_activity = time.monotonic() - 100.0
        self.assertFalse(dummy.should_idle_shutdown())
        dummy.end_request()
        self.assertFalse(dummy.should_idle_shutdown())


if __name__ == "__main__":
    unittest.main()
