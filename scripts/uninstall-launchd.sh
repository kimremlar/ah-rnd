#!/bin/sh
# Stop and remove the hourly collector agent.
set -eu
LABEL="no.ahrnd.collector"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
echo "Removed $LABEL."
