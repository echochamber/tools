#!/usr/bin/env python3
"""Shrink each new macOS or QuickRecorder screen recording in a folder, with a notification at the start and end.

    shrink-new-recordings.py <folder>

launchd runs this whenever the watched folder changes.
Turn it off with `enabled = false` in ~/.config/shrink-video.conf; the file is read on every run.

Python 3.9 compatible: launchd runs it with /usr/bin/python3.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
import time

HOME = Path.home()
CONFIG = Path(os.environ.get("SHRINK_VIDEO_CONFIG", HOME / ".config" / "shrink-video.conf"))
SEEN = Path(os.environ.get("SHRINK_VIDEO_SEEN", HOME / ".local" / "state" / "shrink-video" / "seen.txt"))
SHRINK = Path(__file__).resolve().parent / "shrink-video.sh"
RECORDINGS = (
    re.compile(r"^Screen Recording \d{4}-\d\d-\d\d at [\d.]+(\s[AP]M)?( \(?\d+\)?)?\.mov$"),
    re.compile(r"^Recording at \d{4}-\d\d-\d\d [\d.]+(\s[AP]M)?( \(?\d+\)?)?\.(mov|mp4)$"),
)
SHRUNK_MARKER = "shrink-video"
MAX_AGE_S = 3600  # keeps a first run, or turning it back on, from converting the old backlog
SETTLE_TIMEOUT_S = 120


def enabled() -> bool:
    try:
        text = CONFIG.read_text()
    except FileNotFoundError:
        return True
    match = re.search(r"^\s*enabled\s*=\s*[\"']?(\w+)", text, re.MULTILINE | re.IGNORECASE)
    return not match or match.group(1).lower() not in {"false", "off", "no", "0"}


def notify(title: str, body: str) -> None:
    script = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"
    subprocess.run(["osascript", "-e", script, title, body], capture_output=True)


def seen() -> set[str]:
    try:
        return set(SEEN.read_text().splitlines())
    except FileNotFoundError:
        return set()


def mark_seen(path: Path) -> None:
    SEEN.parent.mkdir(parents=True, exist_ok=True)
    with SEEN.open("a") as handle:
        handle.write(path.name + "\n")


def is_recording_name(name: str) -> bool:
    return any(pattern.match(name) for pattern in RECORDINGS)


def already_shrunk(path: Path) -> bool:
    prefix = re.sub(r"\s", "-", path.stem).lower() + "-"
    return any(
        p != path and p.name.startswith(prefix) and p.suffix == ".mp4"
        for p in path.parent.iterdir()
    )


def has_shrunk_marker(path: Path) -> bool:
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format_tags=comment",
            "-of",
            "default=nw=1:nk=1",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    return probe.returncode == 0 and probe.stdout.strip() == SHRUNK_MARKER


def has_video_stream(path: Path) -> bool:
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_type",
            "-of",
            "default=nw=1:nk=1",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    return probe.returncode == 0 and probe.stdout.strip() == "video"


def pending(folder: Path) -> list[Path]:
    done, now, found = seen(), time.time(), []
    for path in folder.iterdir():
        if not is_recording_name(path.name) or path.name in done:
            continue
        try:
            if now - path.stat().st_mtime < MAX_AGE_S and not already_shrunk(path):
                found.append(path)
        except FileNotFoundError:
            continue
    return sorted(found)


def settled(path: Path) -> bool:
    """True once the file has stopped growing and ffprobe can read it."""
    deadline, last = time.time() + SETTLE_TIMEOUT_S, -1
    while time.time() < deadline:
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return False
        if size and size == last:
            probe = subprocess.run(["ffprobe", "-v", "error", str(path)], capture_output=True)
            if probe.returncode == 0:
                return True
        last = size
        time.sleep(1)
    return False


def megabytes(size: int) -> str:
    mb = size / 1e6
    return f"{mb:.0f} MB" if mb >= 10 else f"{mb:.1f} MB"


def shrink(path: Path) -> bool:
    mark_seen(path)
    before = path.stat().st_size
    notify("Shrinking recording", f"{megabytes(before)}, {path.name}")
    result = subprocess.run([str(SHRINK), str(path)], capture_output=True, text=True)
    print(f"{time.strftime('%F %T')} {path.name}\n{result.stdout}{result.stderr}", flush=True)
    if result.returncode != 0:
        notify("Could not shrink recording", f"The original is untouched: {path.name}")
        return False
    out = Path(result.stdout.splitlines()[-1])
    after = out.stat().st_size
    if after >= before:
        out.unlink()
        notify("Recording was already small", f"Kept only the original: {path.name}")
        return True
    notify("Recording shrunk", f"{megabytes(before)} to {megabytes(after)}: {out.name}")
    return True


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        raise SystemExit("usage: shrink-new-recordings.py <folder>")
    folder, ok, skipped = Path(argv[0]), True, set()
    # Rescan after each encode: a recording can land while one is running.
    while enabled():
        todo = [p for p in pending(folder) if p.name not in skipped]
        if not todo:
            break
        if settled(todo[0]):
            if has_shrunk_marker(todo[0]) or not has_video_stream(todo[0]):
                mark_seen(todo[0])
                continue
            ok = shrink(todo[0]) and ok
        else:
            skipped.add(todo[0].name)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
