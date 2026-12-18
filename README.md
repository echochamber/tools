# tools

Standalone macOS and developer utilities packaged as self-contained folders with downloadable GitHub Release zips.

Read this to browse published tools, inspect their source, or download the latest zip archive.

- **You want a pre-packaged archive instead of cloning:** download a zip from [Releases](https://github.com/echochamber/tools/releases).
- **You want install steps for one published tool:** open [agent-telemetry](https://github.com/echochamber/tools/tree/main/agent-telemetry) or [shrink-video](https://github.com/echochamber/tools/tree/main/shrink-video).

## Available tools

Each tool folder contains its own source, README, and LICENSE file.

| Tool | Description | Download |
| --- | --- | --- |
| [agent-telemetry](https://github.com/echochamber/tools/tree/main/agent-telemetry) | Local OTLP receiver and SQLite CLI for agent token and skill costs. | [agent-telemetry.zip](https://github.com/echochamber/tools/releases/download/agent-telemetry-latest/agent-telemetry.zip) |
| [shrink-video](https://github.com/echochamber/tools/tree/main/shrink-video) | Shrinks new macOS screen recordings into smaller H.264 MP4s automatically. | [shrink-video.zip](https://github.com/echochamber/tools/releases/download/shrink-video-latest/shrink-video.zip) |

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
