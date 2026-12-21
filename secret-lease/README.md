# secret-lease

Human-minted timed credential leases (HTTP proxy, pinned wrappers, and fetch hooks) paired with PreToolUse guard hooks for coding agents.

Use this with Claude Code, Codex, or Antigravity when an agent needs API calls, Postgres queries, or gated scripts without raw secrets.

- **You want to write a custom non-HTTP connector (Postgres, Redis, CLI):** see [wrappers/README.md](wrappers/README.md).
- **You want pre/post-fetch hooks (GCP PAM grants, audit headers):** see [extensions/README.md](extensions/README.md).
- **You are a coding agent:** read [AGENTS.md](AGENTS.md) instead.

## Three layers, one tool

Use the HTTP proxy for APIs, pinned wrappers for tools like Postgres, and guard hooks to keep agents on the rails.

| Layer | Use when | Entry point |
| --- | --- | --- |
| HTTP credential proxy | REST APIs such as a Discord bot or SaaS API | `secret-lease req`, `LeaseClient` |
| Pinned non-HTTP wrappers | Databases and CLIs (includes Postgres `psql` wrapper) | `secret-lease run`, [wrappers/](wrappers/README.md) |
| Fetch-hook extensions | Break-glass grants (GCP PAM) and audit attribution | [extensions/](extensions/README.md) |
| PreToolUse guard hooks | Blocking secret fetches and static CLI auth files | [hooks/](hooks/guard-secret-lease.py) |

## Configure profiles and secret managers

Copy the example config, drop shared packs into profiles.d, pin each CLI binary, register hooks, and lock the folder.

1. Create profiles.json
   Copy [profiles.example.json](profiles.example.json) to `~/.config/secret-lease/profiles.json`. Drop shared team packs into `profiles.d/*.json`.
2. Put secret-lease on PATH
   Symlink `secret-lease` into `~/.local/bin/secret-lease`; it resolves symlinks to locate sibling config and wrappers.
3. Configure and register hooks
   Copy both `hooks/*.config.example.json` files, verify with `--show-config`, and wire PreToolUse hooks (see [AGENTS.md](AGENTS.md)).
4. Lock the folder
   On macOS, run `chflags -R uchg <folder>` and add an Edit/Write deny rule so agents cannot edit profiles, hooks, or wrappers.

| Secret manager | Provider key | CLI |
| --- | --- | --- |
| **Cloud** |  |  |
| Google Cloud Secret Manager | `gcp` | `gcloud` |
| AWS Secrets Manager | `aws-secretsmanager` | `aws` |
| AWS SSM Parameter Store | `aws-ssm` | `aws` |
| Azure Key Vault | `azure-keyvault` | `az` |
| **Vault, SaaS, and local** |  |  |
| HashiCorp Vault and OpenBao | `vault` | `vault`, `bao` |
| 1Password | `1password` | `op` |
| Doppler | `doppler` | `doppler` |
| macOS Keychain | `keychain` | `security` |

## Mint leases and call tools

Humans run `start` and `stop`; agents run `status`, `profiles`, `req`, `run`, or `LeaseClient`.

```bash
secret-lease start example-discord-bot --ttl 2h                         # mint a read-only Discord API lease (human only)
secret-lease start example-postgres-prod --ttl 30m --reason "audit"     # mint a read-only Postgres lease with audit reason
secret-lease start example-discord-bot --rw --session <id> --ttl 30m    # mint a write-enabled, session-scoped lease (human only)
secret-lease req example-discord-bot GET /api/v10/users/@me             # send an HTTP call through an active lease
secret-lease run example-postgres-prod -- --json --sql "SELECT now()"   # run a read-only query via Postgres wrapper
secret-lease stop example-discord-bot                                   # revoke a lease and wipe memory (human only)
```

Call HTTP or wrapper leases from Python using secret_lease_client.py.

```python
from secret_lease_client import LeaseClient

api = LeaseClient("example-discord-bot")
me = api.get("/api/v10/users/@me").json()

pg = LeaseClient("example-postgres-prod")
rows = pg.run(["--json", "--sql", "SELECT now()"])
```

Call HTTP or wrapper leases from TypeScript or Node using secret_lease_client.ts.

```typescript
import { LeaseClient } from "./secret_lease_client.ts";

const pg = new LeaseClient("example-postgres-prod");
const rows = (await pg.run(["--json", "--sql", "SELECT now()"])).stdoutJson();
```

## Run the tests

Core and hooks use Python standard library only; the TypeScript client uses Node built-ins.

```bash
/usr/bin/python3 -B test_secret_lease.py               # test proxy, profiles.d, wrapper runner, and expiry
node --test test_secret_lease_client.ts                # test TypeScript client against live leases
python3 -B wrappers/test_postgres_wrapper.py           # test Postgres wrapper read-only guards
python3 -B extensions/test_gcp_pam_audit.py            # test opt-in GCP PAM and audit hook
python3 -B hooks/test_guard_secret_lease.py            # test secret-lease guard and multi-provider matching
python3 -B hooks/test_guard_secret_scripts.py          # test secret-scripts guard across built-in CLIs
python3 -B hooks/test_guard_secret_scripts_config.py   # test config loading and fail-closed errors
```

## How a session works

Follow the secret, lease handle, local proxy, and guard hooks from first request to expiry.

1. Direct secret read blocked
   The agent tries to read the secret directly. Guard hooks block it, so the agent requests a lease.

   ![Direct read blocked](images/step-1-direct-read-blocked.png)
2. Lease minted into proxy memory
   The human runs `start --ttl 2h` to pipe the secret into proxy RAM. The agent gets a handle.

   ![Lease minted](images/step-2-lease-minted.png)
3. HTTP APIs: handle in, secret injected
   The agent sends `req` with the handle. The proxy injects the secret, scrubs responses, and blocks writes.

   ![HTTP requests proxied](images/step-3-http-requests.png)
4. Pinned wrappers: daemon runs wrapper
   The agent calls `run` with the handle. The daemon passes the secret to a locked wrapper (like Postgres).

   ![Pinned wrappers](images/step-4-pinned-wrappers.png)
5. Lease expired: memory wiped
   On timer expiry or `stop`, the proxy wipes memory and exits while keeping the redacted audit log.

   ![Lease expired](images/step-5-lease-expired.png)

> [!NOTE]
> Best-effort guardrail for non-malicious agents; real boundaries belong in IAM, read-only DB roles, and OS isolation.

<!-- Built by noslop from README.noslop.json. Edit the plan, then run: readme build README.noslop.json -->
