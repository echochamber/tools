#!/usr/bin/env bash
# Install or uninstall publish-tool into ~/.local/bin/publish-tool.
#
# Usage:
#   ./install.sh              copy files to ~/.local/share/publish-tool and symlink ~/.local/bin/publish-tool
#   ./install.sh --in-place   symlink directly to this directory without copying
#   ./install.sh --uninstall  remove the symlink and copied install directory (keeps config)
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
INSTALL_DIR="$HOME/.local/share/publish-tool"
BIN_LINK="$HOME/.local/bin/publish-tool"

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
      echo "Usage: ./install.sh [--in-place | --uninstall]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      echo "Usage: ./install.sh [--in-place | --uninstall]" >&2
      exit 2
      ;;
  esac
done

if [ "$mode" = "uninstall" ]; then
  rm -f "$BIN_LINK"
  rm -rf "$INSTALL_DIR"
  echo "Removed $BIN_LINK and $INSTALL_DIR."
  if [ -e "${XDG_CONFIG_HOME:-$HOME/.config}/publish-tool/config.json" ]; then
    echo "Kept config at ${XDG_CONFIG_HOME:-$HOME/.config}/publish-tool/config.json"
  fi
  exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required (Python 3.9 or newer)." >&2
  exit 1
fi

if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)'; then
  py_ver=$(python3 -c 'import sys; print(".".join(map(str, sys.version_info[:3])))' 2>/dev/null || echo "unknown")
  echo "Error: Python 3.9 or newer is required (found $py_ver)." >&2
  exit 1
fi

if ! command -v git >/dev/null 2>&1; then
  echo "Error: git is required on PATH." >&2
  exit 1
fi

if [ ! -f "$HERE/publish-tool" ]; then
  echo "Error: publish-tool script not found next to install.sh in $HERE." >&2
  exit 1
fi

mkdir -p "$HOME/.local/bin"

if [ "$in_place" -eq 1 ]; then
  chmod +x "$HERE/publish-tool" "$HERE/install.sh"
  ln -sf "$HERE/publish-tool" "$BIN_LINK"
  target_dir="$HERE"
else
  if [ "$HERE" != "$INSTALL_DIR" ]; then
    rm -rf "$INSTALL_DIR"
    mkdir -p "$INSTALL_DIR"
    cp -R "$HERE"/. "$INSTALL_DIR"/
    rm -rf "$INSTALL_DIR/.git" "$INSTALL_DIR/__pycache__"
    find "$INSTALL_DIR" -name '.DS_Store' -delete 2>/dev/null || true
    find "$INSTALL_DIR" -name '*.pyc' -delete 2>/dev/null || true
  fi
  chmod +x "$INSTALL_DIR/publish-tool" "$INSTALL_DIR/install.sh"
  ln -sf "$INSTALL_DIR/publish-tool" "$BIN_LINK"
  target_dir="$INSTALL_DIR"
fi

echo "Installed publish-tool:"
echo "  Executable: $BIN_LINK -> $target_dir/publish-tool"
echo "  Config:     copy $target_dir/config.example.json to ~/.config/publish-tool/config.json"

case ":$PATH:" in
  *":$HOME/.local/bin:"*) ;;
  *)
    echo ""
    echo "Note: ~/.local/bin is not on your PATH. Add this to your shell profile:"
    echo '  export PATH="$HOME/.local/bin:$PATH"'
    ;;
esac
