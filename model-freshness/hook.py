#!/usr/bin/env python3
"""Harness hook adapter for model-freshness (SessionStart + PreToolUse subagent guard).

WHY: Catches outdated versioned model names in two places:
     1. SessionStart: scans prompts loaded into the session (global + workspace rules,
        agents, skills) plus user-maintained skills/owned plugins and Paseo profiles.
        Shows a user-visible notice when findings are new, changed, or past the 24h
        cooldown, and injects a tiny model-only reminder during cooldown so agents do
        not copy stale model names into subagent calls.
     2. PreToolUse (subagent/agent spawn): inspects explicit model parameters on
        Claude Code Agent/Task, Antigravity invoke_subagent, and Paseo create_agent.
        Prompts for confirmation (`ask`) if an explicit outdated model ID is requested,
        naming the latest version in that family.
     Always fails open so hook errors never break a session or tool call.
ADDED: 2026-12-30 by Antigravity, at jschein's request.

Usage:
  hook.py claude-session-start
  hook.py claude-pretool
  hook.py agy-session-start
  hook.py agy-pretool
  hook.py codex-session-start
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import model_freshness as mf  # noqa: E402

AGY_ALLOW = json.dumps({"decision": "allow"})


def _scope_key(workspace_paths: list[str]) -> str:
    for p in workspace_paths:
        if p:
            top = mf._git_toplevel(Path(os.path.expanduser(p)))
            return str(top or Path(os.path.expanduser(p)).resolve())
    return "global"


def _agent_frontmatter_model(subagent_type: str, cwd: str, home: Path | None = None) -> str | None:
    if not subagent_type:
        return None
    home = home or Path.home()
    candidates = []
    if cwd:
        candidates.append(Path(cwd) / ".claude" / "agents" / f"{subagent_type}.md")
    candidates.append(home / ".claude" / "agents" / f"{subagent_type}.md")
    for path in candidates:
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        if not lines or lines[0].strip() != "---":
            continue
        for line in lines[1:]:
            if line.strip() == "---":
                break
            m = re.match(r"^model\s*:\s*(.+?)\s*$", line)
            if m:
                return m.group(1).strip().strip("\"'")
    return None


def _extract_paseo_create_model(args: dict) -> str:
    for key in ("model", "provider"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            # Paseo create_agent passes provider="claude/claude-opus-5-5"
            if key == "provider" and "/" not in val:
                continue
            return val.strip()
    return ""


def _pretool_warning(raw_model: str, catalog: dict, cfg: dict) -> str | None:
    if not raw_model:
        return None
    ignore_models = [str(m) for m in (cfg.get("ignore_models") or ())]
    res = mf.check_model_string(raw_model, catalog, ignore_models=ignore_models)
    if not res:
        return None
    _, family, latest_id, reason = res
    return (
        f"model-freshness: subagent requested outdated model `{raw_model}` "
        f"({reason}). Latest in `{family}` is `{latest_id}`. "
        "Approve to run anyway, or retry with the latest model / an unversioned alias."
    )


# ---------------------------------------------------------------------------
# SessionStart handlers
# ---------------------------------------------------------------------------

def handle_claude_session_start(payload: dict) -> None:
    cwd = str(payload.get("cwd") or "")
    ws_paths = [cwd] if cwd else []
    cfg = mf.load_config()
    findings, _ = mf.scan_workspace(ws_paths, cfg=cfg, harness="claude", allow_async_refresh=True)
    if not findings:
        return

    fp = mf.findings_fingerprint(findings)
    cooldown = float(cfg.get("cooldown_hours", 24))
    loud = mf.should_notify_user(_scope_key(ws_paths), fp, cooldown)
    if loud:
        summary = mf.format_compact_summary(findings, markdown_links=False)
        print(
            json.dumps(
                {
                    "systemMessage": summary,
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": summary,
                    },
                }
            )
        )
    else:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": mf.format_model_only_reminder(findings),
                    }
                }
            )
        )


def handle_agy_session_start(payload: dict) -> None:
    ws_paths: list[str] = []
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd:
        ws_paths.append(cwd)
    ws = payload.get("workspacePaths")
    if isinstance(ws, list):
        ws_paths.extend(p for p in ws if isinstance(p, str) and p)

    cfg = mf.load_config()
    findings, _ = mf.scan_workspace(ws_paths, cfg=cfg, harness="agy", allow_async_refresh=True)
    if not findings:
        print("{}")
        return

    fp = mf.findings_fingerprint(findings)
    cooldown = float(cfg.get("cooldown_hours", 24))
    loud = mf.should_notify_user(_scope_key(ws_paths), fp, cooldown)
    if loud:
        summary_plain = mf.format_compact_summary(findings, markdown_links=False)
        summary_md = mf.format_compact_summary(findings, markdown_links=True)
        print(
            json.dumps(
                {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": summary_plain,
                                "metadata": {"user_markdown": summary_md},
                            }
                        }
                    ]
                }
            )
        )
    else:
        print(
            json.dumps(
                {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": mf.format_model_only_reminder(findings),
                            }
                        }
                    ]
                }
            )
        )


def handle_codex_session_start(payload: dict) -> None:
    cwd = str(payload.get("cwd") or os.getcwd())
    cfg = mf.load_config()
    findings, _ = mf.scan_workspace([cwd], cfg=cfg, harness="codex", allow_async_refresh=True)
    if not findings:
        return
    fp = mf.findings_fingerprint(findings)
    cooldown = float(cfg.get("cooldown_hours", 24))
    loud = mf.should_notify_user(_scope_key([cwd]), fp, cooldown)
    text = (
        mf.format_compact_summary(findings, markdown_links=False)
        if loud
        else mf.format_model_only_reminder(findings)
    )
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": text,
                }
            }
        )
    )


# ---------------------------------------------------------------------------
# PreToolUse subagent handlers
# ---------------------------------------------------------------------------

def handle_claude_pretool(payload: dict) -> None:
    tool_name = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    cwd = str(payload.get("cwd") or "")

    raw_model = ""
    if tool_name in ("Agent", "Task"):
        raw_model = str(tool_input.get("model") or "").strip()
        if not raw_model:
            stype = str(tool_input.get("subagent_type") or "").strip()
            raw_model = _agent_frontmatter_model(stype, cwd) or ""
    elif tool_name == "mcp__paseo__create_agent":
        raw_model = _extract_paseo_create_model(tool_input)
    else:
        return

    if not raw_model:
        return

    cfg = mf.load_config()
    catalog = mf.load_catalog(cfg, allow_async_refresh=True)
    warning = _pretool_warning(raw_model, catalog, cfg)
    if warning:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "ask",
                        "permissionDecisionReason": warning,
                    }
                }
            )
        )


def handle_agy_pretool(payload: dict) -> None:
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    name = str(tool_call.get("name") or "")
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}

    raw_model = ""
    if name == "invoke_subagent":
        raw_model = str(args.get("Model") or args.get("model") or "").strip()
    elif name == "call_mcp_tool":
        if args.get("ServerName") == "paseo" and args.get("ToolName") == "create_agent":
            mcp_args = args.get("Arguments") if isinstance(args.get("Arguments"), dict) else {}
            raw_model = _extract_paseo_create_model(mcp_args)
    else:
        print(AGY_ALLOW)
        return

    if not raw_model:
        print(AGY_ALLOW)
        return

    cfg = mf.load_config()
    catalog = mf.load_catalog(cfg, allow_async_refresh=True)
    warning = _pretool_warning(raw_model, catalog, cfg)
    if warning:
        print(json.dumps({"decision": "ask", "reason": warning}))
        return
    print(AGY_ALLOW)


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        if mode == "agy-pretool":
            print(AGY_ALLOW)
        elif mode.startswith("agy-"):
            print("{}")
        return 0

    try:
        if mode == "claude-session-start":
            handle_claude_session_start(payload)
        elif mode == "claude-pretool":
            handle_claude_pretool(payload)
        elif mode == "agy-session-start":
            handle_agy_session_start(payload)
        elif mode == "agy-pretool":
            handle_agy_pretool(payload)
        elif mode == "codex-session-start":
            handle_codex_session_start(payload)
        elif mode.startswith("agy-"):
            print("{}")
    except Exception:
        if mode == "agy-pretool":
            print(AGY_ALLOW)
        elif mode.startswith("agy-"):
            print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
