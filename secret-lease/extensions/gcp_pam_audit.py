#!/usr/bin/env python3
"""Optional `secret-lease` fetch_hook for GCP audit metadata and PAM grants.

Attach to any `provider: "gcp"` profile in profiles.json via `fetch_hook` and
`fetch_hook_config`. Core `secret-lease` remains cloud- and org-agnostic; this
extension never receives the secret value.

What it does:
  1. Injects `CLOUDSDK_METRICS_ENVIRONMENT`, `CLOUDSDK_METRICS_ENVIRONMENT_VERSION`,
     and `CLOUDSDK_CORE_REQUEST_REASON` into the secret-fetch subprocess so
     Cloud Audit Logs identify `secret-lease`, caller source (`terminal`,
     `paseo`, etc.), hostname, and justification.
  2. When `fetch_hook_config.pam` is configured, creates a GCP Privileged Access
     Manager (PAM) grant in `before`, waits until `ACTIVE`, attaches the grant
     ID to `CLOUDSDK_CORE_REQUEST_REASON`, and revokes the grant in `after` once
     the secret is loaded into proxy RAM.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from typing import Any

TERMINAL_FAILURE_STATES = frozenset(
    {"DENIED", "REVOKED", "EXPIRED", "ACTIVATION_FAILED", "WITHDRAWN", "ENDED"}
)
TOKEN_BAD_RE = re.compile(r"[^A-Za-z0-9._-]+")
MAX_REASON_CHARS = 240


def sanitize_token(raw: str, max_len: int = 64) -> str:
    cleaned = TOKEN_BAD_RE.sub("-", (raw or "").strip()).strip("-")
    return cleaned[:max_len]


def sanitize_header(raw: str, max_len: int = MAX_REASON_CHARS) -> str:
    collapsed = re.sub(r"[\r\n\t]+", " ", raw or "")
    ascii_only = "".join(ch if 32 <= ord(ch) <= 126 else " " for ch in collapsed)
    normalized = re.sub(r" {2,}", " ", ascii_only).strip()
    if len(normalized) <= max_len:
        return normalized
    return normalized[: max_len - 3].rstrip() + "..."


def _require_safe_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    s = value.strip()
    if s.startswith("-") or any(ch in s for ch in ("\x00", "\r", "\n")):
        raise ValueError(f"{label} contains invalid characters")
    return s


def _build_gcloud_env(
    secret: dict[str, Any], metrics_env: str, metrics_env_ver: str
) -> dict[str, str]:
    env = dict(os.environ)
    gcp_config = secret.get("config")
    if isinstance(gcp_config, str) and gcp_config.strip():
        env["CLOUDSDK_ACTIVE_CONFIG_NAME"] = gcp_config.strip()
    env["CLOUDSDK_METRICS_ENVIRONMENT"] = metrics_env
    if metrics_env_ver:
        env["CLOUDSDK_METRICS_ENVIRONMENT_VERSION"] = metrics_env_ver
    return env


def _run_gcloud_json(
    cmd: list[str], env: dict[str, str], timeout: float
) -> dict[str, Any]:
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd="/",
        timeout=timeout,
        shell=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or "").strip() or f"exit status {proc.returncode}"
        raise RuntimeError(f"gcloud command failed ({' '.join(cmd[1:4])}): {err}")
    raw = (proc.stdout or "").strip()
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise RuntimeError("expected JSON object from gcloud")
    return parsed


def _create_and_wait_pam_grant(
    gcloud_bin: str,
    pam: dict[str, Any],
    secret: dict[str, Any],
    payload: dict[str, Any],
    gcloud_env: dict[str, str],
    source: str,
    host_short: str,
) -> tuple[str, str, str]:
    entitlement = _require_safe_str(pam.get("entitlement"), "pam.entitlement")
    project = _require_safe_str(pam.get("project") or secret.get("project"), "pam.project")
    location = _require_safe_str(pam.get("location") or "global", "pam.location")
    duration = _require_safe_str(pam.get("duration") or "1800s", "pam.duration")
    wait_timeout = float(pam.get("wait_timeout_seconds", 30.0))
    poll_interval = max(0.05, float(pam.get("poll_interval_seconds", 1.0)))
    require_reason = bool(pam.get("require_reason", True))

    reason_text = str(payload.get("reason") or "").strip()
    if not reason_text:
        reason_text = str(pam.get("default_reason") or "").strip()
    if require_reason and not reason_text:
        raise ValueError(
            f"PAM entitlement '{entitlement}' requires a justification; "
            f"re-run with --reason \"...\""
        )

    operator = sanitize_token(str(payload.get("operator") or ""), 32) or "operator"
    mode = sanitize_token(str(payload.get("mode") or "ro"), 8)
    ttl_seconds = int(payload.get("ttl_seconds") or 0)
    origin = f"{source}, {host_short}" if host_short else source
    justification = sanitize_header(
        f"secret-lease ({origin}, {operator}, {mode}, {ttl_seconds}s): "
        f"{reason_text or 'lease start'}",
        max_len=MAX_REASON_CHARS,
    )

    create_cmd = [
        gcloud_bin,
        "pam",
        "grants",
        "create",
        f"--entitlement={entitlement}",
        f"--project={project}",
        f"--location={location}",
        f"--requested-duration={duration}",
        f"--justification={justification}",
        "--format=json",
    ]
    created = _run_gcloud_json(create_cmd, gcloud_env, timeout=max(15.0, wait_timeout))
    grant_name = str(created.get("name") or "").strip()
    if not grant_name:
        raise RuntimeError("gcloud pam grants create did not return a grant name")
    grant_id = grant_name.rsplit("/", 1)[-1]
    state = str(created.get("state") or "").upper()

    deadline = time.monotonic() + wait_timeout
    while state != "ACTIVE":
        if state in TERMINAL_FAILURE_STATES:
            raise RuntimeError(
                f"PAM grant {grant_id} entered terminal state {state} ({grant_name})"
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(
                f"timed out waiting for PAM grant {grant_id} to activate "
                f"(last state={state or 'UNKNOWN'}, name={grant_name})"
            )
        time.sleep(min(poll_interval, remaining))
        desc = _run_gcloud_json(
            [gcloud_bin, "pam", "grants", "describe", grant_name, "--format=json"],
            gcloud_env,
            timeout=max(10.0, remaining),
        )
        state = str(desc.get("state") or "").upper()

    return grant_name, grant_id, reason_text


def handle_before(payload: dict[str, Any]) -> dict[str, Any]:
    secret = payload.get("secret")
    if not isinstance(secret, dict) or secret.get("provider") != "gcp":
        provider = secret.get("provider") if isinstance(secret, dict) else None
        raise ValueError(f"gcp_pam_audit only supports secret.provider='gcp' (got {provider!r})")

    config = payload.get("config")
    if not isinstance(config, dict):
        config = {}

    gcloud_bin = _require_safe_str(payload.get("provider_binary"), "provider_binary")
    source = sanitize_token(
        str(payload.get("source") or ("terminal" if payload.get("tty") else "cli")), 32
    ) or "cli"
    host_short = sanitize_token(str(payload.get("hostname") or "").split(".")[0], 32)
    operator = sanitize_token(str(payload.get("operator") or ""), 32)
    session = sanitize_token(str(payload.get("session") or ""), 24)
    metrics_env = sanitize_token(
        str(config.get("metrics_environment") or "secret-lease"), 48
    ) or "secret-lease"
    metrics_env_ver = sanitize_token(
        f"{source}-{host_short}" if host_short else source, 64
    )

    gcloud_env = _build_gcloud_env(secret, metrics_env, metrics_env_ver)
    state: dict[str, Any] = {}
    audit: dict[str, Any] = {"metrics_env_version": metrics_env_ver}
    grant_id: str | None = None
    reason_text = str(payload.get("reason") or "").strip()

    pam = config.get("pam")
    if isinstance(pam, dict) and pam.get("entitlement"):
        grant_name, grant_id, effective_reason = _create_and_wait_pam_grant(
            gcloud_bin, pam, secret, payload, gcloud_env, source, host_short
        )
        state["pam_grant_name"] = grant_name
        state["pam_grant_id"] = grant_id
        audit["pam_grant"] = grant_id
        reason_text = effective_reason

    reason_parts = [f"secret-lease source={source}"]
    if host_short:
        reason_parts.append(f"host={host_short}")
    if operator:
        reason_parts.append(f"operator={operator}")
    if grant_id:
        reason_parts.append(f"pam={grant_id}")
    if session:
        reason_parts.append(f"session={session[:12]}")
    if reason_text:
        reason_parts.append(f"reason={reason_text}")

    request_reason = sanitize_header(" ".join(reason_parts), max_len=MAX_REASON_CHARS)
    env_out = {
        "CLOUDSDK_METRICS_ENVIRONMENT": metrics_env,
        "CLOUDSDK_METRICS_ENVIRONMENT_VERSION": metrics_env_ver,
        "CLOUDSDK_CORE_REQUEST_REASON": request_reason,
    }
    return {"env": env_out, "state": state, "audit": audit}


def handle_after(payload: dict[str, Any]) -> dict[str, Any]:
    state = payload.get("state")
    config = payload.get("config")
    secret = payload.get("secret")
    if not isinstance(state, dict) or not isinstance(config, dict) or not isinstance(secret, dict):
        return {}
    grant_name = str(state.get("pam_grant_name") or "").strip()
    pam = config.get("pam")
    if not grant_name or not isinstance(pam, dict):
        return {}
    if not bool(pam.get("revoke_after_fetch", True)):
        return {}

    gcloud_bin = _require_safe_str(payload.get("provider_binary"), "provider_binary")
    metrics_env = sanitize_token(
        str(config.get("metrics_environment") or "secret-lease"), 48
    ) or "secret-lease"
    source = sanitize_token(str(payload.get("source") or "cli"), 32) or "cli"
    host_short = sanitize_token(str(payload.get("hostname") or "").split(".")[0], 32)
    metrics_env_ver = sanitize_token(
        f"{source}-{host_short}" if host_short else source, 64
    )
    gcloud_env = _build_gcloud_env(secret, metrics_env, metrics_env_ver)

    revoke_reason = sanitize_header(
        str(pam.get("revoke_reason") or "secret-lease loaded secret into RAM"),
        max_len=160,
    )
    cmd = [
        gcloud_bin,
        "pam",
        "grants",
        "revoke",
        grant_name,
        f"--reason={revoke_reason}",
        "--format=json",
    ]
    try:
        _run_gcloud_json(cmd, gcloud_env, timeout=20.0)
    except Exception as exc:
        print(
            f"gcp_pam_audit: failed to revoke PAM grant ({exc}). "
            f"Revoke manually: gcloud pam grants revoke {grant_name} --reason=\"{revoke_reason}\"",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    return {}


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in ("before", "after"):
        print("usage: gcp_pam_audit.py <before|after>", file=sys.stderr)
        return 2
    phase = argv[0]
    raw = sys.stdin.read()
    payload = json.loads(raw) if raw.strip() else {}
    if not isinstance(payload, dict):
        print("gcp_pam_audit: stdin must be a JSON object", file=sys.stderr)
        return 2
    try:
        result = handle_before(payload) if phase == "before" else handle_after(payload)
    except (ValueError, RuntimeError) as exc:
        print(f"gcp_pam_audit: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(json.dumps(result, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
