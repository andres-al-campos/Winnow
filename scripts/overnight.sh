#!/usr/bin/env bash
# Overnight run: discover a big batch of new keepers, then gate+scrape everything unscraped.
# Phase 2 only spends a review scrape on companies the cheap hiring gate says are hiring a core role.
# Redirect to var/logs/ if backgrounding, e.g.: scripts/overnight.sh > var/logs/overnight.log 2>&1 &
set -uo pipefail
cd "$(dirname "$0")/.."
mkdir -p var/logs

# Line-buffer Python stdout so the log streams live when redirected to a file (nohup/background),
# instead of block-buffering and lagging behind the actual crawl.
export PYTHONUNBUFFERED=1

LIMIT="${1:-500}"
RETRY="${2:-6}"
ts() { date '+%H:%M:%S'; }

echo "[$(ts)] PHASE 1 — discover --graph --limit $LIMIT"
uv run python src/discover.py --graph --limit "$LIMIT"
rc=$?
echo "[$(ts)] PHASE 1 done (exit $rc)"
if [ "$rc" -ne 0 ]; then
  echo "[$(ts)] PHASE 1 FAILED (exit $rc) — discovery crashed; NOT starting phase 2 on a half-built pool."
  echo "         Fix the error above, then rerun. Candidates found before the crash are already saved."
  exit "$rc"
fi

echo "[$(ts)] PHASE 2 — batch: gate + scrape unscraped (retry $RETRY)"
uv run python src/batch.py --retry "$RETRY" --html
echo "[$(ts)] PHASE 2 done (exit $?) — all finished"
