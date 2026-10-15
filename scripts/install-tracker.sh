#!/usr/bin/env bash
# Install (or reinstall) the daily Winnow tracker as a launchd agent.
# Substitutes this repo's absolute path into the plist template and loads it.
#   ./scripts/install-tracker.sh            # install / reload
#   ./scripts/install-tracker.sh --uninstall
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"     # repo root (this script lives in scripts/)
LABEL="local.winnow.track"
PLIST_DST="$HOME/Library/LaunchAgents/$LABEL.plist"
TEMPLATE="$REPO/scripts/$LABEL.plist.template"

if [ "${1:-}" = "--uninstall" ]; then
  launchctl unload "$PLIST_DST" 2>/dev/null || true
  rm -f "$PLIST_DST"
  echo "Uninstalled $LABEL."
  exit 0
fi

[ -f "$TEMPLATE" ] || { echo "Missing template: $TEMPLATE"; exit 1; }
mkdir -p "$HOME/Library/LaunchAgents"

# Substitute the repo path and write the live plist.
sed "s#__REPO__#$REPO#g" "$TEMPLATE" > "$PLIST_DST"

# Reload: unload any prior copy, then load the fresh one.
launchctl unload "$PLIST_DST" 2>/dev/null || true
launchctl load "$PLIST_DST"

echo "Installed $LABEL — daily tracking at 09:07 local."
echo "  plist:  $PLIST_DST"
echo "  logs:   $REPO/var/logs/track.log"
echo "  run now: launchctl start $LABEL"
echo "  remove:  ./scripts/install-tracker.sh --uninstall"
