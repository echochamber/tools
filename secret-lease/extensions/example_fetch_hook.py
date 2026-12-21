#!/usr/bin/env python3
"""Minimal template for building a custom `secret-lease` fetch_hook extension.

Configure a profile in profiles.json with:
  "my-profile": {
    "secret": {"provider": "gcp", "project": "my-proj", "name": "my-secret"},
    "fetch_hook": "extensions/example_fetch_hook.py",
    "fetch_hook_config": {"tag": "demo"},
    "upstream": "https://api.example.com",
    "allowed_path_prefixes": ["/v1/"]
  }

`secret-lease start` invokes `<fetch_hook> before` before fetching the secret
and `<fetch_hook> after` in a `finally` block once the fetch completes. The
hook never receives the secret value.
"""

from __future__ import annotations

import json
import sys


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in ("before", "after"):
        print("usage: example_fetch_hook.py <before|after>", file=sys.stderr)
        return 2

    phase = argv[0]
    payload = json.loads(sys.stdin.read() or "{}")
    config = payload.get("config") or {}

    if phase == "before":
        tag = str(config.get("tag") or "default")
        out = {
            "env": {},
            "state": {"tag": tag},
            "audit": {"hook_tag": tag},
        }
        sys.stdout.write(json.dumps(out, separators=(",", ":")) + "\n")
        return 0

    # `after` runs even when the secret fetch fails (`payload["outcome"] == "error"`).
    sys.stdout.write("{}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
