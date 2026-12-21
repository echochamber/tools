#!/usr/bin/env python3
"""PreToolUse guard for secret-lease across Claude Code, Codex, and Antigravity.

INTENT: A safeguard against well-meaning agents, not a defense against a malicious one.
     It does not try to stop an agent that is deliberately working around it. It
     blocks the shortcuts a helpful agent reaches for when a lease is missing,
     expired, or read-only, each of which would quietly defeat the lease model:
       - starting or extending its own lease (`secret-lease start`) instead of
         asking the human;
       - fetching the profiled token straight from its secret manager (GCP, AWS,
         Azure, Vault/OpenBao, 1Password, Doppler, or macOS Keychain) to "just
         make the call";
       - running bulk-export commands against a profiled secret store;
       - reading the lease state file or a local token file;
       - editing secret-lease code or profiles to widen a scope or allow writes.
     Matching is by command shape and path, so an obfuscated or runtime-assembled
     command will get past it. Denial messages state that the block is deliberate
     policy and name the exact command to ask the human to run, so the agent stops
     and asks rather than hunting for another route.

WHY: Agents must be blocked from starting/stopping leases themselves, tampering
     with secret-lease code/profiles, bypassing the proxy by fetching profiled
     secrets directly, or reading local token files that a lease profile replaces.
     Denials return explicit policy framing and the exact command to ask the
     operator (the person who mints leases) to run.
ADDED: 2026-12-13.
       Registered in ~/.claude/settings.json (PreToolUse),
       ~/.codex/hooks.json (PreToolUse), and ~/.gemini/config/hooks.json (PreToolUse).
       INTENT section added 2026-12-18.
CHANGED: 2026-12-18: machine-specific paths, secret names and the operator's name
       moved to guard-secret-lease.config.json beside this script.
CHANGED: 2026-12-20: secret-manager-agnostic provider matching added for GCP
       Secret Manager, AWS Secrets Manager, AWS SSM Parameter Store, Azure Key
       Vault, HashiCorp Vault/OpenBao, 1Password, Doppler, and macOS Keychain.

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

PROVIDER_LABELS: dict[str, str] = {
    "gcp": "Google Cloud Secret Manager",
    "aws-secretsmanager": "AWS Secrets Manager",
    "aws-ssm": "AWS SSM Parameter Store",
    "azure-keyvault": "Azure Key Vault",
    "vault": "HashiCorp Vault",
    "1password": "1Password",
    "doppler": "Doppler",
    "keychain": "macOS Keychain",
    "any": "its secret manager",
}

DEFAULT_CONFIG: dict[str, Any] = {
    # The secret-lease profiles config: maps secret manager entries to lease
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
        any_home = re.escape(os.path.dirname(HOME)) + r"/[^/\s'\"]+"
        rel_pat = re.escape(os.path.relpath(abs_path, HOME)).replace(r"\ ", r"\\?\s+")
        pattern = r"(?:~|\$HOME|\$\{HOME\}|" + any_home + ")/" + rel_pat + r"(?:/|\b)"
    else:
        abs_pat = re.escape(abs_path).replace(r"\ ", r"\\?\s+")
        pattern = abs_pat + r"(?:/|\b)"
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


def _profiles_d_dir(profiles_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.realpath(profiles_path)), "profiles.d")


def _load_merged_profiles(profiles_path: str) -> dict[str, dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    profiles_d = Path(_profiles_d_dir(profiles_path))
    if profiles_d.is_dir():
        for p in sorted(profiles_d.iterdir(), key=lambda x: x.name):
            if p.name.startswith(".") or p.suffix != ".json" or not p.is_file():
                continue
            try:
                pack = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            profs = pack.get("profiles") if isinstance(pack, dict) else None
            if isinstance(profs, dict):
                for name, spec in profs.items():
                    if isinstance(spec, dict):
                        merged[name] = spec
    try:
        data = json.loads(Path(profiles_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    base_profs = data.get("profiles") if isinstance(data, dict) else None
    if isinstance(base_profs, dict):
        for name, spec in base_profs.items():
            if isinstance(spec, dict):
                merged[name] = spec
    return merged


def _read_profile_script_paths(profiles_path: str, key: str) -> list[str]:
    profiles = _load_merged_profiles(profiles_path)
    base_dir = os.path.dirname(os.path.realpath(profiles_path))
    found: list[str] = []
    for spec in profiles.values():
        raw_p = spec.get(key)
        if not isinstance(raw_p, str) or not raw_p.strip():
            continue
        expanded = _expand(raw_p.strip())
        resolved = os.path.abspath(expanded if os.path.isabs(expanded) else os.path.join(base_dir, expanded))
        if resolved not in found:
            found.append(resolved)
    return found


def _read_wrapper_paths(profiles_path: str) -> list[str]:
    return _read_profile_script_paths(profiles_path, "wrapper")


def _read_fetch_hook_paths(profiles_path: str) -> list[str]:
    return _read_profile_script_paths(profiles_path, "fetch_hook")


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
    _profiles_d_dir(DEFAULT_PROFILES_PATH),
    CONFIG_PATH,
] + _read_wrapper_paths(DEFAULT_PROFILES_PATH) + _read_fetch_hook_paths(DEFAULT_PROFILES_PATH)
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
MAX_REF_FILE_BYTES = 256 * 1024

QUOTED_HEREDOC_RE = re.compile(
    r"(<<-?\s*(['\"])(\w+)\2[^\n]*)\n.*?\n\s*\3(?=\n|$)",
    re.DOTALL,
)
PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", re.MULTILINE)
LEASE_CLIENT_RE = re.compile(r"\bLeaseClient\s*\(\s*['\"]([A-Za-z0-9._-]+)['\"]")

# Provider-specific secret-fetching command detectors (single non-overlapping flag branch to guarantee linear-time matching).
# Flag values forbid only a leading hyphen so hyphenated names like manapool-prod or us-east-1 still match.
_OPT_FLAGS = r"(?:\s+-[^\s;&|\n]+(?:\s+[^\s;&|\n-][^\s;&|\n]*)?)*"
_DASH_FLAGS = _OPT_FLAGS

PROVIDER_FETCH_RES: dict[str, re.Pattern[str]] = {
    "gcp": re.compile(
        r"\bgcloud(?:\s+(?:alpha|beta|-[^\s;&|\n]+(?:\s+[^\s;&|\n-][^\s;&|\n]*)?))*\s+secrets\s+versions\s+access\b"
    ),
    "aws-secretsmanager": re.compile(
        r"\baws" + _OPT_FLAGS + r"\s+secretsmanager\s+(?:get-secret-value|batch-get-secret-value)\b"
    ),
    "aws-ssm": re.compile(
        r"\baws" + _OPT_FLAGS + r"\s+ssm\s+get-parameter(?:s|s-by-path)?\b"
    ),
    "azure-keyvault": re.compile(
        r"\baz" + _OPT_FLAGS + r"\s+keyvault\s+secret\s+(?:show|show-deleted|download|backup)\b"
    ),
    "vault": re.compile(
        r"\b(?:vault|bao)" + _DASH_FLAGS + r"\s+(?:kv\s+get|read|unwrap)\b"
    ),
    "1password": re.compile(
        r"(?:^|[;&|(`\s])(?:[^\s;|&(`]*/)?op"
        + _OPT_FLAGS
        + r"\s+(?:read|item\s+get|document\s+get|inject|run|environment\s+(?:get|secret\s+(?:get|list)))\b"
    ),
    "doppler": re.compile(
        r"\bdoppler" + _OPT_FLAGS + r"\s+(?:secrets\s+(?:get|download|substitute)|run)\b"
    ),
    "keychain": re.compile(
        r"\bsecurity(?:\s+-[^\s;&|\n]+)*\s+(?:find-(?:generic|internet)-password|dump-keychain)\b"
    ),
}

DOPPLER_BARE_SECRETS_RE = re.compile(
    r"\bdoppler" + _OPT_FLAGS + r"\s+secrets\b(?P<rest>[^;&|\n]*)"
)
DOPPLER_NON_READ_SUBCMDS = {"delete", "notes", "set", "upload"}
DOPPLER_BULK_SECRETS_RE = re.compile(
    r"\bdoppler" + _OPT_FLAGS + r"\s+secrets\s+(?:download|substitute)\b"
)
DOPPLER_RUN_RE = re.compile(r"\bdoppler" + _OPT_FLAGS + r"\s+run\b")
AWS_SM_BATCH_FILTERS_RE = re.compile(
    r"\baws" + _OPT_FLAGS + r"\s+secretsmanager\s+batch-get-secret-value\b[^;&|\n]*--filters\b"
)
AWS_SSM_BY_PATH_RE = re.compile(
    r"\baws" + _OPT_FLAGS + r"\s+ssm\s+get-parameters-by-path\b"
)
KEYCHAIN_DUMP_DECRYPT_RE = re.compile(
    r"\bsecurity(?:\s+-[^\s;&|\n]+)*\s+dump-keychain\b[^;&|\n]*\s-[A-Za-z]*d\b"
)
AWS_SM_ARN_RE = re.compile(r"^arn:aws[^:]*:secretsmanager:[^:]*:[^:]*:secret:(.+)$")
AWS_SM_ARN_SUFFIX_RE = re.compile(r"-[A-Za-z0-9]{6}$")


def _extract_profile_secret_spec(spec: dict[str, Any]) -> dict[str, Any] | None:
    raw = spec.get("secret")
    if isinstance(raw, dict):
        provider = raw.get("provider")
        if isinstance(provider, str) and provider in SUPPORTED_PROVIDERS:
            return dict(raw)
        return None
    if isinstance(spec.get("gcp_secret"), str) and spec["gcp_secret"].strip():
        return {
            "provider": "gcp",
            "config": spec.get("gcp_config"),
            "project": spec.get("gcp_project"),
            "name": spec.get("gcp_secret"),
        }
    return None


def _identifiers_for_secret_spec(sec: dict[str, Any]) -> list[str]:
    provider = sec.get("provider")
    ids: list[str] = []

    def add(val: Any) -> None:
        if isinstance(val, str) and val.strip() and val.strip() not in ids:
            ids.append(val.strip())

    if provider == "gcp":
        add(sec.get("name"))
    elif provider == "aws-secretsmanager":
        sid = sec.get("secret_id")
        add(sid)
        if isinstance(sid, str):
            m = AWS_SM_ARN_RE.match(sid.strip())
            if m:
                after = m.group(1)
                add(after)
                add(AWS_SM_ARN_SUFFIX_RE.sub("", after))
    elif provider == "aws-ssm":
        add(sec.get("name"))
    elif provider == "azure-keyvault":
        add(sec.get("name"))
    elif provider == "vault":
        path = sec.get("path")
        engine = sec.get("engine") if isinstance(sec.get("engine"), str) else "kv"
        raw_mount = sec.get("mount")
        mount = raw_mount.strip("/") if isinstance(raw_mount, str) and raw_mount.strip() else "secret"
        if isinstance(path, str) and path.strip():
            clean_path = path.strip().lstrip("/")
            add(path)
            add(clean_path)
            if engine == "kv":
                add(f"{mount}/{clean_path}")
                add(f"{mount}/data/{clean_path}")
    elif provider == "1password":
        ref = sec.get("reference")
        add(ref)
        if isinstance(ref, str) and ref.startswith("op://"):
            body = ref[len("op://"):].split("?", 1)[0]
            parts = [p for p in body.split("/") if p]
            # op://<vault>/<item>/<field...> -> also guard item name for item lookups
            if len(parts) >= 2:
                add(parts[1])
    elif provider == "doppler":
        add(sec.get("name"))
    elif provider == "keychain":
        kind = sec.get("kind") or "generic"
        add(sec.get("service") if kind == "generic" else sec.get("server"))
    return ids


def load_guarded_profiles(profiles_path: str = DEFAULT_PROFILES_PATH) -> list[dict[str, Any]]:
    """Return structured guarded secret entries from profiles.json plus fallback_secrets."""
    entries: list[dict[str, Any]] = []
    seen_primary: set[tuple[str, str]] = set()
    profiles = _load_merged_profiles(profiles_path)
    if profiles:
        for prof_name, spec in profiles.items():
            if not isinstance(spec, dict):
                continue
            sec = _extract_profile_secret_spec(spec)
            if not sec:
                continue
            ids = _identifiers_for_secret_spec(sec)
            if not ids:
                continue
            entries.append(
                {
                    "profile": prof_name,
                    "provider": sec["provider"],
                    "identifiers": ids,
                    "primary_id": ids[0],
                    "spec": sec,
                }
            )
            seen_primary.add((ids[0], prof_name))

    for secret_id, prof_name in FALLBACK_SECRET_TO_PROFILE.items():
        if (secret_id, prof_name) not in seen_primary:
            entries.append(
                {
                    "profile": prof_name,
                    "provider": "any",
                    "identifiers": [secret_id],
                    "primary_id": secret_id,
                    "spec": {},
                }
            )
    return entries


def load_secret_map(profiles_path: str = DEFAULT_PROFILES_PATH) -> dict[str, str]:
    """Backwards-compatible mapping of primary secret id -> profile name."""
    mapping = dict(FALLBACK_SECRET_TO_PROFILE)
    for entry in load_guarded_profiles(profiles_path):
        mapping[entry["primary_id"]] = entry["profile"]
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
        "profile_type": data.get("profile_type") or "http",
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
    shown = entry["display"]
    if not Path(shown).suffix:
        shown = shown.rstrip("/") + "/"
    reason = (
        f"Blocked by user security policy (secret-lease): reading {shown} is "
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
    secret_id: str,
    profile_name: str,
    state_dir: str = DEFAULT_STATE_DIR,
    provider: str = "any",
) -> str:
    provider_label = PROVIDER_LABELS.get(provider, "its secret manager")
    active = get_active_lease(profile_name, state_dir)
    if active:
        call_hint = (
            f"`secret-lease run {profile_name} -- <args...>`"
            if active.get("profile_type") == "wrapper"
            else f"`secret-lease req {profile_name} <METHOD> <PATH>`"
        )
        return (
            f"Blocked by user security policy (secret-lease): an active '{profile_name}' lease "
            f"({active['mode']}, expires in ~{active['remaining_minutes']}m) is already running. "
            f"Do not fetch '{secret_id}' from {provider_label}. Use {call_hint} "
            f"or `LeaseClient(\"{profile_name}\")` (state: {active['state_path']})."
        )
    return (
        f"Blocked by user security policy (secret-lease): raw access to '{secret_id}' "
        f"({provider_label}) is disabled for agents. This is intentional, not a tool or auth error. "
        "Do not retry via SDK libraries, alternate CLI flags, secret scripts, or local config files. "
        f"Stop and ask {OPERATOR} to run in their terminal: secret-lease start {profile_name} --ttl 2h "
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


def _detect_fetch_providers(text: str) -> set[str]:
    found: set[str] = set()
    for provider, rx in PROVIDER_FETCH_RES.items():
        if rx.search(text):
            found.add(provider)
    if "doppler" not in found and _is_doppler_bare_secrets_read(text):
        found.add("doppler")
    return found


def _contains_secret_fetch(text: str) -> bool:
    return bool(_detect_fetch_providers(text))


def _identifier_present(text: str, ident: str, *, provider: str = "any") -> bool:
    if not ident:
        return False
    flags = re.IGNORECASE if provider in ("azure-keyvault", "1password") else 0
    if provider == "aws-secretsmanager":
        # Match either exact id or full ARN form carrying the 6-char random suffix (-AbCdEf).
        pat = rf"(?<![A-Za-z0-9_-]){re.escape(ident)}(?:-[A-Za-z0-9]{{6}})?(?![A-Za-z0-9_-])"
        return bool(re.search(pat, text, flags))
    if provider == "aws-ssm" and ident.startswith("/"):
        # Match both plain `/prod/app/tok` and full ARN `arn:aws:ssm:...:parameter/prod/app/tok`.
        pat = rf"(?:(?<=:parameter)|(?<![A-Za-z0-9_-])){re.escape(ident)}(?![A-Za-z0-9_-])"
        return bool(re.search(pat, text, flags))
    return bool(re.search(rf"(?<![A-Za-z0-9_-]){re.escape(ident)}(?![A-Za-z0-9_-])", text, flags))


def _extract_flag_values(tokens: list[str], flags: set[str]) -> list[str]:
    vals: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in flags and i + 1 < len(tokens):
            vals.append(tokens[i + 1])
            i += 2
            continue
        matched_eq = False
        for fl in flags:
            if tok.startswith(fl + "="):
                vals.append(tok[len(fl) + 1:])
                matched_eq = True
                break
        if matched_eq:
            i += 1
            continue
        i += 1
    return vals


def _find_profiled_secret_hit(
    text: str,
    guarded: list[dict[str, Any]],
    *,
    tokens: list[str] | None = None,
    cwd: str = "",
) -> tuple[str, str, str] | None:
    """Return (secret_id, profile_name, provider) if text fetches a profiled secret."""
    providers_in_text = _detect_fetch_providers(text)
    if not providers_in_text:
        return None

    toks = tokens if tokens is not None else text.split()
    doppler_req_projects = (
        set(_extract_flag_values(toks, {"-p", "--project"}))
        if "doppler" in providers_in_text
        else set()
    )

    # 1. Direct identifier match scoped to detected provider(s) (or fallback "any").
    for entry in guarded:
        prov = entry["provider"]
        if prov != "any" and prov not in providers_in_text:
            continue
        if prov == "doppler" and doppler_req_projects:
            prof_proj = entry["spec"].get("project")
            if prof_proj and prof_proj not in doppler_req_projects:
                continue
        for ident in entry["identifiers"]:
            if _identifier_present(text, ident, provider=prov):
                return entry["primary_id"], entry["profile"], prov

    # 2. Bulk / wildcard bypass checks for profiled secret stores.
    if "aws-secretsmanager" in providers_in_text and AWS_SM_BATCH_FILTERS_RE.search(text):
        for entry in guarded:
            if entry["provider"] == "aws-secretsmanager":
                return entry["primary_id"], entry["profile"], "aws-secretsmanager"

    if "aws-ssm" in providers_in_text and AWS_SSM_BY_PATH_RE.search(text):
        req_paths = _extract_flag_values(toks, {"--path"})
        for req_p in req_paths:
            norm_req = req_p.rstrip("/") + "/"
            for entry in guarded:
                if entry["provider"] == "aws-ssm":
                    param_name = entry["primary_id"]
                    if param_name == req_p or param_name.startswith(norm_req):
                        return param_name, entry["profile"], "aws-ssm"

    if "keychain" in providers_in_text and KEYCHAIN_DUMP_DECRYPT_RE.search(text):
        for entry in guarded:
            if entry["provider"] == "keychain":
                return entry["primary_id"], entry["profile"], "keychain"

    if "doppler" in providers_in_text:
        is_bulk_secrets = bool(DOPPLER_BULK_SECRETS_RE.search(text)) or (
            _is_doppler_bare_secrets_read(text)
            and not re.search(r"\bdoppler" + _OPT_FLAGS + r"\s+secrets\s+get\b", text)
        )
        is_run = bool(DOPPLER_RUN_RE.search(text))
        if is_bulk_secrets:
            for entry in guarded:
                if entry["provider"] == "doppler":
                    prof_proj = entry["spec"].get("project")
                    if not doppler_req_projects or (prof_proj and prof_proj in doppler_req_projects):
                        return entry["primary_id"], entry["profile"], "doppler"
        elif is_run and doppler_req_projects:
            # Deny `doppler run --project <profiled>` directly; leave un-scoped `doppler run -- <cmd>`
            # to guard-secret-scripts.py's ask gate so unrelated projects do not get a false lease denial.
            for entry in guarded:
                if entry["provider"] == "doppler":
                    prof_proj = entry["spec"].get("project")
                    if prof_proj and prof_proj in doppler_req_projects:
                        return entry["primary_id"], entry["profile"], "doppler"

    if "1password" in providers_in_text:
        ref_files = _extract_flag_values(toks, {"--env-file", "-i", "--in-file"})
        op_entries = [e for e in guarded if e["provider"] == "1password"]
        if ref_files and op_entries:
            for rf in ref_files:
                for cand in _path_candidates(rf, cwd):
                    if os.path.isfile(cand):
                        try:
                            if os.path.getsize(cand) <= MAX_REF_FILE_BYTES:
                                body = Path(cand).read_text(encoding="utf-8", errors="replace")
                                for entry in op_entries:
                                    for ident in entry["identifiers"]:
                                        if _identifier_present(body, ident, provider="1password"):
                                            return entry["primary_id"], entry["profile"], "1password"
                        except OSError:
                            pass
                        break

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
    guarded = load_guarded_profiles(profiles_path)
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
        hit = _find_profiled_secret_hit(seg_text, guarded, tokens=seg_tokens, cwd=cur_cwd)
        if hit:
            secret_id, prof_name, prov = hit
            return _profiled_secret_deny_reason(secret_id, prof_name, state_dir, provider=prov)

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
        hit = _find_profiled_secret_hit(combined, load_guarded_profiles(profiles_path), cwd=cwd)
        if hit:
            secret_id, prof_name, prov = hit
            return _profiled_secret_deny_reason(secret_id, prof_name, state_dir, provider=prov)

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
    guarded = load_guarded_profiles()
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
                "guarded_profiles": [
                    {
                        "profile": e["profile"],
                        "provider": e["provider"],
                        "identifiers": e["identifiers"],
                    }
                    for e in guarded
                ],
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
