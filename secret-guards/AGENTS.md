# secret-guards: Agent and Reference Guide

Read this file when wiring `guard-secret-scripts.py` or `guard-secret-lease.py` into Claude Code, Codex, or Antigravity, configuring JSON options, or auditing what commands are matched.

## Hooks overview

Both hooks use Python 3 standard library only (Python 3.9+) and read `<hook-name>.config.json` from their own resolved directory (following symlinks). No environment variable or CLI flag overrides the config path.

- **Missing config file:** falls back to built-in `DEFAULT_CONFIG`.
- **Invalid or unreadable config file:** fails closed and denies every inspected tool call until fixed.
- **Inspect resolved config:** run `python3 hooks/guard-secret-scripts.py --show-config` or `python3 hooks/guard-secret-lease.py --show-config` (exits `1` on config error).

## Harness registration

| Harness | Command (`guard-secret-lease.py`) | Command (`guard-secret-scripts.py`) |
| :--- | :--- | :--- |
| Claude Code / Codex | `python3 /path/to/hooks/guard-secret-lease.py` | `python3 /path/to/hooks/guard-secret-scripts.py claude` |
| Antigravity | `python3 /path/to/hooks/guard-secret-lease.py agy` | `python3 /path/to/hooks/guard-secret-scripts.py agy` |

Decision mapping:

- Claude Code / Codex: returns `hookSpecificOutput.permissionDecision` (`deny` or `ask`), or exits silently to allow.
- Antigravity: returns `{"decision": "deny" | "force_ask" | "allow", "reason": "..."}`.

## Built-in secret manager coverage

| Secret manager | CLI commands matched |
| :--- | :--- |
| Google Cloud Secret Manager | `gcloud` (`secrets versions access`, including `alpha`/`beta` and global flags) |
| AWS Secrets Manager | `aws` (`secretsmanager get-secret-value`, `batch-get-secret-value`) |
| AWS SSM Parameter Store | `aws` (`ssm get-parameter`, `get-parameters`, `get-parameters-by-path`) |
| Azure Key Vault | `az` (`keyvault secret show`, `show-deleted`, `download`, `backup`) |
| HashiCorp Vault / OpenBao | `vault`, `bao` (`kv get`, `read`, `unwrap`) |
| 1Password | `op` (`read`, `item get`, `document get`, `inject`, `run`, `environment`) |
| Doppler | `doppler` (`secrets get`, `download`, `substitute`, `run`, bare `secrets` without `--only-names`) |
| macOS Keychain | `security` (`find-generic-password`, `find-internet-password`, `dump-keychain -d`) |

Behavioral nuances:

- **AWS SSM:** `guard-secret-scripts.py` requires `--with-decryption` so plaintext config parameters are not gated; `guard-secret-lease.py` denies reads of leased SSM parameters with or without `--with-decryption`, including `get-parameters-by-path` over a parent path.
- **Bulk dumps in `guard-secret-lease.py`:** denies `aws secretsmanager batch-get-secret-value --filters`, `security dump-keychain -d`, `doppler secrets download`/`substitute`/bare `secrets`, `doppler run --project <profiled>`, and `op run`/`inject` when a local `--env-file` or `-i` template references a leased `op://` item.
- **Case and ARN matching:** Azure and 1Password identifiers match case-insensitively; AWS Secrets Manager matches both full ARN and short name (`-AbCdEf` suffix); AWS SSM matches both `/path` and `:parameter/path` ARNs; Vault matches `path`, `<mount>/<path>`, and `<mount>/data/<path>`.
- **Quoted heredocs and backslash continuations:** backslash-newline continuations are collapsed before matching; quoted heredoc bodies are skipped so commit messages mentioning commands are allowed.

## Config files

- `hooks/guard-secret-scripts.config.json` (template: `hooks/guard-secret-scripts.config.example.json`):
  - `sanctioned_dirs`: list of folder paths or `{"path": "...", "note": "..."}` objects where secret-fetching scripts may be written (defaults: `~/.local/share/secret-scripts` and `/tmp/claude-secrets`).
  - `extra_fetch_patterns`: list of `{"label": "...", "regex": "..."}` entries appended to the built-in patterns.
- `hooks/guard-secret-lease.config.json` (template: `hooks/guard-secret-lease.config.example.json`):
  - `profiles_path`: path to `secret-lease`'s `profiles.json`.
  - `protected_paths`: list of paths agents may read but not modify (the hook, its config, and `profiles_path` are always protected).
  - `protected_token_paths`: list of `{"path": "...", "profile": "...", "label": "..."}` objects that agents may not read at all.
  - `fallback_secrets`: `{"secret_id": "profile_name"}` map enforced even if `profiles.json` is unreadable.

## Running tests

Run from a human terminal (`test_guard_secret_scripts.py` contains literal secret-fetch strings that trigger the live hook under an agent):

```bash
python3 -B hooks/test_guard_secret_lease.py
python3 -B hooks/test_guard_secret_scripts.py
python3 -B hooks/test_guard_secret_scripts_config.py
```
