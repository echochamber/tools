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
     runtime, or that calls a secret manager API directly will get past it. Real
     enforcement is IAM on the secrets themselves; this hook keeps an agent's normal
     habits from quietly routing around the human approval step.

RULES: Enforced the same way in Claude Code, Codex, and Antigravity:
     1. Any script containing a secret-fetching call (GCP Secret Manager, AWS
        Secrets Manager or SSM, Azure Key Vault, HashiCorp Vault/OpenBao,
        1Password, Doppler, macOS Keychain, or extra_fetch_patterns) must be
        written only inside the sanctioned zones (by default
        ~/.local/share/secret-scripts/ or ~/.cache/secret-scripts/); writes
        elsewhere are denied with a redirect message.
     2. Executing any script in the sanctioned zones, running an inline
        secret-fetching command, or executing ANY local script on disk whose
        contents contain secret-fetching calls requires interactive human approval
        (`ask` / `force_ask`), preventing silent execution by background agents.
     3. If an existing sanctioned directory is not owned by the current user or
        is group- or world-writable, writes and executions targeting it are
        denied until ownership or permissions are fixed (`chmod 700`).

ADDED: 2026-11-30.
       Registered in ~/.claude/settings.json (PreToolUse),
       ~/.codex/hooks.json (PreToolUse), and ~/.gemini/config/hooks.json (PreToolUse).
       INTENT section added 2026-12-18.
CHANGED: 2026-12-18: the sanctioned folders and extra secret-fetching patterns are
       now configurable from guard-secret-scripts.config.json beside this script.
CHANGED: 2026-12-20: expanded built-in secret manager detection to cover Azure Key
       Vault, Doppler, OpenBao, and additional read/export/run subcommands across
       all supported secret managers; moved default ephemeral sanctioned dir out
       of shared /tmp to ~/.cache/secret-scripts and added ownership/write-bit
       checks on existing sanctioned directories.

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
import stat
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
        {"path": "~/.cache/secret-scripts", "note": "ephemeral"},
    ],
    # More secret-fetching commands to recognize, on top of SECRET_FETCH_PATTERNS:
    #   {"label": "Infisical CLI", "regex": "\\binfisical\\s+(?:secrets\\s+get|export|run)\\b"}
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
DIRS_TEXT = _or_join(_DIR_LABELS)
DIRS_TEXT_NOTED = _or_join(
    [f"{lbl} ({_d['note']})" if _d.get("note") else lbl for lbl, _d in zip(_DIR_LABELS, CONFIG["sanctioned_dirs"])]
)

FILE_WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit", "write_file", "edit_file"}
SHELL_TOOLS = {"Bash", "shell", "run_command"}
DOC_EXTS = {".md", ".txt", ".rst"}

# Flag values forbid only a leading hyphen so hyphenated names like manapool-prod or us-east-1 still match.
_OPT_FLAGS = r"(?:\s+-[^\s;&|\n]+(?:\s+[^\s;&|\n-][^\s;&|\n]*)?)*"
_DASH_FLAGS = _OPT_FLAGS

SUPPORTED_PROVIDERS = (
    "gcp",
    "aws-secretsmanager",
    "aws-ssm",
    "azure-keyvault",
    "vault",
    "1password",
    "doppler",
    "keychain",
)

SECRET_FETCH_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "GCP Secret Manager (gcloud)",
        re.compile(
            r"\bgcloud(?:\s+(?:alpha|beta|-[^\s;&|\n]+(?:\s+[^\s;&|\n-][^\s;&|\n]*)?))*\s+secrets\s+versions\s+access\b"
        ),
    ),
    (
        "AWS Secrets Manager (aws)",
        re.compile(
            r"\baws" + _OPT_FLAGS + r"\s+secretsmanager\s+(?:get-secret-value|batch-get-secret-value)\b"
        ),
    ),
    (
        "AWS SSM Parameter Store (aws)",
        re.compile(
            r"\baws" + _OPT_FLAGS + r"\s+ssm\s+get-parameter(?:s|s-by-path)?\b[^;&|\n]*--with-decryption\b"
        ),
    ),
    (
        "Azure Key Vault (az)",
        re.compile(
            r"\baz" + _OPT_FLAGS + r"\s+keyvault\s+secret\s+(?:show|show-deleted|download|backup)\b"
        ),
    ),
    (
        "HashiCorp Vault / OpenBao (vault)",
        re.compile(r"\b(?:vault|bao)" + _DASH_FLAGS + r"\s+(?:kv\s+get|read|unwrap)\b"),
    ),
    (
        "1Password CLI (op)",
        re.compile(
            r"(?:^|[;&|(`\s])(?:[^\s;|&(`]*/)?op"
            + _OPT_FLAGS
            + r"\s+(?:read|item\s+get|document\s+get|inject|run|environment\s+(?:get|secret\s+(?:get|list)))\b"
        ),
    ),
    (
        "Doppler CLI (doppler)",
        re.compile(
            r"\bdoppler" + _OPT_FLAGS + r"\s+(?:secrets\s+(?:get|download|substitute)|run)\b"
        ),
    ),
    (
        "macOS Keychain (security)",
        re.compile(
            r"\bsecurity(?:\s+-[^\s;&|\n]+)*\s+(?:find-(?:generic|internet)-password|dump-keychain\b[^;&|\n]*\s-[A-Za-z]*d)\b"
        ),
    ),
]

DOPPLER_BARE_SECRETS_RE = re.compile(
    r"\bdoppler" + _OPT_FLAGS + r"\s+secrets\b(?P<rest>[^;&|\n]*)"
)
DOPPLER_NON_READ_SUBCMDS = {"delete", "notes", "set", "upload"}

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


def find_sanctioned_root(raw_path: str, cwd: str = "") -> str | None:
    if not raw_path:
        return None
    p = os.path.expanduser(raw_path)
    if not os.path.isabs(p) and cwd:
        p = os.path.join(cwd, p)
    abs_p = os.path.abspath(p)
    real_p = os.path.realpath(p)
    for root in SANCTIONED_DIRS:
        for cand in (abs_p, real_p):
            try:
                if os.path.commonpath([cand, root]) == root:
                    return root
            except ValueError:
                pass
    return None


def is_under_sanctioned(raw_path: str, cwd: str = "") -> bool:
    return find_sanctioned_root(raw_path, cwd) is not None


def check_sanctioned_dir_safety(raw_path: str, cwd: str = "") -> str | None:
    """Return a denial reason if the matched sanctioned directory exists with unsafe ownership or write bits."""
    root = find_sanctioned_root(raw_path, cwd)
    if not root:
        return None
    try:
        st = os.stat(root)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"Blocked: cannot inspect sanctioned directory '{root}': {exc}"
    if not stat.S_ISDIR(st.st_mode):
        return f"Blocked: sanctioned path '{root}' is not a directory."
    uid = os.getuid()
    if st.st_uid != uid:
        return (
            f"Blocked: sanctioned directory '{root}' is owned by uid {st.st_uid}, "
            f"not your user (uid {uid}). Fix ownership or choose a user-owned folder in {CONFIG_PATH}."
        )
    if st.st_mode & 0o022:
        mode_oct = f"{stat.S_IMODE(st.st_mode):04o}"
        return (
            f"Blocked: sanctioned directory '{root}' is group- or world-writable (mode {mode_oct}). "
            f"Run chmod 700 {root} before writing or executing secret scripts there."
        )
    return None


def _is_doppler_bare_secrets_read(text: str) -> bool:
    for m in DOPPLER_BARE_SECRETS_RE.finditer(text):
        rest = m.group("rest")
        if re.search(r"(?:^|\s)(?:--only-names|--help)(?:\s|$)", rest):
            continue
        first_word = re.match(r"^\s*([a-z-]+)\b", rest)
        if first_word and first_word.group(1) in DOPPLER_NON_READ_SUBCMDS:
            continue
        return True
    return False


def find_secret_fetch(text: str) -> str | None:
    if not text:
        return None
    # Collapse shell backslash-newline continuations so multiline commands match reliably.
    normalized = text.replace("\\\n", " ")
    for label, rx in SECRET_FETCH_PATTERNS:
        if rx.search(normalized):
            return label
    if _is_doppler_bare_secrets_read(normalized):
        return "Doppler CLI (doppler)"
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
            j = i + 1
            while j < len(seg):
                arg = seg[j]
                if arg in ("-c", "-e", "-m"):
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
    if hit:
        if not is_under_sanctioned(raw_path, cwd):
            return (
                "deny",
                f"Blocked: file '{raw_path}' contains secret-fetching call ({hit}). "
                f"Write secret-fetching scripts only in {DIRS_TEXT_NOTED} "
                "so they are gated by interactive approval.",
            )
        unsafe = check_sanctioned_dir_safety(raw_path, cwd)
        if unsafe:
            return ("deny", unsafe)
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
                unsafe = check_sanctioned_dir_safety(dest, cwd)
                if unsafe:
                    return ("deny", unsafe)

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
            unsafe = check_sanctioned_dir_safety(sp, cwd)
            if unsafe:
                return ("deny", unsafe)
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
                "supported_providers": list(SUPPORTED_PROVIDERS),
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
