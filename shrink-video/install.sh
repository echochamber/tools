#!/bin/bash
# Install shrink-video and the launchd job that shrinks new screen recordings.
# Usage: ./install.sh [folder-to-watch]   (default: your macOS screenshot folder)
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
dest="$HOME/.local/share/shrink-video"
label=com.user.shrink-recordings
plist="$HOME/Library/LaunchAgents/$label.plist"
log="$HOME/Library/Logs/shrink-recordings.log"

folder=${1:-$(defaults read com.apple.screencapture location 2>/dev/null || echo "$HOME/Desktop")}
folder=${folder/#\~/$HOME}
[ -d "$folder" ] || { echo "folder not found: $folder" >&2; exit 1; }

command -v ffmpeg >/dev/null || PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
command -v ffmpeg >/dev/null || { echo "ffmpeg not found. Install it first: brew install ffmpeg" >&2; exit 1; }

# Copy the tool somewhere stable, so deleting the unzipped folder does not break the job.
mkdir -p "$dest" "$HOME/.config" "$HOME/Library/LaunchAgents"
if [ "$here" != "$dest" ]; then
  rsync -a --exclude install.sh "$here/" "$dest/"
  cp "$here/install.sh" "$dest/"
fi
chmod +x "$dest/scripts/"*
[ -e "$HOME/.config/shrink-video.conf" ] || cp "$dest/shrink-video.conf" "$HOME/.config/shrink-video.conf"

sed -e "s|__INSTALL_DIR__|$dest|g" -e "s|__FOLDER__|$folder|g" -e "s|__LOG__|$log|g" \
  "$dest/$label.plist" > "$plist"
plutil -lint "$plist" >/dev/null

launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$plist"

echo "Installed. Watching: $folder"
echo "Tool:      $dest"
echo "On/off:    $HOME/.config/shrink-video.conf"
echo "Log:       $log"
