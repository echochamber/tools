# shrink-video

A macOS `launchd` watcher and `ffmpeg` script that shrinks new screen recordings into verified H.264 MP4s and organizes captures.

Use this on macOS when Screen Recording or QuickRecorder captures are too large to share and you want automatic compression.

- **You only want to compress one video without installing a background job:** run [scripts/shrink-video.sh](scripts/shrink-video.sh) directly from the command line.
- **You are a coding agent:** read [SKILL.md](SKILL.md) instead.

## Install automatic shrinking

Needs macOS and `ffmpeg` (`brew install ffmpeg`); copies itself to `~/.local/share/shrink-video` so you can delete the zip.

```bash
brew install ffmpeg                # install ffmpeg if missing
./install.sh                       # watch your macOS screenshot folder and load launchd
./install.sh ~/Movies/Recordings   # watch a custom folder instead
```

1. Copy files to ~/.local/share/shrink-video
   Deleting the unzipped download folder will not break the job.
2. Create ~/.config/shrink-video.conf
   Controls `enabled`, `keep_raw`, `title_screenshots`, and `auto_title` without restarting launchd.
3. Load the LaunchAgent
   Fills `com.user.shrink-recordings.plist` into `~/Library/LaunchAgents/` and runs `launchctl bootstrap`.

> [!NOTE]
> If the watched folder is Desktop, Documents, or Downloads, allow `python3` under System Settings > Privacy & Security > Files and Folders.

## Configure watching or shrink by hand

New Screen Recordings, QuickRecorder videos, and PNG screenshots move into `videos/` and `pictures/` inside the watched folder.

- **Compression and safety:** Encodes H.264 at 75% width (2560px max), verifies frames, duration, and audio, or remuxes if already smaller.
- **Raw file cleanup:** Removes raw videos only after verification passes; set `keep_raw = true` in `~/.config/shrink-video.conf` to keep them.
- **Screenshots and metadata:** Tags timestamps, source name, frontmost app, and `comment=shrink-video`; set `title_screenshots = false` to skip PNGs.
- **Naming and backlog:** Skips files older than one hour (unless `--backfill` is passed) and falls back to timestamp stems without `title-video.py`.

```bash
scripts/shrink-video.sh "video.mov"                         # shrink one video beside the untouched original
scripts/shrink-video.sh "video.mov" --full-size             # keep original resolution with H.264 compression
scripts/shrink-video.sh "video.mov" --width 1280            # shrink to an explicit pixel width
scripts/shrink-new-recordings.py --backfill ~/Screenshots   # process older captures in a folder once
```

> [!NOTE]
> Pause automatic processing any time by setting `enabled = false` in `~/.config/shrink-video.conf`.

## Troubleshoot or uninstall

Check the launchd log if a capture produces no notification within a minute.

```bash
tail -50 ~/Library/Logs/shrink-recordings.log   # read recent watcher output and ffmpeg errors
launchctl list | grep shrink-recordings         # confirm the LaunchAgent is loaded
~/.local/share/shrink-video/uninstall.sh        # stop launchd and remove installed tool files
```

> [!NOTE]
> Matches English macOS and QuickRecorder names; edit `VIDEO_PATTERNS` and `IMAGE_PATTERNS` in `scripts/shrink-new-recordings.py` for other locales.

<details>
<summary>Optional: link SKILL.md for Claude Code</summary>

Run `mkdir -p ~/.claude/skills && ln -s ~/.local/share/shrink-video ~/.claude/skills/shrink-video` to expose `SKILL.md` inside Claude Code.

</details>

## Files in this folder

Every script and template needed for standalone installation lives here.

| File | Purpose |
| --- | --- |
| `install.sh` | Copies tool files, writes plist, and loads launchd |
| `uninstall.sh` | Unloads launchd job and removes installed files |
| `com.user.shrink-recordings.plist` | LaunchAgent template watched on your recordings folder |
| `shrink-video.conf` | Default config copied to ~/.config/shrink-video.conf |
| `scripts/shrink-video.sh` | Encodes one video to a smaller H.264 MP4 |
| `scripts/shrink-new-recordings.py` | Watches, shrinks, verifies, tags, and organizes new captures |
| `SKILL.md` | Optional Claude Code skill definition |

<!-- Built by noslop from README.noslop.json. Edit the plan, then run: readme build README.noslop.json -->
