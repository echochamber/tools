# shrink-video

A macOS `launchd` watcher and `ffmpeg` script that writes smaller H.264 MP4 copies beside new screen recordings.

Use this on macOS when `Screen Recording ... .mov` files are too large to share and you want automatic small copies.

- **You only want to compress one video without installing a background job:** run [scripts/shrink-video.sh](scripts/shrink-video.sh) directly from the command line.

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
   Controls the on/off switch without restarting launchd.
3. Load the LaunchAgent
   Fills `com.user.shrink-recordings.plist` into `~/Library/LaunchAgents/` and runs `launchctl bootstrap`.

> [!NOTE]
> If the watched folder is Desktop, Documents, or Downloads, allow `python3` under System Settings > Privacy & Security > Files and Folders.

## Use, pause, or shrink by hand

Record with `Cmd+Shift+5`; notifications mark start and finish, and the original `.mov` stays untouched.

- **Output sizing:** Encodes H.264 at 75% width (capped at 2560px); deletes the MP4 if it is not smaller.
- **Backlog safety:** Skips recordings older than one hour so installing does not convert old files.
- **Turn on or off:** Set `enabled = true` or `false` in `~/.config/shrink-video.conf`.

```bash
scripts/shrink-video.sh "video.mov"                # shrink one video at 75% width
scripts/shrink-video.sh "video.mov" --full-size    # keep original resolution with H.264 compression
scripts/shrink-video.sh "video.mov" --width 1280   # shrink to an explicit pixel width
```

> [!NOTE]
> After `./install.sh`, the same script lives at `~/.local/share/shrink-video/scripts/shrink-video.sh`.

## Troubleshoot or uninstall

Check the launchd log if a recording produces no notification within a minute.

```bash
tail -50 ~/Library/Logs/shrink-recordings.log   # read recent watcher output and ffmpeg errors
launchctl list | grep shrink-recordings         # confirm the LaunchAgent is loaded
~/.local/share/shrink-video/uninstall.sh        # stop launchd and remove installed tool files
```

> [!NOTE]
> The watcher matches English macOS names (`Screen Recording ... .mov`); edit `RECORDING` in `scripts/shrink-new-recordings.py` for other locales.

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
| `shrink-video.conf` | Default on/off config copied to ~/.config/shrink-video.conf |
| `scripts/shrink-video.sh` | Encodes one video to a smaller H.264 MP4 |
| `scripts/shrink-new-recordings.py` | Detects settled new recordings and runs the encoder |
| `SKILL.md` | Optional Claude Code skill definition |

<!-- Built by noslop from README.noslop.json. Edit the plan, then run: readme build README.noslop.json -->
