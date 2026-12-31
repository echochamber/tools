# tools

Standalone macOS and developer utilities packaged as self-contained folders with downloadable GitHub Release zips.

Read this to browse published tools, inspect their source, or download the latest zip archive.

- **You want a pre-packaged archive instead of cloning:** download a zip from [Releases](https://github.com/echochamber/tools/releases).
- **You want install steps or options for one tool:** open its folder README in [echochamber/tools](https://github.com/echochamber/tools/tree/main).

## Available tools

Each tool folder contains its own source, README, and LICENSE file.

| Tool | Description | Download |
| --- | --- | --- |
| **Agent security** |  |  |
| [secret-lease](https://github.com/echochamber/tools/tree/main/secret-lease) | Timed credential proxy, pinned non-HTTP wrappers, and PreToolUse secret guards. | [secret-lease.zip](https://github.com/echochamber/tools/releases/download/secret-lease-latest/secret-lease.zip) |
| **Agent workflows** |  |  |
| [agent-telemetry](https://github.com/echochamber/tools/tree/main/agent-telemetry) | Local OTLP receiver and SQLite CLI for agent token and skill costs. | [agent-telemetry.zip](https://github.com/echochamber/tools/releases/download/agent-telemetry-latest/agent-telemetry.zip) |
| [chatlog](https://github.com/echochamber/tools/tree/main/chatlog) | Local session log search CLI for Claude Code, Codex, and Antigravity. | [chatlog.zip](https://github.com/echochamber/tools/releases/download/chatlog-latest/chatlog.zip) |
| [publish-tool](https://github.com/echochamber/tools/tree/main/publish-tool) | TUI and CLI to publish opt-in tools to a public GitHub monorepo. | [publish-tool.zip](https://github.com/echochamber/tools/releases/download/publish-tool-latest/publish-tool.zip) |
| **macOS & UI** |  |  |
| [janitor](https://github.com/echochamber/tools/tree/main/janitor) | Scheduled age-based macOS file pruner driven by JSON rules. | [janitor.zip](https://github.com/echochamber/tools/releases/download/janitor-latest/janitor.zip) |
| [shrink-video](https://github.com/echochamber/tools/tree/main/shrink-video) | Shrinks new macOS screen recordings into smaller H.264 MP4s automatically. | [shrink-video.zip](https://github.com/echochamber/tools/releases/download/shrink-video-latest/shrink-video.zip) |
| [wireframe](https://github.com/echochamber/tools/tree/main/wireframe) | Renders live web pages as gray-box wireframe PNGs with proposed placeholders. | [wireframe.zip](https://github.com/echochamber/tools/releases/download/wireframe-latest/wireframe.zip) |
| **Agent Tooling** |  |  |
| [model-freshness](https://github.com/echochamber/tools/tree/main/model-freshness) | Checks prompts, skills, and subagent calls for outdated model names. | [model-freshness.zip](https://github.com/echochamber/tools/releases/download/model-freshness-latest/model-freshness.zip) |

## How releases work

Pushes to main package changed tool folders into rolling GitHub Releases.

1. Pick a tool
   Open the tool folder to read its README or grab its zip from Releases.
2. Run its installer
   Unzip the archive and follow the install commands in that tool's README.
3. Check its license
   Each tool folder carries its own `LICENSE` file.

> [!NOTE]
> The workflow in `.github/workflows/release.yml` updates each changed tool's `<tool>-latest` release on push to `main`.

<!-- Built by noslop from README.noslop.json. Edit the plan, then run: readme build README.noslop.json -->
