#!/usr/bin/env bash
# Install or uninstall chatlog and its local embedding helper.
#
# Usage:
#   ./install.sh              copy chatlog + embed_daemon.py to ~/.local/share/chatlog/app and symlink ~/.local/bin/chatlog
#   ./install.sh --in-place   symlink ~/.local/bin/chatlog directly to this directory without copying
#   ./install.sh --uninstall  remove ~/.local/bin/chatlog and ~/.local/share/chatlog/app (keeps config and cache)
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
DATA_DIR="${HOME}/.local/share/chatlog"
APP_DIR="${DATA_DIR}/app"
BIN_DIR="${HOME}/.local/bin"
BIN_LINK="${BIN_DIR}/chatlog"

mode="install"
in_place=0
for arg in "$@"; do
  case "$arg" in
    --in-place)
      in_place=1
      ;;
    --uninstall)
      mode="uninstall"
      ;;
    -h|--help)
      echo "usage: install.sh [--in-place | --uninstall]"
      exit 0
      ;;
    *)
      echo "usage: install.sh [--in-place | --uninstall]" >&2
      exit 2
      ;;
  esac
done

if [ "$mode" = "uninstall" ]; then
  rm -f "$BIN_LINK"
  rm -rf "$APP_DIR"
  echo "Uninstalled chatlog from $BIN_LINK and $APP_DIR (config in ~/.config/chatlog and cache in ~/.cache/chatlog were kept)."
  exit 0
fi

if [ ! -f "$HERE/chatlog" ] || [ ! -f "$HERE/embed_daemon.py" ]; then
  echo "install.sh: expected chatlog and embed_daemon.py in $HERE" >&2
  exit 1
fi

tool_dir="$APP_DIR"
if [ "$in_place" -eq 1 ]; then
  tool_dir="$HERE"
else
  mkdir -p -m 700 "$DATA_DIR" "$APP_DIR"
  chmod 700 "$DATA_DIR" "$APP_DIR"
  cp "$HERE/chatlog" "$HERE/embed_daemon.py" "$APP_DIR/"
fi

chmod +x "$tool_dir/chatlog" "$tool_dir/embed_daemon.py"
mkdir -p "$BIN_DIR"
ln -sf "$tool_dir/chatlog" "$BIN_LINK"

echo "Installed chatlog:"
echo "  App files -> $tool_dir"
echo "  CLI link  -> $BIN_LINK"
echo "  Config    -> ${HOME}/.config/chatlog/config.json"
echo "  Cache     -> ${HOME}/.cache/chatlog/"

case ":${PATH}:" in
  *":${BIN_DIR}:"*)
    ;;
  *)
    echo ""
    echo "Note: ~/.local/bin is not on your PATH. Add this to your shell rc (e.g. ~/.zshrc or ~/.bashrc):"
    echo '  export PATH="$HOME/.local/bin:$PATH"'
    ;;
esac
