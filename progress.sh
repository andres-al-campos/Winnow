#!/usr/bin/env bash
# Watch the running Winnow batch. Reads the heartbeat files the batch writes
# (batch_status.json + batch_progress.log) and reprints every few seconds.
#
#   ./progress.sh          # follow the raw progress log (tail -f) — the default feed
#   ./progress.sh watch    # live auto-refreshing summary panel (Ctrl-C to stop watching)
#   ./progress.sh once     # print current state once and exit
#
# Stopping the watcher never stops the batch — they're separate processes.

cd "$(dirname "$0")" || exit 1   # run from the repo root regardless of CWD

STATUS=var/batch_status.json
LOG=var/logs/batch_progress.log

summary() {
  if [ ! -f "$STATUS" ]; then
    echo "no $STATUS yet — is the batch running? (uv run python src/batch.py ...)"
    return
  fi
  python3 - "$STATUS" <<'PY'
import json, sys, time, os
p = sys.argv[1]
try:
    d = json.load(open(p))
except Exception as e:
    print(f"(status unreadable: {e})"); sys.exit()
age = int(time.time() - os.path.getmtime(p))
state = d.get("state", "?")
line = f"{state}  |  {d.get('company','-')} ({d.get('i','?')}/{d.get('total','?')})"
if d.get("page"):
    line += f"  |  page {d['page']}  {d.get('collected','')}/{d.get('expected','')}"
if d.get("waiting"):
    line += f"  |  {d['waiting']}"
line += f"  |  scraped this run: {d.get('scraped_this_run','?')}"
print(line)
print(f"on disk: {len([f for f in os.listdir('data/reviews') if f.startswith('employer-')]) if os.path.isdir('data/reviews') else 0} companies"
      f"   ·   heartbeat {age}s ago" + ("   ⚠ STALE (>120s) — batch may have died" if age > 120 else ""))
PY
}

case "${1:-log}" in
  once) summary ;;
  watch)
    while true; do
      clear
      echo "Winnow batch  ·  $(date '+%H:%M:%S')  ·  Ctrl-C to stop watching (batch keeps running)"
      echo "────────────────────────────────────────────────────────────────────"
      summary
      echo
      echo "recent:"
      [ -f "$LOG" ] && tail -6 "$LOG" | sed 's/^/  /'
      sleep 5
    done ;;
  log|*)
    [ -f "$LOG" ] || { echo "no $LOG yet — is the batch running?"; exit 1; }
    tail -f "$LOG" ;;
esac
