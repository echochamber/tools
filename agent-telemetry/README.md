# Agent Telemetry (`agent-otel`)

## When you need this

Use `agent-otel` to track local token usage, cache hit ratio, idle-gap cache busts, compactions, and per-skill costs across Claude Code, Codex, and Antigravity (Gemini) without sending anything off your Mac. Prompt text, assistant responses, thinking, and tool parameters/outputs are never logged.

## Requirements

- macOS (`launchd` for the background receiver; on Linux you can run `node receiver.mjs` under systemd)
- Node.js 20+ (zero external npm dependencies)
- Python 3.9+ (stdlib only)

## Install

```sh
cd path/to/agent-telemetry
./install.sh
```

`install.sh` copies the tool to `~/.local/share/agent-telemetry/app` (so you can delete the unzipped folder), symlinks `agent-otel` into `~/.local/bin/agent-otel`, and loads `~/Library/LaunchAgents/com.user.agent-telemetry.plist` listening on `127.0.0.1:4320`.

If `~/.local/bin` is not already on your `PATH`, add `export PATH="$HOME/.local/bin:$PATH"` to `~/.zshrc`.

Verify the receiver is up:

```sh
curl -s http://127.0.0.1:4320/health
```

Other installer flags:
- `./install.sh --in-place`: run directly from the current folder instead of copying to `~/.local/share/agent-telemetry/app`.
- `./install.sh --print`: preview the generated plist without modifying anything.
- `./install.sh --uninstall`: stop the launchd agent and remove installed app files (keeps your telemetry data in `~/.local/share/agent-telemetry/`).

## Wire up your agent harnesses

### Claude Code (`~/.claude/settings.json`)

Add OTLP export under `"env"`:

```json
{
  "env": {
    "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
    "OTEL_LOGS_EXPORTER": "otlp",
    "OTEL_METRICS_EXPORTER": "none",
    "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "http://127.0.0.1:4320/v1/logs",
    "OTEL_LOG_USER_PROMPTS": "0",
    "OTEL_LOG_ASSISTANT_RESPONSES": "0",
    "OTEL_LOG_TOOL_DETAILS": "0"
  }
}
```

Optional skill cost tracking under `"hooks"` -> `"PostToolUse"`:

```json
{
  "matcher": "Skill|Read",
  "hooks": [
    {
      "type": "command",
      "command": "python3 \"$HOME/.local/share/agent-telemetry/app/skill-hook.py\" claude",
      "timeout": 2
    }
  ]
}
```

### Codex (`~/.codex/config.toml`)

```toml
[otel]
log_user_prompt = false

[otel.exporter.otlp-http]
endpoint = "http://127.0.0.1:4320/v1/logs"
protocol = "json"
```

### Antigravity (`~/.gemini/config/hooks.json`)

Add a `Stop` hook so transcripts are shipped incrementally to `:4320/v1/logs`:

```json
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "python3 \"$HOME/.local/share/agent-telemetry/app/ship-antigravity.py\" --hook"
          }
        ]
      }
    ]
  }
}
```

## Common commands

```sh
agent-otel status
agent-otel skills --since 30d --files
agent-otel skills --since 30d --by-harness
agent-otel compare --skill my-skill --by-version
agent-otel compare --skill my-skill --before 2026-12-05 --after 2026-12-05
agent-otel session <id_prefix>
agent-otel sync --backfill 14d
```

## Optional local config overrides

`receiver.mjs` and the Python tools (`agent-otel`, `skill-hook.py`, `ship-antigravity.py`) read `~/.config/agent-telemetry/config.json` on top of the bundled `config.json` defaults when present (and `AGENT_TELEMETRY_URL` overrides the receiver URL per process). Use it to change the port, output path, or forward specific projects to a separate OTLP receiver:

```json
{
  "forward_projects": ["my-isolated-project"],
  "forward_endpoint": "http://127.0.0.1:4319/v1/logs",
  "store_forwarded": false
}
```

## Architecture

- **Receiver (`receiver.mjs`, `127.0.0.1:4320`):** Accepts `POST /v1/logs` (OTLP/HTTP JSON, gzip supported) and `POST /v1/skill-event`, appending normalized JSONL lines to `~/.local/share/agent-telemetry/events.jsonl`.
- **Skill hook (`skill-hook.py`):** `PostToolUse` hook matched on `Skill|Read`. Exits immediately without network calls on non-skill reads; for skill files, computes an 8-char SHA-256 fingerprint and byte/line count and POSTs to `:4320/v1/skill-event`.
- **Antigravity shipper (`ship-antigravity.py`):** Tails Antigravity transcript logs (`~/.gemini/antigravity*/brain/`) by `(inode, byte_offset)` and exports token counts and tool/skill summaries as OTLP/HTTP JSON.
- **Query CLI (`agent-otel`):** Lazily indexes `events.jsonl` into `~/.local/share/agent-telemetry/telemetry.sqlite` (WAL mode, `flock`-serialized).

## Tests

```sh
node --test receiver.test.mjs
python3 -m unittest discover -s . -p 'test_*.py' -v
```
