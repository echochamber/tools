# Writing custom `secret-lease` wrappers

## When you need a wrapper

Use a wrapper for timed access to a non-HTTP tool like Postgres, Redis, or a CLI. Wrappers share the same `--ttl`, `--rw`, `--session`, scrubbing, and `audit.jsonl` lifecycle as HTTP leases. For pre-fetch hooks (like GCP PAM), see [extensions/README.md](../extensions/README.md).

## Contract

Declare a wrapper profile in `profiles.json` with `"kind": "wrapper"` and a pinned `wrapper` executable path (absolute, or relative to the `secret-lease` directory):

```json
"example-postgres": {
  "kind": "wrapper",
  "secret": {
    "provider": "gcp",
    "project": "example-project",
    "name": "example-db-password"
  },
  "wrapper": "wrappers/postgres.py",
  "secret_delivery": "env",
  "secret_env": "PGPASSWORD",
  "wrapper_config": {
    "host": "db.example.internal",
    "port": 5432,
    "dbname": "postgres",
    "user": "readonly_user",
    "sslmode": "require"
  },
  "timeout_seconds": 60,
  "default_ttl": "1h",
  "max_ttl": "2h",
  "description": "Read-only Postgres queries via pinned psql wrapper"
}
```

When an agent calls `secret-lease run <profile> -- <args...>`:

1. `LeaseServer` checks `Host`, `X-Secret-Lease`, `--session`, and monotonic + wall-clock TTL expiry.
2. `LeaseServer` spawns the pinned `wrapper` directly (`shell=False`) with an allowlisted environment plus:
   - `SECRET_LEASE_MODE`: `"ro"` or `"rw"`
   - `SECRET_LEASE_PROFILE`: profile name
   - `SECRET_LEASE_CONFIG_JSON`: compact JSON of `wrapper_config`
   - Secret via `secret_env` (when `secret_delivery` is `"env"`) or `stdin` (when `secret_delivery` is `"stdin"`). Secrets are never passed in `argv`.
3. `LeaseServer` scrubs raw, URL-encoded, and base64 secret variants from `stdout` and `stderr`, writes a redacted audit entry, and returns `{returncode, stdout, stderr}`.

## Rules for safe wrappers

- **Lock the wrapper file:** `guard-secret-lease.py` protects every `wrapper` path listed in `profiles.json` or `profiles.d/`. On macOS, keep custom wrappers under `chflags uchg`.
- **Validate caller arguments:** reject shell-escape meta-commands (like `psql`'s `\!`), dangerous flags, and writes when `SECRET_LEASE_MODE != "rw"`.
- **Never print secrets:** stdout and stderr scrubbing catches direct leaks. Even so, wrappers should not echo env vars or connection URLs.
- **Keep real boundaries in IAM/DB roles:** pair read-only wrappers with a read-only database user whenever possible.

See [example_wrapper.py](example_wrapper.py) for a minimal template and [postgres.py](postgres.py) for a full implementation.
