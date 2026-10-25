#!/usr/bin/env bash
# Watch the running Winnow batch. Reads the heartbeat files the batch writes
# (batch_status.json + batch_progress.log) and reprints every few seconds.
#
#   scripts/progress.sh          # live auto-refreshing 3-phase summary panel (default; works in every phase)
#   scripts/progress.sh log      # follow the raw phase-2 scrape log (tail -f) — only has output during scraping
#   scripts/progress.sh once     # print current state once and exit
#
# Stopping the watcher never stops the batch — they're separate processes.

cd "$(dirname "$0")/.." || exit 1   # run from the repo root regardless of CWD

STATUS=var/state/batch_status.json
HISTORY=var/state/phase_history.json
LOG=var/logs/batch_progress.log
PHASE_MARKER=var/state/.progress_live_phase   # summary() writes the current live phase here; watch loop reads it

summary() {
  if [ ! -f "$STATUS" ] && [ ! -f "$HISTORY" ]; then
    echo "no $STATUS yet — is a phase running? (discover.py --graph / batch.py)"
    : > "$PHASE_MARKER" 2>/dev/null
    return
  fi
  python3 - "$STATUS" "$HISTORY" "$PHASE_MARKER" <<'PY'
import json, sys, time, os

status_path, history_path, phase_marker = sys.argv[1], sys.argv[2], sys.argv[3]

def load(p):
    try:
        return json.load(open(p))
    except Exception:
        return {}

live = load(status_path)
history = load(history_path)
run_history = load(os.path.join(os.path.dirname(history_path), "run_phase_history.json"))

# When did this run start? report_status stamps 'started' on the live phase and carries it
# forward. Print it above the phase checklist so the panel opens with "batch started HH:MM".
# Fallback for a run whose process predates the 'started' field: read the phase process's
# own start time from ps (robust — survives status-file churn), matched by its script name.
# run_started spans the whole run (scrape → hiring-check → enrich → rescore); 'started' resets
# at each phase boundary, so using it here reported the newest phase's age as the batch's age.
started = live.get("run_started") or live.get("started")
if started:
    try:
        import datetime
        t0 = datetime.datetime.strptime(started, "%Y-%m-%d %H:%M:%S")
        elapsed = datetime.datetime.now() - t0
        mins = int(elapsed.total_seconds() // 60)
        ago = f"{mins//60}h {mins%60}m ago" if mins >= 60 else f"{mins}m ago"
        print(f"batch started: {started}  ({ago})")
    except ValueError:
        print(f"batch started: {started}")
    print()

PHASES = ("discover", "hiring-check", "scraping", "enrich", "rescore")
LABELS = {"discover": "discover", "hiring-check": "hiring-check", "scraping": "scrape",
          "enrich": "enrich", "rescore": "rescore", "backfill": "backfill-counts"}

# Older status files (pre-multi-phase) have no "phase" key. Their state vocabularies don't
# overlap except "done", so infer from state as a fallback rather than showing a bare "?".
_STATE_TO_PHASE = {"scraping": "scraping", "cached": "scraping", "RATE_LIMITED": "scraping",
                   "STOPPED_RATE_LIMIT": "scraping", "checking": "hiring-check",
                   "scanning": "discover"}
live_phase = live.get("phase") or _STATE_TO_PHASE.get(live.get("state"))

# Record the live phase for the watch loop, which uses it to decide whether the phase-2 scrape
# log is worth tailing. batch_progress.log is written ONLY by phase 2 (hiring-check/scraping);
# during phase 1 (discover) it holds lines from a PRIOR session, so the loop suppresses it then.
try:
    with open(phase_marker, "w") as f:
        f.write(live_phase or "")
except OSError:
    pass

# Discover is the FIRST phase, so any history present while discover is live must be from a
# PRIOR session (this session hasn't finished a phase yet). Drop it, so we don't show a stale
# "hiring-check ✓" from last time. Once we're past discover, phases ran in order this session and
# history is trustworthy, so leave it alone.
if live_phase == "discover":
    history = {}

# A standalone scrape (scrape_batch.py, launched by the MCP start_scrape) has no discover or
# hiring-check upstream — it scrapes an explicit name list. Any history for those phases is from
# a PRIOR foreground run, so show them as n/a rather than stale ticks: only the scrape line is real.
scrape_only = live.get("scope") == "scrape_only"

# Checklist across all three phases: done (from history, unless live is currently past it),
# active (live phase), or not-yet-run.
for ph in PHASES:
    label = LABELS[ph]
    if ph == live_phase:
        continue   # rendered in detail below, not as a checklist line
    if scrape_only and ph == "discover":
        print(f"  ·  {label} (n/a — scrape-only batch)")
        continue
    # A scrape-only batch keeps its own history file; the shared one holds a PRIOR foreground
    # run, and crediting this batch with that work is what produced the misleading
    # "✓ scrape — 0 scraped this run". Read the batch's own record instead.
    done = (run_history if scrape_only else history).get(ph)
    if scrape_only and done and done.get("run_started") != live.get("run_started"):
        done = None    # a previous scrape-only batch, not this one
    if done and done.get("state") in ("done", "STOPPED_RATE_LIMIT"):
        mark = "✓" if done.get("state") == "done" else "⚠ stopped (rate limit)"
        extra = ""
        if ph == "discover":
            extra = f" — {done.get('kept','?')} kept"
        elif ph == "hiring-check":
            extra = f" — {done.get('hiring','?')}/{done.get('total','?')} hiring"
        elif ph == "scraping":
            extra = f" — {done.get('scraped_this_run','?')} scraped this run"
        elif ph == "enrich":
            extra = f" — {done.get('hits','?')}/{done.get('total','?')} described"
        elif ph == "rescore":
            extra = f" — {done.get('companies','?')} companies scored"
        print(f"  {mark}  {label}{extra}")
    else:
        print(f"  ·  {label} (not run yet this session)")

if live:
    age = int(time.time() - os.path.getmtime(status_path)) if os.path.exists(status_path) else None
    state = live.get("state", "?")
    label = LABELS.get(live_phase, live_phase or "?")
    if live_phase == "discover":
        line = f"→ {label}: {state}  |  page {live.get('page','?')}/{live.get('pages','?')}  |  kept {live.get('kept','?')}"
        if live.get("corpus"):
            line += f"  |  corpus {live['corpus']:,}"
    elif live_phase == "hiring-check":
        line = f"→ {label}: {state}  |  {live.get('i','?')}/{live.get('total','?')}  |  hiring {live.get('hiring','?')}"
        if live.get("company"):
            line += f"  |  last: {live['company']}"
    elif live_phase == "enrich":
        line = f"→ {label}: {state}  |  {live.get('i','?')}/{live.get('total','?')}  |  described {live.get('hits','?')}"
        if live.get("company"):
            line += f"  |  last: {live['company']}"
    elif live_phase == "rescore":
        line = f"→ {label}: {state}  |  {live.get('i','?')}/{live.get('total','?')} scored"
    elif live_phase == "backfill":
        line = f"→ {label}: {state}  |  {live.get('i','?')}/{live.get('total','?')} filled"
        if live.get("company"):
            line += f"  |  last: {live['company']} ({live.get('reviews','?')} reviews)"
    else:
        line = f"→ {label}: {state}  |  {live.get('company','-')} ({live.get('i','?')}/{live.get('total','?')})"
        if live.get("page"):
            line += f"  |  page {live['page']}  {live.get('collected','')}/{live.get('expected','')}"
        if live.get("waiting"):
            line += f"  |  {live['waiting']}"
        line += f"  |  scraped this run: {live.get('scraped_this_run','?')}"
    print(line)
    # A finished phase leaves state="done" in the status file and stops updating it. Say so
    # plainly — otherwise the watcher just shows an ever-older heartbeat and never announces the end.
    #
    # Only 'scraping' and 'backfill' are TERMINAL — nothing runs after them, so their 'done' is the
    # end of the run. 'discover'/'hiring-check' also write 'done', but that's just a handoff: the next
    # phase (a separate process) starts moments later, so exiting there would quit mid-pipeline.
    TERMINAL = ("scraping", "backfill")
    if state == "done":
        if live_phase in TERMINAL:
            print(f"\n✓ {label} COMPLETE — {live.get('i','?')}/{live.get('total','?')} done. "
                  f"Run finished.")
            print("__WINNOW_DONE__")   # sentinel: the watch loop greps for this to stop watching
        else:
            print(f"\n✓ {label} done — handing off to the next phase…")
    elif age is not None:
        stale = "   ⚠ STALE (>120s) — may have died" if age > 120 and state not in ("STOPPED_RATE_LIMIT",) else ""
        print(f"heartbeat {age}s ago{stale}")

print(f"on disk: {len([f for f in os.listdir('data/reviews') if f.startswith('employer-')]) if os.path.isdir('data/reviews') else 0} companies scraped total")
PY
}

case "${1:-watch}" in
  once) summary | grep -v '^__WINNOW_DONE__$' ;;
  log)
    [ -f "$LOG" ] || { echo "no $LOG yet — the scrape log only exists once phase 2 (batch.py) starts."; exit 1; }
    tail -f "$LOG" ;;
  watch|*)
    # Default: watch live, then auto-exit once the LAST phase is done (summary prints a
    # __WINNOW_DONE__ sentinel on a terminal 'done'). Pass 'watch --no-exit' to idle forever
    # instead (Ctrl-C to leave) — useful if you want the panel to stay up after the run ends.
    no_exit=""
    [ "${2:-}" = "--no-exit" ] && no_exit=1
    while true; do
      out="$(summary)"
      clear
      echo "Winnow batch  ·  $(date '+%H:%M:%S')  ·  Ctrl-C to stop watching (batch keeps running)"
      echo "────────────────────────────────────────────────────────────────────"
      echo "$out" | grep -v '^__WINNOW_DONE__$'
      echo
      # The scrape log (batch_progress.log) is written ONLY by the phase-2 scrape. For any other
      # phase — discover, backfill — it holds a PRIOR session's scrape tail, which is misleading
      # noise (the recent-reviews scroll took most of a past run but says nothing about THIS one).
      # So only tail it while scraping/hiring-check are live; otherwise point at the live line above.
      phase="$(cat "$PHASE_MARKER" 2>/dev/null)"
      case "$phase" in
        scraping|hiring-check)
          echo "recent:"
          [ -f "$LOG" ] && tail -6 "$LOG" | sed 's/^/  /' ;;
        *)
          echo "recent: (no per-line log this phase — see the live '$phase' line above)" ;;
      esac
      # Terminal phase finished → stop watching (unless --no-exit). The batch process itself
      # already exited; there's nothing left to update, so idling would just spin.
      if [ -z "$no_exit" ] && printf '%s' "$out" | grep -q '^__WINNOW_DONE__$'; then
        echo
        echo "watcher exiting (run complete). Re-run scripts/progress.sh once to re-check, or watch --no-exit to idle."
        break
      fi
      sleep 5
    done ;;
esac
