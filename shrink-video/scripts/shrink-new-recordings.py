#!/usr/bin/env python3
"""Shrink and auto-title new macOS/QuickRecorder recordings and PNG screenshots in a folder.

    shrink-new-recordings.py [--backfill] <folder>

launchd runs this whenever the watched folder changes.
Configure via ~/.config/shrink-video.conf (`enabled`, `auto_title`, `title_screenshots`,
`keep_raw`); the file is read on every run.

Python 3.9 compatible: launchd runs it with /usr/bin/python3.
"""

from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib

HOME = Path.home()
CONFIG = Path(os.environ.get("SHRINK_VIDEO_CONFIG", HOME / ".config" / "shrink-video.conf"))
STATE_DIR = Path(os.environ.get("SHRINK_VIDEO_STATE_DIR", HOME / ".local" / "state" / "shrink-video"))
SEEN = Path(os.environ.get("SHRINK_VIDEO_SEEN", STATE_DIR / "seen.txt"))
LOCK = Path(os.environ.get("SHRINK_VIDEO_LOCK", STATE_DIR / "lock"))
SCRIPTS_DIR = Path(__file__).resolve().parent
SHRINK = SCRIPTS_DIR / "shrink-video.sh"
TITLER = SCRIPTS_DIR / "title-video.py"

VIDEO_PATTERNS = (
    re.compile(
        r"^Screen Recording (?P<date>\d{4}-\d\d-\d\d) at (?P<h>\d{1,2})\.(?P<m>\d\d)\.(?P<s>\d\d)"
        r"(?:\s(?P<ampm>[AP]M))?( \(?\d+\)?)?\.mov$"
    ),
    re.compile(
        r"^Recording at (?P<date>\d{4}-\d\d-\d\d) (?P<h>\d{1,2})\.(?P<m>\d\d)\.(?P<s>\d\d)"
        r"(?:\s(?P<ampm>[AP]M))?( \(?\d+\)?)?\.(mov|mp4)$"
    ),
)
IMAGE_PATTERNS = (
    re.compile(
        r"^Screenshot (?P<date>\d{4}-\d\d-\d\d) at (?P<h>\d{1,2})\.(?P<m>\d\d)\.(?P<s>\d\d)"
        r"(?:\s(?P<ampm>[AP]M))?( \(?\d+\)?)?\.png$"
    ),
)
SHRUNK_MARKER = "shrink-video"
SOURCE_PREFIX = "shrink-video-source:"
VIDEOS_SUBDIR = "videos"
PICTURES_SUBDIR = "pictures"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_AGE_S = 3600  # keeps a first run, or turning it back on, from converting the old backlog
SETTLE_TIMEOUT_S = 120
TITLE_TIMEOUT_S = 30


def _config_bool(key: str, default: bool = True) -> bool:
    try:
        text = CONFIG.read_text()
    except FileNotFoundError:
        return default
    match = re.search(rf"^\s*{re.escape(key)}\s*=\s*[\"']?(\w+)", text, re.MULTILINE | re.IGNORECASE)
    if not match:
        return default
    return match.group(1).lower() not in {"false", "off", "no", "0"}


def enabled() -> bool:
    return _config_bool("enabled", default=True)


def auto_title_enabled() -> bool:
    return _config_bool("auto_title", default=True)


def title_screenshots_enabled() -> bool:
    return _config_bool("title_screenshots", default=True)


def keep_raw_enabled() -> bool:
    return _config_bool("keep_raw", default=False)


def notify(title: str, body: str) -> None:
    script = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"
    subprocess.run(["osascript", "-e", script, title, body], capture_output=True)


def seen() -> set[str]:
    try:
        return set(SEEN.read_text().splitlines())
    except FileNotFoundError:
        return set()


def mark_seen(name: str) -> None:
    SEEN.parent.mkdir(parents=True, exist_ok=True)
    with SEEN.open("a") as handle:
        handle.write(name + "\n")


def match_video(name: str) -> re.Match[str] | None:
    for pattern in VIDEO_PATTERNS:
        match = pattern.match(name)
        if match:
            return match
    return None


def match_image(name: str) -> re.Match[str] | None:
    for pattern in IMAGE_PATTERNS:
        match = pattern.match(name)
        if match:
            return match
    return None


def is_recording_name(name: str) -> bool:
    return match_video(name) is not None


def is_screenshot_name(name: str) -> bool:
    return match_image(name) is not None


def original_timestamps(path: Path) -> tuple[str, str]:
    """Return (local_iso, utc_iso) parsed from capture filename or file mtime."""
    match = match_video(path.name) or match_image(path.name)
    local_tz = datetime.now().astimezone().tzinfo
    if match:
        hour = int(match.group("h"))
        minute = int(match.group("m"))
        second = int(match.group("s"))
        ampm = match.group("ampm")
        if ampm == "PM" and hour != 12:
            hour += 12
        elif ampm == "AM" and hour == 12:
            hour = 0
        year, month, day = (int(part) for part in match.group("date").split("-"))
        dt = datetime(year, month, day, hour, minute, second, tzinfo=local_tz)
    else:
        st = path.stat()
        ts = getattr(st, "st_birthtime", st.st_mtime)
        dt = datetime.fromtimestamp(ts, tz=local_tz)
    local_iso = dt.isoformat(timespec="seconds")
    utc_iso = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return local_iso, utc_iso


def fallback_stem(kind: str, local_iso: str) -> str:
    stamp = local_iso[:16].replace("T", "-").replace(":", ".")
    return f"{kind}-{stamp}"


def capture_frontmost_app() -> tuple[str, str]:
    """Return (display_name, bundle_id) of the frontmost macOS app without TCC prompts."""
    try:
        front = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True, timeout=2)
        asn = front.stdout.strip()
        if front.returncode != 0 or not asn:
            return "", ""
        info = subprocess.run(
            ["lsappinfo", "info", "-only", "name", "-only", "bundleid", asn],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if info.returncode != 0:
            return "", ""
        name_m = re.search(r'"LSDisplayName"="([^"]+)"', info.stdout)
        bundle_m = re.search(r'"CFBundleIdentifier"="([^"]+)"', info.stdout)
        return (name_m.group(1) if name_m else ""), (bundle_m.group(1) if bundle_m else "")
    except (subprocess.TimeoutExpired, OSError):
        return "", ""


def build_description(orig_name: str, local_iso: str, app_name: str, bundle_id: str) -> str:
    parts = [f"{SOURCE_PREFIX}{orig_name}", f"recorded:{local_iso}"]
    if app_name:
        app_part = f"{app_name} ({bundle_id})" if bundle_id else app_name
        parts.append(f"app:{app_part}")
    return " | ".join(parts)


def _ffprobe_tag(path: Path, tag: str) -> str:
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            f"format_tags={tag}",
            "-of",
            "default=nw=1:nk=1",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    return probe.stdout.strip() if probe.returncode == 0 else ""


def has_shrunk_marker(path: Path) -> bool:
    return _ffprobe_tag(path, "comment") == SHRUNK_MARKER


def probe_video_stats(path: Path) -> dict[str, object] | None:
    """Return video width, height, packets, duration, and audio presence for verification."""
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-count_packets",
            "-show_entries",
            "stream=codec_type,width,height,nb_read_packets:format=duration,size",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        return None
    try:
        data = json.loads(probe.stdout)
    except ValueError:
        return None
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video:
        return None
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    fmt = data.get("format") or {}
    try:
        width = int(video.get("width") or 0)
        height = int(video.get("height") or 0)
        packets = int(video.get("nb_read_packets") or 0)
        duration = float(fmt.get("duration") or 0.0)
        size = int(fmt.get("size") or path.stat().st_size)
    except (TypeError, ValueError, OSError):
        return None
    return {
        "width": width,
        "height": height,
        "packets": packets,
        "duration": duration,
        "size": size,
        "has_audio": has_audio,
    }


def verify_shrunk(before: dict[str, object], after: dict[str, object] | None) -> tuple[bool, str]:
    if not after:
        return False, "ffprobe failed on shrunk output"
    if int(after["size"]) <= 0 or int(after["width"]) <= 0 or int(after["height"]) <= 0:
        return False, "shrunk output has invalid dimensions or zero size"
    b_packets, a_packets = int(before["packets"]), int(after["packets"])
    if b_packets > 0:
        tol = max(2, int(b_packets * 0.01))
        if abs(a_packets - b_packets) > tol:
            return False, f"frame count mismatch ({b_packets} -> {a_packets})"
    b_dur, a_dur = float(before["duration"]), float(after["duration"])
    if b_dur > 0:
        dur_tol = max(1.0, b_dur * 0.02)
        if abs(a_dur - b_dur) > dur_tol:
            return False, f"duration mismatch ({b_dur:.2f}s -> {a_dur:.2f}s)"
    if bool(before["has_audio"]) and not bool(after["has_audio"]):
        return False, "audio stream missing in shrunk output"
    return True, "ok"


def pending(folder: Path, *, backfill: bool = False) -> list[tuple[str, Path]]:
    done = set() if backfill else seen()
    now, found = time.time(), []
    want_images = title_screenshots_enabled()
    for path in folder.iterdir():
        if path.name in done:
            continue
        if is_recording_name(path.name):
            kind = "video"
        elif want_images and is_screenshot_name(path.name):
            kind = "image"
        else:
            continue
        try:
            if backfill or now - path.stat().st_mtime < MAX_AGE_S:
                found.append((kind, path))
        except FileNotFoundError:
            continue
    if backfill:
        return sorted(found, key=lambda item: (original_timestamps(item[1])[0], item[1].name))
    return sorted(found, key=lambda item: item[1].name)


def settled_video(path: Path) -> bool:
    """True once the video has stopped growing and ffprobe can read it."""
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


def settled_image(path: Path) -> bool:
    """True once the PNG has stopped growing and has a valid PNG header and IEND chunk."""
    deadline, last = time.time() + 30, -1
    while time.time() < deadline:
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return False
        if size and size == last:
            try:
                data = path.read_bytes()
            except OSError:
                return False
            if data.startswith(PNG_SIGNATURE) and b"IEND" in data[-16:]:
                return True
        last = size
        time.sleep(1)
    return False


def megabytes(size: int) -> str:
    mb = size / 1e6
    return f"{mb:.0f} MB" if mb >= 10 else f"{mb:.1f} MB"


def _find_uv() -> str | None:
    found = shutil.which("uv")
    if found:
        return found
    candidate = HOME / ".local" / "bin" / "uv"
    return str(candidate) if candidate.is_file() else None


def generate_title_slug(media: Path, context: str = "") -> str | None:
    if not auto_title_enabled() or not TITLER.is_file():
        return None
    uv = _find_uv()
    if not uv:
        print("title-video skipped: uv not found on PATH", flush=True)
        return None
    cmd = [uv, "run", "--script", str(TITLER), str(media)]
    if context:
        cmd.extend(["--context", context])
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=TITLE_TIMEOUT_S)
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(f"title-video skipped: {exc}", flush=True)
        return None
    if result.returncode != 0:
        err = (result.stderr or "").strip().splitlines()
        reason = err[-1] if err else f"exit {result.returncode}"
        print(f"title-video skipped: {reason}", flush=True)
        return None
    slug = result.stdout.strip()
    return slug or None


def unique_path(folder: Path, stem: str, suffix: str) -> Path:
    candidate = folder / f"{stem}{suffix}"
    counter = 2
    while candidate.exists():
        candidate = folder / f"{stem}-{counter}{suffix}"
        counter += 1
    return candidate


def inject_png_text_metadata(src: Path, dst: Path, metadata: dict[str, str]) -> None:
    """Losslessly copy a PNG while inserting standard tEXt chunks before IEND."""
    data = src.read_bytes()
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError(f"not a PNG: {src}")
    pos = len(PNG_SIGNATURE)
    chunks: list[bytes] = [PNG_SIGNATURE]
    inserted = False
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        chunk_type = data[pos + 4 : pos + 8]
        chunk_end = pos + 12 + length
        if chunk_end > len(data):
            raise ValueError(f"truncated PNG chunk in {src}")
        if chunk_type == b"IEND" and not inserted:
            for key, value in metadata.items():
                if not value:
                    continue
                payload = key.encode("latin-1", errors="ignore") + b"\x00" + value.encode("latin-1", errors="ignore")
                crc = zlib.crc32(b"tEXt" + payload) & 0xFFFFFFFF
                chunks.append(struct.pack(">I", len(payload)) + b"tEXt" + payload + struct.pack(">I", crc))
            inserted = True
        chunks.append(data[pos:chunk_end])
        pos = chunk_end
    if not inserted:
        raise ValueError(f"missing IEND chunk in {src}")
    dst.write_bytes(b"".join(chunks))


def remux_with_metadata(src: Path, dst: Path, creation_time: str, description: str) -> bool:
    """Stream-copy a video with metadata tags (used when original is already smaller than re-encode)."""
    proc = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-n",
            "-i",
            str(src),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            "-metadata",
            f"comment={SHRUNK_MARKER}",
            "-metadata",
            f"description={description}",
            "-metadata",
            f"creation_time={creation_time}",
            str(dst),
        ],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0 and dst.exists() and dst.stat().st_size > 0


def process_video(path: Path, *, backfill: bool = False) -> bool:
    orig_name = path.name
    mark_seen(orig_name)
    before_stats = probe_video_stats(path)
    if not before_stats:
        return True
    if has_shrunk_marker(path):
        return True

    st = path.stat()
    before_size = st.st_size
    local_iso, utc_iso = original_timestamps(path)
    app_name, bundle_id = ("", "") if backfill else capture_frontmost_app()
    description = build_description(orig_name, local_iso, app_name, bundle_id)
    context = f"Active app: {app_name}" if app_name else ""

    if not backfill:
        notify("Shrinking recording", f"{megabytes(before_size)}, {orig_name}")
    work_dir = Path(tempfile.mkdtemp(prefix=".shrink-video-work.", dir=path.parent))
    try:
        staged = work_dir / "shrunk.mp4"
        result = subprocess.run(
            [
                str(SHRINK),
                str(path),
                "--out",
                str(staged),
                "--creation-time",
                utc_iso,
                "--description",
                description,
            ],
            capture_output=True,
            text=True,
        )
        print(f"{time.strftime('%F %T')} {orig_name}\n{result.stdout}{result.stderr}", flush=True)
        if result.returncode != 0 or not staged.exists():
            if not backfill:
                notify("Could not shrink recording", f"Kept original: {orig_name}")
            return False

        after_stats = probe_video_stats(staged)
        ok, reason = verify_shrunk(before_stats, after_stats)
        if not ok:
            print(f"verification failed for {orig_name}: {reason}; keeping original", flush=True)
            if not backfill:
                notify("Shrink check failed", f"Kept original: {orig_name}")
            return False

        after_size = int(after_stats["size"]) if after_stats else staged.stat().st_size
        final_staged = staged
        used_raw_remux = False
        if after_size >= before_size:
            remuxed = work_dir / f"remux{path.suffix}"
            if remux_with_metadata(path, remuxed, utc_iso, description):
                remux_stats = probe_video_stats(remuxed)
                remux_ok, _ = verify_shrunk(before_stats, remux_stats)
                if remux_ok:
                    final_staged = remuxed
                    after_size = remuxed.stat().st_size
                    used_raw_remux = True

        slug = generate_title_slug(final_staged, context=context) or fallback_stem("recording", local_iso)
        dest_dir = path.parent / VIDEOS_SUBDIR
        dest_dir.mkdir(parents=True, exist_ok=True)
        out = unique_path(dest_dir, slug, final_staged.suffix)
        os.replace(final_staged, out)
        os.utime(out, (st.st_atime, st.st_mtime))
        if not keep_raw_enabled():
            path.unlink()
        print(f"saved: {out}", flush=True)
        if not backfill:
            if used_raw_remux:
                notify("Recording titled", f"Already small ({megabytes(after_size)}): {out.name}")
            else:
                notify("Recording shrunk", f"{megabytes(before_size)} to {megabytes(after_size)}: {out.name}")
        return True
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def process_image(path: Path, *, backfill: bool = False) -> bool:
    orig_name = path.name
    mark_seen(orig_name)
    st = path.stat()
    local_iso, _ = original_timestamps(path)
    app_name, bundle_id = ("", "") if backfill else capture_frontmost_app()
    description = build_description(orig_name, local_iso, app_name, bundle_id)
    context = f"Active app: {app_name}" if app_name else ""

    slug = generate_title_slug(path, context=context) or fallback_stem("screenshot", local_iso)
    dest_dir = path.parent / PICTURES_SUBDIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = unique_path(dest_dir, slug, ".png")

    work_dir = Path(tempfile.mkdtemp(prefix=".shrink-video-work.", dir=path.parent))
    try:
        staged = work_dir / "titled.png"
        meta = {
            "Comment": SHRUNK_MARKER,
            "Creation Time": local_iso,
            "Source": orig_name,
            "Description": description,
        }
        if app_name:
            meta["Application"] = f"{app_name} ({bundle_id})" if bundle_id else app_name
        inject_png_text_metadata(path, staged, meta)
        if not staged.exists() or staged.stat().st_size < st.st_size:
            raise RuntimeError("staged PNG smaller than original")
        os.replace(staged, out)
        os.utime(out, (st.st_atime, st.st_mtime))
        path.unlink()
        print(f"{time.strftime('%F %T')} {orig_name} -> {out.name}", flush=True)
        return True
    except Exception as exc:
        print(f"screenshot titling failed for {orig_name}: {exc}", flush=True)
        return False
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def main(argv: list[str]) -> int:
    backfill = "--backfill" in argv
    args = [a for a in argv if a != "--backfill"]
    if len(args) != 1:
        raise SystemExit("usage: shrink-new-recordings.py [--backfill] <folder>")
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with LOCK.open("w") as lock_handle:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        folder, ok, skipped = Path(args[0]), True, set()
        # Rescan after each item: a new capture can land while one is running.
        while enabled():
            todo = [(kind, p) for kind, p in pending(folder, backfill=backfill) if p.name not in skipped]
            if not todo:
                break
            kind, target = todo[0]
            if kind == "video":
                if backfill or settled_video(target):
                    ok = process_video(target, backfill=backfill) and ok
                else:
                    skipped.add(target.name)
            else:
                if backfill or settled_image(target):
                    ok = process_image(target, backfill=backfill) and ok
                else:
                    skipped.add(target.name)
        return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
