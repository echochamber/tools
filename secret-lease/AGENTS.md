# secret-lease: Agent and Reference Guide

Read this file when configuring `secret-lease` profiles, calling an active lease from an agent or Python script, or auditing the security model.

## Agent usage rules

- Never run `secret-lease start`, `secret-lease stop`, or `secret-lease _serve`. Those commands are human-only and refused when agent environment variables (`CLAUDECODE`, `CODEX_THREAD_ID`, `PASEO_AGENT_ID`, `ANTIGRAVITY_AGENT`, `GEMINI_CLI`, etc.) are set.
- Never fetch a profiled secret directly from its secret manager when a lease is inactive, expired, or read-only. Stop and ask the configured `operator` to run `secret-lease start <profile> --ttl 2h` (add `--rw` for writes).
- Allowed agent commands: `secret-lease profiles`, `secret-lease status`, `secret-lease req <profile> <METHOD> <PATH>`, and importing `LeaseClient` from `secret_lease_client.py`.

## Calling an active lease

CLI:

```zsh
secret-lease status
secret-lease req example-gcp-bot GET /api/v10/users/@me
secret-lease req example-gcp-bot POST /api/v10/channels/<id>/messages --json '{"content":"hello"}'
```

Python (`secret_lease_client.py`):

```python
import sys
sys.path.insert(0, "/path/to/secret-lease")
from secret_lease_client import LeaseClient

api = LeaseClient("example-gcp-bot")
me = api.get("/api/v10/users/@me").json()
```

Runtime state files live in `~/.local/state/secret-lease/<profile>.json` (`0600`). Audit records append to `~/.local/state/secret-lease/audit.jsonl` (`0600`) with secrets scrubbed.

## `profiles.json` schema

`secret-lease` loads `profiles.json` beside the resolved script if present, otherwise `~/.config/secret-lease/profiles.json` (using `pwd.getpwuid(os.getuid()).pw_dir`, never the `HOME` environment variable).

Top-level keys:

- `version`: schema version (`1`).
- `operator`: human name shown in "ask <operator> to run ..." errors (defaults to `the user`).
- `binaries`: map of CLI name (`gcloud`, `aws`, `az`, `vault`, `bao`, `op`, `doppler`, `security`) to an absolute binary path. Relative paths and `PATH` lookups are rejected.
- `gcloud_bin`: legacy alias for `binaries.gcloud`.
- `profiles`: map of profile name to profile object.

Per-profile keys:

- `secret`: backend object (`provider` plus backend keys below). Unknown keys inside `secret` are rejected. Legacy flat `gcp_config`, `gcp_project`, and `gcp_secret` keys remain supported.
- `upstream`: single origin URL (`https://...`) that requests forward to.
- `allowed_path_prefixes`: list of allowed path prefixes (defaults to `["/"]`).
- `auth_header`: injected header name (defaults to `Authorization`).
- `auth_value_template`: header value template with `{secret}` placeholder (defaults to `{secret}`).
- `default_ttl`, `max_ttl`: duration strings such as `30m`, `2h`, `4h` (defaults `2h` and `4h`).
- `kind`: set to `discord` to enable `--guild <id>` write scoping.
- `description`: summary printed by `secret-lease profiles`.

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

Backend notes:

- `json_key`: extracts a top-level or dot-separated key when the stored secret is a JSON object.
- `version`: string for `gcp` and `azure-keyvault`; positive integer for `vault`.
- `vault`: `binaries.vault` wins over `binaries.bao`; set `addr` to pin the Vault server and `engine: "raw"` for non-KV engines.
- `aws-secretsmanager` and `aws-ssm`: decode `--output json` scalars so binary/null secrets fail loudly instead of proxying `"None"`.

## Security model and limits

- **Process isolation:** `secret-lease` runs under Apple-signed `/usr/bin/python3 -I` (blocks same-user `lldb` attach under SIP while `DevToolsSecurity` is off) and delivers secrets to `_serve` over a stdin pipe.
- **Allowlisted fetch environment:** fetch subprocesses run with `cwd="/"` and a minimal allowlisted environment (`PATH=/usr/bin:/bin:/usr/sbin:/sbin`, `HOME` and `USER` from `pwd`, locale, `TMPDIR`, plus provider-specific auth pass-throughs). Shell-launcher (`SHELLOPTS`, `PS4`, `BASH_ENV`, `BASH_FUNC_*`), proxy, and endpoint-override variables are dropped. `OP_CACHE=false`, `VAULT_DISABLE_REDIRECTS=true`, `BAO_DISABLE_REDIRECTS=true`, and `AWS_PAGER=""` are enforced.
- **Auth-flow caveats:** because `PATH` is fixed, AWS `credential_process` helpers need absolute paths in `~/.aws/config`. 1Password Connect (`OP_CONNECT_*`) is not passed through.
- **Proxy defenses:** enforces exact `Host: 127.0.0.1:<port>` and `X-Secret-Lease` header, rejects browser headers (`Origin`, `Referer`, `Sec-Fetch-*`), rejects path traversal (`..`, `%2e`, `%2f`), disables `3xx` redirect following, and scrubs raw, URL-encoded, and base64 secret variants from responses, headers, errors, and audit logs.
- **Trust boundary:** any same-user process can read `~/.local/state/secret-lease/<profile>.json` unless `--session` is passed, and an adversarial same-user process can strip env vars or read secret-manager CLI caches (`~/.vault-token`, `~/.azure/msal_token_cache.json`, `~/.doppler/.doppler.yaml`, `~/.aws/credentials`). Real enforcement against untrusted code belongs in IAM.

## Running tests

```zsh
/usr/bin/python3 -B test_secret_lease.py
```
