#!/bin/bash
# Stop and remove the shrink-recordings launchd job. Leaves your videos alone.
set -u
label=com.user.shrink-recordings
launchctl bootout "gui/$(id -u)/$label" 2>/dev/null
rm -f "$HOME/Library/LaunchAgents/$label.plist"
rm -rf "$HOME/.local/share/shrink-video" "$HOME/.local/state/shrink-video"
echo "Removed. ~/.config/shrink-video.conf and the log in ~/Library/Logs are left in place."
