#!/usr/bin/env python3
"""Incremental Antigravity transcript-to-OTLP shipper.

Reads ~/.gemini/antigravity*/brain/<id>/.system_generated/logs/transcript.jsonl,
tracks per-file (inode, byte_offset) checkpoints in ~/.local/share/agent-telemetry/agy-state.json,
and ships PLANNER_RESPONSE token usage, skill read_file events, and tool summaries as
OTLP/HTTP JSON to http://127.0.0.1:4320/v1/logs (or appends directly to events.jsonl with --direct).

Can be run:
  - As an Antigravity Stop hook:  python3 ship-antigravity.py --hook
  - Manually / catch-up sync:     python3 ship-antigravity.py [--since 14d] [--direct]
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Ensure sibling modules resolve even when invoked via symlink or PYTHONSAFEPATH=1
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from common import (  # noqa: E402
    DEFAULT_AGY_STATE_PATH,
    DEFAULT_EVENTS_PATH,
    DEFAULT_RECEIVER_URL,
    detect_project,
    fingerprint_file,
    parse_since,
    parse_skill_path,
    read_complete_lines,
    split_model_effort,
    unwrap_quoted,
)

AGY_BRAIN = Path.home() / ".gemini" / "antigravity" / "brain"
DEFAULT_AGY_BRAINS = (
    AGY_BRAIN,
    Path.home() / ".gemini" / "antigravity-cli" / "brain",
)


def _otlp_attr(key: str, val: Any) -> dict[str, Any] | None:
    if val is None:
        return None
    if isinstance(val, bool):
        return {"key": key, "value": {"boolValue": val}}
    if isinstance(val, int):
        return {"key": key, "value": {"intValue": str(val)}}
    if isinstance(val, float):
        return {"key": key, "value": {"doubleValue": val}}
    return {"key": key, "value": {"stringValue": str(val)}}


def _build_log_record(body: str, ts_iso: str, attributes: dict[str, Any]) -> dict[str, Any]:
    attr_list = []
    for k, v in attributes.items():
        a = _otlp_attr(k, v)
        if a is not None:
            attr_list.append(a)
    try:
        dt = datetime.fromisoformat(ts_iso.replace("Z", "+00:00"))
        ns = str(int(dt.timestamp() * 1e9))
    except ValueError:
        ns = str(int(time.time() * 1e9))
    return {
        "timeUnixNano": ns,
        "observedTimeUnixNano": ns,
        "body": {"stringValue": body},
        "attributes": attr_list,
    }


def _event_to_otlp_record(ev: dict[str, Any], step_index: Any = None) -> dict[str, Any]:
    kind = ev["kind"]
    ts = ev["ts"]
    if kind == "api_request":
        tok = ev["tokens"]
        attrs = {
            "event.name": "antigravity.api_request",
            "event.timestamp": ts,
            "session.id": ev["session"],
            "model": ev["model"],
            "effort": ev["effort"],
            "query_source": ev["query_source"],
            "request_id": ev["request_id"],
            "step_index": step_index,
            "input_tokens": tok["input"],
            "cache_creation_tokens": tok["cache_write"],
            "cache_read_tokens": tok["cache_read"],
            "output_tokens": tok["output"],
            "project": ev["project"],
        }
        return _build_log_record("antigravity.api_request", ts, attrs)
    if kind == "tool_result":
        attrs = {
            "event.name": "antigravity.tool_result",
            "event.timestamp": ts,
            "session.id": ev["session"],
            "tool_name": ev["tool_name"],
            "success": ev["success"],
            "project": ev["project"],
        }
        return _build_log_record("antigravity.tool_result", ts, attrs)
    attrs = {
        "event.name": "antigravity.skill_event",
        "event.timestamp": ts,
        "session.id": ev["session"],
        "skill": ev["skill"],
        "rel_path": ev["rel_path"],
        "tool_name": ev["tool_name"],
        "file_sha256": ev["file_sha256"],
        "file_bytes": ev["file_bytes"],
        "file_lines": ev["file_lines"],
        "project": ev["project"],
    }
    return _build_log_record("antigravity.skill_event", ts, attrs)


def _infer_project_from_tool_calls(tool_calls: list[dict[str, Any]]) -> str | None:
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        args = tc.get("args")
        if not isinstance(args, dict):
            continue
        for k in ("Path", "path", "file_path", "Cwd"):
            raw = unwrap_quoted(args.get(k))
            if not raw or "/skills/" in raw or "/.gemini/" in raw or "/.claude/" in raw:
                continue
            if raw.startswith("/"):
                proj = detect_project(raw)
                if proj:
                    return proj
    return None


def parse_transcript_chunk(
    session_id: str,
    lines: list[bytes],
    default_project: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """Parse raw JSONL lines from an Antigravity transcript into (otlp_records, direct_events, project)."""
    otlp_records: list[dict[str, Any]] = []
    direct_events: list[dict[str, Any]] = []
    project = default_project

    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, dict) or obj.get("type") != "PLANNER_RESPONSE":
            continue

        ts = str(obj.get("created_at") or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
        step_index = obj.get("step_index")
        model, effort = split_model_effort(obj.get("model"))

        tool_calls = obj.get("tool_calls") or []
        if not isinstance(tool_calls, list):
            tool_calls = []

        if project is None:
            project = _infer_project_from_tool_calls(tool_calls)

        input_tokens = int(obj.get("input_tokens") or 0)
        cache_read = int(obj.get("cache_read_tokens") or 0)
        output_tokens = int(obj.get("output_tokens") or 0)
        req_id = f"step:{step_index}" if step_index is not None else None

        query_source = "planner"
        for tc in tool_calls:
            if isinstance(tc, dict) and tc.get("name") == "invoke_subagent":
                query_source = "planner_spawn_subagent"
                break

        api_ev = {
            "ts": ts,
            "source": "antigravity",
            "kind": "api_request",
            "session": session_id,
            "model": model,
            "effort": effort,
            "query_source": query_source,
            "agent_id": None,
            "parent_agent_id": None,
            "request_id": req_id,
            "prompt_id": None,
            "project": project,
            "tokens": {
                "input": input_tokens,
                "cache_write": 0,
                "cache_read": cache_read,
                "output": output_tokens,
            },
            "cost_usd": None,
            "seconds": None,
            "ttft_ms": None,
        }
        direct_events.append(api_ev)
        otlp_records.append(_event_to_otlp_record(api_ev, step_index=step_index))

        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            tname = str(tc.get("name") or "").strip()
            if not tname:
                continue
            tool_ev = {
                "ts": ts,
                "source": "antigravity",
                "kind": "tool_result",
                "session": session_id,
                "prompt_id": None,
                "tool_name": tname,
                "success": True,
                "duration_ms": None,
                "result_size_bytes": None,
                "decision": None,
                "decision_source": None,
                "project": project,
            }
            direct_events.append(tool_ev)
            otlp_records.append(_event_to_otlp_record(tool_ev))

            if tname in ("read_file", "view_file"):
                args = tc.get("args") or {}
                if isinstance(args, dict):
                    fp = unwrap_quoted(args.get("Path") or args.get("path") or args.get("file_path"))
                    parsed = parse_skill_path(fp)
                    if parsed:
                        skill_name, rel_path = parsed
                        fp_meta = fingerprint_file(fp)
                        skill_ev = {
                            "ts": ts,
                            "source": "antigravity",
                            "kind": "skill_event",
                            "session": session_id,
                            "skill": skill_name,
                            "rel_path": rel_path,
                            "tool_name": tname,
                            "file_sha256": fp_meta["file_sha256"],
                            "file_bytes": fp_meta["file_bytes"],
                            "file_lines": fp_meta["file_lines"],
                            "project": project,
                        }
                        direct_events.append(skill_ev)
                        otlp_records.append(_event_to_otlp_record(skill_ev))

    return otlp_records, direct_events, project


def post_otlp(records: list[dict[str, Any]], receiver_url: str = DEFAULT_RECEIVER_URL) -> bool:
    if not records:
        return True
    payload = {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "antigravity"}},
                    ]
                },
                "scopeLogs": [
                    {
                        "scope": {"name": "antigravity.transcript_shipper", "version": "1.0.0"},
                        "logRecords": records,
                    }
                ],
            }
        ]
    }
    url = receiver_url.rstrip("/") + "/v1/logs"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"content-type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def _load_state(state_path: Path) -> dict[str, Any]:
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"files": {}}


def _save_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    tmp.replace(state_path)


def _is_safe_session_id(session_id: str) -> bool:
    return bool(session_id) and Path(session_id).name == session_id and session_id not in (".", "..")


def ship_transcripts(
    brain_dir: Path | None = None,
    state_path: Path = DEFAULT_AGY_STATE_PATH,
    receiver_url: str = DEFAULT_RECEIVER_URL,
    events_path: Path = DEFAULT_EVENTS_PATH,
    since_ts: float | None = None,
    only_session: str | None = None,
    direct: bool = False,
) -> dict[str, int]:
    """Incrementally tail Antigravity transcript.jsonl files and ship new events."""
    lock_path = state_path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    stats = {"files_checked": 0, "files_shipped": 0, "records_shipped": 0, "failed_posts": 0}

    brain_dirs = [brain_dir] if brain_dir is not None else list(DEFAULT_AGY_BRAINS)

    with open(lock_path, "a") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            state = _load_state(state_path)
            files_state: dict[str, Any] = state.setdefault("files", {})

            candidates: list[Path] = []
            for bdir in brain_dirs:
                if not bdir.is_dir():
                    continue
                if only_session:
                    if not _is_safe_session_id(only_session):
                        continue
                    tp = bdir / only_session / ".system_generated" / "logs" / "transcript.jsonl"
                    if tp.is_file():
                        candidates.append(tp)
                else:
                    for entry in bdir.iterdir():
                        if not entry.is_dir():
                            continue
                        tp = entry / ".system_generated" / "logs" / "transcript.jsonl"
                        if tp.is_file():
                            candidates.append(tp)

            for tp in candidates:
                try:
                    st = tp.stat()
                except OSError:
                    continue
                if since_ts is not None and st.st_mtime < since_ts:
                    continue
                stats["files_checked"] += 1
                key = str(tp)
                prev = files_state.get(key) or {}
                read_res = read_complete_lines(tp, int(prev.get("inode", 0)), int(prev.get("offset", 0)))
                if read_res is None:
                    continue
                lines, inode, new_offset = read_res
                session_id = tp.parents[2].name
                otlp_records, direct_events, proj = parse_transcript_chunk(
                    session_id,
                    lines,
                    default_project=prev.get("project"),
                )

                ok = True
                if otlp_records:
                    if direct:
                        events_path.parent.mkdir(parents=True, exist_ok=True)
                        with open(events_path, "a", encoding="utf-8") as ef:
                            for ev in direct_events:
                                ef.write(json.dumps(ev) + "\n")
                    else:
                        ok = post_otlp(otlp_records, receiver_url=receiver_url)

                if ok:
                    files_state[key] = {
                        "inode": inode,
                        "offset": new_offset,
                        "mtime_ns": st.st_mtime_ns,
                        "project": proj,
                    }
                    if otlp_records:
                        stats["files_shipped"] += 1
                        stats["records_shipped"] += len(otlp_records)
                else:
                    stats["failed_posts"] += 1

            _save_state(state_path, state)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Incremental Antigravity transcript-to-OTLP shipper")
    parser.add_argument("--hook", action="store_true", help="Run as Antigravity Stop hook (reads stdin, exits 0)")
    parser.add_argument("--since", default=None, help="Only scan transcripts modified within window (e.g. 14d)")
    parser.add_argument("--session", default=None, help="Only ship a single conversation ID")
    parser.add_argument("--direct", action="store_true", help="Write directly to events.jsonl instead of POSTing to receiver")
    parser.add_argument("--receiver-url", default=os.environ.get("AGENT_TELEMETRY_URL", DEFAULT_RECEIVER_URL))
    args = parser.parse_args(argv)

    only_session = args.session
    try:
        since_ts = parse_since(args.since) if args.since else None
    except ValueError as err:
        print(f"ship-antigravity: {err}", file=sys.stderr)
        return 2

    if args.hook:
        try:
            raw = sys.stdin.read()
            if raw.strip():
                payload = json.loads(raw)
                if isinstance(payload, dict):
                    only_session = (
                        payload.get("conversationId")
                        or payload.get("conversation_id")
                        or payload.get("sessionId")
                        or payload.get("session_id")
                        or only_session
                    )
        except Exception:
            pass
        # If Stop hook didn't provide conversationId, only scan transcripts modified in last 2 hours.
        if not only_session and since_ts is None:
            since_ts = time.time() - 7200
        try:
            ship_transcripts(only_session=only_session, since_ts=since_ts, receiver_url=args.receiver_url)
        except Exception:
            pass
        return 0

    stats = ship_transcripts(
        since_ts=since_ts,
        only_session=only_session,
        receiver_url=args.receiver_url,
        direct=args.direct,
    )
    print(json.dumps(stats))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
