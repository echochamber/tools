#!/bin/zsh
# Install or uninstall the daily janitor launchd agent (com.user.janitor),
# symlink janitor into ~/.local/bin/janitor, and initialize an empty rules file.
#
# Usage:
#   ./install.sh              copy to ~/.local/share/janitor/app, install launchd agent and CLI symlink
#   ./install.sh --in-place   run directly from this directory instead of copying to ~/.local/share/janitor/app
#   ./install.sh --print      print generated plist without modifying anything
#   ./install.sh --uninstall  unload and remove launchd agent and installed app files (keeps config and logs)
set -euo pipefail

HERE=${0:A:h}
LABEL=com.user.janitor
PLIST_DST=$HOME/Library/LaunchAgents/$LABEL.plist
DATA_DIR=$HOME/.local/share/janitor
APP_DIR=$DATA_DIR/app
BIN_LINK=$HOME/.local/bin/janitor
CONFIG_BASE=${XDG_CONFIG_HOME:-$HOME/.config}
CONFIG_DIR=$CONFIG_BASE/janitor
RULES_FILE=$CONFIG_DIR/rules.json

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
  print -u2 "install.sh targets macOS launchd. On Linux, run janitor.py from a systemd timer or cron."
  exit 1
fi

if [[ $mode == uninstall ]]; then
  launchctl bootout gui/$(id -u)/$LABEL 2>/dev/null || true
  rm -f $PLIST_DST $BIN_LINK
  rm -rf $APP_DIR
  print "Uninstalled $LABEL (rules in $RULES_FILE and logs were kept)"
  exit 0
fi

if [[ ! -x /usr/bin/python3 ]]; then
  print -u2 "install.sh: /usr/bin/python3 not found (install Xcode Command Line Tools)"
  exit 1
fi

if ! /usr/bin/python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)'; then
  print -u2 "install.sh: /usr/bin/python3 must be Python 3.9 or newer"
  exit 1
fi

tool_dir=$APP_DIR
if [[ $in_place == 1 ]]; then
  tool_dir=$HERE
fi

plist=$(/usr/bin/python3 - "$HERE/$LABEL.plist" "$tool_dir" "$HOME" <<'PY'
import plistlib
import sys

tpl, tool_dir, home_dir = sys.argv[1:4]
subs = {
    "__TOOL_DIR__": tool_dir,
    "__HOME__": home_dir,
}


def walk(val):
    if isinstance(val, str):
        for key, rep in subs.items():
            val = val.replace(key, rep)
        return val
    if isinstance(val, list):
        return [walk(item) for item in val]
    if isinstance(val, dict):
        return {k: walk(v) for k, v in val.items()}
    return val


with open(tpl, "rb") as fh:
    data = walk(plistlib.load(fh))
sys.stdout.buffer.write(plistlib.dumps(data, fmt=plistlib.FMT_XML))
PY
)

if [[ $mode == print ]]; then
  print -r -- $plist | plutil -lint - >/dev/null
  print -r -- $plist
  exit 0
fi

mkdir -p $HOME/Library/LaunchAgents $HOME/Library/Logs $HOME/.local/bin $CONFIG_DIR
if [[ ! -e $RULES_FILE && ! -L $RULES_FILE ]]; then
  print -r -- "[]" > $RULES_FILE
fi

if [[ $in_place == 0 && $HERE != $APP_DIR ]]; then
  mkdir -p $APP_DIR
  rsync -a --delete \
    --exclude __pycache__ \
    --exclude '*.pyc' \
    --exclude .DS_Store \
    --exclude publish.json \
    --exclude rules.json \
    "$HERE/" "$APP_DIR/"
fi

chmod +x $tool_dir/janitor.py $tool_dir/install.sh
ln -sf $tool_dir/janitor.py $BIN_LINK

launchctl bootout gui/$(id -u)/$LABEL 2>/dev/null || true
print -r -- $plist > $PLIST_DST
plutil -lint $PLIST_DST >/dev/null
launchctl bootstrap gui/$(id -u) $PLIST_DST

print "Installed $LABEL (daily at 05:30)"
print "App files  -> $tool_dir"
print "CLI link   -> $BIN_LINK"
print "Rules file -> $RULES_FILE"
print "Example    -> $tool_dir/rules.example.json"
print "Log file   -> $HOME/Library/Logs/janitor.log"

if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
  print ""
  print "Note: ~/.local/bin is not on your PATH. Add this to ~/.zshrc to run 'janitor' directly:"
  print '  export PATH="$HOME/.local/bin:$PATH"'
fi
