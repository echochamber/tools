# Writing `secret-lease` fetch-hook extensions

## When you need a fetch hook

Use a `fetch_hook` when minting a lease needs setup around reading the secret. Examples include break-glass elevation (GCP PAM or AWS STS), audit headers, or pre-fetch policy checks. For a pinned non-HTTP connector that runs after lease start (like Postgres), see [wrappers/README.md](../wrappers/README.md).

## Contract

Opt a profile into a pinned executable in `profiles.json` using `fetch_hook` (absolute, or relative to the `secret-lease` directory) and an opaque `fetch_hook_config` object:

```json
"example-postgres-prod": {
  "kind": "wrapper",
  "secret": {
    "provider": "gcp",
    "config": "default",
    "project": "example-prod",
    "name": "example-postgres-password-prod"
  },
  "fetch_hook": "extensions/gcp_pam_audit.py",
  "fetch_hook_config": {
    "pam": {
      "entitlement": "prod-postgres-admin-secret",
      "location": "global",
      "duration": "1800s",
      "revoke_after_fetch": true
    }
  },
  "wrapper": "wrappers/postgres.py",
  "secret_delivery": "env",
  "secret_env": "PGPASSWORD",
  "default_ttl": "30m",
  "max_ttl": "2h"
}
```

During `secret-lease start <profile> [--reason "..."] [--source "..."]`:

1. Core spawns `[fetch_hook, "before"]` (`shell=False`, allowlisted env, `cwd="/"`) with a JSON object on stdin containing `phase`, `profile`, `mode`, `ttl_seconds`, `operator`, `source`, `reason`, `session`, `tty`, `hostname`, `secret` (metadata only, never the secret value), `provider_binary`, and `config`.
2. The `before` phase may print a JSON object to stdout with optional keys:
   - `env`: `dict[str, str]` merged into the secret-fetch subprocess environment (core rejects loader/path variables such as `PATH`, `HOME`, `LD_*`, `DYLD_*`, and `PYTHON*`).
   - `state`: opaque JSON object passed back to `after`.
   - `audit`: flat metadata recorded in local `audit.jsonl`.
   A non-zero exit aborts `start` before the secret is read.
3. Core fetches the secret using its built-in provider with the merged `env`.
4. In a `finally` block, core spawns `[fetch_hook, "after"]` with the same context plus `outcome` (`"ok"` or `"error"`) and `state`. Cleanup failures print a warning to stderr without discarding a fetched lease.

## Included extension: `gcp_pam_audit.py`

[gcp_pam_audit.py](gcp_pam_audit.py) is a generic GCP Secret Manager extension with two opt-in capabilities:

- **Audit attribution (always on when attached):** sets `CLOUDSDK_METRICS_ENVIRONMENT`, `CLOUDSDK_METRICS_ENVIRONMENT_VERSION` (`<source>-<hostname>`), and `CLOUDSDK_CORE_REQUEST_REASON` so Cloud Audit Logs identify `secret-lease`, caller source, host, operator, and reason.
- **PAM grant lifecycle (when `fetch_hook_config.pam` is set):** opens a PAM grant before fetching and waits for `ACTIVE`. Tags `CLOUDSDK_CORE_REQUEST_REASON` with the grant ID, then revokes the grant in `after` when `revoke_after_fetch` is true (default).

## Security rules

- **Never touches secrets:** the hook only wraps acquisition; raw secret bytes stay in core `secret-lease`.
- **Automatically write-protected:** `guard-secret-lease.py` adds every `fetch_hook` path listed in `profiles.json` or `profiles.d/` to `PROTECTED_WRITE_ROOTS`. Keep custom extensions under `chflags uchg` on macOS.
- **Minimal template:** see [example_fetch_hook.py](example_fetch_hook.py).
