"""Shared helpers for config loading, skill path parsing, file fingerprinting, and project detection."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HOME = Path.home()
DATA_DIR = HOME / ".local" / "share" / "agent-telemetry"
USER_CONFIG_PATH = HOME / ".config" / "agent-telemetry" / "config.json"


def _load_user_config() -> dict[str, Any]:
    try:
        data = json.loads(USER_CONFIG_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _default_paths_from_config() -> tuple[Path, str]:
    cfg = _load_user_config()
    raw_output = cfg.get("output")
    events_path = (
        Path(os.path.expanduser(raw_output)).resolve()
        if isinstance(raw_output, str) and raw_output.strip()
        else DATA_DIR / "events.jsonl"
    )
    host = cfg.get("host") if isinstance(cfg.get("host"), str) and cfg.get("host") else "127.0.0.1"
    raw_port = cfg.get("port", 4320)
    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        port = 4320
    return events_path, f"http://{host}:{port}"


DEFAULT_EVENTS_PATH, DEFAULT_RECEIVER_URL = _default_paths_from_config()
DEFAULT_DB_PATH = DATA_DIR / "telemetry.sqlite"
DEFAULT_AGY_STATE_PATH = DATA_DIR / "agy-state.json"

# Matches .../skills/<skill-name>/<rel-path> across ~/.claude/skills, ~/.agents/skills,
# ~/.gemini/config/plugins/*/skills, ~/.gemini/antigravity*/builtin/skills, ~/.codex/skills,
# and repo-local .claude/skills or .agents/skills.
SKILL_PATH_RE = re.compile(r"(?:^|/)skills/([^/]+)/(.+)$")

# Standard roots where Claude Code / Antigravity / Codex skills live (for resolving Skill tool names to SKILL.md).
SKILL_SEARCH_ROOTS = [
    HOME / ".agents" / "skills",
    HOME / ".claude" / "skills",
    HOME / ".gemini" / "config" / "skills",
    HOME / ".gemini" / "antigravity" / "builtin" / "skills",
    HOME / ".gemini" / "antigravity-cli" / "builtin" / "skills",
    HOME / ".codex" / "skills",
]

GEMINI_PLUGINS_DIR = HOME / ".gemini" / "config" / "plugins"


def unwrap_quoted(val: Any) -> str:
    """Return a trimmed string with surrounding JSON quotes unwrapped if present."""
    if val is None:
        return ""
    s = str(val).strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            unwrapped = json.loads(s)
            if isinstance(unwrapped, str):
                return unwrapped
        except ValueError:
            return s[1:-1]
    return s


def parse_date(spec: str) -> float:
    """Parse YYYY-MM-DD or ISO-8601 timestamp into UTC epoch seconds."""
    s = spec.strip()
    if len(s) == 10 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        dt = datetime.fromisoformat(s + "T00:00:00+00:00")
        return dt.timestamp()
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def parse_since(spec: str | None) -> float | None:
    """Parse a relative duration (e.g. 6h, 14d, 4w) or ISO date into epoch seconds."""
    if not spec:
        return None
    s = spec.strip()
    m = re.fullmatch(r"(\d+)([mhdw])", s.lower())
    if m:
        mult = {"m": 60, "h": 3600, "d": 86400, "w": 604800}[m.group(2)]
        return time.time() - int(m.group(1)) * mult
    return parse_date(s)


def read_complete_lines(path: Path, prev_inode: int, prev_offset: int) -> tuple[list[bytes], int, int] | None:
    """Read only newline-terminated bytes appended since (prev_inode, prev_offset).

    Returns (lines, inode, new_offset), or None if the file has no new complete lines.
    """
    try:
        st = path.stat()
    except OSError:
        return None
    offset = prev_offset if prev_inode == st.st_ino and st.st_size >= prev_offset else 0
    if offset >= st.st_size:
        return None
    with open(path, "rb") as fh:
        fh.seek(offset)
        chunk = fh.read()
    last_nl = chunk.rfind(b"\n")
    if last_nl < 0:
        return None
    new_offset = offset + last_nl + 1
    return chunk[: last_nl + 1].splitlines(), st.st_ino, new_offset


def parse_skill_path(file_path: str | None) -> tuple[str, str] | None:
    """Return (skill_name, rel_path) if file_path points inside a skills/<name>/ directory."""
    if not file_path or not isinstance(file_path, str):
        return None
    cleaned = unwrap_quoted(file_path).replace("\\", "/")
    m = SKILL_PATH_RE.search(cleaned)
    if not m:
        return None
    skill_name = m.group(1).strip()
    rel_path = m.group(2).strip().lstrip("/")
    if not skill_name or not rel_path:
        return None
    return skill_name, rel_path


def resolve_skill_md(skill_name: str, cwd: str | None = None) -> Path | None:
    """Best-effort lookup of SKILL.md for a Skill tool invocation by name."""
    if not skill_name:
        return None
    # Strip optional plugin namespace prefix like "plugin:skill" -> "skill"
    bare = skill_name.split(":")[-1].strip()
    if not bare:
        return None
    candidates: list[Path] = []
    if cwd:
        cwd_p = Path(cwd)
        candidates.append(cwd_p / ".claude" / "skills" / bare / "SKILL.md")
        candidates.append(cwd_p / ".agents" / "skills" / bare / "SKILL.md")
    for root in SKILL_SEARCH_ROOTS:
        candidates.append(root / bare / "SKILL.md")
    try:
        if GEMINI_PLUGINS_DIR.is_dir():
            for skills_dir in sorted(GEMINI_PLUGINS_DIR.glob("*/skills")):
                candidates.append(skills_dir / bare / "SKILL.md")
    except OSError:
        pass
    for p in candidates:
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def fingerprint_file(path: str | Path | None) -> dict[str, Any]:
    """Return short 8-char SHA-256, byte size, and line count for a file on disk."""
    if not path:
        return {"file_sha256": None, "file_bytes": None, "file_lines": None}
    s = unwrap_quoted(path)
    p = Path(os.path.expanduser(s))
    try:
        data = p.read_bytes()
    except OSError:
        return {"file_sha256": None, "file_bytes": None, "file_lines": None}
    sha = hashlib.sha256(data).hexdigest()[:8]
    lines = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
    return {"file_sha256": sha, "file_bytes": len(data), "file_lines": lines}


def extract_skill_event(
    tool_name: str,
    tool_input: dict[str, Any],
    *,
    session_id: str,
    source: str,
    ts: str,
    cwd: str | None = None,
    project: str | None = None,
    include_kind: bool = False,
) -> dict[str, Any] | None:
    """Extract a privacy-safe skill_event dict from a Skill or Read tool invocation, or None."""
    skill_name: str | None = None
    rel_path: str | None = None
    disk_path: Any = None

    if tool_name == "Skill":
        raw_skill = str(tool_input.get("skill") or tool_input.get("name") or "").strip()
        bare = raw_skill.split(":")[-1].strip() if raw_skill else ""
        if not bare:
            return None
        skill_name = bare
        rel_path = "SKILL.md"
        disk_path = resolve_skill_md(raw_skill, cwd=cwd)
    elif tool_name in ("Read", "read_file", "view_file"):
        fp = (
            tool_input.get("file_path")
            or tool_input.get("path")
            or tool_input.get("Path")
            or ""
        )
        parsed = parse_skill_path(str(fp))
        if not parsed:
            return None
        skill_name, rel_path = parsed
        disk_path = fp
    else:
        return None

    fp_meta = fingerprint_file(disk_path)
    ev: dict[str, Any] = {
        "ts": ts,
        "source": source,
        "session": session_id,
        "skill": skill_name,
        "rel_path": rel_path,
        "tool_name": tool_name,
        "file_sha256": fp_meta["file_sha256"],
        "file_bytes": fp_meta["file_bytes"],
        "file_lines": fp_meta["file_lines"],
        "project": project,
    }
    if include_kind:
        ev["kind"] = "skill_event"
    return ev


def detect_project(cwd: str | None) -> str | None:
    """Return short repo/workspace basename for a working directory or file path (no full path)."""
    if not cwd or not isinstance(cwd, str):
        return None
    s = unwrap_quoted(cwd)
    if not s:
        return None
    p = Path(os.path.expanduser(s))
    try:
        is_file_like = p.is_file() or (not p.exists() and bool(p.suffix))
        cur = p.parent if is_file_like else p
    except OSError:
        return p.name or None

    # Walk up at most 6 levels looking for a .git file/dir to normalize subdirectories to repo root.
    probe = cur
    for _ in range(6):
        try:
            if (probe / ".git").exists():
                return probe.name or None
        except OSError:
            break
        if probe.parent == probe:
            break
        probe = probe.parent
    return cur.name or None


def split_model_effort(model: str | None) -> tuple[str | None, str | None]:
    """Extract embedded effort suffix from Antigravity model strings like gemini-4-neon-medium."""
    if not model or not isinstance(model, str):
        return None, None
    for suffix in ("-low", "-medium", "-high", "-max"):
        if model.endswith(suffix):
            return model[: -len(suffix)], suffix[1:]
    return model, None
