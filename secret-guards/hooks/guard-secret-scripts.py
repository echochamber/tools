#!/usr/bin/env python3
"""Gate scripts and commands that fetch secrets, across Claude Code, Codex, and Antigravity.

INTENT: A safeguard against well-meaning agents, not a defense against a malicious one.
     It does not try to stop an agent that is deliberately working around it. It
     catches the ordinary ways a helpful agent ends up handling live secrets without
     anyone deciding it should. A naive check that matches only the inline command
     misses most of those ways, because the fetch is hidden one step away:
       - the agent writes a convenience helper script that fetches the secret, then
         runs the script instead of the command;
       - the script is left in /tmp, and a later session or background agent runs it
         without knowing it reads a live secret;
       - the fetch is written to a file through a shell redirect, tee, or heredoc
         rather than the Write/Edit tools.
     This hook covers those common forms. A command that is obfuscated, assembled at
     runtime, or that calls the Secret Manager API directly will get past it. Real
     enforcement is IAM on the secrets themselves; this hook keeps an agent's normal
     habits from quietly routing around the human approval step.

RULES: Enforced the same way in Claude Code, Codex, and Antigravity:
     1. Any script containing a secret-fetching call (Secret Manager, AWS Secrets
        Manager or SSM, 1Password, macOS Keychain, Vault) must be written only inside
        the sanctioned zones (by default ~/.local/share/secret-scripts/ or
        /tmp/claude-secrets/); writes elsewhere are denied with a redirect message.
     2. Executing any script in the sanctioned zones, running an inline
        secret-fetching command, or executing ANY local script on disk whose contents
        contain secret-fetching calls requires interactive human approval
        (`ask` / `force_ask`), preventing silent execution by background agents.

ADDED: 2026-11-30.
       Registered in ~/.claude/settings.json (PreToolUse),
       ~/.codex/hooks.json (PreToolUse), and ~/.gemini/config/hooks.json (PreToolUse).
       INTENT section added 2026-12-18.
CHANGED: 2026-12-18: the sanctioned
       folders and extra secret-fetching patterns are now configurable so the hook
       can be published, from guard-secret-scripts.config.json beside this script
       (see guard-secret-scripts.config.example.json).

CONFIG: <this script, symlinks resolved, minus .py>.config.json. There is no
     environment or argv override, so nothing an agent controls can repoint it.
     A missing file means the defaults in DEFAULT_CONFIG. A file that exists but
     cannot be used denies every call this hook checks, with the reason, until it
     is fixed.

Usage:
  guard-secret-scripts.py claude
  guard-secret-scripts.py agy
  guard-secret-scripts.py --show-config   (print the resolved config; exit 1 if invalid)
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path

SELF_PATH = os.path.realpath(__file__)

CONFIG_PATH = os.path.splitext(SELF_PATH)[0] + ".config.json"

DEFAULT_CONFIG: dict = {
    # The only folders where scripts that fetch secrets may be written. Each entry
    # is a path, or {"path": ..., "note": ...}; the note is shown beside the path
    # in the redirect message.
    "sanctioned_dirs": [
        {"path": "~/.local/share/secret-scripts", "note": "persistent"},
        {"path": "/tmp/claude-secrets", "note": "ephemeral"},
    ],
    # More secret-fetching commands to recognize, on top of SECRET_FETCH_PATTERNS:
    #   {"label": "Doppler CLI", "regex": "\\bdoppler\\s+secrets\\s+get\\b"}
    "extra_fetch_patterns": [],
}


def load_config(config_path: str = CONFIG_PATH) -> dict:
    """Return DEFAULT_CONFIG overlaid with the config file; raise ValueError if the file is unusable."""
    cfg = {k: list(v) for k, v in DEFAULT_CONFIG.items()}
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

    def is_str(v) -> bool:
        return isinstance(v, str) and bool(v.strip())

    if "sanctioned_dirs" in raw:
        dirs = raw["sanctioned_dirs"]
        ok = isinstance(dirs, list) and bool(dirs) and all(
            is_str(d) or (isinstance(d, dict) and is_str(d.get("path")) and ("note" not in d or is_str(d["note"])))
            for d in dirs
        )
        if not ok:
            raise ValueError(
                f'{config_path}: sanctioned_dirs must be a non-empty list of paths or {{"path": ..., "note": ...}} objects'
            )
        cfg["sanctioned_dirs"] = [{"path": d} if isinstance(d, str) else dict(d) for d in dirs]
    if "extra_fetch_patterns" in raw:
        pats = raw["extra_fetch_patterns"]
        ok = isinstance(pats, list) and all(
            isinstance(e, dict) and is_str(e.get("label")) and is_str(e.get("regex")) for e in pats
        )
        if not ok:
            raise ValueError(
                f'{config_path}: extra_fetch_patterns must be a list of {{"label": ..., "regex": ...}} objects'
            )
        for e in pats:
            try:
                re.compile(e["regex"])
            except re.error as exc:
                raise ValueError(f"{config_path}: bad regex for '{e['label']}': {exc}") from exc
        cfg["extra_fetch_patterns"] = [dict(e) for e in pats]
    return cfg


def _or_join(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " or " + parts[-1]


CONFIG_ERROR: str | None = None
try:
    CONFIG = load_config()
except ValueError as _exc:
    CONFIG_ERROR = str(_exc)
    CONFIG = load_config(os.devnull + ".missing")

SANCTIONED_DIRS: list[str] = []
for _d in CONFIG["sanctioned_dirs"]:
    _p = os.path.expanduser(_d["path"])
    for _cand in (os.path.realpath(_p), os.path.abspath(_p)):
        if _cand not in SANCTIONED_DIRS:
            SANCTIONED_DIRS.append(_cand)
_DIR_LABELS = [_d["path"].rstrip("/") + "/" for _d in CONFIG["sanctioned_dirs"]]
# "~/a/ or /tmp/b/", and the same with each folder's note: "~/a/ (persistent) or /tmp/b/ (ephemeral)".
DIRS_TEXT = _or_join(_DIR_LABELS)
DIRS_TEXT_NOTED = _or_join(
    [f"{lbl} ({_d['note']})" if _d.get("note") else lbl for lbl, _d in zip(_DIR_LABELS, CONFIG["sanctioned_dirs"])]
)

FILE_WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit", "write_file", "edit_file"}
SHELL_TOOLS = {"Bash", "shell", "run_command"}
DOC_EXTS = {".md", ".txt", ".rst"}

SECRET_FETCH_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("gcloud secrets versions access", re.compile(r"\bgcloud\b[^;&|\n]*\bsecrets\s+versions\s+access\b")),
    ("aws secretsmanager get-secret-value", re.compile(r"\baws\b[^;&|\n]*\bsecretsmanager\s+get-secret-value\b")),
    ("aws ssm get-parameter --with-decryption", re.compile(r"\baws\b[^;&|\n]*\bssm\s+get-parameter(?:s|s-by-path)?\b[^;&|\n]*--with-decryption\b")),
    ("1Password CLI (op read / item get)", re.compile(r"(?:^|[;&|(`\s])op\s+(?:read|item\s+get)\b")),
    ("macOS Keychain (security find-*-password)", re.compile(r"\bsecurity\s+find-(?:generic|internet)-password\b")),
    ("HashiCorp Vault (vault kv get / read)", re.compile(r"\bvault\s+(?:kv\s+get|read)\b")),
]

SECRET_FETCH_PATTERNS += [(_e["label"], re.compile(_e["regex"])) for _e in CONFIG["extra_fetch_patterns"]]

QUOTED_HEREDOC_RE = re.compile(
    r"<<-?\s*(['\"])(\w+)\1[^\n]*\n.*?\n\s*\2(?=\n|$)",
    re.DOTALL,
)

INTERPRETERS = {
    "bash", "sh", "zsh", "dash", "ksh", "source", ".",
    "python", "python3", "node", "bun", "deno", "ruby", "perl", "ts-node", "tsx",
}
WRAPPERS = {"env", "command", "exec", "nohup", "time", "sudo"}
SCRIPT_EXTS = {".sh", ".bash", ".zsh", ".py", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl"}
MAX_SCAN_BYTES = 256 * 1024


def is_under_sanctioned(raw_path: str, cwd: str = "") -> bool:
    if not raw_path:
        return False
    p = os.path.expanduser(raw_path)
    if not os.path.isabs(p) and cwd:
        p = os.path.join(cwd, p)
    abs_p = os.path.abspath(p)
    real_p = os.path.realpath(p)
    for root in SANCTIONED_DIRS:
        for cand in (abs_p, real_p):
            try:
                if os.path.commonpath([cand, root]) == root:
                    return True
            except ValueError:
                pass
    return False


def find_secret_fetch(text: str) -> str | None:
    if not text:
        return None
    for label, rx in SECRET_FETCH_PATTERNS:
        if rx.search(text):
            return label
    return None


def resolve_path(tok: str, cwd: str) -> str | None:
    if not tok or tok.startswith("-"):
        return None
    p = os.path.expanduser(tok)
    if not os.path.isabs(p):
        if not cwd:
            return None
        p = os.path.join(cwd, p)
    return os.path.abspath(p)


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
    for t in tokens:
        if t and set(t) <= set(";&|()"):
            if cur:
                segs.append(cur)
                cur = []
        else:
            cur.append(t)
    if cur:
        segs.append(cur)
    return segs


def extract_executed_scripts(cmd: str, cwd: str) -> list[str]:
    """Return candidate local script file paths executed by the shell command."""
    scripts: list[str] = []
    for seg in shell_segments(cmd):
        i = 0
        while i < len(seg):
            tok = seg[i]
            base = os.path.basename(tok)
            if base in WRAPPERS or ("=" in tok and not tok.startswith("/")):
                i += 1
                continue
            break
        if i >= len(seg):
            continue
        head = seg[i]
        head_base = os.path.basename(head)
        if head_base in INTERPRETERS:
            # Find the first non-flag arg that looks like a file path
            j = i + 1
            while j < len(seg):
                arg = seg[j]
                if arg in ("-c", "-e", "-m"):
                    # Inline code, handled by inline regex check
                    break
                if arg.startswith("-"):
                    j += 1
                    continue
                rp = resolve_path(arg, cwd)
                if rp:
                    scripts.append(rp)
                break
        elif "/" in head or head.startswith("~"):
            rp = resolve_path(head, cwd)
            if rp:
                scripts.append(rp)
    return scripts


def check_file_write(tool_input: dict, cwd: str) -> tuple[str, str] | None:
    raw_path = ""
    for k in ("Path", "file_path", "path", "notebook_path"):
        v = tool_input.get(k)
        if isinstance(v, str) and v:
            raw_path = v
            break
    if not raw_path:
        return None

    real = os.path.realpath(os.path.expanduser(raw_path))
    if real in (SELF_PATH, CONFIG_PATH):
        return ("ask", f"Modifying the secret-scripts guard hook ({raw_path}) requires explicit approval.")

    ext = Path(raw_path).suffix.lower()
    if ext in DOC_EXTS or Path(raw_path).name.startswith("test_guard_secret_scripts"):
        return None

    content_parts = []
    for k in ("Content", "content", "Replacement", "new_string", "new_source"):
        v = tool_input.get(k)
        if isinstance(v, str):
            content_parts.append(v)
    combined = "\n".join(content_parts)
    hit = find_secret_fetch(combined)
    if hit and not is_under_sanctioned(raw_path, cwd):
        return (
            "deny",
            f"Blocked: file '{raw_path}' contains secret-fetching call ({hit}). "
            f"Write secret-fetching scripts only in {DIRS_TEXT_NOTED} "
            "so they are gated by interactive approval.",
        )
    return None


def check_shell_command(cmd: str, cwd: str) -> tuple[str, str] | None:
    if not cmd:
        return None

    # 1. Check for shell write/redirect of secret-fetching code to a file outside sanctioned zones
    full_hit = find_secret_fetch(cmd)
    if full_hit:
        redir_m = re.search(r"(?:>>?|\btee\s+(?:-a\s+)?)\s*[\"']?([^\s\"'&|;]+)", cmd)
        if redir_m:
            dest = redir_m.group(1)
            if not dest.startswith("/dev/") and Path(dest).suffix.lower() not in DOC_EXTS:
                if not is_under_sanctioned(dest, cwd):
                    return (
                        "deny",
                        f"Blocked: writing secret-fetching code ({full_hit}) to '{dest}'. "
                        f"Place secret-fetching scripts only in {DIRS_TEXT}.",
                    )

    # 2. Check inline secret-fetching commands (outside quoted heredocs)
    stripped = QUOTED_HEREDOC_RE.sub("<<heredoc", cmd)
    inline_hit = find_secret_fetch(stripped)
    if inline_hit:
        return (
            "ask",
            f"Command invokes a secret-fetching CLI ({inline_hit}); explicit human approval is required.",
        )

    # 3. Check executed local scripts: sanctioned zone OR any local script whose contents fetch secrets
    for sp in extract_executed_scripts(stripped, cwd):
        if is_under_sanctioned(sp, cwd):
            return (
                "ask",
                f"Executing secret script '{sp}' requires explicit human approval.",
            )
        if os.path.isfile(sp):
            try:
                if os.path.getsize(sp) <= MAX_SCAN_BYTES:
                    body = Path(sp).read_text(encoding="utf-8", errors="replace")
                    script_hit = find_secret_fetch(body)
                    if script_hit:
                        return (
                            "ask",
                            f"Script '{sp}' contains secret-fetching code ({script_hit}); "
                            f"explicit human approval is required (and consider moving it to {DIRS_TEXT}).",
                        )
            except OSError:
                pass

    return None


def evaluate(tool_name: str, args: dict, cwd: str) -> tuple[str, str] | None:
    if tool_name in FILE_WRITE_TOOLS:
        return check_file_write(args, cwd)
    if tool_name in SHELL_TOOLS:
        cmd = args.get("CommandLine") or args.get("command") or args.get("cmd") or ""
        if isinstance(cmd, list):
            cmd = " ".join(shlex.quote(str(x)) for x in cmd)
        if isinstance(cmd, str):
            return check_shell_command(cmd, cwd)
    return None


def show_config() -> int:
    print(
        json.dumps(
            {
                "config_path": CONFIG_PATH,
                "config_found": os.path.isfile(CONFIG_PATH),
                "config_error": CONFIG_ERROR,
                "sanctioned_dirs": SANCTIONED_DIRS,
                "redirect_text": DIRS_TEXT_NOTED,
                "fetch_patterns": [label for label, _ in SECRET_FETCH_PATTERNS],
            },
            indent=2,
        )
    )
    return 1 if CONFIG_ERROR else 0


def evaluate_or_config_error(tool_name: str, args: dict, cwd: str) -> tuple[str, str] | None:
    if CONFIG_ERROR and (tool_name in FILE_WRITE_TOOLS or tool_name in SHELL_TOOLS):
        return (
            "deny",
            f"Blocked: the guard-secret-scripts hook cannot use its config ({CONFIG_ERROR}). Every "
            "write and shell call is denied until that file is fixed, so its rules are never "
            f"silently dropped. Do not work around this: stop and ask the user to repair {CONFIG_PATH}.",
        )
    return evaluate(tool_name, args, cwd)


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "claude"
    if mode == "--show-config":
        return show_config()
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        if mode == "agy":
            print(json.dumps({"decision": "allow"}))
        return 0

    if mode == "agy":
        tc = payload.get("toolCall") or {}
        tool_name = tc.get("name") or ""
        args = tc.get("args") or {}
        cwd = payload.get("cwd") or ""
        if not cwd:
            ws = payload.get("workspacePaths")
            if isinstance(ws, list) and ws:
                cwd = ws[0]
        res = evaluate_or_config_error(tool_name, args, cwd)
        if res is None:
            print(json.dumps({"decision": "allow"}))
        else:
            action, reason = res
            agy_dec = "deny" if action == "deny" else "force_ask"
            print(json.dumps({"decision": agy_dec, "reason": reason}))
        return 0

    # claude / codex mode
    tool_name = payload.get("tool_name") or ""
    args = payload.get("tool_input") or {}
    cwd = payload.get("cwd") or ""
    res = evaluate_or_config_error(tool_name, args, cwd)
    if res is not None:
        action, reason = res
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": action,
                        "permissionDecisionReason": reason,
                    }
                }
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
