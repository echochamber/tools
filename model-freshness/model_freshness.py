#!/usr/bin/env python3
"""Detect outdated model names in repos (CI) and local prompts, skills, configs, and subagent calls.

Single-file, zero-dependency Python 3.9+ standard library engine usable in two modes:
  1. Repo / CI mode (`--mode repo`): fetches live public model catalogs (OpenRouter +
     models.dev, zero API keys), scans repository prompts/skills/agents (or only newly
     added lines in a PR diff via `--diff-base`), and outputs text, JSON, or GitHub
     Actions annotations + step summary. Fails open on network errors when
     `--fail-open-network` is set.
  2. Local state mode (`--mode local`, default): uses local Paseo + Codex model catalogs
     (with public fallback), scans session-loaded prompts/rules, user-maintained skills,
     owned plugins, active harness configs, and unmanaged local scripts while excluding
     built-in and third-party skills/plugins.

ADDED: 2026-12-30 by Antigravity, at jschein's request.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
DEFAULT_CACHE_PATH = Path.home() / ".cache" / "model-freshness" / "catalog.json"
DEFAULT_STATE_PATH = Path.home() / ".local" / "state" / "model-freshness" / "notified.json"

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
MODELS_DEV_URL = "https://models.dev/api.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "catalog_ttl_seconds": 21600,
    "cooldown_hours": 24,
    "providers": ["claude", "antigravity", "grok"],
    "owned_git_orgs": ["echochamber", "manapoolinc"],
    "owned_local_plugins": ["migrated-settings", "gmail-work-readonly"],
    "exclude_skills": ["obsidian-bases", "obsidian-cli", "obsidian-markdown", "json-canvas"],
    "extra_scan_paths": [],
    "ignore_models": [],
    "ignore_files": [],
}

DEFAULT_REPO_ROOT_FILES = (
    "CLAUDE.md",
    "CLAUDE.local.md",
    "AGENTS.md",
    "AGENTS.override.md",
    "GEMINI.md",
)

DEFAULT_REPO_DIRS = (
    ".claude",
    ".agents",
    ".gemini",
    ".codex",
    "skills",
)

SCANNABLE_EXTS = {".md", ".yaml", ".yml", ".json", ".toml", ".py", ".sh", ".mjs", ".js", ".ts"}
CODE_EXTS = {".py", ".sh", ".mjs", ".js", ".ts"}
SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".trash",
    "synced",
    ".system",
    "dist",
    "evals",
    "examples",
    "tests",
    "__tests__",
    "fixtures",
    "cache",
    ".venv",
    "venv",
}
SKIP_FILENAMES = {"CHANGELOG.md", "package-lock.json", "pnpm-lock.yaml", "VENDOR.json"}
MAX_FILE_BYTES = 262_144

UNVERSIONED_ALIASES = {
    "opus",
    "sonnet",
    "haiku",
    "fable",
    "inherit",
    "default",
    "auto",
    "flash",
    "flash_lite",
    "pro",
    "astra",
    "sol",
    "terra",
    "luna",
    "neon",
    "carbon",
    "helium",
    "hydrogen",
}

EFFORT_SUFFIX_RE = re.compile(r"-(?:low|medium|high|xhigh|max|off|thinking|ultracode)$", re.I)
BRACKET_SUFFIX_RE = re.compile(r"\[[^\]]+\]$")
DATE_SUFFIX_RE = re.compile(r"-(?:20\d{6}|\d{4})$")
PREVIEW_SUFFIX_RE = re.compile(r"-(?:preview|latest|exp|experimental|free|tee|lite)$", re.I)

HISTORY_LINE_RE = re.compile(
    r"^\s*(?:#|//|\*|\"\"\"|'''|-)?\s*(?:ADDED|UPDATED|CREATED|MIGRATED|HISTORY)\s*[:\-]",
    re.I,
)

# Fast file-level prefilter so files with zero model mentions skip regex scanning.
QUICK_KEYWORD_RE = re.compile(
    r"claude|opus|sonnet|haiku|fable|gpt-|gemini|grok|kimi-k|glm-|muse-|composer-",
    re.I,
)

# Regex for scanning text/markdown/code files for versioned model mentions.
MODEL_MENTION_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])("
    # Anthropic IDs: claude-opus-5-5, claude-sonnet-4-6[1m], claude-3-5-sonnet-20241022
    r"claude-(?:opus|sonnet|haiku|fable)-[0-9]+(?:[.\-][0-9]+)?(?:\[[^\]]+\])?(?:-[0-9]{8})?"
    r"|claude-[0-9]+(?:[.\-][0-9]+)?-(?:opus|sonnet|haiku|fable)(?:-[0-9]{8})?"
    # Anthropic prose: Opus 5.5, Claude Opus 5.5, Sonnet 4.6, Fable 5.1, Haiku 4.5
    r"|(?:claude\s+)?(?:opus|sonnet|haiku|fable)\s+[0-9]+(?:\.[0-9]+)?"
    # OpenAI IDs & prose: gpt-5.6-sol, gpt-6-astra, gpt-4o-mini, gpt-5.4, GPT-6.2 Sol
    r"|gpt-[0-9]+(?:\.[0-9]+)?o?(?:-(?:astra|sol|terra|luna|codex|mini|nano|turbo|pro))?(?:-(?:low|medium|high|xhigh))?"
    r"|gpt-[0-9]+(?:\.[0-9]+)?\s+(?:astra|sol|terra|luna|codex|mini|nano)"
    # Google Gemini IDs: gemini-3-flash-preview, gemini-2.5-flash-lite, gemini-4-neon-high, gemini-3.1-pro
    r"|gemini-[0-9]+(?:\.[0-9]+)?-(?:flash|pro|ultra|neon|carbon|hydrogen|helium|argon)(?:-(?:lite|preview|exp|latest|low|medium|high|xhigh))*"
    # Google Gemini prose: Gemini 2.5 Pro, Gemini 3 Flash, Gemini 4 Carbon
    r"|gemini\s+[0-9]+(?:\.[0-9]+)?\s+(?:flash|pro|ultra|neon|carbon|hydrogen|helium|argon)"
    # xAI Grok: grok-4.6, Grok 4.6
    r"|grok-[0-9]+(?:\.[0-9]+)?|grok\s+[0-9]+(?:\.[0-9]+)?"
    # Other cataloged families: kimi-k2.7-code, glm-5.2, glm-5p3, muse-spark-1.3, composer-2.5
    r"|kimi-k[0-9]+(?:\.[0-9]+)?(?:-[a-z]+)?"
    r"|glm-[0-9]+(?:[.\-p][0-9]+)?(?:-flash)?"
    r"|muse-(?:spark|ember|wonder)-[0-9]+(?:\.[0-9]+)?"
    r"|composer-[0-9]+(?:\.[0-9]+)?"
    r")(?![A-Za-z0-9_-]|\.[A-Za-z0-9])",
    re.I,
)


@dataclass(frozen=True)
class ParsedModel:
    raw: str
    family: str
    version: tuple[int, ...]
    canonical: str


@dataclass(frozen=True)
class Finding:
    scope: str          # "repo" | "session" | "skill" | "agent" | "plugin" | "config"
    path: str
    line: int
    matched: str
    family: str
    latest_id: str
    reason: str
    snippet: str


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or Path(os.environ.get("MODEL_FRESHNESS_CONFIG") or CONFIG_PATH)
    cfg = dict(DEFAULT_CONFIG)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            cfg.update(raw)
    except (OSError, ValueError):
        pass
    return cfg


def cache_path() -> Path:
    override = os.environ.get("MODEL_FRESHNESS_CACHE")
    return Path(override).expanduser() if override else DEFAULT_CACHE_PATH


def state_path() -> Path:
    override = os.environ.get("MODEL_FRESHNESS_STATE")
    return Path(override).expanduser() if override else DEFAULT_STATE_PATH


def _parse_ver(text: str) -> tuple[int, ...]:
    cleaned = text.replace("p", ".").replace("-", ".").rstrip("oO")
    parts = [int(p) for p in re.findall(r"\d+", cleaned)]
    if not parts:
        return ()
    if len(parts) == 1:
        return (parts[0], 0)
    return tuple(parts[:3])


def _strip_provider_prefix(raw: str) -> str:
    s = raw.strip()
    if "/" in s:
        s = s.rsplit("/", 1)[-1]
    if ":" in s:
        s = s.split(":", 1)[0]
    return s.strip()


def _strip_suffixes(s: str) -> str:
    cur = BRACKET_SUFFIX_RE.sub("", s.strip())
    cur = DATE_SUFFIX_RE.sub("", cur)
    for _ in range(3):
        nxt = EFFORT_SUFFIX_RE.sub("", cur)
        nxt = PREVIEW_SUFFIX_RE.sub("", nxt)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _normalize_canonical_id(mid: str, parsed: ParsedModel) -> str:
    """Normalize provider display IDs to a consistent canonical form (e.g. claude-opus-5-6)."""
    clean = BRACKET_SUFFIX_RE.sub("", _strip_provider_prefix(mid))
    # OpenRouter uses dots in Claude IDs (claude-opus-5.6); Anthropic API uses hyphens (claude-opus-5-6).
    if parsed.family.startswith("claude-"):
        clean = re.sub(r"(claude-(?:opus|sonnet|haiku|fable)-)(\d+)\.(\d+)", r"\1\2-\3", clean, flags=re.I)
    return clean


def parse_model(raw: str) -> ParsedModel | None:
    """Parse a model ID or prose mention into (family, version_tuple, canonical)."""
    if not raw or not isinstance(raw, str):
        return None
    base = _strip_provider_prefix(raw)
    low = base.lower().strip()
    if not low or low in UNVERSIONED_ALIASES:
        return None
    if "orchestrator" in low or "embedding" in low or "tts" in low or "image" in low:
        return None

    norm = _strip_suffixes(low)

    # 1. Anthropic IDs: claude-opus-5-6, claude-opus-5.6, claude-opus-5
    m = re.fullmatch(r"claude-(opus|sonnet|haiku|fable)-(\d+(?:[.\-]\d+)?)", norm)
    if m:
        fam = f"claude-{m.group(1)}"
        ver = _parse_ver(m.group(2))
        return ParsedModel(raw=raw, family=fam, version=ver, canonical=f"{fam}-{m.group(2).replace('.', '-')}")

    # 2. Old Anthropic IDs: claude-3-5-sonnet, claude-3.7-sonnet
    m = re.fullmatch(r"claude-(\d+(?:[.\-]\d+)?)-(opus|sonnet|haiku|fable)", norm)
    if m:
        fam = f"claude-{m.group(2)}"
        ver = _parse_ver(m.group(1))
        return ParsedModel(raw=raw, family=fam, version=ver, canonical=f"{fam}-{m.group(1).replace('.', '-')}")

    # 3. Anthropic prose: "Opus 5.5", "Claude Opus 5.5", "Fable 5.1"
    m = re.fullmatch(r"(?:claude\s+)?(opus|sonnet|haiku|fable)\s+(\d+(?:\.\d+)?)", low)
    if m:
        fam = f"claude-{m.group(1)}"
        ver = _parse_ver(m.group(2))
        return ParsedModel(raw=raw, family=fam, version=ver, canonical=f"{fam}-{m.group(2).replace('.', '-')}")

    # 4. OpenAI subfamilies: gpt-5.6-sol, gpt-6.3-astra, gpt-4o-mini, "GPT-6.2 Sol"
    m = re.fullmatch(r"gpt-(\d+(?:\.\d+)?)o?[\s-]+(astra|sol|terra|luna|codex|mini|nano)", norm)
    if m:
        sub = m.group(2)
        ver = _parse_ver(m.group(1))
        return ParsedModel(raw=raw, family=f"gpt-{sub}", version=ver, canonical=f"gpt-{m.group(1)}-{sub}")

    # 5. OpenAI plain flagship: gpt-5.5, gpt-5.4, gpt-4o, gpt-4.1, gpt-3.5-turbo
    m = re.fullmatch(r"gpt-(\d+(?:\.\d+)?)(o|-turbo)?", norm)
    if m:
        ver = _parse_ver(m.group(1))
        return ParsedModel(raw=raw, family="gpt", version=ver, canonical=norm)

    # 6. Gemini numbered tier IDs & prose: gemini-3.8-flash, gemini-2.5-pro, gemini-4-neon
    m = re.fullmatch(r"gemini[\s-]+(\d+(?:\.\d+)?)[\s-]+(flash|pro|ultra|neon|carbon|hydrogen|helium|argon)", norm)
    if m:
        tier = m.group(2)
        ver = _parse_ver(m.group(1))
        return ParsedModel(raw=raw, family=f"gemini-{tier}", version=ver, canonical=f"gemini-{m.group(1)}-{tier}")

    # 7. Grok: grok-4.7, "Grok 4.6"
    m = re.fullmatch(r"grok[\s-]+(\d+(?:\.\d+)?)", norm)
    if m:
        ver = _parse_ver(m.group(1))
        return ParsedModel(raw=raw, family="grok", version=ver, canonical=f"grok-{m.group(1)}")

    # 8. Kimi: kimi-k3, kimi-k2.7-code
    m = re.fullmatch(r"kimi-k(\d+(?:\.\d+)?)(?:-[a-z]+)?", norm)
    if m:
        ver = _parse_ver(m.group(1))
        return ParsedModel(raw=raw, family="kimi", version=ver, canonical=norm)

    # 9. GLM: glm-5.2, glm-5p3, glm-5p3-flash
    m = re.fullmatch(r"glm-(\d+(?:[.\-p]\d+)?)(-flash)?", norm)
    if m:
        fam = "glm-flash" if m.group(2) else "glm"
        ver = _parse_ver(m.group(1))
        return ParsedModel(raw=raw, family=fam, version=ver, canonical=norm)

    # 10. Muse / Composer
    m = re.fullmatch(r"muse-(spark|ember|wonder)-(\d+(?:\.\d+)?)", norm)
    if m:
        ver = _parse_ver(m.group(2))
        return ParsedModel(raw=raw, family=f"muse-{m.group(1)}", version=ver, canonical=norm)

    m = re.fullmatch(r"composer-(\d+(?:\.\d+)?)", norm)
    if m:
        ver = _parse_ver(m.group(1))
        return ParsedModel(raw=raw, family="composer", version=ver, canonical=norm)

    return None


# ---------------------------------------------------------------------------
# Catalog discovery: public endpoints (CI) + local Paseo/Codex caches
# ---------------------------------------------------------------------------

def _http_get_json(url: str, timeout: int = 8) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "model-freshness/1.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _collect_from_openrouter(timeout: int = 8) -> tuple[list[dict[str, Any]], list[str]]:
    url = os.environ.get("MODEL_FRESHNESS_OPENROUTER_URL") or OPENROUTER_MODELS_URL
    try:
        data = _http_get_json(url, timeout=timeout)
    except (OSError, urllib.error.URLError, ValueError):
        return [], []
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return [], []
    records: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "")
        if not mid or ":" in mid or mid.startswith("~"):
            continue
        created = item.get("created")
        records.append(
            {
                "id": mid,
                "provider": "openrouter",
                "legacy": False,
                "created": int(created) if isinstance(created, (int, float)) else None,
                "description": str(item.get("description") or ""),
            }
        )
    return records, (["openrouter"] if records else [])


def _collect_from_models_dev(timeout: int = 8) -> tuple[list[dict[str, Any]], list[str]]:
    url = os.environ.get("MODEL_FRESHNESS_MODELS_DEV_URL") or MODELS_DEV_URL
    try:
        data = _http_get_json(url, timeout=timeout)
    except (OSError, urllib.error.URLError, ValueError):
        return [], []
    if not isinstance(data, dict):
        return [], []
    records: list[dict[str, Any]] = []
    for prov in ("anthropic", "openai", "google", "xai"):
        pobj = data.get(prov)
        models = pobj.get("models") if isinstance(pobj, dict) else None
        if not isinstance(models, dict):
            continue
        for mid, meta in models.items():
            if not isinstance(mid, str) or not mid:
                continue
            status = str(meta.get("status") or "").lower() if isinstance(meta, dict) else ""
            records.append(
                {
                    "id": mid,
                    "provider": f"models.dev:{prov}",
                    "legacy": status in ("deprecated", "legacy", "retired"),
                    "created": None,
                    "description": "",
                }
            )
    return records, (["models.dev"] if records else [])


def _collect_from_paseo_cli(providers: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    paseo_bin = shutil.which("paseo") or os.path.expanduser("~/.local/bin/paseo")
    if not paseo_bin or not os.path.isfile(paseo_bin):
        return [], []
    records: list[dict[str, Any]] = []
    sources: list[str] = []
    for prov in providers:
        try:
            proc = subprocess.run(
                [paseo_bin, "provider", "models", prov, "--json"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                continue
            items = json.loads(proc.stdout)
            if isinstance(items, list) and items:
                sources.append(f"paseo:{prov}")
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    mid = item.get("id")
                    desc = str(item.get("description") or "")
                    if isinstance(mid, str) and mid:
                        records.append(
                            {
                                "id": mid,
                                "provider": prov,
                                "legacy": bool(item.get("legacy")) or ("previous release" in desc.lower()),
                                "created": None,
                                "description": desc,
                            }
                        )
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
    return records, sources


def _collect_from_paseo_cache() -> tuple[list[dict[str, Any]], list[str]]:
    p = Path.home() / ".paseo" / "cache" / "provider-catalogs.json"
    if not p.is_file():
        return [], []
    records: list[dict[str, Any]] = []
    sources: list[str] = []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], []
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        return [], []
    for prov, buckets in entries.items():
        if not isinstance(buckets, dict):
            continue
        best_bucket = None
        best_ts = ""
        for bucket in buckets.values():
            if not isinstance(bucket, dict):
                continue
            ts = str(bucket.get("fetchedAt") or "")
            if ts >= best_ts:
                best_ts = ts
                best_bucket = bucket
        if not best_bucket:
            continue
        mods = (best_bucket.get("catalog") or {}).get("models")
        if isinstance(mods, list) and mods:
            sources.append(f"paseo-cache:{prov}")
            for m in mods:
                if not isinstance(m, dict):
                    continue
                mid = m.get("id")
                desc = str(m.get("description") or "")
                if isinstance(mid, str) and mid:
                    records.append(
                        {
                            "id": mid,
                            "provider": prov,
                            "legacy": bool(m.get("legacy")) or ("previous release" in desc.lower()),
                            "created": None,
                            "description": desc,
                        }
                    )
    return records, sources


def _collect_from_codex_cache() -> tuple[list[dict[str, Any]], list[str]]:
    p = Path.home() / ".codex" / "models_cache.json"
    if not p.is_file():
        return [], []
    records: list[dict[str, Any]] = []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], []
    mods = data.get("models") if isinstance(data, dict) else None
    if not isinstance(mods, list):
        return [], []
    for m in mods:
        if not isinstance(m, dict):
            continue
        slug = m.get("slug")
        if isinstance(slug, str) and slug:
            records.append(
                {
                    "id": slug,
                    "provider": "codex",
                    "legacy": m.get("visibility") == "hide",
                    "created": None,
                    "description": str(m.get("description") or ""),
                }
            )
    return records, (["codex-cache"] if records else [])


def build_catalog(records: list[dict[str, Any]], sources: list[str]) -> dict[str, Any]:
    """Compute latest version and canonical ID per family from provider model records.

    Handles non-monotonic oddball versions (such as xAI's `grok-4.20`, created months
    before `grok-4.7`) by preferring the newer-created model when two same-major records
    carry creation timestamps more than 7 days apart.
    """
    by_family: dict[str, list[tuple[ParsedModel, dict[str, Any], str]]] = {}
    for rec in records:
        mid = str(rec.get("id") or "")
        parsed = parse_model(mid)
        if not parsed or not parsed.version:
            continue
        suggested = _normalize_canonical_id(mid, parsed)
        by_family.setdefault(parsed.family, []).append((parsed, rec, suggested))

    latest: dict[str, dict[str, Any]] = {}
    legacy_ids: dict[str, str] = {}

    for fam, items in by_family.items():
        # Filter out oddball versions whose timestamp is clearly older (>7d) than another
        # same-major model in the same family (e.g. grok-4.20 vs grok-4.7).
        oddball_canonicals: set[str] = set()
        for p_a, r_a, _ in items:
            ca = r_a.get("created")
            if not isinstance(ca, (int, float)):
                continue
            for p_b, r_b, _ in items:
                cb = r_b.get("created")
                if not isinstance(cb, (int, float)):
                    continue
                if p_a.version[0] == p_b.version[0] and p_a.version > p_b.version and (cb - ca) > 7 * 86400:
                    oddball_canonicals.add(p_a.canonical)
                    break

        best_p: ParsedModel | None = None
        best_r: dict[str, Any] | None = None
        best_id = ""
        for parsed, rec, suggested in items:
            if parsed.canonical in oddball_canonicals:
                continue
            ver = parsed.version
            if (
                best_p is None
                or ver > best_p.version
                or (ver == best_p.version and len(suggested) < len(best_id))
            ):
                best_p = parsed
                best_r = rec
                best_id = suggested

        if best_p is None or best_r is None:
            continue

        latest[fam] = {
            "version": list(best_p.version),
            "id": best_id,
            "provider": str(best_r.get("provider") or ""),
        }

        for parsed, rec, _ in items:
            if parsed.canonical in oddball_canonicals:
                legacy_ids[parsed.canonical] = best_id
            elif rec.get("legacy") and parsed.version < best_p.version:
                legacy_ids[parsed.canonical] = best_id

    return {
        "fetched_at": time.time(),
        "fetched_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "sources": sorted(set(sources)),
        "latest": latest,
        "legacy_ids": legacy_ids,
    }


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def refresh_catalog(
    cfg: dict[str, Any] | None = None,
    *,
    source: str = "auto",
    write_cache: bool = True,
) -> dict[str, Any]:
    cfg = cfg or load_config()
    records: list[dict[str, Any]] = []
    sources: list[str] = []

    if source in ("local", "auto"):
        providers = [str(p) for p in (cfg.get("providers") or DEFAULT_CONFIG["providers"])]
        p_recs, p_srcs = _collect_from_paseo_cli(providers)
        records.extend(p_recs)
        sources.extend(p_srcs)

        seen_provs = {s.split(":", 1)[-1] for s in p_srcs if s.startswith("paseo:")}
        c_recs, c_srcs = _collect_from_paseo_cache()
        for r in c_recs:
            if r.get("provider") not in seen_provs:
                records.append(r)
        for s in c_srcs:
            if s.split(":", 1)[-1] not in seen_provs:
                sources.append(s)

        x_recs, x_srcs = _collect_from_codex_cache()
        records.extend(x_recs)
        sources.extend(x_srcs)

    if source == "public" or (source == "auto" and not records):
        or_recs, or_srcs = _collect_from_openrouter()
        records.extend(or_recs)
        sources.extend(or_srcs)
        md_recs, md_srcs = _collect_from_models_dev()
        records.extend(md_recs)
        sources.extend(md_srcs)

    catalog = build_catalog(records, sources)
    if write_cache and catalog["latest"]:
        try:
            _write_json_atomic(cache_path(), catalog)
        except OSError:
            pass
    return catalog


def _spawn_background_refresh(source: str = "auto") -> None:
    try:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--refresh-only", "--catalog-source", source],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


def load_catalog(
    cfg: dict[str, Any] | None = None,
    *,
    source: str = "auto",
    force_refresh: bool = False,
    allow_async_refresh: bool = False,
    use_cache: bool = True,
) -> dict[str, Any]:
    cfg = cfg or load_config()
    if not use_cache:
        return refresh_catalog(cfg, source=source, write_cache=False)

    ttl = int(cfg.get("catalog_ttl_seconds") or DEFAULT_CONFIG["catalog_ttl_seconds"])
    cp = cache_path()
    cached: dict[str, Any] | None = None
    if not force_refresh and cp.is_file():
        try:
            raw = json.loads(cp.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("latest"), dict) and raw["latest"]:
                cached = raw
        except (OSError, ValueError):
            cached = None

    if cached is not None:
        age = time.time() - float(cached.get("fetched_at") or 0)
        if age < ttl:
            return cached
        if allow_async_refresh:
            _spawn_background_refresh(source)
            return cached

    fresh = refresh_catalog(cfg, source=source, write_cache=True)
    if fresh.get("latest"):
        return fresh
    return cached or fresh


# ---------------------------------------------------------------------------
# Model staleness check
# ---------------------------------------------------------------------------

def check_model_string(
    raw: str,
    catalog: dict[str, Any],
    *,
    ignore_models: Iterable[str] = (),
) -> tuple[bool, str, str, str] | None:
    """Return (is_outdated, family, latest_id, reason) or None if current/unrecognized."""
    parsed = parse_model(raw)
    if not parsed:
        return None
    ignored = {m.lower() for m in ignore_models}
    if raw.lower() in ignored or parsed.canonical in ignored:
        return None

    latest_map = catalog.get("latest") or {}
    top = latest_map.get(parsed.family)
    if not isinstance(top, dict):
        return None

    top_ver = tuple(int(x) for x in (top.get("version") or ()))
    top_id = str(top.get("id") or "")
    if not top_ver or not top_id:
        return None

    legacy_ids = catalog.get("legacy_ids") or {}
    if parsed.canonical in legacy_ids:
        rep = legacy_ids[parsed.canonical]
        return (True, parsed.family, rep, f"superseded release (latest: {rep})")

    if parsed.version < top_ver:
        v_old = ".".join(str(x) for x in parsed.version).removesuffix(".0")
        v_new = ".".join(str(x) for x in top_ver).removesuffix(".0")
        return (True, parsed.family, top_id, f"{parsed.family} {v_old} < latest {v_new} ({top_id})")

    return None


# ---------------------------------------------------------------------------
# Discovery helpers
# ---------------------------------------------------------------------------

def _git_remote_org(path: Path) -> str | None:
    cur = path.resolve()
    if cur.is_file():
        cur = cur.parent
    while True:
        git_cfg = cur / ".git" / "config"
        if git_cfg.is_file():
            try:
                text = git_cfg.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                return None
            m = re.search(r"url\s*=\s*(?:https?://[^/]+/|git@[^:]+:)([^/\s]+)/", text)
            if m:
                return m.group(1).lower()
            return None
        if cur.parent == cur:
            return None
        cur = cur.parent


def _git_toplevel(path: Path) -> Path | None:
    cur = path.resolve()
    if cur.is_file():
        cur = cur.parent
    while True:
        if (cur / ".git").exists():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


def _load_third_party_skill_lock(home: Path) -> set[str]:
    lock_file = home / ".agents" / ".skill-lock.json"
    if not lock_file.is_file():
        return set()
    try:
        data = json.loads(lock_file.read_text(encoding="utf-8"))
        skills = data.get("skills")
        if isinstance(skills, dict):
            return {str(k) for k in skills.keys()}
    except (OSError, ValueError):
        pass
    return set()


def _is_test_file(name: str) -> bool:
    low = name.lower()
    return (
        low.startswith("test_")
        or ".test." in low
        or ".node-test." in low
        or ".spec." in low
        or low.endswith("_test.py")
    )


def _walk_dir_files(root: Path, *, extra_skip_dirs: set[str] | None = None) -> list[Path]:
    out: list[Path] = []
    if not root.is_dir():
        return out
    skip = SKIP_DIRS | (extra_skip_dirs or set())
    for dirpath, dirnames, filenames in os.walk(root, followlinks=True):
        dirnames[:] = sorted(d for d in dirnames if d not in skip and not d.startswith("."))
        for fn in sorted(filenames):
            if fn in SKIP_FILENAMES or _is_test_file(fn):
                continue
            p = Path(dirpath) / fn
            if p.suffix.lower() in SCANNABLE_EXTS:
                out.append(p)
    return out


def _is_third_party_skill_dir(skill_dir: Path, lock_names: set[str], exclude_skills: set[str]) -> bool:
    name = skill_dir.name
    if name.startswith(".") or name in ("synced", ".trash", ".system") or name in exclude_skills:
        return True
    if name in lock_names:
        return True
    if (skill_dir / ".paseo-managed-files.json").is_file():
        return True
    real_str = str(skill_dir.resolve())
    if "/builtin/" in real_str or "/antigravity-cli/builtin/" in real_str:
        return True
    return False


def _discover_owned_claude_plugin_dirs(home: Path, owned_orgs: set[str]) -> list[Path]:
    settings_file = home / ".claude" / "settings.json"
    known_file = home / ".claude" / "plugins" / "known_marketplaces.json"
    installed_file = home / ".claude" / "plugins" / "installed_plugins.json"
    if not (settings_file.is_file() and known_file.is_file() and installed_file.is_file()):
        return []
    try:
        settings = json.loads(settings_file.read_text(encoding="utf-8"))
        known = json.loads(known_file.read_text(encoding="utf-8"))
        installed = json.loads(installed_file.read_text(encoding="utf-8")).get("plugins") or {}
    except (OSError, ValueError):
        return []

    owned_marketplaces: set[str] = set()
    if isinstance(known, dict):
        for mname, spec in known.items():
            if not isinstance(spec, dict):
                continue
            src = spec.get("source")
            repo = str(src.get("repo") or "") if isinstance(src, dict) else ""
            owner = repo.split("/", 1)[0].lower() if "/" in repo else ""
            if owner in owned_orgs:
                owned_marketplaces.add(mname)

    enabled = settings.get("enabledPlugins") or {}
    dirs: list[Path] = []
    for plugin_key, is_on in enabled.items():
        if not is_on or "@" not in plugin_key:
            continue
        marketplace = plugin_key.rsplit("@", 1)[-1]
        if marketplace not in owned_marketplaces:
            continue
        entries = installed.get(plugin_key) or []
        chosen = None
        for e in entries:
            if isinstance(e, dict) and e.get("scope") == "user" and e.get("installPath"):
                chosen = Path(e["installPath"])
                break
        if chosen is None:
            for e in entries:
                if isinstance(e, dict) and e.get("installPath"):
                    chosen = Path(e["installPath"])
                    break
        if chosen and chosen.is_dir():
            dirs.append(chosen)
    return dirs


def discover_targets(
    workspace_paths: Iterable[str],
    cfg: dict[str, Any] | None = None,
    *,
    home: Path | None = None,
    harness: str = "all",
) -> list[tuple[str, Path]]:
    """Return deduplicated (scope, path) pairs for local session prompts + user-maintained skills/plugins."""
    cfg = cfg or load_config()
    home = (home or Path.home()).resolve()
    owned_orgs = {str(o).lower() for o in (cfg.get("owned_git_orgs") or ())}
    owned_local_plugins = {str(p) for p in (cfg.get("owned_local_plugins") or ())}
    exclude_skills = {str(s) for s in (cfg.get("exclude_skills") or ())}
    lock_names = _load_third_party_skill_lock(home)

    targets: list[tuple[str, Path]] = []
    seen_real: set[Path] = set()

    def add_file(scope: str, p: Path) -> None:
        try:
            if not p.is_file():
                return
            rp = p.resolve()
        except OSError:
            return
        if rp in seen_real:
            return
        seen_real.add(rp)
        targets.append((scope, p))

    # 1. Global session-loaded prompts & rules
    for gp in (
        home / "AGENTS.md",
        home / ".claude" / "CLAUDE.md",
        home / ".claude" / "work.md",
        home / ".claude" / "manapool.md",
        home / ".codex" / "AGENTS.md",
        home / ".gemini" / "GEMINI.md",
    ):
        add_file("session", gp)

    migrated_rules = home / ".gemini" / "config" / "plugins" / "migrated-settings" / "rules"
    if migrated_rules.is_dir():
        for f in sorted(migrated_rules.glob("*.md")):
            add_file("session", f)

    # 2. Workspace ancestor chain + project-local rules, agents, commands, skills
    checked_roots: set[Path] = set()
    for raw_ws in workspace_paths:
        if not raw_ws or not isinstance(raw_ws, str):
            continue
        ws = Path(os.path.expanduser(raw_ws))
        if not ws.exists():
            continue
        ws = ws.resolve()
        if ws.is_file():
            ws = ws.parent

        cur = ws
        while cur != home and cur.parent != cur:
            if cur not in checked_roots:
                checked_roots.add(cur)
                for fn in DEFAULT_REPO_ROOT_FILES:
                    add_file("session", cur / fn)
                for rules_rel in (".claude/rules", ".gemini/rules", ".agents/rules"):
                    rdir = cur / rules_rel
                    if rdir.is_dir():
                        for f in sorted(rdir.glob("*.md")):
                            add_file("session", f)
            cur = cur.parent

        project_dirs = [ws]
        top = _git_toplevel(ws)
        if top and top != ws:
            project_dirs.append(top)
        for pdir in project_dirs:
            for rel, scope in (
                (".claude/agents", "agent"),
                (".claude/commands", "session"),
                (".claude/skills", "skill"),
                (".agents/skills", "skill"),
                (".gemini/skills", "skill"),
                (".codex/skills", "skill"),
            ):
                d = pdir / rel
                if d.is_dir():
                    for f in _walk_dir_files(d):
                        add_file(scope, f)

    # 3. User-maintained global agents
    for adir in (
        home / ".claude" / "agents",
        home / ".gemini" / "config" / "plugins" / "migrated-settings" / "agents",
    ):
        if adir.is_dir():
            for f in sorted(adir.glob("*.md")):
                add_file("agent", f)

    # 4. User-maintained global skills
    for sroot in (
        home / ".agents" / "skills",
        home / ".claude" / "skills",
        home / ".codex" / "skills",
        home / ".gemini" / "config" / "plugins" / "migrated-settings" / "skills",
    ):
        if not sroot.is_dir():
            continue
        for child in sorted(sroot.iterdir()):
            if not child.is_dir():
                continue
            if _is_third_party_skill_dir(child, lock_names, exclude_skills):
                continue
            for f in _walk_dir_files(child):
                add_file("skill", f)

    # 5. Owned plugins (scoped by harness, deduplicated across Claude/AGY copies)
    seen_plugin_rel: set[tuple[str, str]] = set()
    if harness in ("agy", "all"):
        agy_plugins = home / ".gemini" / "config" / "plugins"
        if agy_plugins.is_dir():
            for pdir in sorted(agy_plugins.iterdir()):
                if not pdir.is_dir() or pdir.name == "migrated-settings":
                    continue
                org = _git_remote_org(pdir)
                if pdir.name in owned_local_plugins or (org and org in owned_orgs):
                    for sub in ("skills", "agents", "rules"):
                        sd = pdir / sub
                        if sd.is_dir():
                            for f in _walk_dir_files(sd):
                                key = (pdir.name, str(f.relative_to(pdir)))
                                if key not in seen_plugin_rel:
                                    seen_plugin_rel.add(key)
                                    add_file("plugin", f)

    if harness in ("claude", "all"):
        for pdir in _discover_owned_claude_plugin_dirs(home, owned_orgs):
            plugin_name = pdir.parent.name if pdir.parent else pdir.name
            for sub in ("skills", "agents", "commands"):
                sd = pdir / sub
                if sd.is_dir():
                    for f in _walk_dir_files(sd):
                        key = (plugin_name, str(f.relative_to(pdir)))
                        if key not in seen_plugin_rel:
                            seen_plugin_rel.add(key)
                            add_file("plugin", f)

    # 6. User-configured extra paths (unmanaged local scripts)
    for extra in cfg.get("extra_scan_paths") or ():
        if not isinstance(extra, str) or not extra.strip():
            continue
        ep = Path(os.path.expanduser(extra))
        if ep.is_file():
            add_file("config", ep)
        elif ep.is_dir():
            for f in _walk_dir_files(ep):
                add_file("config", f)

    return targets


# ---------------------------------------------------------------------------
# Repo / CI discovery + PR diff line extraction
# ---------------------------------------------------------------------------

def load_repo_config(repo_root: Path, explicit_path: str | None = None) -> dict[str, Any]:
    path = Path(explicit_path) if explicit_path else (repo_root / ".model-freshness.json")
    if not path.is_absolute():
        path = repo_root / path
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def discover_repo_targets(
    repo_root: Path,
    *,
    explicit_paths: Iterable[str] = (),
    repo_cfg: dict[str, Any] | None = None,
) -> list[Path]:
    """Discover prompt, agent, and skill files inside a repository for CI mode."""
    repo_root = repo_root.resolve()
    repo_cfg = repo_cfg or {}
    extra_skip = {str(d) for d in (repo_cfg.get("skip_dirs") or ())}
    targets: list[Path] = []
    seen_real: set[Path] = set()

    def add_file(p: Path) -> None:
        try:
            if not p.is_file():
                return
            rp = p.resolve()
            # Stay inside repo_root unless explicit path was passed
            rp.relative_to(repo_root)
        except (OSError, ValueError):
            return
        if rp in seen_real:
            return
        seen_real.add(rp)
        targets.append(p)

    configured_paths = list(explicit_paths) or [str(p) for p in (repo_cfg.get("paths") or ())]
    if configured_paths:
        for raw in configured_paths:
            p = (repo_root / raw) if not os.path.isabs(raw) else Path(raw)
            if p.is_file():
                add_file(p)
            elif p.is_dir():
                for f in _walk_dir_files(p, extra_skip_dirs=extra_skip):
                    add_file(f)
        return targets

    # Default repo layout: root instruction files + standard agent/skill directories + nested AGENTS.md/CLAUDE.md
    for fn in DEFAULT_REPO_ROOT_FILES:
        add_file(repo_root / fn)
    for dname in DEFAULT_REPO_DIRS:
        d = repo_root / dname
        if d.is_dir():
            for f in _walk_dir_files(d, extra_skip_dirs=extra_skip):
                add_file(f)

    # Also catch nested AGENTS.md / CLAUDE.md files anywhere in the repo (excluding SKIP_DIRS)
    skip = SKIP_DIRS | extra_skip
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(d for d in dirnames if d not in skip and not d.startswith("."))
        for fn in filenames:
            if fn in DEFAULT_REPO_ROOT_FILES:
                add_file(Path(dirpath) / fn)

    # Plus extra_paths from .model-freshness.json
    for raw in repo_cfg.get("extra_paths") or ():
        if not isinstance(raw, str) or not raw.strip():
            continue
        p = repo_root / raw
        if p.is_file():
            add_file(p)
        elif p.is_dir():
            for f in _walk_dir_files(p, extra_skip_dirs=extra_skip):
                add_file(f)

    return targets


def git_added_lines(repo_root: Path, diff_base: str) -> dict[Path, set[int]]:
    """Return {resolved_file_path: {added_1_based_line_numbers}} for `git diff <diff_base>...HEAD`."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "diff", "--unified=0", "--no-color", f"{diff_base}...HEAD"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode != 0:
            # Fallback to direct diff when merge-base is unavailable (shallow clone)
            proc = subprocess.run(
                ["git", "-C", str(repo_root), "diff", "--unified=0", "--no-color", diff_base, "HEAD"],
                capture_output=True,
                text=True,
                timeout=15,
            )
        if proc.returncode != 0:
            return {}
    except (OSError, subprocess.SubprocessError):
        return {}

    added: dict[Path, set[int]] = {}
    cur_file: Path | None = None
    cur_line = 0
    for line in proc.stdout.splitlines():
        if line.startswith("+++ b/"):
            rel = line[6:].strip()
            cur_file = (repo_root / rel).resolve()
            added.setdefault(cur_file, set())
        elif line.startswith("+++ /dev/null"):
            cur_file = None
        elif line.startswith("@@ ") and cur_file is not None:
            m = re.search(r"\+(\d+)(?:,(\d+))?", line)
            if m:
                cur_line = int(m.group(1))
        elif cur_file is not None:
            if line.startswith("+") and not line.startswith("+++"):
                added[cur_file].add(cur_line)
                cur_line += 1
            elif not line.startswith("-") and not line.startswith("\\"):
                cur_line += 1
    return added


# ---------------------------------------------------------------------------
# Scanning files + structured harness configs
# ---------------------------------------------------------------------------

def _path_ignored(path_str: str, ignore_files: list[str]) -> bool:
    for pat in ignore_files:
        if pat and pat in path_str:
            return True
    return False


def scan_text_file(
    scope: str,
    path: Path,
    catalog: dict[str, Any],
    *,
    ignore_models: Iterable[str] = (),
    only_lines: set[int] | None = None,
) -> list[Finding]:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return []
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if not QUICK_KEYWORD_RE.search(text):
        return []
    is_code = path.suffix.lower() in CODE_EXTS
    findings: list[Finding] = []
    seen_on_line: set[tuple[int, str]] = set()
    lines: list[str] | None = None

    for m in MODEL_MENTION_RE.finditer(text):
        token = m.group(1).strip()
        res = check_model_string(token, catalog, ignore_models=ignore_models)
        if not res:
            continue
        lineno = text.count("\n", 0, m.start()) + 1
        if only_lines is not None and lineno not in only_lines:
            continue
        if lines is None:
            lines = text.splitlines()
        line = lines[lineno - 1] if 1 <= lineno <= len(lines) else ""
        if "model-freshness-ignore" in line:
            continue
        if is_code and HISTORY_LINE_RE.match(line):
            continue
        _, family, latest_id, reason = res
        dedup_key = (lineno, token.lower())
        if dedup_key in seen_on_line:
            continue
        seen_on_line.add(dedup_key)
        findings.append(
            Finding(
                scope=scope,
                path=str(path),
                line=lineno,
                matched=token,
                family=family,
                latest_id=latest_id,
                reason=reason,
                snippet=line.strip()[:120],
            )
        )
    return findings


def scan_harness_configs(
    catalog: dict[str, Any],
    *,
    home: Path | None = None,
    ignore_models: Iterable[str] = (),
    ignore_files: list[str] = (),
) -> list[Finding]:
    home = (home or Path.home()).resolve()
    findings: list[Finding] = []

    paseo_cfg = home / ".paseo" / "config.json"
    if paseo_cfg.is_file() and not _path_ignored(str(paseo_cfg), list(ignore_files)):
        try:
            raw_text = paseo_cfg.read_text(encoding="utf-8")
            data = json.loads(raw_text)
            lines = raw_text.splitlines()
            daemon = data.get("daemon") if isinstance(data, dict) else None
            if isinstance(daemon, dict):
                for prof in daemon.get("agentProfiles") or ():
                    if not isinstance(prof, dict):
                        continue
                    model = prof.get("model")
                    pname = prof.get("name") or prof.get("id") or "profile"
                    if isinstance(model, str):
                        res = check_model_string(model, catalog, ignore_models=ignore_models)
                        if res:
                            _, family, latest_id, reason = res
                            ln = next((i for i, l in enumerate(lines, 1) if f'"{model}"' in l), 1)
                            findings.append(
                                Finding(
                                    scope="config",
                                    path=str(paseo_cfg),
                                    line=ln,
                                    matched=model,
                                    family=family,
                                    latest_id=latest_id,
                                    reason=reason,
                                    snippet=f'Paseo profile "{pname}": model={model}',
                                )
                            )
                sys_prompt = daemon.get("appendSystemPrompt")
                if isinstance(sys_prompt, str):
                    for m in MODEL_MENTION_RE.finditer(sys_prompt):
                        tok = m.group(1).strip()
                        res = check_model_string(tok, catalog, ignore_models=ignore_models)
                        if res:
                            _, family, latest_id, reason = res
                            findings.append(
                                Finding(
                                    scope="session",
                                    path=str(paseo_cfg),
                                    line=1,
                                    matched=tok,
                                    family=family,
                                    latest_id=latest_id,
                                    reason=reason,
                                    snippet="Paseo daemon.appendSystemPrompt",
                                )
                            )
        except (OSError, ValueError):
            pass

    claude_cfg = home / ".claude" / "settings.json"
    if claude_cfg.is_file() and not _path_ignored(str(claude_cfg), list(ignore_files)):
        try:
            raw_text = claude_cfg.read_text(encoding="utf-8")
            data = json.loads(raw_text)
            model = data.get("model") if isinstance(data, dict) else None
            if isinstance(model, str):
                res = check_model_string(model, catalog, ignore_models=ignore_models)
                if res:
                    _, family, latest_id, reason = res
                    ln = next((i for i, l in enumerate(raw_text.splitlines(), 1) if '"model"' in l), 1)
                    findings.append(
                        Finding(
                            scope="config",
                            path=str(claude_cfg),
                            line=ln,
                            matched=model,
                            family=family,
                            latest_id=latest_id,
                            reason=reason,
                            snippet=f'Claude default model: "{model}"',
                        )
                    )
        except (OSError, ValueError):
            pass

    codex_cfg = home / ".codex" / "config.toml"
    if codex_cfg.is_file() and not _path_ignored(str(codex_cfg), list(ignore_files)):
        try:
            in_migrations = False
            for lineno, line in enumerate(codex_cfg.read_text(encoding="utf-8").splitlines(), start=1):
                stripped = line.strip()
                if stripped.startswith("["):
                    in_migrations = "migration" in stripped.lower()
                    continue
                if in_migrations or stripped.startswith("#"):
                    continue
                m = re.match(r'^model\s*=\s*"([^"]+)"', stripped)
                if m:
                    model = m.group(1)
                    res = check_model_string(model, catalog, ignore_models=ignore_models)
                    if res:
                        _, family, latest_id, reason = res
                        findings.append(
                            Finding(
                                scope="config",
                                path=str(codex_cfg),
                                line=lineno,
                                matched=model,
                                family=family,
                                latest_id=latest_id,
                                reason=reason,
                                snippet=stripped[:120],
                            )
                        )
        except OSError:
            pass

    return findings


def scan_workspace(
    workspace_paths: Iterable[str],
    *,
    cfg: dict[str, Any] | None = None,
    catalog: dict[str, Any] | None = None,
    home: Path | None = None,
    harness: str = "all",
    catalog_source: str = "auto",
    force_refresh: bool = False,
    allow_async_refresh: bool = False,
) -> tuple[list[Finding], dict[str, Any]]:
    cfg = cfg or load_config()
    if catalog is None:
        catalog = load_catalog(
            cfg,
            source=catalog_source,
            force_refresh=force_refresh,
            allow_async_refresh=allow_async_refresh,
        )
    if not catalog.get("latest"):
        return [], catalog

    ignore_models = [str(m) for m in (cfg.get("ignore_models") or ())]
    ignore_files = [str(f) for f in (cfg.get("ignore_files") or ())]

    findings: list[Finding] = []
    for scope, path in discover_targets(workspace_paths, cfg, home=home, harness=harness):
        if _path_ignored(str(path), ignore_files):
            continue
        findings.extend(scan_text_file(scope, path, catalog, ignore_models=ignore_models))

    findings.extend(
        scan_harness_configs(
            catalog,
            home=home,
            ignore_models=ignore_models,
            ignore_files=ignore_files,
        )
    )
    findings.sort(key=lambda f: (f.scope, f.path, f.line, f.matched))
    return findings, catalog


def scan_repo(
    repo_root: Path,
    *,
    explicit_paths: Iterable[str] = (),
    repo_config_path: str | None = None,
    diff_base: str | None = None,
    catalog: dict[str, Any] | None = None,
    catalog_source: str = "public",
    use_cache: bool = False,
) -> tuple[list[Finding], dict[str, Any]]:
    """Scan a single repository (CI mode), optionally restricted to added lines since `diff_base`."""
    repo_root = repo_root.resolve()
    repo_cfg = load_repo_config(repo_root, repo_config_path)
    if catalog is None:
        catalog = load_catalog(source=catalog_source, force_refresh=not use_cache, use_cache=use_cache)
    if not catalog.get("latest"):
        return [], catalog

    ignore_models = [str(m) for m in (repo_cfg.get("ignore_models") or ())]
    ignore_files = [str(f) for f in (repo_cfg.get("ignore_files") or ())]

    diff_lines_by_file: dict[Path, set[int]] | None = None
    if diff_base:
        diff_lines_by_file = git_added_lines(repo_root, diff_base)
        if not diff_lines_by_file:
            return [], catalog

    findings: list[Finding] = []
    for path in discover_repo_targets(repo_root, explicit_paths=explicit_paths, repo_cfg=repo_cfg):
        try:
            rel = str(path.resolve().relative_to(repo_root))
        except ValueError:
            rel = str(path)
        if _path_ignored(rel, ignore_files) or _path_ignored(str(path), ignore_files):
            continue
        only_lines = None
        if diff_lines_by_file is not None:
            only_lines = diff_lines_by_file.get(path.resolve())
            if not only_lines:
                continue
        file_findings = scan_text_file("repo", path, catalog, ignore_models=ignore_models, only_lines=only_lines)
        for f in file_findings:
            findings.append(
                Finding(
                    scope="repo",
                    path=rel,
                    line=f.line,
                    matched=f.matched,
                    family=f.family,
                    latest_id=f.latest_id,
                    reason=f.reason,
                    snippet=f.snippet,
                )
            )
    findings.sort(key=lambda f: (f.path, f.line, f.matched))
    return findings, catalog


# ---------------------------------------------------------------------------
# Fingerprinting, cooldown state, and human/CI formatting
# ---------------------------------------------------------------------------

def findings_fingerprint(findings: list[Finding]) -> str:
    h = hashlib.sha256()
    for f in findings:
        h.update(f"{f.path}|{f.matched.lower()}|{f.latest_id}\n".encode("utf-8"))
    return h.hexdigest()[:24]


def should_notify_user(scope_key: str, fp: str, cooldown_hours: float) -> bool:
    sp = state_path()
    state: dict[str, Any] = {}
    if sp.is_file():
        try:
            raw = json.loads(sp.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                state = raw
        except (OSError, ValueError):
            state = {}

    now = time.time()
    prev = state.get(scope_key)
    if isinstance(prev, dict) and prev.get("fingerprint") == fp:
        last_ts = float(prev.get("notified_at") or 0)
        if now - last_ts < cooldown_hours * 3600:
            return False

    state[scope_key] = {
        "fingerprint": fp,
        "notified_at": now,
        "notified_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
    }
    try:
        _write_json_atomic(sp, state)
    except OSError:
        pass
    return True


def _shorten_path(p: str) -> str:
    home = str(Path.home())
    return "~" + p[len(home):] if p.startswith(home + "/") else p


def format_compact_summary(findings: list[Finding], *, markdown_links: bool = False, max_items: int = 8) -> str:
    grouped: dict[str, list[tuple[int, str, str]]] = {}
    for f in findings:
        entries = grouped.setdefault(f.path, [])
        if not any(e[1].lower() == f.matched.lower() for e in entries):
            entries.append((f.line, f.matched, f.latest_id))

    lines = [f"Outdated model names detected ({len(grouped)} file(s)):"]
    shown = 0
    for path, items in grouped.items():
        if shown >= max_items:
            remaining = len(grouped) - shown
            lines.append(f"- ...and {remaining} more file(s) (run `model-freshness` for full list)")
            break
        first_line = items[0][0]
        pairs = ", ".join(f"`{old}` -> `{new}`" for _, old, new in items[:3])
        if len(items) > 3:
            pairs += f", +{len(items) - 3} more"
        short = _shorten_path(path)
        loc = f"[{short}:{first_line}]({path}:{first_line})" if markdown_links else f"{short}:{first_line}"
        lines.append(f"- {loc}: {pairs}")
        shown += 1
    lines.append("Run `model-freshness` to see all matches. Do not spawn subagents with these older model IDs.")
    return "\n".join(lines)


def format_model_only_reminder(findings: list[Finding]) -> str:
    replacements: dict[str, str] = {}
    for f in findings:
        replacements.setdefault(f.matched, f.latest_id)
    pairs = ", ".join(f"{old} -> {new}" for old, new in list(replacements.items())[:8])
    return (
        f"model-freshness note: some loaded prompts/skills still reference outdated model names ({pairs}). "
        "Use current model IDs or unversioned aliases (opus/sonnet/inherit) when spawning subagents."
    )


def format_markdown_report(findings: list[Finding], catalog: dict[str, Any]) -> str:
    sources = ", ".join(catalog.get("sources") or ["unknown"])
    if not findings:
        return f"### Model Freshness\n\nNo outdated model names found (catalog: {sources}).\n"
    lines = [
        f"### Outdated Model Names ({len(findings)} finding(s))",
        "",
        "| File | Line | Found | Latest |",
        "| --- | ---: | --- | --- |",
    ]
    for f in findings:
        lines.append(f"| `{f.path}` | {f.line} | `{f.matched}` | `{f.latest_id}` |")
    lines.append("")
    lines.append(
        f"Catalog sources: {sources} ({catalog.get('fetched_at_iso')}). "
        "Silence an intentional pin with `model-freshness-ignore` on that line or in `.model-freshness.json`."
    )
    return "\n".join(lines) + "\n"


def _emit_github_annotations(findings: list[Finding], severity: str) -> None:
    level = "error" if severity == "error" else "warning"
    for f in findings:
        msg = f"Outdated model `{f.matched}` (latest in {f.family}: `{f.latest_id}`). Add `model-freshness-ignore` to silence."
        print(f"::{level} file={f.path},line={f.line},title=Outdated model name::{msg}")


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="model-freshness",
        description="Check repository CI files or local prompts/skills/configs for outdated model names.",
    )
    parser.add_argument("--mode", choices=("local", "repo"), default="local", help="Scan mode: local state or single repo CI")
    parser.add_argument("--cwd", default=os.getcwd(), help="Workspace or repository root directory (default: cwd)")
    parser.add_argument("--paths", nargs="*", default=[], help="Repo mode: explicit files or directories to scan")
    parser.add_argument("--repo-config", default=None, help="Repo mode: path to .model-freshness.json")
    parser.add_argument("--diff-base", default=None, help="Repo mode: only flag lines added since this git ref")
    parser.add_argument(
        "--catalog-source",
        choices=("auto", "public", "local"),
        default=None,
        help="Model catalog source (default: public in repo mode, auto in local mode)",
    )
    parser.add_argument("--refresh", action="store_true", help="Force refresh model catalog before scanning")
    parser.add_argument("--refresh-only", action="store_true", help="Refresh cached catalog and exit")
    parser.add_argument("--catalog", action="store_true", help="Show latest discovered version per model family")
    parser.add_argument("--format", choices=("text", "json", "github", "markdown"), default="text", help="Output format")
    parser.add_argument("--json", action="store_true", help="Alias for --format json")
    parser.add_argument("--severity", choices=("warning", "error"), default="warning", help="GitHub annotation severity")
    parser.add_argument("--fail-on-findings", action="store_true", default=None, help="Exit 1 when findings exist (default true for text/json, false for github unless set)")
    parser.add_argument("--no-fail-on-findings", action="store_true", help="Exit 0 even when findings exist")
    parser.add_argument("--fail-open-network", action="store_true", help="Exit 0 with warning if live catalog cannot be fetched")
    parser.add_argument("--write-report", default=None, help="Write Markdown report to this file path")
    parser.add_argument("--reset-cooldown", action="store_true", help="Clear SessionStart notification cooldown state")
    args = parser.parse_args(argv)

    out_fmt = "json" if args.json else args.format
    cat_source = args.catalog_source or ("public" if args.mode == "repo" else "auto")
    cfg = load_config()

    if args.reset_cooldown:
        sp = state_path()
        if sp.is_file():
            sp.unlink()
        print("Cleared SessionStart cooldown state.")
        return 0

    if args.refresh_only:
        refresh_catalog(cfg, source=cat_source, write_cache=True)
        return 0

    if args.catalog:
        cat = load_catalog(
            cfg,
            source=cat_source,
            force_refresh=args.refresh or (cat_source == "public"),
            use_cache=(cat_source != "public"),
        )
        if out_fmt == "json":
            print(json.dumps(cat, indent=2, sort_keys=True))
            return 0
        print(f"Catalog updated: {cat.get('fetched_at_iso')} (sources: {', '.join(cat.get('sources') or ['none'])})")
        for fam, info in sorted((cat.get("latest") or {}).items()):
            ver = ".".join(str(x) for x in info["version"]).removesuffix(".0")
            print(f"  {fam:18s} latest={ver:6s} id={info['id']} ({info.get('provider')})")
        return 0

    if args.mode == "repo":
        findings, cat = scan_repo(
            Path(args.cwd),
            explicit_paths=args.paths,
            repo_config_path=args.repo_config,
            diff_base=args.diff_base,
            catalog_source=cat_source,
            use_cache=False,
        )
    else:
        findings, cat = scan_workspace(
            [args.cwd],
            cfg=cfg,
            catalog_source=cat_source,
            force_refresh=args.refresh,
        )

    if not cat.get("latest"):
        msg = f"model-freshness: could not load model catalog (source={cat_source})."
        if out_fmt == "github":
            print(f"::warning::{msg}")
        else:
            print(msg, file=sys.stderr)
        return 0 if args.fail_open_network else 2

    md_report = format_markdown_report(findings, cat)
    if args.write_report:
        Path(args.write_report).write_text(md_report, encoding="utf-8")

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if out_fmt == "github" and summary_file:
        try:
            with open(summary_file, "a", encoding="utf-8") as sf:
                sf.write(md_report)
        except OSError:
            pass

    if out_fmt == "json":
        print(
            json.dumps(
                {
                    "mode": args.mode,
                    "cwd": args.cwd,
                    "catalog_fetched_at": cat.get("fetched_at_iso"),
                    "sources": cat.get("sources"),
                    "count": len(findings),
                    "findings": [asdict(f) for f in findings],
                },
                indent=2,
            )
        )
    elif out_fmt == "markdown":
        print(md_report, end="")
    elif out_fmt == "github":
        _emit_github_annotations(findings, args.severity)
        if not findings:
            print(f"OK: no outdated model names found (catalog: {', '.join(cat.get('sources') or [])}).")
        else:
            print(f"Found {len(findings)} outdated model reference(s).")
    else:
        if not findings:
            print(f"OK: no outdated model names found (catalog: {', '.join(cat.get('sources') or ['none'])}).")
        else:
            print(f"Found {len(findings)} outdated model reference(s) (catalog: {cat.get('fetched_at_iso')}):\n")
            by_scope: dict[str, list[Finding]] = {}
            for f in findings:
                by_scope.setdefault(f.scope, []).append(f)
            for scope in ("repo", "session", "agent", "skill", "plugin", "config"):
                items = by_scope.get(scope)
                if not items:
                    continue
                print(f"[{scope}]")
                for f in items:
                    print(f"  {_shorten_path(f.path)}:{f.line}  {f.matched} -> {f.latest_id}")
                    print(f"    {f.snippet}")
                print()

    if args.no_fail_on_findings:
        return 0
    if args.fail_on_findings is True:
        return 1 if findings else 0
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
