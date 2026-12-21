#!/usr/bin/env python3
"""Stdlib-only Python client for scripts calling an active secret-lease proxy.

The name used in "ask <operator> to run ..." errors comes from the `operator`
key of the profiles config (profiles.json beside this file when present,
otherwise ~/.config/secret-lease/profiles.json).
"""

from __future__ import annotations

import base64
import datetime
import http.client
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_STATE_DIR = os.path.expanduser("~/.local/state/secret-lease")
USER_PROFILES_PATH = os.path.expanduser("~/.config/secret-lease/profiles.json")
DEFAULT_OPERATOR = "the user"
SESSION_ENV_VARS = ("PASEO_AGENT_ID", "CODEX_THREAD_ID")


def _caller_session_ids(env: Mapping[str, str] | None = None) -> list[str]:
    env_map = os.environ if env is None else env
    ids: list[str] = []
    for key in SESSION_ENV_VARS:
        val = env_map.get(key)
        if isinstance(val, str) and val.strip():
            norm = val.strip().lower()
            if norm not in ids:
                ids.append(norm)
    return ids


def _session_matches(allowed: str, caller_ids: list[str]) -> bool:
    needle = allowed.strip().lower()
    if not needle:
        return True
    for cid in caller_ids:
        norm = cid.strip().lower()
        if norm == needle:
            return True
        if len(needle) >= 6 and norm.startswith(needle):
            return True
    return False


def load_operator(profiles_path: str | None = None) -> str:
    if profiles_path is None:
        sibling = os.path.join(os.path.dirname(os.path.realpath(__file__)), "profiles.json")
        profiles_path = sibling if os.path.isfile(sibling) else USER_PROFILES_PATH
    try:
        raw = json.loads(Path(profiles_path).read_text(encoding="utf-8")).get("operator")
    except (OSError, ValueError, AttributeError):
        return DEFAULT_OPERATOR
    return raw.strip() if isinstance(raw, str) and raw.strip() else DEFAULT_OPERATOR


class LeaseError(RuntimeError):
    """Base error for secret-lease client failures."""


class LeaseUnavailableError(LeaseError):
    """Raised when no active, unexpired lease exists for the profile."""


class LeaseDeniedError(LeaseError):
    """Raised when the lease proxy rejects a request (read-only, scope, or expired)."""


@dataclass(frozen=True)
class LeaseResponse:
    status: int
    headers: dict[str, str]
    body: bytes

    def text(self, encoding: str = "utf-8") -> str:
        return self.body.decode(encoding, errors="replace")

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


@dataclass(frozen=True)
class LeaseRunResult:
    returncode: int
    stdout: bytes
    stderr: bytes

    def stdout_text(self, encoding: str = "utf-8") -> str:
        return self.stdout.decode(encoding, errors="replace")

    def stderr_text(self, encoding: str = "utf-8") -> str:
        return self.stderr.decode(encoding, errors="replace")


def _parse_iso_utc(raw: Any) -> datetime.datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


class LeaseClient:
    """HTTP client talking to a local secret-lease proxy without holding the raw secret."""

    def __init__(
        self,
        profile: str,
        state_dir: str | None = None,
        timeout: float = 30.0,
        operator: str | None = None,
    ) -> None:
        self.profile = profile
        self.operator = operator or load_operator()
        self.state_dir = Path(state_dir or DEFAULT_STATE_DIR)
        self.timeout = timeout
        self.state_path = self.state_dir / f"{profile}.json"

    def _load_active_state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            raise LeaseUnavailableError(
                f"No active lease for '{self.profile}'. Ask {self.operator} to run: "
                f"secret-lease start {self.profile} --ttl 2h"
            )
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise LeaseUnavailableError(
                f"Unable to read lease state for '{self.profile}': {exc}"
            ) from exc

        expiry = _parse_iso_utc(state.get("expires_at"))
        now = datetime.datetime.now(datetime.timezone.utc)
        if expiry is None or expiry <= now:
            raise LeaseUnavailableError(
                f"Lease '{self.profile}' has expired. Ask {self.operator} to run: "
                f"secret-lease start {self.profile} --ttl 2h"
            )
        allowed_session = state.get("session")
        cids = _caller_session_ids()
        if isinstance(allowed_session, str) and allowed_session.strip():
            if cids and not _session_matches(allowed_session, cids):
                raise LeaseDeniedError(
                    f"Active '{self.profile}' lease is scoped to session '{allowed_session}', "
                    f"which does not match this session ({', '.join(cids)}). "
                    f"Ask {self.operator} to start a lease for your session or without --session."
                )
        return state

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        data: bytes | str | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> LeaseResponse:
        state = self._load_active_state()
        port = int(state["port"])
        lease_header = str(state.get("lease_header") or "X-Secret-Lease")
        lease_token = str(state["lease_token"])

        req_headers: dict[str, str] = dict(headers or {})
        req_headers["Host"] = f"127.0.0.1:{port}"
        req_headers[lease_header] = lease_token
        cids = _caller_session_ids()
        if cids:
            req_headers["X-Secret-Lease-Session"] = ",".join(cids)

        body: bytes | None = None
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        elif isinstance(data, str):
            body = data.encode("utf-8")
        elif isinstance(data, bytes):
            body = data

        upper_method = method.upper()
        conn = http.client.HTTPConnection(
            "127.0.0.1", port, timeout=timeout if timeout is not None else self.timeout
        )
        try:
            conn.request(upper_method, path, body=body, headers=req_headers)
            resp = conn.getresponse()
            resp_body = b"" if upper_method == "HEAD" else resp.read()
        except OSError as exc:
            raise LeaseUnavailableError(
                f"Could not reach secret-lease proxy for '{self.profile}' on port {port}. "
                f"Ask {self.operator} to run: secret-lease start {self.profile} --ttl 2h"
            ) from exc
        finally:
            conn.close()

        resp_headers = {k: v for k, v in resp.getheaders()}
        if resp.status in (403, 410):
            try:
                err_obj = json.loads(resp_body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                err_obj = {}
            err_code = err_obj.get("error")
            if resp.status == 410 or err_code in (
                "write_blocked_by_ro_lease",
                "write_outside_guild_scope",
                "session_scope_mismatch",
                "lease_expired",
                "invalid_lease_token",
                "invalid_host",
                "invalid_path",
                "wrapper_profile_requires_run",
                "http_profile_forbids_run",
            ):
                raise LeaseDeniedError(err_obj.get("message") or f"Lease denied ({resp.status})")

        return LeaseResponse(status=resp.status, headers=resp_headers, body=resp_body)

    def get(self, path: str, **kwargs: Any) -> LeaseResponse:
        return self.request("GET", path, **kwargs)

    def head(self, path: str, **kwargs: Any) -> LeaseResponse:
        return self.request("HEAD", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> LeaseResponse:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> LeaseResponse:
        return self.request("PUT", path, **kwargs)

    def patch(self, path: str, **kwargs: Any) -> LeaseResponse:
        return self.request("PATCH", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> LeaseResponse:
        return self.request("DELETE", path, **kwargs)

    def run(
        self,
        args: list[str],
        *,
        stdin: bytes | str | None = None,
        timeout: float | None = None,
    ) -> LeaseRunResult:
        """Invoke a pinned wrapper on an active wrapper lease without seeing the raw secret."""
        payload: dict[str, Any] = {"args": list(args)}
        if timeout is not None:
            payload["timeout"] = timeout
        if stdin is not None:
            raw_in = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
            payload["stdin_b64"] = base64.b64encode(raw_in).decode("ascii")
        resp = self.request(
            "POST",
            "/_lease/run",
            json_body=payload,
            timeout=(timeout + 10.0) if timeout is not None else max(self.timeout, 70.0),
        )
        if resp.status != 200:
            try:
                err_obj = resp.json()
                msg = err_obj.get("message") or resp.text()
            except ValueError:
                msg = resp.text()
            raise LeaseDeniedError(msg)
        data = resp.json()
        return LeaseRunResult(
            returncode=int(data.get("returncode", 1)),
            stdout=base64.b64decode(data.get("stdout_b64") or ""),
            stderr=base64.b64decode(data.get("stderr_b64") or ""),
        )
