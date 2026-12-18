#!/bin/zsh
# Install or uninstall the local agent-telemetry launchd receiver (127.0.0.1:4320)
# and symlink agent-otel into ~/.local/bin/agent-otel.
#
# Usage:
#   ./install.sh              copy to ~/.local/share/agent-telemetry/app, install launchd agent and CLI symlink
#   ./install.sh --in-place   run directly from this directory instead of copying to ~/.local/share/agent-telemetry/app
#   ./install.sh --print      print generated plist without modifying anything
#   ./install.sh --uninstall  unload and remove launchd agent and installed app files (keeps telemetry data)
set -euo pipefail

HERE=${0:A:h}
LABEL=com.user.agent-telemetry
PLIST_DST=$HOME/Library/LaunchAgents/$LABEL.plist
DATA_DIR=$HOME/.local/share/agent-telemetry
APP_DIR=$DATA_DIR/app
BIN_LINK=$HOME/.local/bin/agent-otel

mode=install
in_place=0
for arg in "$@"; do
  case $arg in
    --print) mode=print ;;
    --uninstall) mode=uninstall ;;
    --in-place) in_place=1 ;;
    *) print -u2 "usage: install.sh [--in-place] [--print | --uninstall]"; exit 2 ;;
  esac
done

if [[ $(uname -s) != Darwin ]]; then
  print -u2 "install.sh targets macOS launchd. On Linux, run 'node receiver.mjs' under systemd and symlink agent-otel into ~/.local/bin."
  exit 1
fi

if [[ $mode == uninstall ]]; then
  launchctl bootout gui/$(id -u)/$LABEL 2>/dev/null || true
  rm -f $PLIST_DST $BIN_LINK
  rm -rf $APP_DIR
  print "Uninstalled $LABEL (telemetry data in $DATA_DIR was kept)"
  exit 0
fi

node_path=$(command -v node) || { print -u2 "install.sh: no node on PATH"; exit 1 }
# Only dereference ephemeral multishell shims (like fnm); keep stable Homebrew/Volta paths intact.
if [[ $node_path == *fnm_multishells* ]]; then
  node_path=${node_path:A}
fi
path_value=${node_path:h}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin

tool_dir=$APP_DIR
if [[ $in_place == 1 ]]; then
  tool_dir=$HERE
fi

plist=$(python3 - "$HERE/$LABEL.plist" "$node_path" "$tool_dir" "$DATA_DIR" "$path_value" <<'PY'
import plistlib, sys
tpl, node_path, tool_dir, data_dir, path_val = sys.argv[1:6]
subs = {
    "__NODE__": node_path,
    "__TOOL_DIR__": tool_dir,
    "__DATA_DIR__": data_dir,
    "__PATH__": path_val,
}
def walk(v):
    if isinstance(v, str):
        for k, rep in subs.items():
            v = v.replace(k, rep)
        return v
    if isinstance(v, list):
        return [walk(x) for x in v]
    if isinstance(v, dict):
        return {k: walk(val) for k, val in v.items()}
    return v
with open(tpl, "rb") as fh:
    data = walk(plistlib.load(fh))
sys.stdout.buffer.write(plistlib.dumps(data, fmt=plistlib.FMT_XML))
PY
)

if [[ $mode == print ]]; then
  print -r -- $plist
  exit 0
fi

mkdir -p -m 700 $DATA_DIR
chmod 700 $DATA_DIR
mkdir -p $HOME/Library/LaunchAgents $HOME/.local/bin
if [[ $in_place == 0 && $HERE != $APP_DIR ]]; then
  mkdir -p $APP_DIR
  rsync -a --delete --exclude __pycache__ --exclude .DS_Store --exclude publish.json "$HERE/" "$APP_DIR/"
fi
chmod +x $tool_dir/agent-otel $tool_dir/receiver.mjs $tool_dir/skill-hook.py $tool_dir/ship-antigravity.py $tool_dir/install.sh
ln -sf $tool_dir/agent-otel $BIN_LINK

launchctl bootout gui/$(id -u)/$LABEL 2>/dev/null || true
print -r -- $plist > $PLIST_DST
plutil -lint $PLIST_DST >/dev/null
launchctl bootstrap gui/$(id -u) $PLIST_DST

print "Installed $LABEL -> http://127.0.0.1:4320/v1/logs"
print "App files     -> $tool_dir"
print "Symlinked CLI -> $BIN_LINK"
print "Data & logs   -> $DATA_DIR"
print "Optional overrides -> $HOME/.config/agent-telemetry/config.json"

if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
  print ""
  print "Note: ~/.local/bin is not on your PATH. Add this to ~/.zshrc to run 'agent-otel' directly:"
  print '  export PATH="$HOME/.local/bin:$PATH"'
fi
