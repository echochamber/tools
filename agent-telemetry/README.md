# agent-telemetry

A local OpenTelemetry receiver and SQLite CLI (`agent-otel`) that tracks coding agent token spend, cache hits, and skill costs.

Use this on macOS to measure Claude Code, Codex, and Antigravity usage locally without sending telemetry off your machine.

- **You want a hosted team dashboard or shared collector:** point your agents at the [OpenTelemetry Collector](https://opentelemetry.io/docs/collector/) instead.

## Install on macOS

Needs Node.js 20+, Python 3.9+, and macOS `launchd` (on Linux, run `node receiver.mjs` under systemd).

```bash
./install.sh                           # copy app files, load launchd agent, symlink agent-otel
curl -s http://127.0.0.1:4320/health   # confirm the local receiver is listening
./install.sh --in-place                # run from the current folder without copying
./install.sh --uninstall               # remove launchd agent and app files; keep data
```

> [!NOTE]
> Add `export PATH="$HOME/.local/bin:$PATH"` to `~/.zshrc` if `~/.local/bin` is not already on your `PATH`.

## Wire up agent harnesses

Point each harness at `http://127.0.0.1:4320/v1/logs` and optionally enable skill hooks.

Claude Code OTLP env in `~/.claude/settings.json`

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

Optional Claude Code `PostToolUse` hook for skill cost attribution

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

Codex OTLP export in `~/.codex/config.toml`

```toml
[otel]
log_user_prompt = false

[otel.exporter.otlp-http]
endpoint = "http://127.0.0.1:4320/v1/logs"
protocol = "json"
```

Antigravity `Stop` hook in `~/.gemini/config/hooks.json`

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

## Query usage and skill costs

`agent-otel` lazily indexes `~/.local/share/agent-telemetry/events.jsonl` into SQLite on demand.

```bash
agent-otel status                                  # show receiver health and indexed totals
agent-otel skills --since 30d --files              # rank skills with progressive-disclosure file reach
agent-otel skills --since 30d --by-harness         # split skill cost by harness
agent-otel compare --skill my-skill --by-version   # compare skill runs across SKILL.md SHA-256 hashes
agent-otel session <id_prefix>                     # show turn-by-turn tokens, cache hits, and compactions
agent-otel sync --backfill 14d                     # ship Antigravity transcripts and backfill Claude history
```

> [!NOTE]
> Prompt text, assistant responses, thinking, and tool parameters are stripped and never written to disk.

## Override config locally

Create `~/.config/agent-telemetry/config.json` to override defaults from `config.json` across both Node and Python tools.

Example `~/.config/agent-telemetry/config.json` for per-project forwarding

```json
{
  "forward_projects": ["my-isolated-project"],
  "forward_endpoint": "http://127.0.0.1:4319/v1/logs",
  "store_forwarded": false
}
```

> [!NOTE]
> Set `AGENT_TELEMETRY_URL` to override the receiver URL for a single command.

## Files and tests

Zero external dependencies: Node 20+ stdlib for the receiver and Python 3.9+ stdlib for CLI and hooks.

| File | Purpose |
| --- | --- |
| `receiver.mjs` | HTTP OTLP and skill-event receiver on 127.0.0.1:4320 |
| `agent-otel` | SQLite indexer and CLI for status, skills, compare, session, sync |
| `skill-hook.py` | PostToolUse hook that fingerprints skill file reads |
| `ship-antigravity.py` | Incremental Antigravity transcript-to-OTLP shipper |
| `install.sh` | Installs launchd plist (`com.user.agent-telemetry.plist`) and CLI link |
| `config.json` | Default port, output path, and forwarding settings |

```bash
node --test receiver.test.mjs                         # run receiver normalization and HTTP tests
python3 -m unittest discover -s . -p 'test_*.py' -v   # run CLI, hook, and shipper unit tests
```

<!-- Built by noslop from README.noslop.json. Edit the plan, then run: readme build README.noslop.json -->
