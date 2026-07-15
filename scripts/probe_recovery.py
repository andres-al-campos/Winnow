"""Measure how long Glassdoor's review-endpoint wall takes to CLEAR.

Run this while already rate-limited (e.g. right after killing a walled batch). It polls
the endpoint at a slow, escalating cadence and reports the elapsed time at the FIRST
success — the real recovery window. The batch's fixed 15m ladder can't measure this
(it always waits 15m, so we never learn whether 5m would have worked). See QUESTIONS.md Q3.

  uv run python scripts/probe_recovery.py                 # poll until it clears, up to 30 min
  uv run python scripts/probe_recovery.py --every 60      # check once a minute instead of escalating

Each probe is a SINGLE request (we don't hammer — that would reset the window). A fresh
session per attempt rules out per-session-token effects vs. pure IP/time recovery.
"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))  # import winnow from src/
import winnow

PROBE_EMPLOYER = 40772     # Glassdoor itself — large, always resolvable, many pages
PROBE_NAME = "Glassdoor"

# Escalating gaps between single probe requests (seconds). Front-loaded so we catch a
# short window early, but back off so we're not nibbling the limit if it's long.
DEFAULT_SCHEDULE = [30, 30, 60, 60, 120, 120, 180, 300, 300, 300, 300]


def one_probe(employer, name):
    """One isolated request on a FRESH session. Returns (ok, status, hints)."""
    s = winnow.new_session()
    try:
        dpid = winnow.resolve_dynamic_profile_id(s, employer, name)
        winnow.fetch_page(s, employer, dpid, 1)
        return True, 200, {}
    except winnow.RateLimited as e:
        return False, e.status, e.hints
    except Exception as e:
        return False, f"ERR:{type(e).__name__}", {}


def main():
    ap = argparse.ArgumentParser(description="Measure rate-limit recovery time.")
    ap.add_argument("--every", type=int, default=None,
                    help="Fixed seconds between probes (default: escalating schedule)")
    ap.add_argument("--max", type=int, default=30 * 60,
                    help="Give up after this many seconds (default 1800 = 30 min)")
    ap.add_argument("--employer", type=int, default=PROBE_EMPLOYER)
    ap.add_argument("--name", default=PROBE_NAME)
    args = ap.parse_args()

    print(f"recovery probe: E{args.employer}, give up after {args.max//60}m")
    print("  (run this while already walled — measures time until the first success)")
    print(f"{'t+s':>7}  {'result':>8}  note")

    t0 = time.time()
    sched = iter(([args.every] * 1000) if args.every else DEFAULT_SCHEDULE)
    # probe immediately at t=0 to confirm we ARE walled, then on the schedule
    while True:
        elapsed = time.time() - t0
        ok, status, hints = one_probe(args.employer, args.name)
        if ok:
            print(f"{elapsed:7.0f}  {'CLEARED':>8}  *** recovered after {elapsed:.0f}s "
                  f"({elapsed/60:.1f} min) ***")
            print(f"\n=> the real window is ~{elapsed/60:.1f} min, not the assumed 15. "
                  f"Tighten RATE_LIMIT_BACKOFF accordingly.")
            return 0
        note = f"still walled ({status})" + (f"  hints={hints}" if hints else "")
        print(f"{elapsed:7.0f}  {str(status):>8}  {note}")
        if elapsed >= args.max:
            print(f"\n=> no recovery in {args.max//60}m. Window is longer than that, "
                  f"or IP reputation is degraded. The 15m+ backoff is justified.")
            return 1
        gap = next(sched, 300)
        time.sleep(gap)


if __name__ == "__main__":
    raise SystemExit(main())
