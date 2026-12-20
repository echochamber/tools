# secret-guards

Two PreToolUse hooks that stop coding agents from quietly fetching raw secrets or bypassing secret-lease.

Use this with Claude Code, Codex, or Antigravity on machines that have secret-manager CLI access or local API tokens.

- **You need the timed local HTTP credential proxy itself:** see [secret-lease](https://github.com/echochamber/tools/tree/main/secret-lease).
- **You are a coding agent:** read [AGENTS.md](AGENTS.md) instead.

## What the two hooks enforce

Both hooks are stdlib-only Python 3.9+ scripts that read their config beside the resolved script.

| Hook | Enforces | Config file |
| --- | --- | --- |
| [guard-secret-scripts.py](hooks/guard-secret-scripts.py) | Redirects secret script writes; asks before running fetches | `guard-secret-scripts.config.json` |
| [guard-secret-lease.py](hooks/guard-secret-lease.py) | Denies lease start/stop, edits, and direct leased-secret fetches | `guard-secret-lease.config.json` |

- **Missing config:** Falls back to built-in defaults.
- **Invalid config:** Fails closed and denies every checked call until repaired.
- **No env override:** Neither hook accepts an env var or flag to repoint its config.

## Built-in secret manager coverage

Both hooks recognize major cloud, vault, SaaS, and local secret CLIs without extra config.

| Secret manager | CLI |
| --- | --- |
| **Cloud** |  |
| Google Cloud Secret Manager | `gcloud` |
| AWS Secrets Manager | `aws` |
| AWS SSM Parameter Store | `aws` |
| Azure Key Vault | `az` |
| **Vault, SaaS, and local** |  |
| HashiCorp Vault and OpenBao | `vault`, `bao` |
| 1Password | `op` |
| Doppler | `doppler` |
| macOS Keychain | `security` |

> [!NOTE]
> Add custom CLIs with `extra_fetch_patterns` in `guard-secret-scripts.config.json`; see [AGENTS.md](AGENTS.md) for matched subcommands.

## Install and register

Copy the hooks to a fixed folder, create their config files, register them, and lock the folder.

1. Copy hooks and example configs
   Copy each `*.config.example.json` beside its hook as `*.config.json` and edit paths.
2. Verify resolved configs
   Run `--show-config` on each hook to confirm zero config errors.
3. Register PreToolUse hooks
   Wire both hooks in Claude Code, Codex, or Antigravity using the commands in [AGENTS.md](AGENTS.md).
4. Lock the hooks folder
   On macOS, run `chflags -R uchg /path/to/hooks` and add an Edit/Write deny rule.

```bash
python3 hooks/guard-secret-scripts.py --show-config   # print resolved folders and fetch patterns
python3 hooks/guard-secret-lease.py --show-config     # print resolved protected paths and leased secrets
```

## Run the tests

Run the test suites from a human terminal; `test_guard_secret_scripts.py` triggers the live hook under an agent.

```bash
python3 -B hooks/test_guard_secret_lease.py            # test secret-lease guard and multi-provider matching
python3 -B hooks/test_guard_secret_scripts.py          # test secret-scripts guard across built-in CLIs
python3 -B hooks/test_guard_secret_scripts_config.py   # test config loading, custom patterns, and fail-closed errors
```

<!-- Built by noslop from README.noslop.json. Edit the plan, then run: readme build README.noslop.json -->
