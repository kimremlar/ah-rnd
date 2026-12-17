#!/bin/sh
# Install (or reinstall) the hourly collector as a macOS launchd agent for this user.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="no.ahrnd.collector"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"
mkdir -p "$ROOT/logs" "$HOME/Library/LaunchAgents"
sed "s#__ROOT__#$ROOT#g" "$ROOT/deploy/$LABEL.plist.template" > "$DEST"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$DEST"
echo "Installed $DEST (runs at minute 10 of every hour)."
