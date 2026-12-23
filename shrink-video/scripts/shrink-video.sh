#!/bin/bash
# Re-encode a screen recording to a much smaller H.264 mp4 beside the original.
# Usage: shrink-video.sh <video> [--width N | --full-size] [--crf N] [--out PATH]
set -euo pipefail

usage() { echo "usage: shrink-video.sh <video> [--width N | --full-size] [--crf N] [--out PATH]" >&2; exit 2; }

src="" width="" full=0 crf=23 out=""
while [ $# -gt 0 ]; do
  case "$1" in
    --width) [ $# -ge 2 ] || usage; width=$2; shift 2 ;;
    --full-size) full=1; shift ;;
    --crf) [ $# -ge 2 ] || usage; crf=$2; shift 2 ;;
    --out) [ $# -ge 2 ] || usage; out=$2; shift 2 ;;
    -*) usage ;;
    *) [ -z "$src" ] || usage; src=$1; shift ;;
  esac
done
[ -n "$src" ] || usage

# macOS puts U+202F, not a space, before AM/PM in recording names, so a retyped path misses.
if [ ! -f "$src" ]; then
  nnbsp=$(printf '\342\200\257')
  alt=$(printf '%s' "$src" | sed -E "s/ ([AP]M)/${nnbsp}\1/")
  [ -f "$alt" ] || { echo "not found: $src" >&2; exit 1; }
  src=$alt
fi

src_w=$(ffprobe -v error -select_streams v:0 -show_entries stream=width -of csv=p=0 "$src" | tr -dc '0-9')
if [ "$full" = 1 ]; then
  width=$src_w
elif [ -z "$width" ]; then
  width=$((src_w * 3 / 4))
  [ "$width" -le 2560 ] || width=2560
fi
[ "$width" -le "$src_w" ] || width=$src_w
width=$((width / 2 * 2))

if [ -z "$out" ]; then
  base=$(basename "${src%.*}" | sed "s/$(printf '\342\200\257')/ /g" | tr ' ' '-' | tr '[:upper:]' '[:lower:]')
  out="$(dirname "$src")/$base-$width.mp4"
fi
[ ! -e "$out" ] || { echo "already exists: $out" >&2; exit 1; }

# Encode in a hidden temp directory so an interrupted run leaves no half-written mp4.
tmpdir=$(mktemp -d "$(dirname "$out")/.shrink-video.XXXXXX")
trap 'rm -rf -- "$tmpdir"' EXIT
trap 'exit 143' TERM INT HUP

ffmpeg -nostdin -v error -n -i "$src" -vf "scale=$width:-2:flags=lanczos" \
  -c:v libx264 -preset slow -crf "$crf" -pix_fmt yuv420p -fps_mode passthrough \
  -c:a aac -movflags +faststart -metadata comment=shrink-video "$tmpdir/out.mp4"
mv -n -- "$tmpdir/out.mp4" "$out"

describe() {
  ffprobe -v error -select_streams v:0 -count_packets \
    -show_entries stream=width,height,nb_read_packets:format=duration,size -of compact=p=0 "$1" | tr '\n' ' '
}
echo "before: $(describe "$src")"
echo "after:  $(describe "$out")"
echo "$out"
