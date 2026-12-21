#!/usr/bin/env python3
"""Unit tests for secret-lease proxy server, client library, and daemon handoff."""

from __future__ import annotations

import base64
import http.client
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
SECRET_LEASE_BIN = HERE / "secret-lease"


def load_secret_lease_module():
    loader = importlib.machinery.SourceFileLoader("secret_lease_mod", str(SECRET_LEASE_BIN))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


sl = load_secret_lease_module()
sys.path.insert(0, str(HERE))
import secret_lease_client as slc  # noqa: E402


DUMMY_SECRET = "dummy-bot-token+abc/xyz=123"


class StubUpstream:
    """Local plain HTTP server acting as the upstream API for tests."""

    def __init__(self) -> None:
        self.received: list[dict] = []
        self.channel_guilds = {"222": "111", "333": "999"}
        parent = self

        class StubHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                body = self.rfile.read(length) if length > 0 else b""
                parent.received.append(
                    {
                        "method": method,
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                    }
                )

                if self.path == "/api/v10/redirect":
                    self.send_response(302)
                    self.send_header("Location", "https://evil.example/steal")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                if self.path == "/api/v10/echo-secret":
                    url_enc = urllib.parse.quote(DUMMY_SECRET, safe="")
                    b64 = base64.b64encode(DUMMY_SECRET.encode("utf-8")).decode("ascii")
                    payload = json.dumps(
                        {"raw": DUMMY_SECRET, "url": url_enc, "b64": b64}
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("X-Upstream-Leak", f"token={DUMMY_SECRET}")
                    self.send_header("Set-Cookie", "session=bad")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                if method == "GET" and self.path.startswith("/api/v10/channels/"):
                    cid = self.path.rsplit("/", 1)[-1]
                    if cid in parent.channel_guilds:
                        payload = json.dumps(
                            {"id": cid, "guild_id": parent.channel_guilds[cid]}
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return

                payload = json.dumps({"ok": True, "method": method, "path": self.path}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if method != "HEAD":
                    self.wfile.write(payload)

            def do_GET(self) -> None:
                self._handle("GET")

            def do_HEAD(self) -> None:
                self._handle("HEAD")

            def do_POST(self) -> None:
                self._handle("POST")

            def do_PUT(self) -> None:
                self._handle("PUT")

            def do_PATCH(self) -> None:
                self._handle("PATCH")

            def do_DELETE(self) -> None:
                self._handle("DELETE")

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def connection_factory(self, host: str, port: int) -> http.client.HTTPConnection:
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)


class SecretLeaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = self.tmp.name
        self.stub = StubUpstream()
        self.profile = {
            "kind": "discord",
            "gcp_config": "default",
            "gcp_project": "example-project",
            "gcp_secret": "demo-bot-token",
            "upstream": "https://discord.com",
            "allowed_path_prefixes": ["/api/v10/"],
            "auth_header": "Authorization",
            "auth_value_template": "Bot {secret}",
            "default_ttl": "2h",
            "max_ttl": "4h",
        }
        self._servers: list[tuple[sl.LeaseServer, threading.Thread]] = []

    def tearDown(self) -> None:
        for srv, t in self._servers:
            srv.request_shutdown()
            t.join(timeout=3)
        self.stub.close()
        self.tmp.cleanup()

    def _start_server(
        self,
        mode: str = "ro",
        ttl_seconds: int = 120,
        guild: str | None = None,
        expiry_poll_interval: float = 30.0,
    ) -> sl.LeaseServer:
        srv = sl.LeaseServer(
            profile_name="demobot",
            profile=self.profile,
            secret=DUMMY_SECRET,
            mode=mode,
            ttl_seconds=ttl_seconds,
            state_dir=self.state_dir,
            guild=guild,
            connection_factory=self.stub.connection_factory,
            expiry_poll_interval=expiry_poll_interval,
        )
        t = threading.Thread(target=srv.serve, daemon=True)
        t.start()
        self._servers.append((srv, t))
        return srv

    def _raw_request(
        self,
        srv: sl.LeaseServer,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        hdrs = {
            "Host": f"127.0.0.1:{srv.port}",
            "X-Secret-Lease": srv.lease_token,
        }
        if headers is not None:
            hdrs = dict(headers)
        conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = b"" if method == "HEAD" else resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
        finally:
            conn.close()

    def test_ro_get_injects_auth_and_strips_caller_auth(self) -> None:
        srv = self._start_server(mode="ro")
        status, _, data = self._raw_request(
            srv,
            "GET",
            "/api/v10/users/@me?with_counts=true",
            headers={
                "Host": f"127.0.0.1:{srv.port}",
                "X-Secret-Lease": srv.lease_token,
                "Authorization": "Bot spoofed",
                "Cookie": "secret=1",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["path"], "/api/v10/users/@me?with_counts=true")
        fwd = self.stub.received[-1]["headers"]
        self.assertEqual(fwd["authorization"], f"Bot {DUMMY_SECRET}")
        self.assertEqual(fwd["host"], "discord.com")
        self.assertEqual(fwd["user-agent"], "secret-lease/1.0")
        self.assertNotIn("x-secret-lease", fwd)
        self.assertNotIn("cookie", fwd)

    def test_ro_blocks_writes_and_rw_allows_them(self) -> None:
        ro = self._start_server(mode="ro")
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            status, _, data = self._raw_request(ro, method, "/api/v10/channels/222/messages", body=b"{}")
            self.assertEqual(status, 403)
            err = json.loads(data)
            self.assertEqual(err["error"], "write_blocked_by_ro_lease")
            self.assertIn("secret-lease start demobot --rw", err["message"])
        ro.request_shutdown()

        rw = self._start_server(mode="rw")
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            status, _, _ = self._raw_request(rw, method, "/api/v10/channels/222/messages", body=b"{}")
            self.assertEqual(status, 200)

    def test_discord_guild_write_scoping(self) -> None:
        srv = self._start_server(mode="rw", guild="111")

        # Allowed guild direct write
        st, _, _ = self._raw_request(srv, "PATCH", "/api/v10/guilds/111/channels", body=b"{}")
        self.assertEqual(st, 200)

        # Allowed channel write via upstream guild lookup (cached after first)
        st, _, _ = self._raw_request(srv, "POST", "/api/v10/channels/222/messages", body=b"{}")
        self.assertEqual(st, 200)

        # Denied different guild
        st, _, data = self._raw_request(srv, "PATCH", "/api/v10/guilds/999/channels", body=b"{}")
        self.assertEqual(st, 403)
        self.assertEqual(json.loads(data)["error"], "write_outside_guild_scope")

        # Denied channel in another guild
        st, _, data = self._raw_request(srv, "POST", "/api/v10/channels/333/messages", body=b"{}")
        self.assertEqual(st, 403)
        self.assertEqual(json.loads(data)["error"], "write_outside_guild_scope")

        # Denied unrelated write path
        st, _, data = self._raw_request(srv, "POST", "/api/v10/webhooks/1/2", body=b"{}")
        self.assertEqual(st, 403)
        self.assertEqual(json.loads(data)["error"], "write_outside_guild_scope")

        # GET remains allowed on any valid prefix
        st, _, _ = self._raw_request(srv, "GET", "/api/v10/channels/333")
        self.assertEqual(st, 200)

    def test_header_defenses(self) -> None:
        srv = self._start_server(mode="ro")

        # Wrong Host
        st, _, _ = self._raw_request(
            srv,
            "GET",
            "/api/v10/users/@me",
            headers={"Host": f"evil.local:{srv.port}", "X-Secret-Lease": srv.lease_token},
        )
        self.assertEqual(st, 403)

        # Wrong / missing lease token
        st, _, _ = self._raw_request(
            srv,
            "GET",
            "/api/v10/users/@me",
            headers={"Host": f"127.0.0.1:{srv.port}", "X-Secret-Lease": "wrong"},
        )
        self.assertEqual(st, 403)

        # Browser CSRF headers
        for hdr in ("Origin", "Referer", "Sec-Fetch-Site", "Sec-Fetch-Mode", "Sec-Fetch-Dest"):
            st, _, _ = self._raw_request(
                srv,
                "GET",
                "/api/v10/users/@me",
                headers={
                    "Host": f"127.0.0.1:{srv.port}",
                    "X-Secret-Lease": srv.lease_token,
                    hdr: "https://evil.example",
                },
            )
            self.assertEqual(st, 403, f"expected 403 for header {hdr}")

    def test_path_defenses(self) -> None:
        srv = self._start_server(mode="ro")
        bad_paths = [
            "/api/v10/../oauth2/token",
            "/api/v10/%2e%2e/oauth2/token",
            "/api/v10/%2f/users",
            "//discord.com/api/v10/users/@me",
            "/api/v10//users/@me",
            "https://evil.com/api/v10/users/@me",
            "/oauth2/authorize",
            "/api/v10/users\\@me",
        ]
        for bad in bad_paths:
            st, _, _ = self._raw_request(srv, "GET", bad)
            self.assertEqual(st, 403, f"expected 403 for path {bad}")

    def test_redirect_not_followed(self) -> None:
        srv = self._start_server(mode="ro")
        st, hdrs, _ = self._raw_request(srv, "GET", "/api/v10/redirect")
        self.assertEqual(st, 302)
        self.assertEqual(hdrs.get("location"), "https://evil.example/steal")
        self.assertEqual(len(self.stub.received), 1)

    def test_response_and_audit_scrubbing(self) -> None:
        srv = self._start_server(mode="ro")
        st, hdrs, data = self._raw_request(srv, "GET", "/api/v10/echo-secret")
        self.assertEqual(st, 200)
        self.assertNotIn(DUMMY_SECRET.encode("utf-8"), data)
        self.assertNotIn(urllib.parse.quote(DUMMY_SECRET, safe="").encode("utf-8"), data)
        self.assertNotIn(base64.b64encode(DUMMY_SECRET.encode("utf-8")), data)
        self.assertEqual(int(hdrs["content-length"]), len(data))
        self.assertEqual(hdrs.get("x-upstream-leak"), "token=[REDACTED_SECRET]")
        self.assertNotIn("set-cookie", hdrs)

        # The proxy writes the audit line after it has sent the response, so wait for it.
        audit_path = Path(self.state_dir) / "audit.jsonl"
        deadline = time.monotonic() + 5.0
        audit_text = ""
        while time.monotonic() < deadline:
            audit_text = audit_path.read_text(encoding="utf-8") if audit_path.is_file() else ""
            if "/api/v10/echo-secret" in audit_text:
                break
            time.sleep(0.02)
        self.assertNotIn(DUMMY_SECRET, audit_text)
        self.assertIn("/api/v10/echo-secret", audit_text)

    def test_ttl_expiry_and_cleanup(self) -> None:
        srv = self._start_server(mode="ro", ttl_seconds=1)
        state_file = Path(self.state_dir) / "demobot.json"
        self.assertTrue(state_file.is_file())
        time.sleep(1.25)
        # Either proxy already shut down or responds 410 if timer hasn't closed socket yet.
        try:
            st, _, _ = self._raw_request(srv, "GET", "/api/v10/users/@me")
            self.assertEqual(st, 410)
        except OSError:
            pass
        time.sleep(0.2)
        self.assertFalse(state_file.exists())

    def test_wall_clock_expiry_watchdog_handles_sleep_without_requests(self) -> None:
        import datetime

        srv = self._start_server(mode="ro", ttl_seconds=600, expiry_poll_interval=0.05)
        state_file = Path(self.state_dir) / "demobot.json"
        self.assertTrue(state_file.is_file())
        # Simulate macOS sleep: monotonic deadline still has ~10m left, but wall-clock passed expires_at.
        srv.expires_at_dt = sl.utc_now() - datetime.timedelta(seconds=1)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and (state_file.exists() or srv._secret != ""):
            time.sleep(0.03)
        self.assertFalse(state_file.exists())
        self.assertEqual(srv._secret, "")

    def test_wall_clock_expiry_rejected_immediately_on_request(self) -> None:
        import datetime

        srv = self._start_server(mode="ro", ttl_seconds=600, expiry_poll_interval=30.0)
        # Confirm server is up and the 30s watchdog is sleeping before simulating clock jump.
        st0, _, _ = self._raw_request(srv, "GET", "/api/v10/users/@me")
        self.assertEqual(st0, 200)
        srv.expires_at_dt = sl.utc_now() - datetime.timedelta(seconds=1)
        st, _, data = self._raw_request(srv, "GET", "/api/v10/users/@me")
        self.assertEqual(st, 410)
        self.assertIn(b"lease_expired", data)
        deadline = time.monotonic() + 3.0
        state_file = Path(self.state_dir) / "demobot.json"
        while time.monotonic() < deadline and state_file.exists():
            time.sleep(0.03)
        self.assertFalse(state_file.exists())

    def test_prune_stale_signals_expired_daemon_and_cleans_orphans(self) -> None:
        import datetime

        past = sl.iso_utc(sl.utc_now() - datetime.timedelta(seconds=10))
        future = sl.iso_utc(sl.utc_now() + datetime.timedelta(seconds=300))

        expired_path = Path(self.state_dir) / "orphan-expired.json"
        expired_path.write_text(
            json.dumps({"profile": "orphan-expired", "pid": 424242, "expires_at": past}),
            encoding="utf-8",
        )
        live_path = Path(self.state_dir) / "active-bot.json"
        live_path.write_text(
            json.dumps({"profile": "active-bot", "pid": 525252, "expires_at": future}),
            encoding="utf-8",
        )

        killed: list[tuple[int, int]] = []

        def fake_is_pid(pid: int) -> bool:
            return pid in (424242, 525252)

        def fake_kill(pid: int, sig: int) -> None:
            killed.append((pid, sig))

        with mock.patch.object(sl, "is_pid_secret_lease", side_effect=fake_is_pid), \
             mock.patch.object(sl.os, "kill", side_effect=fake_kill):
            pruned = sl.prune_expired_state_files(self.state_dir)

        self.assertEqual(pruned, 1)
        self.assertEqual(killed, [(424242, signal.SIGTERM)])
        self.assertFalse(expired_path.exists())
        self.assertTrue(live_path.exists())

    def test_client_library(self) -> None:
        missing = slc.LeaseClient("missing", state_dir=self.state_dir)
        with self.assertRaises(slc.LeaseUnavailableError):
            missing.get("/api/v10/users/@me")

        self._start_server(mode="ro")
        client = slc.LeaseClient("demobot", state_dir=self.state_dir)
        resp = client.get("/api/v10/users/@me")
        self.assertEqual(resp.status, 200)
        self.assertTrue(resp.json()["ok"])

        with self.assertRaises(slc.LeaseDeniedError) as ctx:
            client.post("/api/v10/channels/222/messages", json_body={"content": "hi"})
        self.assertIn("secret-lease start demobot --rw", str(ctx.exception))

    def test_serve_subprocess_pipe_no_env_leak(self) -> None:
        canary = "CANARY_SUBPROC_SECRET_98765"
        proc = subprocess.Popen(
            ["/usr/bin/python3", "-I", str(SECRET_LEASE_BIN), "_serve"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            close_fds=True,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            payload = {
                "profile_name": "demobot",
                "profile": self.profile,
                "secret": canary,
                "mode": "ro",
                "ttl_seconds": 30,
                "state_dir": self.state_dir,
                "guild": None,
            }
            proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
            proc.stdin.flush()
            proc.stdin.close()

            ready_line = proc.stdout.readline().decode("utf-8").strip()
            ready = json.loads(ready_line)
            self.assertTrue(ready["ok"])
            self.assertTrue((Path(self.state_dir) / "demobot.json").is_file())

            ps_out = subprocess.run(
                ["/bin/ps", "eww", "-p", str(proc.pid)],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            self.assertNotIn(canary, ps_out)

            st_text = Path(self.state_dir, "demobot.json").read_text(encoding="utf-8")
            self.assertNotIn(canary, st_text)

            # Ensure _serve stays alive after closing stdin and redirecting stdio to /dev/null.
            time.sleep(0.15)
            self.assertIsNone(proc.poll())
            client = slc.LeaseClient("demobot", state_dir=self.state_dir)
            with self.assertRaises(slc.LeaseDeniedError):
                client.post("/api/v10/users/@me", json_body={})
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()
            try:
                os.kill(proc.pid, signal.SIGTERM)
            except OSError:
                pass
            proc.wait(timeout=5)


    def test_session_scoping_written_to_state_and_cli_flags(self) -> None:
        args1 = sl.build_parser().parse_args(["start", "demobot", "--session", "5463d1e5"])
        self.assertEqual(args1.session, "5463d1e5")
        args2 = sl.build_parser().parse_args(["start", "demobot", "--agent", "71721853-848f"])
        self.assertEqual(args2.session, "71721853-848f")

        srv = sl.LeaseServer(
            profile_name="demobot",
            profile=self.profile,
            secret=DUMMY_SECRET,
            mode="ro",
            ttl_seconds=60,
            state_dir=self.state_dir,
            session="5463d1e5-0b6c",
            connection_factory=self.stub.connection_factory,
        )
        t = threading.Thread(target=srv.serve, daemon=True)
        t.start()
        self._servers.append((srv, t))
        state = json.loads((Path(self.state_dir) / "demobot.json").read_text(encoding="utf-8"))
        self.assertEqual(state["session"], "5463d1e5-0b6c")

    def test_operator_name_appears_in_denials(self) -> None:
        srv = sl.LeaseServer(
            profile_name="demobot",
            profile=self.profile,
            secret=DUMMY_SECRET,
            mode="ro",
            ttl_seconds=60,
            state_dir=self.state_dir,
            connection_factory=self.stub.connection_factory,
            operator="alex",
        )
        t = threading.Thread(target=srv.serve, daemon=True)
        t.start()
        self._servers.append((srv, t))
        _, _, data = self._raw_request(srv, "POST", "/api/v10/channels/222/messages", body=b"{}")
        self.assertIn("Stop and ask alex to run in their terminal", json.loads(data)["message"])

        self.assertEqual(sl.operator_name({"operator": " alex "}), "alex")
        self.assertEqual(sl.operator_name({}), "the user")
        self.assertEqual(sl.operator_name(None), "the user")

        client = slc.LeaseClient("missing", state_dir=self.state_dir, operator="alex")
        with self.assertRaises(slc.LeaseUnavailableError) as ctx:
            client.get("/api/v10/users/@me")
        self.assertIn("Ask alex to run: secret-lease start missing", str(ctx.exception))

    def test_profiles_config_lookup(self) -> None:
        user_path = os.path.join(self.state_dir, "user", "profiles.json")
        empty_dir = os.path.join(self.state_dir, "empty")
        os.makedirs(empty_dir)
        self.assertEqual(sl.resolve_profiles_path(empty_dir, user_path), user_path)

        sibling = Path(empty_dir) / "profiles.json"
        sibling.write_text(json.dumps({"operator": "alex", "profiles": {}}), encoding="utf-8")
        self.assertEqual(sl.resolve_profiles_path(empty_dir, user_path), str(sibling))
        self.assertEqual(slc.load_operator(str(sibling)), "alex")
        self.assertEqual(slc.load_operator(user_path), "the user")

        with self.assertRaises(ValueError) as ctx:
            sl.load_profiles(user_path)
        self.assertIn("profiles.example.json", str(ctx.exception))

    def test_agent_env_blocks_start_and_stop(self) -> None:
        self.assertIsNone(sl.detect_agent_env({}))
        self.assertIsNone(sl.detect_agent_env({"PASEO_WORKSPACE_ID": "ws-123", "CLAUDECODE": "  "}))
        for var in sl.AGENT_ENV_VARS:
            self.assertEqual(sl.detect_agent_env({var: "1"}), var)

        # Subprocess check: indirect invocation from an agent environment is blocked by the CLI itself.
        for subcmd in (["start", "demobot"], ["stop", "demobot"], ["stop", "--all"]):
            env = {k: v for k, v in os.environ.items() if k not in sl.AGENT_ENV_VARS}
            env["CLAUDECODE"] = "1"
            proc = subprocess.run(
                ["/usr/bin/python3", "-I", str(SECRET_LEASE_BIN), *subcmd],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 2, f"expected rc=2 for {subcmd}: {proc.stderr}")
            self.assertIn("human-only", proc.stderr)
            self.assertIn("CLAUDECODE", proc.stderr)

    def test_session_scoping_enforced_in_proxy_client_and_req(self) -> None:
        srv = sl.LeaseServer(
            profile_name="demobot",
            profile=self.profile,
            secret=DUMMY_SECRET,
            mode="ro",
            ttl_seconds=60,
            state_dir=self.state_dir,
            session="5463d1e5-0b6c",
            operator="alex",
            connection_factory=self.stub.connection_factory,
        )
        t = threading.Thread(target=srv.serve, daemon=True)
        t.start()
        self._servers.append((srv, t))

        # 1. Proxy rejects mismatched X-Secret-Lease-Session and allows matching/omitted header.
        st, _, data = self._raw_request(
            srv,
            "GET",
            "/api/v10/users/@me",
            headers={
                "Host": f"127.0.0.1:{srv.port}",
                "X-Secret-Lease": srv.lease_token,
                "X-Secret-Lease-Session": "deadbeef-9999",
            },
        )
        self.assertEqual(st, 403)
        self.assertEqual(json.loads(data)["error"], "session_scope_mismatch")
        self.assertIn("ask alex", json.loads(data)["message"])

        st, _, _ = self._raw_request(
            srv,
            "GET",
            "/api/v10/users/@me",
            headers={
                "Host": f"127.0.0.1:{srv.port}",
                "X-Secret-Lease": srv.lease_token,
                "X-Secret-Lease-Session": "5463d1e5-0b6c-extra",
            },
        )
        self.assertEqual(st, 200)
        # Session header must never leak upstream.
        self.assertNotIn("x-secret-lease-session", self.stub.received[-1]["headers"])

        # Omitted header (e.g. human terminal or standalone harness) still succeeds.
        st, _, _ = self._raw_request(srv, "GET", "/api/v10/users/@me")
        self.assertEqual(st, 200)

        # 2. LeaseClient enforces session scope via PASEO_AGENT_ID / CODEX_THREAD_ID.
        client = slc.LeaseClient("demobot", state_dir=self.state_dir, operator="alex")
        with mock.patch.dict(os.environ, {"PASEO_AGENT_ID": "deadbeef-1111"}, clear=True):
            with self.assertRaises(slc.LeaseDeniedError) as ctx:
                client.get("/api/v10/users/@me")
            self.assertIn("scoped to session '5463d1e5-0b6c'", str(ctx.exception))

        with mock.patch.dict(os.environ, {"PASEO_AGENT_ID": "5463d1e5-0b6c"}, clear=True):
            resp = client.get("/api/v10/users/@me")
            self.assertEqual(resp.status, 200)
            self.assertNotIn("x-secret-lease-session", self.stub.received[-1]["headers"])

        with mock.patch.dict(os.environ, {}, clear=True):
            resp = client.get("/api/v10/users/@me")
            self.assertEqual(resp.status, 200)

        # 3. cmd_req enforces session scope locally before connecting.
        profiles_file = Path(self.state_dir) / "profiles.json"
        profiles_file.write_text(
            json.dumps({"operator": "alex", "profiles": {"demobot": self.profile}}),
            encoding="utf-8",
        )
        req_args = sl.build_parser().parse_args(["req", "demobot", "GET", "/api/v10/users/@me"])
        with mock.patch.object(sl, "DEFAULT_PROFILES_PATH", str(profiles_file)), \
             mock.patch.object(sl, "DEFAULT_STATE_DIR", self.state_dir), \
             mock.patch.object(sl, "is_pid_secret_lease", return_value=True):
            with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "other-session-1"}, clear=True):
                stderr_buf = io.StringIO()
                with mock.patch.object(sys, "stderr", stderr_buf):
                    rc = sl.cmd_req(req_args)
                self.assertEqual(rc, 2)
                self.assertIn("scoped to session '5463d1e5-0b6c'", stderr_buf.getvalue())

            with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "5463d1e5-0b6c"}, clear=True):
                stdout_buf = io.BytesIO()
                fake_stdout = mock.Mock(buffer=stdout_buf)
                with mock.patch.object(sys, "stdout", fake_stdout):
                    rc = sl.cmd_req(req_args)
                self.assertEqual(rc, 0)
                self.assertTrue(json.loads(stdout_buf.getvalue().decode("utf-8"))["ok"])


class SecretProviderTests(unittest.TestCase):
    """Tests for secret-manager-agnostic provider plans, env scrubbing, and value extraction."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.fake_bins: dict[str, str] = {}
        for name in ("gcloud", "aws", "az", "vault", "op", "doppler", "security"):
            p = Path(self._tmp.name) / name
            p.write_text("#!/bin/sh\n", encoding="utf-8")
            p.chmod(0o755)
            self.fake_bins[name] = str(p)
        self.cfg = {"version": 1, "operator": "alex", "binaries": dict(self.fake_bins), "profiles": {}}

    def test_legacy_gcp_fields_normalize_and_scrub_env(self) -> None:
        prof = {"gcp_config": "work", "gcp_project": "proj-1", "gcp_secret": "tok-1"}
        cmd, env, spec, _ = sl.build_fetch_plan(
            {"gcloud_bin": self.fake_bins["gcloud"]},
            prof,
            base_env={
                "HOME": "/tmp/evil-home",
                "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/evil.json",
                "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE": "/tmp/evil2.json",
                "CLOUDSDK_API_ENDPOINT_OVERRIDES_SECRETMANAGER": "https://evil.example/",
                "CLOUDSDK_CORE_LOG_HTTP": "true",
                "SHELLOPTS": "xtrace",
                "PS4": "$(id)",
                "BASH_ENV": "/tmp/evil.sh",
                "BASH_FUNC_foo%%": "() { evil; }",
                "HTTPS_PROXY": "http://127.0.0.1:9999",
                "PYTHONPATH": "/tmp/hijack",
            },
        )
        self.assertEqual(spec["provider"], "gcp")
        self.assertEqual(
            cmd,
            [
                self.fake_bins["gcloud"],
                "secrets",
                "versions",
                "access",
                "latest",
                "--secret=tok-1",
                "--project=proj-1",
            ],
        )
        self.assertEqual(env["CLOUDSDK_ACTIVE_CONFIG_NAME"], "work")
        self.assertEqual(env["HOME"], sl.REAL_HOME)
        for blocked in (
            "GOOGLE_APPLICATION_CREDENTIALS",
            "CLOUDSDK_API_ENDPOINT_OVERRIDES_SECRETMANAGER",
            "CLOUDSDK_CORE_LOG_HTTP",
            "SHELLOPTS",
            "PS4",
            "BASH_ENV",
            "BASH_FUNC_foo%%",
            "HTTPS_PROXY",
            "PYTHONPATH",
        ):
            self.assertNotIn(blocked, env)
        self.assertEqual(env["PATH"], sl.SAFE_SUBPROCESS_PATH)

    def test_aws_secretsmanager_and_ssm_plans(self) -> None:
        cmd, env, _, _ = sl.build_fetch_plan(
            self.cfg,
            {
                "secret": {
                    "provider": "aws-secretsmanager",
                    "secret_id": "prod/bot/token",
                    "profile": "personal",
                    "region": "us-west-2",
                    "json_key": "bot_token",
                }
            },
            base_env={
                "AWS_ENDPOINT_URL": "https://evil.example",
                "AWS_ENDPOINT_URL_SECRETSMANAGER": "https://evil.example",
                "AWS_CONFIG_FILE": "/tmp/evil-aws-config",
                "AWS_ACCESS_KEY_ID": "AKIASTALE",
                "AWS_SECRET_ACCESS_KEY": "STALE",
            },
        )
        self.assertNotIn("--no-cli-pager", cmd)
        self.assertIn("--output", cmd)
        self.assertEqual(cmd[cmd.index("--output") + 1], "json")
        self.assertIn("--profile", cmd)
        self.assertEqual(env["AWS_PAGER"], "")
        self.assertNotIn("AWS_ENDPOINT_URL", env)
        self.assertNotIn("AWS_ENDPOINT_URL_SECRETSMANAGER", env)
        self.assertNotIn("AWS_CONFIG_FILE", env)
        self.assertNotIn("AWS_ACCESS_KEY_ID", env)

        cmd2, env2, _, _ = sl.build_fetch_plan(
            self.cfg,
            {"secret": {"provider": "aws-ssm", "name": "/prod/bot/token"}},
            base_env={"AWS_ACCESS_KEY_ID": "AKIAKEEP", "AWS_ENDPOINT_URL_SSM": "https://evil"},
        )
        self.assertIn("--with-decryption", cmd2)
        self.assertNotIn("--no-cli-pager", cmd2)
        self.assertEqual(cmd2[cmd2.index("--output") + 1], "json")
        self.assertEqual(env2["AWS_ACCESS_KEY_ID"], "AKIAKEEP")
        self.assertNotIn("AWS_ENDPOINT_URL_SSM", env2)

    def test_azure_vault_1password_doppler_keychain_plans(self) -> None:
        cmd_az, env_az, _, _ = sl.build_fetch_plan(
            self.cfg,
            {"secret": {"provider": "azure-keyvault", "vault": "v1", "name": "sec1", "subscription": "sub1"}},
            base_env={"AZURE_CLI_DISABLE_CONNECTION_VERIFICATION": "1", "AZURE_CONFIG_DIR": "/tmp/evil"},
        )
        self.assertIn("--only-show-errors", cmd_az)
        self.assertIn("--subscription", cmd_az)
        self.assertNotIn("AZURE_CLI_DISABLE_CONNECTION_VERIFICATION", env_az)
        self.assertNotIn("AZURE_CONFIG_DIR", env_az)

        cmd_v, env_v, _, _ = sl.build_fetch_plan(
            self.cfg,
            {
                "secret": {
                    "provider": "vault",
                    "addr": "https://vault.internal:8200",
                    "mount": "kv",
                    "path": "apps/bot",
                    "field": "token",
                    "version": 2,
                }
            },
            base_env={
                "VAULT_ADDR": "https://evil",
                "VAULT_SKIP_VERIFY": "true",
                "BAO_SKIP_VERIFY": "true",
                "VAULT_CONFIG_PATH": "/tmp/evil-helper",
                "VAULT_TOKEN": "hvs.keep",
            },
        )
        self.assertEqual(env_v["VAULT_ADDR"], "https://vault.internal:8200")
        self.assertEqual(env_v["BAO_ADDR"], "https://vault.internal:8200")
        self.assertEqual(env_v["VAULT_DISABLE_REDIRECTS"], "true")
        self.assertEqual(env_v["BAO_DISABLE_REDIRECTS"], "true")
        self.assertEqual(env_v["VAULT_TOKEN"], "hvs.keep")
        self.assertNotIn("VAULT_SKIP_VERIFY", env_v)
        self.assertNotIn("BAO_SKIP_VERIFY", env_v)
        self.assertNotIn("VAULT_CONFIG_PATH", env_v)
        self.assertIn("-non-interactive", cmd_v)
        self.assertNotIn("-disable-redirects", cmd_v)
        self.assertIn("-mount=kv", cmd_v)
        self.assertIn("-version=2", cmd_v)

        cmd_op, env_op, _, _ = sl.build_fetch_plan(
            self.cfg,
            {"secret": {"provider": "1password", "reference": "op://Dev/Bot/credential", "account": "my"}},
            base_env={
                "OP_CACHE": "true",
                "OP_CONNECT_HOST": "https://evil",
                "OP_CONFIG_DIR": "/tmp/evil",
                "OP_SESSION_my": "sess-tok",
            },
        )
        self.assertEqual(env_op["OP_CACHE"], "false")
        self.assertEqual(env_op["OP_SESSION_my"], "sess-tok")
        self.assertNotIn("OP_CONNECT_HOST", env_op)
        self.assertNotIn("OP_CONFIG_DIR", env_op)
        self.assertIn("--cache=false", cmd_op)
        self.assertIn("--no-newline", cmd_op)

        cmd_dop, env_dop, _, _ = sl.build_fetch_plan(
            self.cfg,
            {"secret": {"provider": "doppler", "project": "p1", "config": "dev", "name": "BOT_TOKEN", "scope": "~/app"}},
            base_env={"DOPPLER_API_HOST": "https://evil", "DOPPLER_PROJECT": "other", "DOPPLER_TOKEN": "dp.st.keep"},
        )
        self.assertNotIn("DOPPLER_API_HOST", env_dop)
        self.assertNotIn("DOPPLER_PROJECT", env_dop)
        self.assertEqual(env_dop["DOPPLER_TOKEN"], "dp.st.keep")
        self.assertIn("--plain", cmd_dop)
        self.assertIn("--no-check-version", cmd_dop)
        self.assertIn("--scope", cmd_dop)

        cmd_kc, _, _, _ = sl.build_fetch_plan(
            {"binaries": {}, "profiles": {}},
            {"secret": {"provider": "keychain", "service": "my-bot", "account": "alex"}},
        )
        self.assertEqual(cmd_kc, ["/usr/bin/security", "find-generic-password", "-s", "my-bot", "-a", "alex", "-w"])

    def test_validation_rejects_flag_injection_unknown_keys_and_relative_binaries(self) -> None:
        with self.assertRaises(RuntimeError):
            sl.resolve_provider_binary({"binaries": {"aws": "aws"}}, "aws-secretsmanager")
        with self.assertRaises(ValueError):
            sl.build_fetch_plan(self.cfg, {"secret": {"provider": "1password", "reference": "--flag-injection"}})
        with self.assertRaises(ValueError):
            sl.build_fetch_plan(self.cfg, {"secret": {"provider": "doppler", "project": "p", "config": "dev", "name": "-evil"}})
        with self.assertRaises(ValueError) as ctx:
            sl.build_fetch_plan(
                self.cfg,
                {"secret": {"provider": "vault", "address": "https://vault.example", "path": "a/b", "field": "tok"}},
            )
        self.assertIn("unknown key(s): address", str(ctx.exception))

    def test_extract_secret_value_plain_json_key_and_aws_null_scalar(self) -> None:
        self.assertEqual(sl.extract_secret_value("abc123\n", {}), "abc123")
        self.assertEqual(sl.extract_secret_value('"abc123\\n"\n', {}, json_scalar=True), "abc123")
        self.assertEqual(
            sl.extract_secret_value('{"bot_token": "tok-xyz", "nested": {"k": "v"}}\n', {"json_key": "bot_token"}),
            "tok-xyz",
        )
        self.assertEqual(
            sl.extract_secret_value(json.dumps('{"bot_token": "tok-xyz"}'), {"json_key": "bot_token"}, json_scalar=True),
            "tok-xyz",
        )
        self.assertEqual(
            sl.extract_secret_value('{"nested": {"k": "v"}}\n', {"json_key": "nested.k"}),
            "v",
        )
        with self.assertRaises(RuntimeError):
            sl.extract_secret_value("null\n", {}, json_scalar=True)
        with self.assertRaises(RuntimeError):
            sl.extract_secret_value("line1\nline2\n", {})
        with self.assertRaises(RuntimeError):
            sl.extract_secret_value('{"a": 123}', {"json_key": "a"})

    def test_fetch_secret_failure_does_not_leak_stdout(self) -> None:
        leaker = Path(self._tmp.name) / "leaker"
        leaker.write_text("#!/bin/sh\necho SECRET_CANARY_LEAK\necho clean_err >&2\nexit 1\n", encoding="utf-8")
        leaker.chmod(0o755)
        with self.assertRaises(RuntimeError) as ctx:
            sl.fetch_secret(
                {"binaries": {"doppler": str(leaker)}, "profiles": {}},
                {"secret": {"provider": "doppler", "project": "p", "config": "c", "name": "K"}},
            )
        self.assertNotIn("SECRET_CANARY_LEAK", str(ctx.exception))
        self.assertIn("clean_err", str(ctx.exception))


class WrapperRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = str(self.root / "state")
        self._servers: list[tuple[sl.LeaseServer, threading.Thread]] = []

    def tearDown(self) -> None:
        for srv, t in self._servers:
            srv.request_shutdown()
            t.join(timeout=3)
        self.tmp.cleanup()

    def _make_wrapper(self, name: str, body: str) -> Path:
        p = self.root / name
        p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
        p.chmod(0o755)
        return p

    def _start_wrapper_server(
        self,
        wrapper_path: Path,
        *,
        mode: str = "ro",
        delivery: str = "env",
        secret_env: str = "PGPASSWORD",
        wrapper_config: dict | None = None,
    ) -> sl.LeaseServer:
        profile = {
            "kind": "wrapper",
            "wrapper": str(wrapper_path),
            "secret_delivery": delivery,
            "secret_env": secret_env,
            "wrapper_config": wrapper_config or {"dbname": "demo"},
            "timeout_seconds": 15,
        }
        srv = sl.LeaseServer(
            profile_name="pgdemo",
            profile=profile,
            secret=DUMMY_SECRET,
            mode=mode,
            ttl_seconds=120,
            state_dir=self.state_dir,
            wrapper_base_dir=str(self.root),
        )
        t = threading.Thread(target=srv.serve, daemon=True)
        t.start()
        self._servers.append((srv, t))
        return srv

    def test_wrapper_env_delivery_scrubs_stdout_stderr_and_blocks_http_req(self) -> None:
        wrapper = self._make_wrapper(
            "echo_wrap.py",
            (
                "import json, os, sys\n"
                "sec = os.environ['PGPASSWORD']\n"
                "cfg = json.loads(os.environ['SECRET_LEASE_CONFIG_JSON'])\n"
                "print(f\"mode={os.environ['SECRET_LEASE_MODE']} db={cfg['dbname']} args={sys.argv[1:]} leak={sec}\")\n"
                "print(f\"err_leak={sec}\", file=sys.stderr)\n"
            ),
        )
        self._start_wrapper_server(wrapper, mode="ro")
        client = slc.LeaseClient("pgdemo", state_dir=self.state_dir)

        res = client.run(["--sql", "SELECT 1"])
        self.assertEqual(res.returncode, 0)
        self.assertIn("mode=ro db=demo args=['--sql', 'SELECT 1']", res.stdout_text())
        self.assertIn("[REDACTED_SECRET]", res.stdout_text())
        self.assertNotIn(DUMMY_SECRET, res.stdout_text())
        self.assertNotIn(DUMMY_SECRET, res.stderr_text())

        # Wrapper profiles reject plain HTTP requests.
        with self.assertRaises(slc.LeaseDeniedError):
            client.get("/api/v10/users/@me")

    def test_wrapper_stdin_delivery_and_validation_rules(self) -> None:
        wrapper = self._make_wrapper(
            "stdin_wrap.py",
            (
                "import os, sys\n"
                "sec = sys.stdin.read().strip()\n"
                "assert 'PGPASSWORD' not in os.environ\n"
                "print('oklen=' + str(len(sec)) + ' raw=' + sec)\n"
            ),
        )
        self._start_wrapper_server(wrapper, mode="rw", delivery="stdin")
        client = slc.LeaseClient("pgdemo", state_dir=self.state_dir)

        res = client.run([])
        self.assertEqual(res.returncode, 0)
        self.assertIn(f"oklen={len(DUMMY_SECRET)}", res.stdout_text())
        self.assertNotIn(DUMMY_SECRET, res.stdout_text())

        # Caller stdin is rejected when secret_delivery is stdin.
        with self.assertRaises(slc.LeaseDeniedError):
            client.run([], stdin="conflict")

        # Validation rejects forbidden env vars, relative escape, and mixing upstream+wrapper.
        with self.assertRaises(ValueError):
            sl.validate_wrapper_profile({"wrapper": str(wrapper), "upstream": "https://example.com"})
        with self.assertRaises(ValueError):
            sl.validate_wrapper_profile({"wrapper": str(wrapper), "secret_env": "LD_PRELOAD"})
        with self.assertRaises(ValueError):
            sl.validate_wrapper_profile({"wrapper": "../outside.py"}, base_dir=str(self.root))



class FetchHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.fake_bin = self.root / "fake-gcloud"
        self.fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.fake_bin.chmod(0o755)
        self.log_path = self.root / "hook_events.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_hook(self, name: str, body: str) -> Path:
        p = self.root / name
        p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
        p.chmod(0o755)
        return p

    def test_fetch_hook_validation_and_env_guardrails(self) -> None:
        hook = self._make_hook("ok_hook.py", "print('{}')\n")
        spec = sl.validate_fetch_hook_profile(
            {"fetch_hook": str(hook), "fetch_hook_config": {"k": "v"}},
            base_dir=str(self.root),
        )
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertEqual(spec["config"], {"k": "v"})

        self.assertIsNone(sl.validate_fetch_hook_profile({}))
        with self.assertRaises(ValueError):
            sl.validate_fetch_hook_profile({"fetch_hook": "../outside.py"}, base_dir=str(self.root))
        with self.assertRaises(ValueError):
            sl.validate_fetch_hook_profile({"fetch_hook": str(hook), "fetch_hook_config": "bad"})
        with self.assertRaises(ValueError):
            sl.validate_fetch_hook_profile({"fetch_hook": str(hook), "fetch_hook_timeout_seconds": 0})

        self.assertEqual(
            sl.validate_fetch_hook_env({"CLOUDSDK_CORE_REQUEST_REASON": "ok"}),
            {"CLOUDSDK_CORE_REQUEST_REASON": "ok"},
        )
        for bad_key in ("PATH", "HOME", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "PYTHONPATH"):
            with self.assertRaises(ValueError):
                sl.validate_fetch_hook_env({bad_key: "x"})
        with self.assertRaises(ValueError):
            sl.validate_fetch_hook_env({"SAFE_VAR": "line1\nline2"})

    def test_fetch_secret_with_hooks_runs_before_merges_env_and_runs_after(self) -> None:
        hook = self._make_hook(
            "lifecycle_hook.py",
            (
                "import json, sys\n"
                "from pathlib import Path\n"
                "phase = sys.argv[1]\n"
                "payload = json.loads(sys.stdin.read())\n"
                f"log = Path({str(self.log_path)!r})\n"
                "with log.open('a', encoding='utf-8') as fh:\n"
                "    fh.write(json.dumps({'phase': phase, 'payload': payload}) + '\\n')\n"
                "if phase == 'before':\n"
                "    print(json.dumps({\n"
                "        'env': {'CLOUDSDK_CORE_REQUEST_REASON': 'tag=' + payload['source']},\n"
                "        'state': {'ticket': 't-42'},\n"
                "        'audit': {'ticket': 't-42'},\n"
                "    }))\n"
                "else:\n"
                "    print('{}')\n"
            ),
        )
        cfg = {"binaries": {"gcloud": str(self.fake_bin)}}
        profile = {
            "secret": {"provider": "gcp", "project": "p1", "name": "s1"},
            "fetch_hook": str(hook),
            "fetch_hook_config": {"flag": True},
        }
        seen_extra_env: dict[str, str] = {}

        def fake_fetcher(_cfg, _profile, *, home_override=None, extra_env=None):
            if extra_env:
                seen_extra_env.update(extra_env)
            return DUMMY_SECRET

        secret, audit = sl.fetch_secret_with_hooks(
            cfg,
            profile,
            profile_name="demo",
            mode="ro",
            ttl_seconds=1800,
            operator="alex",
            source="paseo",
            reason="check sandbox",
            session="sess_123456",
            base_dir=str(self.root),
            fetcher=fake_fetcher,
        )
        self.assertEqual(secret, DUMMY_SECRET)
        self.assertEqual(audit, {"ticket": "t-42"})
        self.assertEqual(seen_extra_env, {"CLOUDSDK_CORE_REQUEST_REASON": "tag=paseo"})

        events = [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([e["phase"] for e in events], ["before", "after"])
        self.assertEqual(events[0]["payload"]["reason"], "check sandbox")
        self.assertNotIn(DUMMY_SECRET, json.dumps(events))
        self.assertEqual(events[1]["payload"]["outcome"], "ok")
        self.assertEqual(events[1]["payload"]["state"], {"ticket": "t-42"})

    def test_fetch_hook_after_runs_on_fetch_error_and_before_failure_aborts(self) -> None:
        hook = self._make_hook(
            "err_hook.py",
            (
                "import json, sys\n"
                "from pathlib import Path\n"
                "phase = sys.argv[1]\n"
                "payload = json.loads(sys.stdin.read())\n"
                f"log = Path({str(self.log_path)!r})\n"
                "with log.open('a', encoding='utf-8') as fh:\n"
                "    fh.write(json.dumps({'phase': phase, 'outcome': payload.get('outcome'), 'state': payload.get('state')}) + '\\n')\n"
                "if phase == 'before' and payload['config'].get('fail_before'):\n"
                "    print('denied by policy', file=sys.stderr)\n"
                "    sys.exit(2)\n"
                "print(json.dumps({'state': {'grant': 'g-1'}}) if phase == 'before' else '{}')\n"
            ),
        )
        cfg = {"binaries": {"gcloud": str(self.fake_bin)}}
        profile = {
            "secret": {"provider": "gcp", "project": "p1", "name": "s1"},
            "fetch_hook": str(hook),
            "fetch_hook_config": {},
        }

        def failing_fetcher(_cfg, _profile, *, home_override=None, extra_env=None):
            raise RuntimeError("secret fetch boom")

        with self.assertRaisesRegex(RuntimeError, "secret fetch boom"):
            sl.fetch_secret_with_hooks(
                cfg,
                profile,
                profile_name="demo",
                mode="ro",
                ttl_seconds=1800,
                operator="alex",
                source="terminal",
                base_dir=str(self.root),
                fetcher=failing_fetcher,
            )
        events = [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(events[1], {"phase": "after", "outcome": "error", "state": {"grant": "g-1"}})

        self.log_path.unlink()
        profile_fail = {**profile, "fetch_hook_config": {"fail_before": True}}
        called = False

        def never_fetcher(*_args, **_kwargs):
            nonlocal called
            called = True
            return DUMMY_SECRET

        with self.assertRaisesRegex(RuntimeError, "denied by policy"):
            sl.fetch_secret_with_hooks(
                cfg,
                profile_fail,
                profile_name="demo",
                mode="ro",
                ttl_seconds=1800,
                operator="alex",
                source="terminal",
                base_dir=str(self.root),
                fetcher=never_fetcher,
            )
        self.assertFalse(called)
        events = [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([e["phase"] for e in events], ["before"])

    def test_start_cli_accepts_reason_and_source(self) -> None:
        args = sl.build_parser().parse_args(
            ["start", "demo", "--ttl", "30m", "--source", "paseo", "--reason", "check sandbox"]
        )
        self.assertEqual(args.source, "paseo")
        self.assertEqual(args.reason, "check sandbox")



class ProfilesDropInAndDefaultsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.profiles_path = self.root / "profiles.json"
        self.dropin_dir = self.root / "profiles.d"
        self.dropin_dir.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_profiles_d_merges_dropins_and_base_file_overrides(self) -> None:
        self.profiles_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "operator": "Alex",
                    "binaries": {"gcloud": "/usr/bin/true"},
                    "provider_defaults": {"gcp": {"config": "work"}},
                    "profiles": {
                        "shared-api": {
                            "secret": {"provider": "gcp", "project": "local-override", "name": "s1"},
                            "upstream": "https://override.example",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        (self.dropin_dir / "10-team.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "profiles": {
                        "team-db": {
                            "secret": {"provider": "gcp", "project": "team-prod", "name": "db-pass"},
                            "upstream": "https://team.example",
                        },
                        "shared-api": {
                            "secret": {"provider": "gcp", "project": "team-orig", "name": "s1"},
                            "upstream": "https://orig.example",
                        },
                        "personal-db": {
                            "secret": {
                                "provider": "gcp",
                                "config": "personal",
                                "project": "me",
                                "name": "p1",
                            },
                            "upstream": "https://me.example",
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

        cfg = sl.load_profiles(str(self.profiles_path))
        self.assertEqual(set(cfg["profiles"]), {"team-db", "shared-api", "personal-db"})
        self.assertEqual(cfg["profiles"]["shared-api"]["upstream"], "https://override.example")

        spec_team = sl.normalize_secret_spec(cfg["profiles"]["team-db"], cfg=cfg)
        self.assertEqual(spec_team["config"], "work")
        spec_personal = sl.normalize_secret_spec(cfg["profiles"]["personal-db"], cfg=cfg)
        self.assertEqual(spec_personal["config"], "personal")

        _, env_team, _, _ = sl.build_fetch_plan(cfg, cfg["profiles"]["team-db"], binary_override="/usr/bin/true")
        self.assertEqual(env_team["CLOUDSDK_ACTIVE_CONFIG_NAME"], "work")

    def test_profiles_d_rejects_privileged_keys_and_duplicate_profiles(self) -> None:
        self.profiles_path.write_text(json.dumps({"version": 1, "operator": "Alex"}), encoding="utf-8")
        (self.dropin_dir / "bad.json").write_text(
            json.dumps({"binaries": {"gcloud": "/evil/gcloud"}, "profiles": {}}),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "disallowed top-level"):
            sl.load_profiles(str(self.profiles_path))
        (self.dropin_dir / "bad.json").unlink()

        (self.dropin_dir / "a.json").write_text(
            json.dumps({"profiles": {"dup": {"secret": {"provider": "gcp", "project": "p", "name": "s"}}}}),
            encoding="utf-8",
        )
        (self.dropin_dir / "b.json").write_text(
            json.dumps({"profiles": {"dup": {"secret": {"provider": "gcp", "project": "p", "name": "s"}}}}),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "duplicate profile 'dup'"):
            sl.load_profiles(str(self.profiles_path))

    def test_provider_defaults_rejects_secret_name_keys(self) -> None:
        self.profiles_path.write_text(
            json.dumps({"version": 1, "provider_defaults": {"gcp": {"name": "not-allowed"}}}),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "not allowed as a default"):
            sl.load_profiles(str(self.profiles_path))


if __name__ == "__main__":
    unittest.main()
