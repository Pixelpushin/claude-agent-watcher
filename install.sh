#!/usr/bin/env bash
# Install claude-agent-watcher into a local virtualenv and, optionally,
# register it as a launchd LaunchAgent so it starts at login and survives
# reboots. No paths outside this repo and $HOME are touched.
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "claude-agent-watcher is macOS-only (it depends on 'rumps', a macOS-only" >&2
  echo "menu bar toolkit). Aborting install on non-macOS system." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

VENV_DIR="$SCRIPT_DIR/.venv"

echo "==> Creating virtualenv at $VENV_DIR"
python3 -m venv "$VENV_DIR"

echo "==> Installing claude-agent-watcher"
"$VENV_DIR/bin/pip" install --upgrade pip >/dev/null
"$VENV_DIR/bin/pip" install -e .

EXECUTABLE="$VENV_DIR/bin/claude-agent-watcher"

echo
echo "Installed. Run it directly with:"
echo "  $EXECUTABLE"
echo

read -r -p "Install as a launchd service so it starts automatically at login? [y/N] " ans
if [[ "${ans:-}" =~ ^[Yy]$ ]]; then
  PLIST_DIR="$HOME/Library/LaunchAgents"
  PLIST_PATH="$PLIST_DIR/com.pixelpushin.claude-agent-watcher.plist"
  mkdir -p "$PLIST_DIR"
  sed -e "s#__EXECUTABLE__#$EXECUTABLE#g" -e "s#__HOME__#$HOME#g" \
    "$SCRIPT_DIR/scripts/com.pixelpushin.claude-agent-watcher.plist.template" > "$PLIST_PATH"

  # Unload any previous copy first so re-running install.sh is idempotent.
  launchctl unload "$PLIST_PATH" >/dev/null 2>&1 || true
  if launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH" 2>/dev/null; then
    :
  else
    launchctl load "$PLIST_PATH"
  fi
  echo "Installed and started launchd service: $PLIST_PATH"
  echo "To stop it:    launchctl bootout gui/\$(id -u) $PLIST_PATH"
  echo "To uninstall:  rm $PLIST_PATH"
else
  echo "Skipped launchd install. You can run '$EXECUTABLE' manually any time,"
  echo "or re-run this script later to add the launchd service."
fi
