# Timed Local API Credential Leases (`secret-lease`)

## When you need this page

Use `secret-lease` when a coding agent calls an HTTP API using a token from a secret manager. The agent gets proxy access without reading the token or prompting on every call.

- **Need cloud CLI credentials (GCP, AWS):** this tool only fronts HTTP APIs. Use short-lived cloud credentials instead.
- **Need non-HTTP secrets (database passwords, SSH keys):** use a per-command approval gate such as [guard-secret-scripts.py](../secret-guards/README.md).

## How it works

1. **You mint a lease in your terminal:** `secret-lease start <profile> --ttl 2h` fetches the token once from the configured secret manager. It pipes the token over stdin into a `/usr/bin/python3 -I` proxy on `127.0.0.1:<port>`, then exits.
2. **Agents call the proxy, never the secret manager:** agents use `secret-lease req ...` or [secret_lease_client.py](secret_lease_client.py). The proxy injects the auth header and forwards only to the pinned upstream host and path prefixes. The proxy scrubs the secret from responses, errors, and logs, and rejects writes without `--rw`.
3. **A companion hook blocks bypasses:** [guard-secret-lease.py](../secret-guards/hooks/guard-secret-lease.py) blocks `secret-lease start`/`stop`, edits to tool files, and direct fetches of leased secrets. The hook also blocks bulk secret dumps and reads of local token folders you list in its config.

## Supported secret managers

| Provider (`secret.provider`) | CLI binary key (`binaries.<key>`) | Required `secret` keys | Optional `secret` keys |
| :--- | :--- | :--- | :--- |
| `gcp` | `gcloud` (or top-level `gcloud_bin`) | `project`, `name` | `config`, `version`, `json_key` |
| `aws-secretsmanager` | `aws` | `secret_id` | `profile`, `region`, `version_stage`, `version_id`, `json_key` |
| `aws-ssm` | `aws` | `name` | `profile`, `region`, `json_key` |
| `azure-keyvault` | `az` | `vault`, `name` | `subscription`, `version`, `json_key` |
| `vault` | `vault` (or `bao`) | `path`, `field` | `addr`, `mount`, `engine`, `namespace`, `version`, `ca_cert`, `json_key` |
| `1password` | `op` | `reference` (`op://...`) | `account`, `json_key` |
| `doppler` | `doppler` | `project`, `config`, `name` | `scope`, `json_key` |
| `keychain` | `security` (defaults to `/usr/bin/security`) | `service` (or `server` for `kind: "internet"`) | `kind`, `account`, `keychain`, `json_key` |

*Notes: Legacy flat `gcp_config`, `gcp_project`, and `gcp_secret` keys still work. `version` is a string for `gcp` and `azure-keyvault`, and a positive integer for `vault`. For `vault`, `binaries.vault` wins over `binaries.bao`; set `addr` to pin the server, and set `engine: "raw"` for non-KV engines. `json_key` extracts a top-level or dot-separated key from JSON secret values. Unknown keys inside `secret` are rejected.*

## Setup

1. Copy [profiles.example.json](profiles.example.json) to `profiles.json` beside `secret-lease`, or to `~/.config/secret-lease/profiles.json`, and edit it. A `profiles.json` beside the script wins.
2. Put `secret-lease` on your `PATH` (a symlink works; the script resolves it).
3. Register [guard-secret-lease.py](../secret-guards/README.md) as a `PreToolUse` hook in each agent harness. Place `guard-secret-lease.config.json` beside the hook with `profiles_path` pointing at your `profiles.json`.
4. Stop agents from editing the tool, its config, and the hook. On macOS, run `chflags -R uchg <folder>`.

No environment variable changes where `profiles.json` is loaded from (`HOME` is read from `pwd`, not the environment). Keeping the config path fixed stops a prepared shell from pointing `start` at another upstream.

### `profiles.json`

| Key | Meaning |
| :--- | :--- |
| `operator` | Name used in "ask <operator> to run ..." messages. Defaults to `the user` |
| `binaries` | Map of CLI name (`gcloud`, `aws`, `az`, `vault`, `op`, `doppler`, `security`) to absolute binary path to trust |
| `gcloud_bin` | Legacy alias for `binaries.gcloud` |
| `profiles.<name>.secret` | Secret backend spec (`provider` plus backend keys from the table above) |
| `profiles.<name>.upstream` | The one origin requests are forwarded to |
| `profiles.<name>.allowed_path_prefixes` | Paths agents may call. Defaults to `/` |
| `profiles.<name>.auth_header` | Header to inject. Defaults to `Authorization` |
| `profiles.<name>.auth_value_template` | Header value, with `{secret}` replaced. Defaults to `{secret}` |
| `profiles.<name>.default_ttl`, `max_ttl` | Lease length when `--ttl` is omitted, and its ceiling. Default `2h` and `4h` |
| `profiles.<name>.kind` | Set to `discord` to allow `--guild` write scoping |
| `profiles.<name>.description` | Shown by `secret-lease profiles` |

## Commands

Human-only (refused inside agent sessions and blocked by the hook):

```zsh
secret-lease start example-gcp-bot --ttl 2h                    # read-only default (GET/HEAD)
secret-lease start example-gcp-bot --rw --ttl 30m              # allow POST/PUT/PATCH/DELETE
secret-lease start example-gcp-bot --rw --guild <id> --ttl 30m # scope Discord writes to one server
secret-lease start example-gcp-bot --session <id> --ttl 2h     # restrict lease use to one agent/session ID
secret-lease stop example-gcp-bot                              # revoke immediately
secret-lease stop --all
```

Agent-callable:

```zsh
secret-lease profiles
secret-lease status
secret-lease req example-gcp-bot GET /api/v10/users/@me
secret-lease req example-gcp-bot POST /api/v10/channels/<id>/messages --json '{"content":"hello"}'
```

Python scripts making many calls can import [secret_lease_client.py](secret_lease_client.py) directly:

```python
import sys
sys.path.insert(0, "/path/to/secret-lease")
from secret_lease_client import LeaseClient

api = LeaseClient("example-gcp-bot")
me = api.get("/api/v10/users/@me").json()
```

## Security model

- **No env, argv, or disk secret:** `start` pipes the token to `_serve` over stdin. On macOS, `/usr/bin/python3 -I` blocks same-user `lldb` attachment under SIP while `DevToolsSecurity` is off.
- **Pinned binaries and allowlisted fetch env:** every path in `binaries` must be absolute (never resolved via `PATH`). Fetch subprocesses run from `cwd="/"` with a minimal allowlisted environment and `HOME` from `pwd`. That environment drops shell-launcher, proxy, and endpoint overrides, and disables `op` caching (`--cache=false`) and Vault/OpenBao redirects.
- **Auth-flow caveats:** because `PATH` is fixed to `/usr/bin:/bin:/usr/sbin:/sbin`, AWS `credential_process` helpers need absolute paths in `~/.aws/config`. 1Password Connect (`OP_CONNECT_*`) is not passed through.
- **CSRF, DNS rebinding, and redirect guards:** the proxy requires `Host: 127.0.0.1:<port>` and the `X-Secret-Lease` handle from `~/.local/state/secret-lease/<profile>.json` (`0600`). The proxy rejects browser headers (`Origin`, `Referer`, `Sec-Fetch-*`) and path traversal (`..`, `%2e`, `%2f`), and never follows `3xx` redirects.
- **Audit log:** `~/.local/state/secret-lease/audit.jsonl` (`0600`) logs timestamp, profile, mode, method, path, status, and bytes with secrets scrubbed.
- **Limits:** any process running as you can read the lease handle unless you pass `--session`. `start` and `stop` refuse to run when agent env vars (`CLAUDECODE`, `CODEX_THREAD_ID`, `PASEO_AGENT_ID`, `ANTIGRAVITY_AGENT`, etc.) are set. An agent that strips env vars or reads CLI auth caches (`~/.vault-token`, `~/.azure/msal_token_cache.json`, `~/.doppler/.doppler.yaml`, `~/.aws/credentials`) can bypass local guards. Real enforcement against untrusted code lives in IAM.

## Tests

```zsh
/usr/bin/python3 -B test_secret_lease.py
```
