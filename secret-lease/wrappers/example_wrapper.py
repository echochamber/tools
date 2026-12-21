#!/usr/bin/env python3
"""Minimal template for building a custom `secret-lease run` wrapper.

Configure a profile in profiles.json with:
  "my-tool": {
    "kind": "wrapper",
    "secret": {"provider": "gcp", "project": "my-proj", "name": "my-secret"},
    "wrapper": "wrappers/example_wrapper.py",
    "secret_delivery": "env",
    "secret_env": "MY_TOOL_TOKEN",
    "wrapper_config": {"target": "example.internal"},
    "default_ttl": "1h",
    "max_ttl": "2h"
  }

Then invoke after human starts the lease:
  secret-lease run my-tool -- ping
"""

from __future__ import annotations

import json
import os
import sys


def main(argv: list[str]) -> int:
    mode = os.environ.get("SECRET_LEASE_MODE", "ro")
    cfg = json.loads(os.environ.get("SECRET_LEASE_CONFIG_JSON", "{}"))
    token = os.environ.get("MY_TOOL_TOKEN", "")
    if not token:
        print("example_wrapper: missing MY_TOOL_TOKEN", file=sys.stderr)
        return 2

    action = argv[0] if argv else "ping"
    if action == "write" and mode != "rw":
        print("example_wrapper: write action requires a --rw lease", file=sys.stderr)
        return 2

    target = cfg.get("target", "unspecified")
    print(f"ok action={action} mode={mode} target={target} token_len={len(token)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
