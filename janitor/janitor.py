#!/usr/bin/env python3
"""Delete regular files whose last modified (mtime) age exceeds N days, per JSON rules.

Each rule names a directory, file name globs, optional exclusions, and an age
threshold in days by modification time (mtime). Only regular files are deleted;
directories, symlinks, and macOS bundles are never deleted or traversed via
symlinks.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime
import fnmatch
import json
import math
import os
from pathlib import Path
import stat
import sys
import time

ALLOWED_KEYS = frozenset({
    "name",
    "path",
    "match",
    "exclude",
    "recursive",
    "max_age_days",
    "why",
    "enabled",
})
REQUIRED_KEYS = frozenset({"name", "path", "max_age_days"})
BUNDLE_EXTENSIONS = (
    ".app",
    ".bundle",
    ".framework",
    ".pkg",
    ".rtfd",
    ".xcodeproj",
    ".photoslibrary",
)


@dataclass
class RuleResult:
    """Outcome counters and matched file paths for a single rule run."""

    scanned: int = 0
    deleted: int = 0
    freed: int = 0
    errors: int = 0
    skipped: bool = False
    paths: list[str] = field(default_factory=list)


def default_rules_path() -> Path:
    """Resolve the default rules file path from JANITOR_RULES or XDG_CONFIG_HOME."""
    env_rules = os.environ.get("JANITOR_RULES")
    if env_rules:
        return Path(env_rules).expanduser()
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    config_base = Path(xdg_config).expanduser() if xdg_config else Path.home() / ".config"
    return config_base / "janitor" / "rules.json"


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"invalid JSON constant: {token}")


def _normalize_abs_path(path_str: str) -> Path:
    norm = os.path.normpath(path_str)
    if norm.startswith("//"):
        norm = "/" + norm.lstrip("/")
    return Path(norm)


def _is_protected_path(raw_path: str) -> bool:
    expanded = os.path.expanduser(raw_path)
    candidates = [_normalize_abs_path(expanded)]
    try:
        candidates.append(Path(expanded).resolve())
    except OSError:
        pass

    home_raw = _normalize_abs_path(str(Path.home()))
    try:
        home_resolved = Path.home().resolve()
    except OSError:
        home_resolved = home_raw

    exact_raw = [
        Path("/"),
        home_raw,
        home_resolved,
        home_raw / "Library",
        home_resolved / "Library",
        Path("/Users"),
        Path("/home"),
        Path("/Applications"),
        Path("/Library"),
        Path("/System"),
        Path("/Volumes"),
        Path("/bin"),
        Path("/dev"),
        Path("/etc"),
        Path("/opt"),
        Path("/private"),
        Path("/private/etc"),
        Path("/private/var"),
        Path("/sbin"),
        Path("/usr"),
        Path("/var"),
    ]
    exact_raw.extend(home_raw.parents)
    exact_raw.extend(home_resolved.parents)

    exact_roots: set[Path] = set()
    for p in exact_raw:
        exact_roots.add(p)
        try:
            exact_roots.add(p.resolve())
        except OSError:
            pass

    system_roots = {Path("/System")}
    try:
        system_roots.add(Path("/System").resolve())
    except OSError:
        pass

    data_roots = {Path("/System/Volumes/Data")}
    try:
        data_roots.add(Path("/System/Volumes/Data").resolve())
    except OSError:
        pass

    for cand in candidates:
        if cand in exact_roots:
            return True
        in_system = any(cand == sr or cand.is_relative_to(sr) for sr in system_roots)
        in_data = any(cand == dr or cand.is_relative_to(dr) for dr in data_roots)
        if in_system and not in_data:
            return True
    return False


def _validate_patterns(
    value: object,
    field_name: str,
    rule_label: str,
    *,
    allow_empty: bool,
) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"rule {rule_label}: {field_name} must be a list of basename globs")
    if not allow_empty and not value:
        raise ValueError(f"rule {rule_label}: {field_name} must be a non-empty list")
    patterns: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            raise ValueError(f"rule {rule_label}: {field_name} entries must be non-empty strings")
        if "/" in item or "\0" in item:
            raise ValueError(
                f"rule {rule_label}: {field_name} entry {item!r} must be a basename without '/' or NUL"
            )
        patterns.append(item.lower())
    return patterns


def validate_rules(data: object) -> list[dict]:
    """Validate and normalize parsed rule objects; raise ValueError on schema errors."""
    if not isinstance(data, list):
        raise ValueError("rules file must contain a JSON array")

    validated: list[dict] = []
    seen_names: set[str] = set()

    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            raise ValueError(f"rule at index {idx} must be a JSON object")

        raw_name = item.get("name")
        rule_label = (
            repr(raw_name)
            if isinstance(raw_name, str) and raw_name.strip()
            else f"at index {idx}"
        )

        unknown = set(item.keys()) - ALLOWED_KEYS
        if unknown:
            raise ValueError(f"rule {rule_label}: unknown key(s): {sorted(unknown)}")

        missing = REQUIRED_KEYS - set(item.keys())
        if missing:
            raise ValueError(f"rule {rule_label}: missing required key(s): {sorted(missing)}")

        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError(f"rule {rule_label}: name must be a non-empty string")
        if raw_name in seen_names:
            raise ValueError(f"duplicate rule name: {raw_name!r}")
        seen_names.add(raw_name)

        raw_path = item["path"]
        if not isinstance(raw_path, str) or not raw_path.strip() or "\0" in raw_path:
            raise ValueError(f"rule {rule_label}: path must be a non-empty string without NUL")
        if not raw_path.startswith(("/", "~")):
            raise ValueError(f"rule {rule_label}: path must start with '/' or '~': {raw_path!r}")
        expanded_path = os.path.expanduser(raw_path)
        if not os.path.isabs(expanded_path):
            raise ValueError(f"rule {rule_label}: path must be absolute after ~ expansion: {raw_path!r}")
        if _is_protected_path(raw_path):
            raise ValueError(f"rule {rule_label}: refusing protected root path: {raw_path!r}")

        age = item["max_age_days"]
        if (
            isinstance(age, bool)
            or not isinstance(age, (int, float))
            or not math.isfinite(age)
            or age < 1
        ):
            raise ValueError(f"rule {rule_label}: max_age_days must be a finite number >= 1")

        match_patterns = (
            _validate_patterns(item["match"], "match", rule_label, allow_empty=False)
            if "match" in item
            else ["*"]
        )
        exclude_patterns = (
            _validate_patterns(item["exclude"], "exclude", rule_label, allow_empty=True)
            if "exclude" in item
            else []
        )

        recursive = item.get("recursive", False)
        if not isinstance(recursive, bool):
            raise ValueError(f"rule {rule_label}: recursive must be a boolean")

        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"rule {rule_label}: enabled must be a boolean")

        normalized: dict = {
            "name": raw_name,
            "path": raw_path,
            "match": match_patterns,
            "exclude": exclude_patterns,
            "recursive": recursive,
            "max_age_days": age,
            "enabled": enabled,
        }
        if "why" in item:
            if not isinstance(item["why"], str):
                raise ValueError(f"rule {rule_label}: why must be a string")
            normalized["why"] = item["why"]

        validated.append(normalized)

    return validated


def load_rules(path: Path) -> list[dict]:
    """Read, parse, and validate rules from a UTF-8 JSON file."""
    text = path.read_text(encoding="utf-8")
    data = json.loads(text, parse_constant=_reject_json_constant)
    return validate_rules(data)


def _walk_fd(
    dir_fd: int,
    current_path: str,
    *,
    rule_name: str,
    recursive: bool,
    match_patterns: tuple[str, ...],
    exclude_patterns: tuple[str, ...],
    cutoff: float,
    dry_run: bool,
    result: RuleResult,
) -> None:
    subdirs: list[str] = []
    try:
        try:
            with os.scandir(dir_fd) as it:
                for entry in it:
                    entry_path = os.path.join(current_path, entry.name)
                    try:
                        if entry.is_symlink():
                            continue
                        is_dir = entry.is_dir(follow_symlinks=False)
                        is_file = False if is_dir else entry.is_file(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        print(f"janitor: {rule_name}: {entry_path}: {exc}", file=sys.stderr, flush=True)
                        result.errors += 1
                        continue

                    if is_dir:
                        if recursive and not entry.name.lower().endswith(BUNDLE_EXTENSIONS):
                            subdirs.append(entry.name)
                        continue

                    if not is_file:
                        continue

                    result.scanned += 1
                    name_lower = entry.name.lower()
                    if not any(fnmatch.fnmatchcase(name_lower, p) for p in match_patterns):
                        continue
                    if any(fnmatch.fnmatchcase(name_lower, p) for p in exclude_patterns):
                        continue

                    try:
                        st = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        print(f"janitor: {rule_name}: {entry_path}: {exc}", file=sys.stderr, flush=True)
                        result.errors += 1
                        continue

                    if not stat.S_ISREG(st.st_mode):
                        continue
                    if st.st_mtime >= cutoff:
                        continue

                    if not dry_run:
                        try:
                            os.unlink(entry.name, dir_fd=dir_fd)
                        except FileNotFoundError:
                            continue
                        except OSError as exc:
                            print(f"janitor: {rule_name}: {entry_path}: {exc}", file=sys.stderr, flush=True)
                            result.errors += 1
                            continue

                    result.deleted += 1
                    result.freed += st.st_size
                    result.paths.append(entry_path)
        except OSError as exc:
            print(f"janitor: {rule_name}: {current_path}: {exc}", file=sys.stderr, flush=True)
            result.errors += 1
            return

        for sub_name in sorted(subdirs):
            sub_path = os.path.join(current_path, sub_name)
            try:
                sub_fd = os.open(
                    sub_name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=dir_fd,
                )
            except FileNotFoundError:
                continue
            except OSError as exc:
                print(f"janitor: {rule_name}: {sub_path}: {exc}", file=sys.stderr, flush=True)
                result.errors += 1
                continue
            _walk_fd(
                sub_fd,
                sub_path,
                rule_name=rule_name,
                recursive=recursive,
                match_patterns=match_patterns,
                exclude_patterns=exclude_patterns,
                cutoff=cutoff,
                dry_run=dry_run,
                result=result,
            )
    finally:
        os.close(dir_fd)


def run_rule(rule: dict, dry_run: bool = False, now: float | None = None) -> RuleResult:
    """Run one rule against its target directory and return a RuleResult."""
    if now is None:
        now = time.time()

    root = os.path.normpath(os.path.expanduser(rule["path"]))
    if root.startswith("//"):
        root = "/" + root.lstrip("/")
    rule_name = rule["name"]

    if os.path.islink(root):
        print(f"janitor: {rule_name}: refusing symlink root: {root}", file=sys.stderr, flush=True)
        return RuleResult(errors=1)

    try:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return RuleResult(skipped=True)
    except OSError as exc:
        print(f"janitor: {rule_name}: {root}: {exc}", file=sys.stderr, flush=True)
        return RuleResult(errors=1)

    match_patterns = tuple(p.lower() for p in rule.get("match", ("*",)))
    exclude_patterns = tuple(p.lower() for p in rule.get("exclude", ()))
    cutoff = now - rule["max_age_days"] * 86400
    result = RuleResult()
    _walk_fd(
        root_fd,
        root,
        rule_name=rule_name,
        recursive=bool(rule.get("recursive", False)),
        match_patterns=match_patterns,
        exclude_patterns=exclude_patterns,
        cutoff=cutoff,
        dry_run=dry_run,
        result=result,
    )
    return result


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description=(
            "Delete regular files whose last modified (mtime) age exceeds "
            "each rule's max_age_days."
        )
    )
    parser.add_argument(
        "--rules",
        type=str,
        default=None,
        help="rules file (default: JANITOR_RULES or ${XDG_CONFIG_HOME:-~/.config}/janitor/rules.json)",
    )
    parser.add_argument(
        "--only",
        action="append",
        help="run only the named rule (repeatable)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would be deleted; delete nothing",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="print each candidate or deleted file path",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)
    rules_path = Path(args.rules).expanduser() if args.rules is not None else default_rules_path()

    try:
        rules = load_rules(rules_path)
    except FileNotFoundError:
        print(f"janitor: rules file not found: {rules_path}", file=sys.stderr, flush=True)
        return 2
    except json.JSONDecodeError as exc:
        print(f"janitor: invalid JSON in {rules_path}: {exc}", file=sys.stderr, flush=True)
        return 2
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"janitor: {exc}", file=sys.stderr, flush=True)
        return 2

    if args.only:
        known = {r["name"] for r in rules}
        unknown = set(args.only) - known
        if unknown:
            print(f"janitor: no rule named {sorted(unknown)}", file=sys.stderr, flush=True)
            return 2
        only_set = set(args.only)
        rules = [r for r in rules if r["name"] in only_set]

    if not rules:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"[{stamp}] No rules configured in {rules_path}", flush=True)
        return 0

    failed = False
    for rule in rules:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if not rule.get("enabled", True):
            print(f"[{stamp}] DISABLED {rule['name']}", flush=True)
            continue

        result = run_rule(rule, args.dry_run, time.time())
        if result.skipped:
            expanded = os.path.normpath(os.path.expanduser(rule["path"]))
            print(f"[{stamp}] SKIPPED {rule['name']}: missing {expanded}", flush=True)
            continue

        if result.errors > 0:
            failed = True
            if args.dry_run:
                print(
                    f"[{stamp}] FAILED {rule['name']}: scanned={result.scanned} "
                    f"would_delete={result.deleted} would_free={result.freed / 2**20:.1f} MiB "
                    f"errors={result.errors} (older than {rule['max_age_days']}d)",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                print(
                    f"[{stamp}] FAILED {rule['name']}: scanned={result.scanned} "
                    f"deleted={result.deleted} freed={result.freed / 2**20:.1f} MiB "
                    f"errors={result.errors} (older than {rule['max_age_days']}d)",
                    file=sys.stderr,
                    flush=True,
                )
        elif args.dry_run:
            print(
                f"[{stamp}] DRY-RUN {rule['name']}: scanned={result.scanned} "
                f"would_delete={result.deleted} would_free={result.freed / 2**20:.1f} MiB "
                f"(older than {rule['max_age_days']}d)",
                flush=True,
            )
        else:
            print(
                f"[{stamp}] PRUNED {rule['name']}: scanned={result.scanned} "
                f"deleted={result.deleted} freed={result.freed / 2**20:.1f} MiB "
                f"(older than {rule['max_age_days']}d)",
                flush=True,
            )

        if args.verbose:
            verb = "would delete" if args.dry_run else "deleted"
            for path in result.paths:
                print(f"  {verb}: {path}", flush=True)

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
