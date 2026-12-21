# How secret-lease keeps secrets out of coding agents

`secret-lease` lets a coding agent call HTTP APIs and run pinned non-HTTP connectors (like Postgres) without ever receiving raw secrets*. This walkthrough traces how the secret, lease handle, local proxy, pinned wrappers, and guard hooks move through a session.

### 1. Direct secret read blocked

An agent tries to read a credential directly from a secret store. The guard hooks block the command before it runs. The secret stays in the store, and the agent asks the human for a timed lease instead.

![Step 1: Direct secret read blocked](images/step-1-direct-read-blocked.png)

### 2. Lease minted into proxy memory

The human runs `start --ttl 2h` to fetch the secret once from the store. The command pipes the secret over `stdin` into a local proxy process. That proxy keeps the secret in memory on a countdown timer and gives the agent an opaque lease handle.

![Step 2: Lease minted into proxy memory](images/step-2-lease-minted.png)

### 3. HTTP APIs: handle in, secret injected

The agent sends HTTP requests (`req`) through the local proxy using only the handle. The proxy injects the real secret on outbound calls to the pinned upstream host. Responses are scrubbed for matching tokens, logged redacted, and read-only leases reject writes (`403`).

![Step 3: HTTP APIs with handle in and secret injected](images/step-3-http-requests.png)

### 4. Pinned wrappers (Postgres, CLIs): daemon runs wrapper

For non-HTTP tools like Postgres, the agent sends `run` with the handle and query arguments. Inside the daemon boundary, the proxy feeds the secret over `env` or `stdin` into a locked, pinned wrapper. The wrapper enforces read-only rules, queries the target, and returns scrubbed output to the agent.

![Step 4: Pinned wrappers executed inside the proxy daemon](images/step-4-pinned-wrappers.png)

### 5. Lease expired: memory wiped

When the wall-clock timer expires or the human runs `stop`, the proxy wipes memory and exits. The agent's handle stops working immediately while the redacted audit log remains intact.

![Step 5: Lease expired and memory wiped](images/step-5-lease-expired.png)

---

*Best-effort guardrail for non-malicious agents. Real security boundaries belong in IAM policies, read-only DB roles, and OS isolation. For one-off scripts without a pinned wrapper, `hooks/guard-secret-scripts.py` restricts writes to `~/.cache/secret-scripts/` or `~/.local/share/secret-scripts/` and requires human approval before execution.
