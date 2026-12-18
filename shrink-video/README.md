# shrink-video: small copies of Mac screen recordings

## Is this for you

Use this if your macOS screen recordings (`Screen Recording ... .mov`) are too big to share. Once installed, every new recording gets a much smaller `.mp4` beside it automatically, usually 5 to 15 times smaller, with UI text still readable. The original is never changed.

You can also shrink any video by hand with `scripts/shrink-video.sh`, without installing the automatic part.

## What you need

- macOS (uses `launchd`, the built-in Mac job runner).
- `ffmpeg`: `brew install ffmpeg`. Install Homebrew first from https://brew.sh if you don't have it.

## Install the automatic shrinking

```sh
cd path/to/unzipped/shrink-video
./install.sh
```

`install.sh` does four things:

1. Copies this folder to `~/.local/share/shrink-video`, so you can delete the unzipped copy afterwards.
2. Creates the on/off setting at `~/.config/shrink-video.conf`.
3. Writes a launchd job file to `~/Library/LaunchAgents/com.user.shrink-recordings.plist`, filled in from the template `com.user.shrink-recordings.plist` in this folder. The job runs the shrink script whenever a file appears in your recordings folder.
4. Loads the job with `launchctl bootstrap`, so it starts now and after every login.

It watches the folder macOS saves screenshots and recordings to (set in the Screenshot app, `Cmd+Shift+5`, under Options; usually `~/Desktop`). To watch a different folder:

```sh
./install.sh ~/Movies/Recordings
```

Run `install.sh` again any time to change the folder or reinstall.

### First run: allow folder access

If the watched folder is Desktop, Documents or Downloads, macOS may block the background job from reading it. Make a short test recording. If no notification appears within a minute, open System Settings > Privacy & Security > Files and Folders (or Full Disk Access) and allow `python3`, then try again.

## Using it

Record the screen as usual (`Cmd+Shift+5`). You get a notification when shrinking starts and another when it's done. The small copy is named like `screen-recording-2026-12-17-at-10.15.02-am-1600.mp4` (the number is its width in pixels).

- Only recordings made in the last hour are picked up, so installing doesn't convert your whole backlog.
- If the small copy would not be smaller, it is deleted and only the original is kept.

## Turn it on or off

Edit `~/.config/shrink-video.conf` and set `enabled = true` or `enabled = false`. The next recording uses the new value; nothing needs restarting.

## Shrink a video by hand

```sh
~/.local/share/shrink-video/scripts/shrink-video.sh "path/to/video.mov"
```

- Default: 75% of the original width (at most 2560 pixels), H.264.
- Same size, just better compression: add `--full-size`.
- Smaller still: add `--width 1280` (any width).

## If a recording was not shrunk

1. Check the log: `tail -50 ~/Library/Logs/shrink-recordings.log`
2. Check the job is loaded: `launchctl list | grep shrink-recordings`
3. Check the folder access step above.
4. The automatic job only recognizes the English macOS name format, `Screen Recording <date> at <time>.mov`. On a Mac set to another language, the pattern `RECORDING` near the top of `scripts/shrink-new-recordings.py` needs changing to match.

## Uninstall

```sh
~/.local/share/shrink-video/uninstall.sh
```

This stops the job and removes the installed files. Your recordings and small copies stay.

## Optional: use it from Claude Code

`SKILL.md` is a Claude Code skill. To let Claude shrink videos on request, link the installed folder into your skills folder:

```sh
mkdir -p ~/.claude/skills
ln -s ~/.local/share/shrink-video ~/.claude/skills/shrink-video
```

## What's in this folder

| File | Purpose |
| --- | --- |
| `install.sh` | Installs everything above |
| `uninstall.sh` | Removes it |
| `com.user.shrink-recordings.plist` | launchd job template |
| `shrink-video.conf` | On/off setting |
| `scripts/shrink-video.sh` | Shrinks one video |
| `scripts/shrink-new-recordings.py` | Finds new recordings and shrinks them |
| `SKILL.md` | Optional Claude Code skill |
