---
name: shrink-video
description: Shrink a screen recording or other video file by re-encoding it efficiently and lowering the resolution slightly, keeping UI text readable. Use when the user asks to compress a video, make a recording smaller, "less huge" or more efficient, reduce a video's resolution, or get a .mov small enough to share. Not for trimming, GIFs, or uploading.
---

# shrink-video: smaller screen recordings

```sh
~/.claude/skills/shrink-video/scripts/shrink-video.sh "<video>"
```

It writes an mp4 beside the original, never touches the original, and prints size, dimensions, frame count and duration for both.

- **Default:** 75% of the source width, capped at 2560, H.264 at CRF 23.
- **Compression only:** `--full-size`.
- **Smaller still:** `--width 1350` (any width). Encode from the original each time, not from an earlier output.
- **Paths:** macOS recording names have a special space (U+202F) before AM/PM. The script accepts the path with a normal space too.

## Automatic copies of new recordings

If the automatic job is installed (see README.md), new screen recordings in the screenshots folder are shrunk without an agent: the launchd job `com.user.shrink-recordings` runs `scripts/shrink-new-recordings.py` when that folder changes. Check for an existing small copy before making one.

- **On or off:** `enabled = true` or `false` in `~/.config/shrink-video.conf`. It applies to the next recording. A missing file means on.
- **What it picks up:** files with the macOS `Screen Recording ... .mov` name, modified in the last hour, not handled before and with no small copy yet. Handled names are in `~/.local/state/shrink-video/seen.txt`.
- **Log:** `~/Library/Logs/shrink-recordings.log`. Job status: `launchctl list | grep shrink-recordings`.

## Check before reporting

1. Frame count and duration match between the `before` and `after` lines.
2. Extract a frame that has small text and look at it: `ffmpeg -v error -ss <seconds> -i <out> -frames:v 1 /tmp/claude-safe/frame.png`. If the text is soft, redo it wider.

Report old size, new size, both resolutions, and the output path.

## Past results

| Source | Output | Before | After |
| --- | --- | --- | --- |
| 4064x2324, 32 s game | 4064x2324 | 380 MB | 63 MB |
| 4064x2324, 32 s game | 2560x1464 | 380 MB | 23 MB |
| 2144x2324, 81 s browser | 1600x1734 | 56 MB | 6.4 MB |
| 2144x2324, 81 s browser | 1350x1464 | 56 MB | 5.5 MB |
