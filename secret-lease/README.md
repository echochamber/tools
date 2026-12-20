# secret-lease

A human-minted, time-bounded local HTTP reverse proxy that injects API tokens for coding agents without exposing raw secrets.

Use this when a local coding agent needs repeated HTTP API calls using a token kept in a secret manager.

- **You need PreToolUse hooks that block agents from fetching secrets directly:** see [secret-guards](https://github.com/echochamber/tools/tree/main/secret-guards).
- **You need per-command approval for non-HTTP secrets like database passwords:** use `guard-secret-scripts.py` in [secret-guards](https://github.com/echochamber/tools/tree/main/secret-guards).
- **You are a coding agent:** read [AGENTS.md](AGENTS.md) instead.

## How a lease works

You mint a timed lease in your terminal; agents call localhost and never see the secret.

1. Mint a lease in your terminal
   `secret-lease start` fetches the token once using a pinned CLI binary and a minimal allowlisted environment.
2. Hand off over a stdin pipe
   The token lives only in memory inside an isolated `/usr/bin/python3 -I` proxy on `127.0.0.1`.
3. Agents call the local proxy
   The proxy injects auth headers, enforces read-only by default, pins the upstream origin, and scrubs responses.

> [!NOTE]
> Pair this tool with `guard-secret-lease.py` from `secret-guards` so agents cannot run `start` or fetch leased secrets directly.

## Configure profiles and backends

Copy the example config, pin each secret-manager CLI path, and lock the folder against agent edits.

1. Create profiles.json
   Copy [profiles.example.json](profiles.example.json) beside `secret-lease` or to `~/.config/secret-lease/profiles.json`.
2. Put secret-lease on PATH
   Symlink `secret-lease` into `~/.local/bin/secret-lease`; it resolves symlinks when locating sibling config.
3. Lock the files
   On macOS, run `chflags -R uchg <folder>` so agents cannot alter profiles or upstream hosts.

| Provider | CLI | Notes |
| --- | --- | --- |
| **Cloud secret managers** |  |  |
| `gcp` | `gcloud` | Google Cloud Secret Manager; legacy `gcp_*` keys still work |
| `aws-secretsmanager` | `aws` | AWS Secrets Manager; supports `json_key` extraction |
| `aws-ssm` | `aws` | AWS SSM Parameter Store with decryption |
| `azure-keyvault` | `az` | Azure Key Vault secret lookup |
| **Vault, SaaS, and local** |  |  |
| `vault` | `vault` or `bao` | HashiCorp Vault and OpenBao (KV or raw engine) |
| `1password` | `op` | 1Password `op://` references with caching disabled |
| `doppler` | `doppler` | Doppler project and config secret lookup |
| `keychain` | `/usr/bin/security` | macOS Keychain generic and internet passwords |

> [!NOTE]
> See [AGENTS.md](AGENTS.md) for every backend key, env allowlist rule, and auth-flow caveat.

## Mint leases and send requests

Humans run `start` and `stop`; agents run `status`, `profiles`, `req`, or `LeaseClient`.

```bash
secret-lease start example-gcp-bot --ttl 2h               # mint a read-only lease (human only)
secret-lease start example-gcp-bot --rw --ttl 30m         # mint a write-enabled lease (human only)
secret-lease start example-gcp-bot --session <id>         # restrict a lease to one agent session
secret-lease stop example-gcp-bot                         # revoke a lease early (human only)
secret-lease status                                       # show active leases and remaining time
secret-lease req example-gcp-bot GET /api/v10/users/@me   # send an HTTP call through an active lease
```

Call an active lease from Python using secret_lease_client.py.

```python
from secret_lease_client import LeaseClient

api = LeaseClient("example-gcp-bot")
me = api.get("/api/v10/users/@me").json()
```

## Files and tests

The tool is Python 3 standard library only; run the test suite with Apple Python on macOS.

| File | Purpose |
| --- | --- |
| `secret-lease` | CLI and isolated local reverse HTTP proxy |
| [secret_lease_client.py](secret_lease_client.py) | Stdlib Python client (`LeaseClient`) |
| [profiles.example.json](profiles.example.json) | Sample config with pinned binaries and profiles |
| [test_secret_lease.py](test_secret_lease.py) | Unit tests for proxy, providers, and scrubbing |
| [AGENTS.md](AGENTS.md) | Full backend schema, security model, and agent rules |

```bash
/usr/bin/python3 -B test_secret_lease.py   # run the unit test suite
```

<!-- Built by noslop from README.noslop.json. Edit the plan, then run: readme build README.noslop.json -->
