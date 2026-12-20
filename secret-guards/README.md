# Secret Guard Hooks (`secret-guards`)

## When you need this page

Use these `PreToolUse` hooks when coding agents (Claude Code, Codex, or Antigravity) run on a machine with secret manager access. They stop agents from quietly fetching raw secrets or working around `secret-lease`.

- **Need the timed local HTTP credential proxy itself:** see [secret-lease](../secret-lease/README.md).
- **Need defense against an adversarial or untrusted agent:** these hooks are guardrails for well-meaning agents, not a security boundary. Real enforcement belongs in IAM and OS-level credential isolation.

## What is included

| Hook | Purpose | Config file (beside hook) |
| :--- | :--- | :--- |
| `hooks/guard-secret-scripts.py` | Blocks writing secret-fetching code outside sanctioned folders; requires interactive approval (`ask` / `force_ask`) before running inline secret fetches or scripts containing them | `guard-secret-scripts.config.json` |
| `hooks/guard-secret-lease.py` | Blocks agents from running `secret-lease start`/`stop`, fetching leased secrets directly (or bulk-dumping them) from any supported secret manager, reading protected local token folders, or editing `secret-lease` files | `guard-secret-lease.config.json` |

Both hooks use Python 3 standard library only (Python 3.9+), with zero external dependencies.

## Built-in secret manager coverage

Both hooks cover these secret manager CLIs out of the box (`guard-secret-scripts.py` also accepts `extra_fetch_patterns`):

| Secret manager | CLI covered |
| :--- | :--- |
| Google Cloud Secret Manager | `gcloud` (`secrets versions access`, including `alpha`/`beta`) |
| AWS Secrets Manager | `aws` (`secretsmanager get-secret-value`, `batch-get-secret-value`) |
| AWS SSM Parameter Store | `aws` (`ssm get-parameter`, `get-parameters`, `get-parameters-by-path`) |
| Azure Key Vault | `az` (`keyvault secret show`, `show-deleted`, `download`, `backup`) |
| HashiCorp Vault / OpenBao | `vault`, `bao` (`kv get`, `read`, `unwrap`) |
| 1Password | `op` (`read`, `item get`, `document get`, `inject`, `run`, `environment`) |
| Doppler | `doppler` (`secrets get`, `download`, `substitute`, `run`, bare `secrets` without `--only-names`) |
| macOS Keychain | `security` (`find-generic-password`, `find-internet-password`, `dump-keychain -d`) |

*Note: For AWS SSM, `guard-secret-scripts.py` gates reads with `--with-decryption` so plaintext config stays open. `guard-secret-lease.py` denies reads of leased SSM parameters either way.*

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
5. Prevent agents from modifying the hooks or their configs. On macOS, lock `hooks/` with `chflags -R uchg /path/to/hooks` and add an `Edit`/`Write` deny rule.

## Config behavior

Each hook reads `<hook-name>.config.json` from its own resolved directory (following symlinks). No environment variable or flag overrides that path, so an agent cannot repoint a guard at another config.

- **Missing config file:** the hook falls back to its built-in `DEFAULT_CONFIG`.
- **Present but invalid config file:** the hook fails closed. Every checked tool call is denied until the config file is fixed.

## Tests

Run these from a human terminal. `test_guard_secret_scripts.py` holds literal fetch strings that trigger the live hook under an agent:

```bash
python3 -B hooks/test_guard_secret_lease.py
python3 -B hooks/test_guard_secret_scripts.py
python3 -B hooks/test_guard_secret_scripts_config.py
```
