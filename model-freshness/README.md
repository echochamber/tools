# Model freshness check (CI + local hooks)

Use this tool to catch outdated versioned model names (for example `claude-opus-5-5`, `gpt-5.6-sol`, `gemini-3-flash-preview`, `grok-4.6`) across both GitHub repositories (via CI) and your local unmanaged prompts, skills, configs, and runtime subagent calls. To inspect or change the locked safety guard hooks, see [hook-links](../hook-links/README.md) instead.

## Two parts, one zero-dependency engine

Everything runs on one Python 3.9+ standard-library file (`model_freshness.py`).

### Part 1: GitHub Actions CI (vendorable across repos)

- **Live unauthenticated catalog (`--catalog-source public`):** Fetches `https://openrouter.ai/api/v1/models` (primary) and `https://models.dev/api.json` (secondary) with zero API keys, resolves the latest version per family (using creation timestamps so non-monotonic oddball builds such as `grok-4.20` do not outrank newer releases such as `grok-4.7`), and fails open on network errors when `--fail-open-network` is passed.
- **Full scheduled sweep (`mode: full`):** Scans repo prompt/agent/skill locations (`CLAUDE.md`, `AGENTS.md`, `GEMINI.md`, `.claude/`, `.agents/`, `.gemini/`, `.codex/`, `skills/`, plus nested `AGENTS.md`/`CLAUDE.md` and `.model-freshness.json` overrides). Designed for a weekly or daily cron workflow that updates one deduplicated tracking issue so a new model release never breaks unrelated PRs.
- **PR diff check (`mode: pr-diff`):** Uses `git diff <base>...HEAD` to flag only newly added lines in changed prompt/skill/agent files as non-blocking `::warning` annotations.
- **Vendoring:**
  - Personal/public repos can call `echochamber/tools/model-freshness/action@main` directly or copy `model_freshness.py` + `action/action.yml` (see [examples/model-freshness.yml](examples/model-freshness.yml)).
  - Mana Pool repos consume the vendored copy in `manapoolinc/ciutils` (`dev/ci/actions/check-model-freshness`) synced via `bash dev/ci/vendor/sync.sh`.

### Part 2: Local unmanaged state (`SessionStart` + subagent `PreToolUse`)

- **Local catalog (`--catalog-source auto`):** Uses Paseo's live provider catalogs (`paseo provider models`) and `~/.codex/models_cache.json` (cached 6 hours in `~/.cache/model-freshness/catalog.json`, refreshed asynchronously when stale), falling back to OpenRouter/models.dev if Paseo is unavailable.
- **`SessionStart` hook (Claude Code and Antigravity):** Scans session-loaded prompts/rules, user-maintained global skills/agents, owned plugins (`manapoolinc/*`, `echochamber/*`, and local plugins `migrated-settings`, `gmail-work-readonly`), active model pins in `~/.paseo/config.json`, `~/.claude/settings.json`, and `~/.codex/config.toml`, plus any `extra_scan_paths` for unmanaged local scripts. Built-ins, Paseo-managed skills (`.paseo-managed-files.json`), `.skill-lock.json` third-party skills, and third-party plugins are skipped. User-facing notices deduplicate with a 24-hour per-workspace fingerprint cooldown; during cooldown, only a 1-line model reminder is injected.
- **`PreToolUse` subagent guard (Claude Code and Antigravity):** Intercepts `Agent`, `Task`, `mcp__paseo__create_agent`, `invoke_subagent`, and `call_mcp_tool` (`paseo:create_agent`). Prompts (`ask`) whenever an explicit outdated model ID is requested; aliases (`opus`, `sonnet`, `inherit`, `flash`, `pro`) and current models pass silently. Fails open on any error.

## Commands

```bash
# Local state (default)
model-freshness                                           # scan local skills, prompts, configs, cwd
model-freshness --refresh                                 # force live catalog refresh
model-freshness --catalog                                 # show latest version per family
model-freshness --reset-cooldown                          # clear SessionStart 24h cooldown

# Repo / CI mode
model-freshness --mode repo --cwd /path/to/repo           # full repo scan using public catalog
model-freshness --mode repo --diff-base origin/dev        # PR diff-only scan
model-freshness --mode repo --format github --fail-open-network
```

## Repo config (`.model-freshness.json`)

```json
{
  "extra_paths": ["scripts/prompts"],
  "ignore_files": ["docs/archive/"],
  "ignore_models": ["gemini-2.5-flash-lite"],
  "skip_dirs": ["vendor"]
}
```

Silence any single line with a comment containing `model-freshness-ignore`.

## Live local files and registrations

| Purpose | Path |
| --- | --- |
| Canonical scanner & CLI | `/Users/jschein/Code/jschein-reusables/toolbox/hooks/model-freshness/model_freshness.py` |
| Composite GitHub Action | `/Users/jschein/Code/jschein-reusables/toolbox/hooks/model-freshness/action/action.yml` |
| Hook adapter | `/Users/jschein/Code/jschein-reusables/toolbox/hooks/model-freshness/hook.py` |
| CLI symlink | `~/.local/bin/model-freshness` |
| Local config | `/Users/jschein/Code/jschein-reusables/toolbox/hooks/model-freshness/config.json` |
| Catalog cache | `~/.cache/model-freshness/catalog.json` |
| Cooldown state | `~/.local/state/model-freshness/notified.json` |
| Claude Code hooks | `~/.claude/settings.json` (`SessionStart`, `PreToolUse`) |
| Antigravity hooks | `~/.gemini/config/hooks.json` (`model-freshness`) |

## Publishing and tests

```bash
python3 -B ~/Code/jschein-reusables/toolbox/hooks/model-freshness/test_model_freshness.py -v
publish-tool --dry-run model-freshness
```
