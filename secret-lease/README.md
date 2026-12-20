# Timed Local API Credential Leases (`secret-lease`)

## When you need this page

Use `secret-lease` when a local coding agent needs to make repeated HTTP API calls with a token kept in Google Secret Manager, and you want it to do that without ever reading the token and without a prompt on every command.

- **Need cloud CLI credentials (GCP, AWS) for an agent:** this tool only fronts HTTP APIs; use short-lived cloud credentials instead.
- **Need a secret for something that is not HTTP (a database password, an SSH key):** use a per-command approval gate such as [guard-secret-scripts.py](../secret-guards/README.md).

## How it works

1. **You mint a lease in your terminal:** `secret-lease start <profile> --ttl 2h` fetches the token once from Secret Manager (using your own login for the profile's `gcp_config`), passes it over a stdin pipe into an isolated `/usr/bin/python3 -I` reverse proxy on `127.0.0.1:<port>`, and exits.
2. **Agents call the proxy, never Secret Manager:** agents use `secret-lease req ...` or [secret_lease_client.py](secret_lease_client.py). The proxy injects the auth header, forwards only to the profile's pinned upstream host and path prefixes, scrubs the secret from any response, error or log, and rejects writes unless `--rw` was granted.
3. **A companion hook blocks bypasses:** [guard-secret-lease.py](../secret-guards/hooks/guard-secret-lease.py) stops agents from running `secret-lease start`/`stop`, editing `secret-lease` files, fetching a profiled secret directly, or reading local token files you list in its config.

## Setup

1. Copy [profiles.example.json](profiles.example.json) to `profiles.json` beside `secret-lease`, or to `~/.config/secret-lease/profiles.json`, and edit it. A `profiles.json` beside the script wins.
2. Put `secret-lease` on your `PATH` (a symlink is fine; the script resolves it).
3. Register [guard-secret-lease.py](../secret-guards/README.md) as a `PreToolUse` hook in each agent harness, and give it a `guard-secret-lease.config.json` beside it whose `profiles_path` points at your `profiles.json`.
4. Stop agents from editing the tool, its config and the hook. On macOS: `chflags -R uchg <folder>`.

There is no environment variable that changes where `profiles.json` is read from. That is deliberate: a shell prepared by an agent must not be able to point `start` at a config with a different upstream.

### `profiles.json`

| Key | Meaning |
| :--- | :--- |
| `operator` | Name used in "ask <operator> to run ..." messages. Defaults to `the user` |
| `gcloud_bin` | Absolute path of the `gcloud` binary to trust |
| `profiles.<name>.gcp_config` | `gcloud` configuration to fetch with |
| `profiles.<name>.gcp_project` | Project holding the secret |
| `profiles.<name>.gcp_secret` | Secret id; the latest version is read |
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
secret-lease start example-bot --ttl 2h                    # read-only default (GET/HEAD)
secret-lease start example-bot --rw --ttl 30m              # allow POST/PUT/PATCH/DELETE
secret-lease start example-bot --rw --guild <id> --ttl 30m # scope Discord writes to one server
secret-lease start example-bot --session <id> --ttl 2h     # restrict lease use to one agent/session ID
secret-lease stop example-bot                              # revoke immediately
secret-lease stop --all
```

Agent-callable:

```zsh
secret-lease profiles
secret-lease status
secret-lease req example-bot GET /api/v10/users/@me
secret-lease req example-bot POST /api/v10/channels/<id>/messages --json '{"content":"hello"}'
```

Python scripts making many calls can import [secret_lease_client.py](secret_lease_client.py) directly:

```python
import sys
sys.path.insert(0, "/path/to/secret-lease")
from secret_lease_client import LeaseClient

api = LeaseClient("example-bot")
me = api.get("/api/v10/users/@me").json()
```

## Security model

- **No env, argv or disk secret:** `start` sends the token to `_serve` over a stdin pipe. On macOS, running under Apple-signed `/usr/bin/python3 -I` blocks same-user `lldb` attachment under SIP while `DevToolsSecurity` is disabled.
- **CSRF, DNS rebinding and redirect guards:** the proxy requires an exact `Host: 127.0.0.1:<port>` and the `X-Secret-Lease` handle from `~/.local/state/secret-lease/<profile>.json` (`0600`), rejects browser headers (`Origin`, `Referer`, `Sec-Fetch-*`), rejects path traversal (`..`, `%2e`, `%2f`), and returns `3xx` responses without following them.
- **Audit log:** `~/.local/state/secret-lease/audit.jsonl` (`0600`) records timestamp, profile, mode, method, path, status and byte count, with secret values scrubbed.
- **Limits:** the lease handle is readable by any process running as you, so a lease grants its API access to every local agent for its lifetime unless you pass `--session`. `start` and `stop` refuse to run when agent harness environment variables (`CLAUDECODE`, `CODEX_THREAD_ID`, `PASEO_AGENT_ID`, `ANTIGRAVITY_AGENT`, etc.) are set, and `--session` is enforced in `req`, `LeaseClient`, and the proxy when the caller's session ID is exported in the environment (and by the hook for all harnesses). Still, an agent that strips environment variables can bypass in-process checks; real enforcement against untrusted code lives in IAM.

## Tests

```zsh
/usr/bin/python3 -B test_secret_lease.py
```
