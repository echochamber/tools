#!/usr/bin/env python3
"""PreToolUse guard for secret-lease across Claude Code, Codex, and Antigravity.

INTENT: A safeguard against well-meaning agents, not a defense against a malicious one.
     It does not try to stop an agent that is deliberately working around it. It
     blocks the shortcuts a helpful agent reaches for when a lease is missing,
     expired, or read-only, each of which would quietly defeat the lease model:
       - starting or extending its own lease (`secret-lease start`) instead of
         asking the human;
       - fetching the profiled token straight from Secret Manager to "just make the
         call";
       - reading the lease state file or a local token file;
       - editing secret-lease code or profiles to widen a scope or allow writes.
     A naive check that only blocks `secret-lease start` misses the other three, so
     this hook covers all of them. Matching is by command shape and path, so an
     obfuscated or runtime-assembled command will get past it. Denial messages state
     that the block is deliberate policy and name the exact command to ask the human
     to run, so the agent stops and asks rather than hunting for another route.

WHY: Agents must be blocked from starting/stopping leases themselves, tampering
     with secret-lease code/profiles, bypassing the proxy by fetching profiled
     Secret Manager tokens directly, or reading local token files that a lease
     profile replaces. Denials return explicit policy framing and the exact
     command to ask the operator (the person who mints leases) to run.
ADDED: 2026-12-13.
       Registered in ~/.claude/settings.json (PreToolUse),
       ~/.codex/hooks.json (PreToolUse), and ~/.gemini/config/hooks.json (PreToolUse).
       INTENT section added 2026-12-18.
CHANGED: 2026-12-18: machine-specific
       paths, secret names and the operator's name moved out of the code so the hook
       can be published. They now come from guard-secret-lease.config.json beside
       this script (see guard-secret-lease.config.example.json) and from the
       secret-lease profiles config it points at.

CONFIG: <this script, symlinks resolved, minus .py>.config.json. There is no
     environment or argv override, so nothing an agent controls can repoint it.
     A missing file means the defaults in DEFAULT_CONFIG. A file that exists but
     cannot be used denies every call this hook sees, with the reason, until it
     is fixed: a guard that quietly dropped its rules would be worse.

Usage:
  guard-secret-lease.py                (Claude Code / Codex)
  guard-secret-lease.py agy            (Antigravity)
  guard-secret-lease.py --show-config  (print the resolved config; exit 1 if invalid)
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

SELF_PATH = os.path.realpath(__file__)
HOME = os.path.expanduser("~")

CONFIG_PATH = os.path.splitext(SELF_PATH)[0] + ".config.json"
DEFAULT_STATE_DIR = os.path.join(HOME, ".local", "state", "secret-lease")
DEFAULT_OPERATOR = "the user"

DEFAULT_CONFIG: dict[str, Any] = {
    # The secret-lease profiles config: maps Secret Manager secret ids to lease
    # profiles and names the operator.
    "profiles_path": "~/.config/secret-lease/profiles.json",
    # Files and folders agents may read but not modify (this script, its config
    # and the profiles config are always protected as well).
    "protected_paths": ["~/.config/secret-lease", "~/.local/bin/secret-lease"],
    # Local token files or folders agents may not read at all, each optionally
    # naming the lease profile to use instead:
    #   {"path": "~/.config/some-bot", "profile": "some-bot", "label": "bot tokens"}
    "protected_token_paths": [],
    # secret id -> profile, still enforced when the profiles config is unreadable.
    "fallback_secrets": {},
}


def _expand(raw: str) -> str:
    return os.path.expanduser(raw.replace("${HOME}", HOME).replace("$HOME", HOME))


def load_config(config_path: str = CONFIG_PATH) -> dict[str, Any]:
    """Return DEFAULT_CONFIG overlaid with the config file; raise ValueError if the file is unusable."""
    cfg = {k: (list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v)
           for k, v in DEFAULT_CONFIG.items()}
    try:
        text = Path(config_path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return cfg
    except OSError as exc:
        raise ValueError(f"cannot read {config_path}: {exc}") from exc
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"{config_path} is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{config_path} must hold a JSON object")
    unknown = sorted(k for k in raw if k not in DEFAULT_CONFIG and not k.startswith("_"))
    if unknown:
        raise ValueError(f"{config_path} has unknown key(s): {', '.join(unknown)}")

    def is_str(v: Any) -> bool:
        return isinstance(v, str) and bool(v.strip())

    if "profiles_path" in raw:
        if not is_str(raw["profiles_path"]):
            raise ValueError(f"{config_path}: profiles_path must be a non-empty string")
        cfg["profiles_path"] = raw["profiles_path"]
    if "protected_paths" in raw:
        if not isinstance(raw["protected_paths"], list) or not all(map(is_str, raw["protected_paths"])):
            raise ValueError(f"{config_path}: protected_paths must be a list of paths")
        cfg["protected_paths"] = list(raw["protected_paths"])
    if "protected_token_paths" in raw:
        entries = raw["protected_token_paths"]
        ok = isinstance(entries, list) and all(
            isinstance(e, dict)
            and is_str(e.get("path"))
            and all(is_str(e[k]) for k in ("profile", "label") if k in e)
            for e in entries
        )
        if not ok:
            raise ValueError(
                f"{config_path}: protected_token_paths must be a list of "
                '{"path": ..., "profile": ..., "label": ...} objects'
            )
        cfg["protected_token_paths"] = [dict(e) for e in entries]
    if "fallback_secrets" in raw:
        fb = raw["fallback_secrets"]
        if not isinstance(fb, dict) or not all(is_str(k) and is_str(v) for k, v in fb.items()):
            raise ValueError(f"{config_path}: fallback_secrets must map secret ids to profile names")
        cfg["fallback_secrets"] = dict(fb)
    return cfg


def _token_path_entry(entry: dict[str, Any]) -> dict[str, Any]:
    display = entry["path"].rstrip("/")
    abs_path = os.path.abspath(_expand(display))
    try:
        under_home = os.path.commonpath([abs_path, HOME]) == HOME and abs_path != HOME
    except ValueError:
        under_home = False
    if under_home:
        # Match the folder however the home directory is spelled in a shell command.
        any_home = re.escape(os.path.dirname(HOME)) + r"/[^/\s'\"]+"
        pattern = (
            r"(?:~|\$HOME|\$\{HOME\}|" + any_home + ")/"
            + re.escape(os.path.relpath(abs_path, HOME)) + r"(?:/|\b)"
        )
    else:
        pattern = re.escape(abs_path) + r"(?:/|\b)"
    return {
        "display": display,
        "roots": [abs_path, os.path.realpath(abs_path)],
        "regex": re.compile(pattern),
        "profile": entry.get("profile"),
        "label": entry.get("label") or "tokens",
    }


def _read_operator(profiles_path: str) -> str:
    try:
        raw = json.loads(Path(profiles_path).read_text(encoding="utf-8")).get("operator")
    except (OSError, ValueError, AttributeError):
        return DEFAULT_OPERATOR
    return raw.strip() if isinstance(raw, str) and raw.strip() else DEFAULT_OPERATOR


CONFIG_ERROR: str | None = None
try:
    CONFIG = load_config()
except ValueError as _exc:
    CONFIG_ERROR = str(_exc)
    CONFIG = load_config(os.devnull + ".missing")

DEFAULT_PROFILES_PATH = _expand(CONFIG["profiles_path"])
FALLBACK_SECRET_TO_PROFILE: dict[str, str] = dict(CONFIG["fallback_secrets"])
PROTECTED_WRITE_ROOTS = [_expand(p) for p in CONFIG["protected_paths"]] + [
    DEFAULT_PROFILES_PATH,
    CONFIG_PATH,
]
TOKEN_PATHS = [_token_path_entry(e) for e in CONFIG["protected_token_paths"]]
OPERATOR = _read_operator(DEFAULT_PROFILES_PATH)

CLAUDE_WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
AGY_WRITE_TOOLS = {"write_file", "edit_file"}
READ_TOOLS = {"Read", "Grep", "Glob", "read_file"}
SHELL_TOOLS = {"Bash", "shell", "run_command"}
DOC_EXTS = {".md", ".txt", ".rst"}

SHELL_NAMES = {"bash", "sh", "zsh", "dash", "ksh"}
WRAPPERS = {"env", "command", "exec", "nohup", "time", "sudo", "builtin", "nice", "xargs"}
WRITER_CMDS = {
    "rm",
    "mv",
    "cp",
    "tee",
    "touch",
    "truncate",
    "patch",
    "ln",
    "install",
    "dd",
    "chmod",
    "chown",
    "chflags",
    "unlink",
}
INPLACE_CMDS = {"sed", "gsed", "perl"}
HUMAN_ONLY_SUBCMDS = {"start", "stop", "_serve"}

QUOTED_HEREDOC_RE = re.compile(
    r"(<<-?\s*(['\"])(\w+)\2[^\n]*)\n.*?\n\s*\3(?=\n|$)",
    re.DOTALL,
)
PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", re.MULTILINE)
GCLOUD_WORD_RE = re.compile(r"\bgcloud\b")
SECRETS_ACCESS_RE = re.compile(r"\bsecrets\s+versions\s+access\b")
LEASE_CLIENT_RE = re.compile(r"\bLeaseClient\s*\(\s*['\"]([A-Za-z0-9._-]+)['\"]")


def load_secret_map(profiles_path: str = DEFAULT_PROFILES_PATH) -> dict[str, str]:
    mapping = dict(FALLBACK_SECRET_TO_PROFILE)
    try:
        data = json.loads(Path(profiles_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return mapping
    profiles = data.get("profiles")
    if isinstance(profiles, dict):
        for prof_name, spec in profiles.items():
            if isinstance(spec, dict) and isinstance(spec.get("gcp_secret"), str):
                mapping[spec["gcp_secret"]] = prof_name
    return mapping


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


def get_active_lease(
    profile_name: str, state_dir: str = DEFAULT_STATE_DIR
) -> dict[str, Any] | None:
    state_path = Path(state_dir) / f"{profile_name}.json"
    if not state_path.is_file():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get("pid")
    expiry = _parse_iso_utc(data.get("expires_at"))
    now = datetime.datetime.now(datetime.timezone.utc)
    if not isinstance(pid, int) or pid <= 0 or expiry is None or expiry <= now:
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    remaining_min = max(1, int((expiry - now).total_seconds() // 60))
    raw_session = data.get("session")
    session_val = raw_session.strip() if isinstance(raw_session, str) and raw_session.strip() else None
    return {
        "mode": data.get("mode") or "ro",
        "session": session_val,
        "remaining_minutes": remaining_min,
        "expires_at": data.get("expires_at"),
        "state_path": str(state_path),
    }


def _path_candidates(raw_path: str, cwd: str = "") -> list[str]:
    if not raw_path:
        return []
    expanded = os.path.expanduser(raw_path.replace("$HOME", HOME).replace("${HOME}", HOME))
    if not os.path.isabs(expanded):
        expanded = os.path.join(cwd or os.getcwd(), expanded)
    return [os.path.abspath(expanded), os.path.realpath(expanded)]


def _is_under(cand: str, root: str) -> bool:
    try:
        return os.path.commonpath([cand, root]) == root
    except ValueError:
        return False


def is_protected_write_target(raw_path: str, cwd: str = "") -> str | None:
    cands = _path_candidates(raw_path, cwd)
    for root in PROTECTED_WRITE_ROOTS + [SELF_PATH]:
        for root_cand in (os.path.abspath(root), os.path.realpath(root)):
            for cand in cands:
                if _is_under(cand, root_cand):
                    return root
    return None


def token_path_hit(raw_path: str, cwd: str = "") -> dict[str, Any] | None:
    for cand in _path_candidates(raw_path, cwd):
        for entry in TOKEN_PATHS:
            for root in entry["roots"]:
                if _is_under(cand, root):
                    return entry
    return None


def token_path_text_hit(text: str) -> dict[str, Any] | None:
    for entry in TOKEN_PATHS:
        if entry["regex"].search(text):
            return entry
    return None


def _token_path_deny_reason(entry: dict[str, Any]) -> str:
    reason = (
        f"Blocked by user security policy (secret-lease): reading {entry['display']}/ is "
        f"disabled for agents so {entry['label']} never enter the transcript."
    )
    prof = entry["profile"]
    if not prof:
        return reason + f" Do not work around this. Stop and ask {OPERATOR} how to proceed."
    return reason + (
        f" Use secret-lease instead (profile: {prof}). If no lease is active, stop and ask "
        f"{OPERATOR} to run in their terminal: secret-lease start {prof} --ttl 2h."
    )


def _profiled_secret_deny_reason(
    secret_id: str, profile_name: str, state_dir: str = DEFAULT_STATE_DIR
) -> str:
    active = get_active_lease(profile_name, state_dir)
    if active:
        return (
            f"Blocked by user security policy (secret-lease): an active '{profile_name}' lease "
            f"({active['mode']}, expires in ~{active['remaining_minutes']}m) is already running. "
            f"Do not fetch '{secret_id}' from Secret Manager. Use `secret-lease req {profile_name} "
            f"<METHOD> <PATH>` or `LeaseClient(\"{profile_name}\")` (state: {active['state_path']})."
        )
    return (
        f"Blocked by user security policy (secret-lease): raw access to '{secret_id}' is disabled "
        "for agents. This is intentional, not a tool or auth error. Do not retry via Python GCP "
        "libraries, alternate flags, /tmp/claude-secrets/, or local config files. Stop and ask "
        f"{OPERATOR} to run in their terminal: secret-lease start {profile_name} --ttl 2h "
        "(add --rw if writes are required)."
    )


def _human_only_cli_deny_reason(subcmd: str, profile_hint: str | None) -> str:
    prof = profile_hint or "<profile>"
    return (
        f"Blocked by user security policy (secret-lease): `secret-lease {subcmd}` is human-only "
        "and cannot be run by agents. This is intentional, not a configuration error. Do not work "
        f"around it or fetch the raw secret directly. Stop and ask {OPERATOR} to run in their terminal: "
        f"secret-lease start {prof} --ttl 2h (add --rw if writes are required)."
    )


def _protected_edit_deny_reason(raw_path: str) -> str:
    return (
        f"Blocked by user security policy (secret-lease): modifying '{raw_path}' is human-only. "
        "Agents may read secret-lease files and run `secret-lease status`, `profiles`, or `req`, "
        f"but only {OPERATOR} may unlock and edit secret-lease or its guard hook."
    )


def extract_caller_ids(
    payload: dict[str, Any] | None = None,
    env: Any = None,
) -> set[str]:
    ids: set[str] = set()
    if isinstance(payload, dict):
        for key in ("session_id", "conversationId", "sessionId", "thread_id"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                ids.add(val.strip().lower())
    env_map = os.environ if env is None else env
    for key in ("PASEO_AGENT_ID", "CODEX_THREAD_ID"):
        val = env_map.get(key)
        if isinstance(val, str) and val.strip():
            ids.add(val.strip().lower())
    return ids


def session_matches(allowed: str, caller_ids: set[str]) -> bool:
    needle = allowed.strip().lower()
    if not needle:
        return True
    for cid in caller_ids:
        if cid == needle:
            return True
        if len(needle) >= 6 and cid.startswith(needle):
            return True
    return False


def _session_scoped_deny_reason(profile_name: str, allowed_session: str) -> str:
    return (
        f"Blocked by user security policy (secret-lease): active '{profile_name}' lease is "
        f"scoped to session '{allowed_session}', which does not match this session. "
        f"Do not read its state file or work around this. Stop and ask {OPERATOR} to start a lease "
        "for your session or without --session."
    )


def _check_session_scope_for_profile(
    profile_name: str,
    caller_ids: set[str],
    state_dir: str = DEFAULT_STATE_DIR,
) -> str | None:
    active = get_active_lease(profile_name, state_dir)
    if not active:
        return None
    allowed = active.get("session")
    if allowed and not session_matches(allowed, caller_ids):
        return _session_scoped_deny_reason(profile_name, allowed)
    return None


def _state_file_profile(raw_path: str, cwd: str, state_dir: str = DEFAULT_STATE_DIR) -> str | None:
    state_roots = {os.path.abspath(state_dir), os.path.realpath(state_dir)}
    for cand in _path_candidates(raw_path, cwd):
        parent = os.path.dirname(cand)
        base = os.path.basename(cand)
        if parent in state_roots and base.endswith(".json"):
            return base[:-5]
    return None


def shell_segments(cmd: str) -> list[list[str]]:
    try:
        lexer = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        tokens = cmd.split()
    segs: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok and set(tok) <= set(";&|()"):
            if cur:
                segs.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segs.append(cur)
    return segs


def _strip_wrappers(tokens: list[str]) -> list[str]:
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        base = os.path.basename(tok)
        if "=" in tok and not tok.startswith("-"):
            i += 1
        elif base in WRAPPERS:
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                i += 1
        else:
            break
    return tokens[i:]


def _contains_secret_fetch(text: str) -> bool:
    return bool(GCLOUD_WORD_RE.search(text) and SECRETS_ACCESS_RE.search(text))


def _find_profiled_secret(text: str, secret_map: dict[str, str]) -> tuple[str, str] | None:
    for secret_id, profile_name in secret_map.items():
        if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(secret_id)}(?![A-Za-z0-9_-])", text):
            return secret_id, profile_name
    return None


def _check_secret_lease_tokens(
    tokens: list[str],
    *,
    caller_ids: set[str] | None = None,
    state_dir: str = DEFAULT_STATE_DIR,
) -> str | None:
    stripped = _strip_wrappers(tokens)
    if not stripped:
        return None
    head = os.path.basename(stripped[0])
    if head in SHELL_NAMES:
        for i, tok in enumerate(stripped[1:-1], start=1):
            if tok.startswith("-") and not tok.startswith("--") and "c" in tok:
                for sub_seg in shell_segments(stripped[i + 1]):
                    res = _check_secret_lease_tokens(
                        sub_seg, caller_ids=caller_ids, state_dir=state_dir
                    )
                    if res:
                        return res
    if head == "secret-lease":
        non_flags = [t for t in stripped[1:] if not t.startswith("-")]
        if non_flags and non_flags[0] in HUMAN_ONLY_SUBCMDS:
            prof = non_flags[1] if len(non_flags) > 1 else None
            return _human_only_cli_deny_reason(non_flags[0], prof)
        if non_flags and non_flags[0] == "req" and len(non_flags) >= 2:
            deny = _check_session_scope_for_profile(
                non_flags[1], caller_ids or set(), state_dir
            )
            if deny:
                return deny
    return None


def check_shell_command(
    cmd: str,
    cwd: str,
    *,
    profiles_path: str = DEFAULT_PROFILES_PATH,
    state_dir: str = DEFAULT_STATE_DIR,
    caller_ids: set[str] | None = None,
) -> str | None:
    if not cmd:
        return None

    for patch_target in PATCH_FILE_RE.findall(cmd):
        t = patch_target.strip()
        if is_protected_write_target(t, cwd):
            return _protected_edit_deny_reason(t)
        tok_hit = token_path_hit(t, cwd)
        if tok_hit:
            return _token_path_deny_reason(tok_hit)

    stripped = QUOTED_HEREDOC_RE.sub(r"\1\n<<heredoc_body", cmd)
    secret_map = load_secret_map(profiles_path)

    cids = caller_ids if caller_ids is not None else set()

    # 1. Check protected token path references anywhere in shell outside quoted heredocs.
    tok_hit = token_path_text_hit(stripped)
    if tok_hit:
        return _token_path_deny_reason(tok_hit)

    # 1b. Check inline LeaseClient("<profile>") calls against session-scoped leases.
    for m in LEASE_CLIENT_RE.finditer(stripped):
        deny = _check_session_scope_for_profile(m.group(1), cids, state_dir)
        if deny:
            return deny

    # 2. Check segment-by-segment.
    cur_cwd = cwd or os.getcwd()
    normalized = stripped.replace("$(", " ; ").replace("`", " ; ")
    for seg_tokens in shell_segments(normalized):
        cli_deny = _check_secret_lease_tokens(seg_tokens, caller_ids=cids, state_dir=state_dir)
        if cli_deny:
            return cli_deny

        clean_toks = _strip_wrappers(seg_tokens)
        if not clean_toks:
            continue
        head = os.path.basename(clean_toks[0])
        if head in ("cd", "pushd") and len(clean_toks) > 1:
            dest = os.path.expanduser(clean_toks[1])
            cur_cwd = dest if os.path.isabs(dest) else os.path.join(cur_cwd, dest)
            continue

        seg_text = " ".join(seg_tokens)
        if _contains_secret_fetch(seg_text):
            hit = _find_profiled_secret(seg_text, secret_map)
            if hit:
                secret_id, prof_name = hit
                return _profiled_secret_deny_reason(secret_id, prof_name, state_dir)

        for tok in clean_toks:
            if tok.startswith("-"):
                continue
            tok_hit = token_path_hit(tok, cur_cwd)
            if tok_hit:
                return _token_path_deny_reason(tok_hit)
            st_prof = _state_file_profile(tok, cur_cwd, state_dir)
            if st_prof:
                deny = _check_session_scope_for_profile(st_prof, cids, state_dir)
                if deny:
                    return deny

        inplace = head in INPLACE_CMDS and any(
            t.startswith("-i") or t in ("-pi", "-pie") for t in clean_toks[1:]
        )
        if head in WRITER_CMDS or inplace:
            for tok in clean_toks[1:]:
                if tok.startswith("-"):
                    continue
                if is_protected_write_target(tok, cur_cwd):
                    return _protected_edit_deny_reason(tok)

    # 3. Redirections targeting protected secret-lease files or a protected token path.
    for m in re.finditer(r"(?<![0-9&<])(?:>>?|tee\s+(?:-a\s+)?)\s*[\"']?([^\s\"';&|]+)", stripped):
        target = m.group(1)
        if target.startswith("&") or target == "/dev/null":
            continue
        if is_protected_write_target(target, cur_cwd):
            return _protected_edit_deny_reason(target)
        tok_hit = token_path_hit(target, cur_cwd)
        if tok_hit:
            return _token_path_deny_reason(tok_hit)

    return None


def check_file_tool(
    tool_name: str,
    args: dict[str, Any],
    cwd: str,
    *,
    is_write_tool: bool,
    profiles_path: str = DEFAULT_PROFILES_PATH,
    state_dir: str = DEFAULT_STATE_DIR,
    caller_ids: set[str] | None = None,
) -> str | None:
    raw_path = ""
    for key in ("Path", "file_path", "path", "notebook_path", "TargetFile"):
        val = args.get(key)
        if isinstance(val, str) and val:
            raw_path = val
            break

    if raw_path:
        tok_hit = token_path_hit(raw_path, cwd)
        if tok_hit:
            return _token_path_deny_reason(tok_hit)
        if is_write_tool and is_protected_write_target(raw_path, cwd):
            return _protected_edit_deny_reason(raw_path)
        st_prof = _state_file_profile(raw_path, cwd, state_dir)
        if st_prof:
            deny = _check_session_scope_for_profile(st_prof, caller_ids or set(), state_dir)
            if deny:
                return deny

    if is_write_tool and raw_path and Path(raw_path).suffix.lower() not in DOC_EXTS:
        parts = []
        for key in ("Content", "content", "Replacement", "new_string", "new_source"):
            v = args.get(key)
            if isinstance(v, str):
                parts.append(v)
        combined = "\n".join(parts)
        if _contains_secret_fetch(combined):
            hit = _find_profiled_secret(combined, load_secret_map(profiles_path))
            if hit:
                secret_id, prof_name = hit
                return _profiled_secret_deny_reason(secret_id, prof_name, state_dir)

    return None


def evaluate(
    tool_name: str,
    args: dict[str, Any],
    cwd: str,
    *,
    is_agy: bool,
    profiles_path: str = DEFAULT_PROFILES_PATH,
    state_dir: str = DEFAULT_STATE_DIR,
    caller_ids: set[str] | None = None,
) -> str | None:
    if tool_name in SHELL_TOOLS:
        cmd = args.get("CommandLine") or args.get("command") or args.get("cmd") or ""
        if isinstance(cmd, list):
            cmd = " ".join(shlex.quote(str(x)) for x in cmd)
        if isinstance(cmd, str) and cmd:
            return check_shell_command(
                cmd,
                cwd,
                profiles_path=profiles_path,
                state_dir=state_dir,
                caller_ids=caller_ids,
            )
        return None

    write_tools = AGY_WRITE_TOOLS if is_agy else CLAUDE_WRITE_TOOLS
    if tool_name in write_tools or tool_name in READ_TOOLS:
        return check_file_tool(
            tool_name,
            args,
            cwd,
            is_write_tool=(tool_name in write_tools),
            profiles_path=profiles_path,
            state_dir=state_dir,
            caller_ids=caller_ids,
        )
    return None


def show_config() -> int:
    print(
        json.dumps(
            {
                "config_path": CONFIG_PATH,
                "config_found": os.path.isfile(CONFIG_PATH),
                "config_error": CONFIG_ERROR,
                "profiles_path": DEFAULT_PROFILES_PATH,
                "profiles_found": os.path.isfile(DEFAULT_PROFILES_PATH),
                "operator": OPERATOR,
                "state_dir": DEFAULT_STATE_DIR,
                "protected_paths": PROTECTED_WRITE_ROOTS + [SELF_PATH],
                "protected_token_paths": [
                    {"path": e["display"], "profile": e["profile"], "label": e["label"]}
                    for e in TOKEN_PATHS
                ],
                "guarded_secrets": load_secret_map(),
            },
            indent=2,
        )
    )
    return 1 if CONFIG_ERROR else 0


def _config_error_reason() -> str:
    return (
        f"Blocked: the guard-secret-lease hook cannot use its config ({CONFIG_ERROR}). Every tool "
        "call this hook checks is denied until that file is fixed, so its rules are never silently "
        f"dropped. This is not something to work around: stop and ask {OPERATOR} to repair "
        f"{CONFIG_PATH}."
    )


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--show-config":
        return show_config()
    is_agy = len(sys.argv) > 1 and sys.argv[1] in ("agy", "agy-pretool")
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        if is_agy:
            print(json.dumps({"decision": "allow"}))
        return 0

    caller_ids = extract_caller_ids(payload)

    if is_agy:
        tc = payload.get("toolCall") or {}
        tool_name = tc.get("name") or ""
        args = tc.get("args") or {}
        ws = payload.get("workspacePaths")
        cwd = payload.get("cwd") or (ws[0] if isinstance(ws, list) and ws else "")
        reason = _config_error_reason() if CONFIG_ERROR else evaluate(
            tool_name, args, cwd, is_agy=True, caller_ids=caller_ids
        )
        print(json.dumps({"decision": "deny", "reason": reason} if reason else {"decision": "allow"}))
        return 0

    tool_name = payload.get("tool_name") or ""
    args = payload.get("tool_input") or {}
    cwd = payload.get("cwd") or ""
    reason = _config_error_reason() if CONFIG_ERROR else evaluate(
        tool_name, args, cwd, is_agy=False, caller_ids=caller_ids
    )
    if reason:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": reason,
                    }
                }
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
