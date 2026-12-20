# Secret Guard Hooks (`secret-guards`)

## When you need this page

Use these `PreToolUse` hooks when you run coding agents (Claude Code, Codex, or Antigravity) on a machine that has access to secret managers or local tokens, and you want agents stopped from quietly fetching raw secrets or working around `secret-lease`.

- **Need the timed local HTTP credential proxy itself:** see [secret-lease](../secret-lease/README.md).
- **Need defense against an adversarial or untrusted agent:** these hooks are guardrails for well-meaning agents, not a security boundary. Real enforcement belongs in IAM and OS-level credential isolation.

## What is included

| Hook | Purpose | Config file (beside hook) |
| :--- | :--- | :--- |
| `hooks/guard-secret-scripts.py` | Blocks writing secret-fetching code outside sanctioned folders; requires interactive approval (`ask` / `force_ask`) before running inline secret fetches or scripts containing them | `guard-secret-scripts.config.json` |
| `hooks/guard-secret-lease.py` | Blocks agents from running `secret-lease start`/`stop`, fetching leased Secret Manager tokens directly, reading protected local token folders, or editing `secret-lease` files | `guard-secret-lease.config.json` |

Both hooks use Python 3 standard library only (Python 3.9+), with zero external dependencies.

## Setup

1. Copy the `hooks/` folder to a fixed location on your machine.
2. Copy each `*.config.example.json` beside its hook:
   - `hooks/guard-secret-scripts.config.example.json` -> `hooks/guard-secret-scripts.config.json`
   - `hooks/guard-secret-lease.config.example.json` -> `hooks/guard-secret-lease.config.json`
3. Verify what each hook resolved:

```bash
python3 hooks/guard-secret-scripts.py --show-config
python3 hooks/guard-secret-lease.py --show-config
```

4. Register both hooks as `PreToolUse` hooks in your harness configuration:
   - **Claude Code / Codex:** run `python3 /path/to/hooks/guard-secret-lease.py` and `python3 /path/to/hooks/guard-secret-scripts.py claude`.
   - **Antigravity:** run `python3 /path/to/hooks/guard-secret-lease.py agy` and `python3 /path/to/hooks/guard-secret-scripts.py agy`.
5. Prevent agents from modifying the hooks or their configs. On macOS, lock the `hooks/` directory with `chflags -R uchg /path/to/hooks` and add an `Edit`/`Write` deny rule in your harness settings.

## Config behavior

Each hook reads `<hook-name>.config.json` from its own resolved directory (following symlinks). There is no environment variable or flag override so an agent cannot repoint a guard at another config.

- **Missing config file:** the hook falls back to its built-in `DEFAULT_CONFIG`.
- **Present but invalid config file:** the hook fails closed and denies every tool call it inspects until the config is fixed.

## Tests

```bash
python3 -B hooks/test_guard_secret_lease.py
python3 -B hooks/test_guard_secret_scripts.py
python3 -B hooks/test_guard_secret_scripts_config.py
```
