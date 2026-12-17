#!/usr/bin/env bash
# install.sh - Idempotent macOS LaunchAgent installer for nt-plaud.
# Usage:
#   bash install.sh            # Install or update LaunchAgent + @plaud-ai/cli
#   bash install.sh --uninstall # Remove LaunchAgent only (keeps recordings & config)
set -euo pipefail

LABEL="${NT_PLAUD_LABEL:-org.nt-plaud.sync}"
SRC="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="${NT_PLAUD_DIR:-$HOME/Library/Application Support/nt-plaud}"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"
CLI_VERSION="${PLAUD_CLI_VERSION:-0.3.15}"
CLI="$APP_DIR/cli/node_modules/@plaud-ai/cli/dist/index.js"

if [ "${1:-}" = "--uninstall" ]; then
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "Removed LaunchAgent $LABEL and $PLIST."
  echo "Kept: $APP_DIR, $HOME/.plaud, and your archived recordings."
  exit 0
fi

require_bin() {
  local name="$1"
  local hint="$2"
  local found
  found="$(command -v "$name" || true)"
  if [ -z "$found" ]; then
    for dir in /opt/homebrew/bin /usr/local/bin "$HOME/.local/bin"; do
      if [ -x "$dir/$name" ]; then
        found="$dir/$name"
        break
      fi
    done
  fi
  if [ -z "$found" ]; then
    echo "Missing required tool: $name ($hint)" >&2
    exit 1
  fi
  echo "$found"
}

NODE_BIN="$(require_bin node "install Node.js 20+ via Homebrew, fnm, or nvm")"
PYTHON_BIN="$(require_bin python3 "install Python 3.10+ via Homebrew")"
require_bin ffmpeg "brew install ffmpeg" >/dev/null
require_bin ffprobe "brew install ffmpeg" >/dev/null

if ! command -v whisper-cli >/dev/null 2>&1 && [ ! -x /opt/homebrew/bin/whisper-cli ]; then
  echo "Note: whisper-cli not found (brew install whisper-cpp). Disable transcription in config.json or install whisper-cpp."
fi

mkdir -p "$APP_DIR/bin" "$APP_DIR/cli" "$APP_DIR/queue" "$APP_DIR/logs" \
  "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
chmod 700 "$APP_DIR"
cp "$SRC/plaud_sync.py" "$APP_DIR/bin/plaud_sync.py"
chmod 700 "$APP_DIR/bin/plaud_sync.py"

if [ ! -f "$APP_DIR/config.json" ]; then
  cp "$SRC/config.example.json" "$APP_DIR/config.json"
  chmod 600 "$APP_DIR/config.json"
  echo "Created starter config at: $APP_DIR/config.json"
  echo "Review and adjust target_dir / whisper model paths before relying on scheduled runs."
fi

if [ ! -f "$CLI" ]; then
  echo "Installing @plaud-ai/cli@$CLI_VERSION into $APP_DIR/cli ..."
  (
    cd "$APP_DIR/cli"
    PATH="$(dirname "$NODE_BIN"):$PATH" npm install --prefix "$APP_DIR/cli" \
      --ignore-scripts --no-audit --no-fund --save-exact "@plaud-ai/cli@$CLI_VERSION"
  )
fi

if [ ! -f "$HOME/.plaud/tokens.json" ]; then
  echo "Note: Not logged in to Plaud yet. Run once:"
  echo "  \"$NODE_BIN\" \"$CLI\" login"
fi

sed \
  -e "s|__LABEL__|$LABEL|g" \
  -e "s|__PYTHON__|$PYTHON_BIN|g" \
  -e "s|__APP__|$APP_DIR|g" \
  -e "s|__HOME__|$HOME|g" \
  "$SRC/launchd/plaud-sync.plist.template" > "$PLIST"
plutil -lint "$PLIST" >/dev/null

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$PLIST"
echo "Installed and started LaunchAgent $LABEL (runs every 15 minutes)."
echo "Logs: $HOME/Library/Logs/nt-plaud.log"
