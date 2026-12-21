#!/usr/bin/env python3
"""Unit tests for extensions/gcp_pam_audit.py."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOOK_PATH = HERE / "gcp_pam_audit.py"


FAKE_GCLOUD_SRC = r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

log_file = Path(os.environ["FAKE_GCLOUD_LOG"])
state_file = Path(os.environ["FAKE_GCLOUD_STATE"])
args = sys.argv[1:]

entry = {
    "args": args,
    "config": os.environ.get("CLOUDSDK_ACTIVE_CONFIG_NAME"),
    "metrics_env": os.environ.get("CLOUDSDK_METRICS_ENVIRONMENT"),
    "metrics_ver": os.environ.get("CLOUDSDK_METRICS_ENVIRONMENT_VERSION"),
}
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\n")

behavior = json.loads(state_file.read_text(encoding="utf-8"))
grant_name = "projects/demo-prod/locations/global/entitlements/db-admin/grants/grant-abc123"

if args[:3] == ["pam", "grants", "create"]:
    if behavior.get("create_fail"):
        print("permission denied", file=sys.stderr)
        sys.exit(1)
    states = behavior.get("states", ["ACTIVE"])
    first = states[0]
    behavior["call_idx"] = 1
    state_file.write_text(json.dumps(behavior), encoding="utf-8")
    print(json.dumps({"name": grant_name, "state": first}))
    sys.exit(0)

if args[:3] == ["pam", "grants", "describe"]:
    states = behavior.get("states", ["ACTIVE"])
    idx = int(behavior.get("call_idx", 1))
    cur = states[min(idx, len(states) - 1)]
    behavior["call_idx"] = idx + 1
    state_file.write_text(json.dumps(behavior), encoding="utf-8")
    print(json.dumps({"name": grant_name, "state": cur}))
    sys.exit(0)

if args[:3] == ["pam", "grants", "revoke"]:
    if behavior.get("revoke_fail"):
        print("revoke exploded", file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"name": grant_name, "state": "REVOKED"}))
    sys.exit(0)

print(f"unexpected args: {args}", file=sys.stderr)
sys.exit(2)
"""


class GcpPamAuditHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.fake_gcloud = self.root / "fake-gcloud"
        self.fake_gcloud.write_text(FAKE_GCLOUD_SRC, encoding="utf-8")
        self.fake_gcloud.chmod(self.fake_gcloud.stat().st_mode | stat.S_IXUSR)
        self.log_file = self.root / "gcloud.jsonl"
        self.state_file = self.root / "gcloud_state.json"
        self._set_behavior({"states": ["ACTIVE"]})

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _set_behavior(self, obj: dict) -> None:
        self.state_file.write_text(json.dumps(obj), encoding="utf-8")

    def _gcloud_calls(self) -> list[dict]:
        if not self.log_file.exists():
            return []
        return [
            json.loads(line)
            for line in self.log_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _run_hook(self, phase: str, payload: dict) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["FAKE_GCLOUD_LOG"] = str(self.log_file)
        env["FAKE_GCLOUD_STATE"] = str(self.state_file)
        return subprocess.run(
            [sys.executable, str(HOOK_PATH), phase],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def _base_payload(self, *, config: dict | None = None, reason: str = "Check staging schema") -> dict:
        return {
            "phase": "before",
            "profile": "example-postgres-prod",
            "mode": "ro",
            "ttl_seconds": 1800,
            "operator": "alex",
            "source": "paseo",
            "reason": reason,
            "session": "agent_1234567890abcdef",
            "tty": False,
            "hostname": "dev-laptop.local",
            "secret": {
                "provider": "gcp",
                "config": "work",
                "project": "demo-prod",
                "name": "db-admin-pass",
                "version": "latest",
            },
            "provider_binary": str(self.fake_gcloud),
            "config": config or {},
        }

    def test_audit_only_mode_sets_gcloud_env_without_calling_pam(self) -> None:
        res = self._run_hook("before", self._base_payload(config={}))
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.assertEqual(out["env"]["CLOUDSDK_METRICS_ENVIRONMENT"], "secret-lease")
        self.assertEqual(out["env"]["CLOUDSDK_METRICS_ENVIRONMENT_VERSION"], "paseo-dev-laptop")
        req_reason = out["env"]["CLOUDSDK_CORE_REQUEST_REASON"]
        self.assertIn("source=paseo", req_reason)
        self.assertIn("host=dev-laptop", req_reason)
        self.assertIn("operator=alex", req_reason)
        self.assertIn("reason=Check staging schema", req_reason)
        self.assertEqual(out["state"], {})
        self.assertEqual(self._gcloud_calls(), [])

        after = self._run_hook("after", {**self._base_payload(config={}), "phase": "after", "outcome": "ok", "state": {}})
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertEqual(self._gcloud_calls(), [])

    def test_pam_lifecycle_creates_polls_tags_and_revokes(self) -> None:
        self._set_behavior({"states": ["SCHEDULED", "ACTIVATING", "ACTIVE"]})
        cfg = {
            "pam": {
                "entitlement": "db-admin",
                "location": "global",
                "duration": "1800s",
                "poll_interval_seconds": 0.05,
                "wait_timeout_seconds": 5,
                "revoke_after_fetch": True,
            }
        }
        before = self._run_hook("before", self._base_payload(config=cfg))
        self.assertEqual(before.returncode, 0, before.stderr)
        out = json.loads(before.stdout)

        self.assertEqual(out["state"]["pam_grant_id"], "grant-abc123")
        self.assertEqual(out["audit"]["pam_grant"], "grant-abc123")
        self.assertIn("pam=grant-abc123", out["env"]["CLOUDSDK_CORE_REQUEST_REASON"])

        calls = self._gcloud_calls()
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0]["args"][:3], ["pam", "grants", "create"])
        self.assertEqual(calls[0]["config"], "work")
        self.assertEqual(calls[0]["metrics_env"], "secret-lease")
        self.assertIn("--entitlement=db-admin", calls[0]["args"])
        self.assertIn("--project=demo-prod", calls[0]["args"])
        self.assertIn("--requested-duration=1800s", calls[0]["args"])
        self.assertEqual(calls[1]["args"][:3], ["pam", "grants", "describe"])
        self.assertEqual(calls[2]["args"][:3], ["pam", "grants", "describe"])

        after_payload = {
            **self._base_payload(config=cfg),
            "phase": "after",
            "outcome": "ok",
            "state": out["state"],
        }
        after = self._run_hook("after", after_payload)
        self.assertEqual(after.returncode, 0, after.stderr)
        calls = self._gcloud_calls()
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[3]["args"][:3], ["pam", "grants", "revoke"])
        self.assertIn(out["state"]["pam_grant_name"], calls[3]["args"])

    def test_pam_revoke_after_fetch_false_leaves_grant_open(self) -> None:
        cfg = {"pam": {"entitlement": "db-admin", "revoke_after_fetch": False}}
        before = self._run_hook("before", self._base_payload(config=cfg))
        self.assertEqual(before.returncode, 0, before.stderr)
        out = json.loads(before.stdout)
        # Immediately ACTIVE from create -> no describe calls.
        self.assertEqual(len(self._gcloud_calls()), 1)

        after = self._run_hook(
            "after",
            {**self._base_payload(config=cfg), "phase": "after", "outcome": "ok", "state": out["state"]},
        )
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertEqual(len(self._gcloud_calls()), 1)

    def test_pam_requires_reason_unless_default_configured(self) -> None:
        cfg = {"pam": {"entitlement": "db-admin"}}
        res = self._run_hook("before", self._base_payload(config=cfg, reason=""))
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("--reason", res.stderr)
        self.assertEqual(self._gcloud_calls(), [])

        cfg_default = {"pam": {"entitlement": "db-admin", "default_reason": "routine check"}}
        res_ok = self._run_hook("before", self._base_payload(config=cfg_default, reason=""))
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        out = json.loads(res_ok.stdout)
        self.assertIn("reason=routine check", out["env"]["CLOUDSDK_CORE_REQUEST_REASON"])

    def test_pam_terminal_failure_state_aborts_immediately(self) -> None:
        self._set_behavior({"states": ["SCHEDULED", "DENIED"]})
        cfg = {"pam": {"entitlement": "db-admin", "poll_interval_seconds": 0.05, "wait_timeout_seconds": 5}}
        res = self._run_hook("before", self._base_payload(config=cfg))
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("DENIED", res.stderr)
        self.assertEqual(len(self._gcloud_calls()), 2)

    def test_sanitizes_control_chars_and_rejects_non_gcp_provider(self) -> None:
        payload = self._base_payload(reason="line1\r\nline2\t" + ("x" * 400))
        res = self._run_hook("before", payload)
        self.assertEqual(res.returncode, 0, res.stderr)
        req_reason = json.loads(res.stdout)["env"]["CLOUDSDK_CORE_REQUEST_REASON"]
        self.assertNotIn("\n", req_reason)
        self.assertNotIn("\r", req_reason)
        self.assertLessEqual(len(req_reason), 240)

        bad = self._base_payload()
        bad["secret"] = {"provider": "aws-secretsmanager", "secret_id": "x"}
        res_bad = self._run_hook("before", bad)
        self.assertNotEqual(res_bad.returncode, 0)
        self.assertIn("provider='gcp'", res_bad.stderr)


if __name__ == "__main__":
    unittest.main()
