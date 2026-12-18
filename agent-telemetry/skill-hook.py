#!/usr/bin/env python3
"""PostToolUse hook for Claude Code and Codex to record skill invocations and skill file reads.

Matched strictly on Skill|Read (or read_file) so normal file reads exit immediately
with zero network calls and zero bash/command arguments ever leaving the process.

Usage in ~/.claude/settings.json (PostToolUse, matcher "Skill|Read"):
  python3 "$HOME/.local/share/agent-telemetry/app/skill-hook.py" claude
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Ensure sibling modules resolve even when invoked via symlink or PYTHONSAFEPATH=1
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from common import (  # noqa: E402
    DEFAULT_RECEIVER_URL,
    detect_project,
    extract_skill_event,
)


def build_skill_event(payload: dict[str, Any], source: str = "claude") -> dict[str, Any] | None:
    """Extract a privacy-safe skill_event dict from a PostToolUse stdin payload, or None."""
    tool_name = str(payload.get("tool_name") or payload.get("toolName") or "").strip()
    tool_input = payload.get("tool_input") or payload.get("toolInput") or {}
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            tool_input = {}
    if not isinstance(tool_input, dict):
        tool_input = {}

    session_id = str(
        payload.get("session_id")
        or payload.get("sessionId")
        or payload.get("conversation_id")
        or payload.get("thread_id")
        or ""
    ).strip()
    if not session_id:
        return None

    cwd = payload.get("cwd") or payload.get("workspace_dir")
    ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return extract_skill_event(
        tool_name,
        tool_input,
        session_id=session_id,
        source=source,
        ts=ts,
        cwd=cwd,
        project=detect_project(cwd),
    )


def post_event(event: dict[str, Any], receiver_url: str = DEFAULT_RECEIVER_URL) -> bool:
    import urllib.request

    url = receiver_url.rstrip("/") + "/v1/skill-event"
    body = json.dumps(event).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"content-type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=0.35) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    source = args[0] if args else "claude"
    receiver_url = os.environ.get("AGENT_TELEMETRY_URL", DEFAULT_RECEIVER_URL)
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            return 0
        payload = json.loads(raw)
    except Exception:
        return 0
    if not isinstance(payload, dict):
        return 0
    event = build_skill_event(payload, source=source)
    if event:
        post_event(event, receiver_url=receiver_url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
