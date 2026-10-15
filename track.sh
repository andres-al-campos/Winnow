#!/usr/bin/env bash
# Daily watchlist tracking pass — folds each watchlist company's current open roles into the
# interval store. Safe to run repeatedly; a zero-success run is a no-op (see track.py).
# Meant to be driven by launchd (see scripts/local.winnow.track.plist.template) but runs fine by hand.
set -uo pipefail
cd "$(dirname "$0")" || exit 1          # repo root, regardless of caller CWD
mkdir -p var/logs

# launchd gives a bare PATH, so resolve uv explicitly: PATH first, then the standard install spot.
UV="$(command -v uv || true)"
[ -z "$UV" ] && [ -x "$HOME/.local/bin/uv" ] && UV="$HOME/.local/bin/uv"
if [ -z "$UV" ]; then
  echo "$(date '+%F %T') uv not found. Install it (https://github.com/astral-sh/uv) or add it to PATH." >> var/logs/track.log
  exit 127
fi

echo "$(date '+%F %T') — daily track run starting" >> var/logs/track.log
PYTHONUNBUFFERED=1 "$UV" run python src/track.py >> var/logs/track.log 2>&1
echo "$(date '+%F %T') — daily track run done (exit $?)" >> var/logs/track.log
