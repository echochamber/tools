# secret-lease: Agent and Reference Guide

Read this file for profile schemas, active lease commands, guard hook wiring, and the security model. For an overview, see [README.md](README.md).

## Agent usage rules

- Never run `secret-lease start`, `secret-lease stop`, or `secret-lease _serve`. Those commands are human-only and refused when agent environment variables (`CLAUDECODE`, `CODEX_THREAD_ID`, `PASEO_AGENT_ID`, `ANTIGRAVITY_AGENT`, `GEMINI_CLI`, etc.) are set.
- Never fetch a profiled secret directly from its secret manager when a lease is inactive, expired, or read-only. Stop and ask the configured `operator` to run `secret-lease start <profile> --ttl 2h` (add `--rw` for writes).
- Allowed agent commands: `secret-lease profiles`, `secret-lease status`, `secret-lease req <profile> <METHOD> <PATH>`, `secret-lease run <profile> -- <args...>`, and importing `LeaseClient` from `secret_lease_client.py` or `secret_lease_client.ts`.

## Calling an active lease

HTTP profiles:

```zsh
secret-lease status
secret-lease req example-discord-bot GET /api/v10/users/@me
secret-lease req example-discord-bot POST /api/v10/channels/<id>/messages --json '{"content":"hello"}'
```

Wrapper profiles (such as Postgres):

```zsh
secret-lease run example-postgres-staging -- --sql "SELECT now()"
secret-lease run example-postgres-prod -- --json --sql "SELECT id, email FROM users LIMIT 5"
```

Python (`secret_lease_client.py`):

```python
import sys
sys.path.insert(0, "/path/to/secret-lease")
from secret_lease_client import LeaseClient

api = LeaseClient("example-discord-bot")
me = api.get("/api/v10/users/@me").json()

pg = LeaseClient("example-postgres-prod")
res = pg.run(["--json", "--sql", "SELECT now()"])
```

TypeScript / Node (`secret_lease_client.ts`, zero external dependencies):

```ts
import { LeaseClient } from "./secret_lease_client.ts";

const api = new LeaseClient("example-discord-bot");
const me = (await api.get("/api/v10/users/@me")).json();

const pg = new LeaseClient("example-postgres-prod");
const rows = (await pg.run(["--json", "--sql", "SELECT now()"])).stdoutJson();
```

Runtime state files live in `~/.local/state/secret-lease/<profile>.json` (`0600`). Audit records append to `~/.local/state/secret-lease/audit.jsonl` (`0600`) with secrets scrubbed.

## `profiles.json` schema

`secret-lease` loads `profiles.json` beside the resolved script if present, otherwise `~/.config/secret-lease/profiles.json` (using `pwd.getpwuid(os.getuid()).pw_dir`, never the `HOME` environment variable).

Top-level keys:

- `version`: schema version (`1`).
- `operator`: human name shown in "ask <operator> to run ..." errors (defaults to `the user`).
- `binaries`: map of CLI name (`gcloud`, `aws`, `az`, `vault`, `bao`, `op`, `doppler`, `security`) to an absolute binary path. Relative paths and `PATH` lookups are rejected.
- `gcloud_bin`: legacy alias for `binaries.gcloud`.
- `provider_defaults`: optional per-provider default `secret` context keys (for example `{"gcp": {"config": "work"}}`) filled in when a profile omits them. Secret identifiers (`name`, `secret_id`, `path`, `reference`, `service`, `server`) are rejected here.
- `profiles`: map of profile name to profile object. Optional when profiles are supplied via `profiles.d/*.json`.

Drop-in profile packs (`profiles.d/*.json`):

- Place team or shared profile files in `profiles.d/*.json` next to `profiles.json` (sorted by filename).
- Drop-in files may only declare `version` and `profiles` (`binaries`, `operator`, and `provider_defaults` are rejected so shared packs cannot override local binary pins).
- Profiles in base `profiles.json` win on name collisions; duplicate names across `profiles.d/*.json` fail closed. `guard-secret-lease.py` protects `profiles.d/` and guards all secrets, wrappers, and fetch hooks declared there.

Common per-profile keys:

- `secret`: backend object (`provider` plus backend keys below). Unknown keys inside `secret` are rejected. Legacy flat `gcp_config`, `gcp_project`, and `gcp_secret` keys remain supported.
- `default_ttl`, `max_ttl`: duration strings such as `30m`, `2h`, `4h` (defaults `2h` and `4h`).
- `description`: summary printed by `secret-lease profiles`.

HTTP profile keys (mutually exclusive with `wrapper`):

- `upstream`: single origin URL (`https://...`) that requests forward to.
- `allowed_path_prefixes`: list of allowed path prefixes (defaults to `["/"]`).
- `auth_header`: injected header name (defaults to `Authorization`).
- `auth_value_template`: header value template with `{secret}` placeholder (defaults to `{secret}`).
- `kind`: set to `discord` to enable `--guild <id>` write scoping.

Wrapper profile keys (mutually exclusive with `upstream`):

- `kind`: `"wrapper"`.
- `wrapper`: executable path (absolute, or relative inside the `secret-lease` folder such as `wrappers/postgres.py`).
- `secret_delivery`: `"env"` (default) or `"stdin"`. Secrets are never passed in `argv`.
- `secret_env`: environment variable name used when `secret_delivery` is `"env"` (default `"SECRET_LEASE_SECRET"`; dangerous loader/shell vars like `PATH`, `LD_PRELOAD`, `DYLD_*`, `PYTHON*` are rejected).
- `wrapper_config`: optional JSON object passed to the wrapper via `SECRET_LEASE_CONFIG_JSON`.
- `timeout_seconds`: per-call timeout (`1`..`300`, default `60`).

See [wrappers/README.md](wrappers/README.md) for the wrapper contract and [wrappers/postgres.py](wrappers/postgres.py) for the Postgres connector.

Fetch-hook extension keys (optional on HTTP or wrapper profiles):

- `fetch_hook`: executable path (absolute, or relative inside the `secret-lease` folder such as `extensions/gcp_pam_audit.py`). Runs `before` and `after` secret acquisition without ever seeing the secret value.
- `fetch_hook_config`: opaque JSON object forwarded to the hook.
- `fetch_hook_timeout_seconds`: per-phase timeout (`1`..`120`, default `30`).

See [extensions/README.md](extensions/README.md) for the fetch-hook contract. See [extensions/gcp_pam_audit.py](extensions/gcp_pam_audit.py) for GCP audit attribution and PAM grants.

## Secret manager backends

| Provider (`secret.provider`) | Binary key (`binaries.<key>`) | Required `secret` keys | Optional `secret` keys |
| :--- | :--- | :--- | :--- |
| `gcp` | `gcloud` (or `gcloud_bin`) | `project`, `name` | `config`, `version`, `json_key` |
| `aws-secretsmanager` | `aws` | `secret_id` | `profile`, `region`, `version_stage`, `version_id`, `json_key` |
| `aws-ssm` | `aws` | `name` | `profile`, `region`, `json_key` |
| `azure-keyvault` | `az` | `vault`, `name` | `subscription`, `version`, `json_key` |
| `vault` | `vault` (or `bao`) | `path`, `field` | `addr`, `mount`, `engine`, `namespace`, `version`, `ca_cert`, `json_key` |
| `1password` | `op` | `reference` (`op://...`) | `account`, `json_key` |
| `doppler` | `doppler` | `project`, `config`, `name` | `scope`, `json_key` |
| `keychain` | `security` (defaults to `/usr/bin/security`) | `service` (or `server` for `kind: "internet"`) | `kind`, `account`, `keychain`, `json_key` |

## PreToolUse guard hooks (`hooks/`)

Both hooks use Python 3 standard library only (Python 3.9+). Each reads `<hook-name>.config.json` beside the resolved script, with no env or CLI override. Missing config falls back to `DEFAULT_CONFIG`; invalid config fails closed and denies checked calls until fixed.

| Harness | Command (`guard-secret-lease.py`) | Command (`guard-secret-scripts.py`) |
| :--- | :--- | :--- |
| Claude Code / Codex | `python3 /path/to/hooks/guard-secret-lease.py` | `python3 /path/to/hooks/guard-secret-scripts.py claude` |
| Antigravity | `python3 /path/to/hooks/guard-secret-lease.py agy` | `python3 /path/to/hooks/guard-secret-scripts.py agy` |

- `hooks/guard-secret-lease.config.json`: `profiles_path`, `protected_paths` (configured `wrapper`, `fetch_hook`, and `profiles.d/` paths are added automatically), `protected_token_paths`, `fallback_secrets`.
- `hooks/guard-secret-scripts.config.json`: `sanctioned_dirs` (defaults: `~/.local/share/secret-scripts` and `~/.cache/secret-scripts`) and `extra_fetch_patterns`. Writes or runs fail if an existing directory is not owned by the current UID or is group/world-writable.
- Inspect resolved hook config: `python3 hooks/guard-secret-lease.py --show-config` and `python3 hooks/guard-secret-scripts.py --show-config`.

## Security model and limits

- **Process isolation:** `secret-lease` runs under Apple-signed `/usr/bin/python3 -I` (blocking same-user `lldb` attach under SIP) and pipes secrets to `_serve` over stdin.
- **Expiry:** checks monotonic and wall-clock `expires_at` on each request and every 30 seconds, so laptop sleep cannot extend a lease. `status`, `start`, and `req` prune expired state files and stop expired daemon PIDs.
- **Allowlisted fetch and wrapper environment:** subprocesses run with minimal allowlisted environments (`SHELLOPTS`, `PS4`, `BASH_ENV`, `BASH_FUNC_*`, proxy, and endpoint-override variables are dropped; `OP_CACHE=false`, `VAULT_DISABLE_REDIRECTS=true`, `BAO_DISABLE_REDIRECTS=true`, `AWS_PAGER=""` are enforced).
- **Proxy defenses:** enforces exact `Host: 127.0.0.1:<port>` and `X-Secret-Lease`, rejects browser headers (`Origin`, `Referer`, `Sec-Fetch-*`), blocks path traversal (`..`, `%2e`, `%2f`), and disables `3xx` redirects.
- **Isolation and scrubbing:** isolates HTTP profiles (`req`) from wrapper profiles (`run`). Scrubs raw, URL-encoded, and base64 secret variants from outputs, headers, errors, and audit logs.
- **Trust boundary:** best-effort guardrail for non-malicious agents. Real enforcement against untrusted code belongs in IAM policies, read-only database roles, and OS isolation.

## Running tests

Run from a human terminal (`hooks/test_guard_secret_scripts.py` contains literal secret-fetch strings that trigger the live hook under an agent):

```zsh
/usr/bin/python3 -B test_secret_lease.py
node --test test_secret_lease_client.ts
python3 -B extensions/test_gcp_pam_audit.py
python3 -B wrappers/test_postgres_wrapper.py
python3 -B hooks/test_guard_secret_lease.py
python3 -B hooks/test_guard_secret_scripts.py
python3 -B hooks/test_guard_secret_scripts_config.py
```
