"""Probe Glassdoor's review-endpoint rate limit to learn its SHAPE, not just guess it.

We've inferred "~7 companies per ~15min window" from n=2 incidental observations, but
that can't distinguish a per-WINDOW limiter (token bucket, slow refill) from a per-MINUTE
rate limit (fast refill). Those want opposite strategies: wait out a window vs. just slow
the steady pace. This fires requests at a fixed cadence, timestamps each, and on the first
wall dumps the limiter's own headers (Retry-After / X-RateLimit-*) — see QUESTIONS.md Q3.

  uv run python probes/probe_ratelimit.py --rps 0.5 --max 80      # ~1 req / 2s, up to 80 reqs

Read the output: requests-until-wall ÷ elapsed-seconds = the actual req/min at the wall.
If a short Retry-After comes back, it's per-minute and our 15m backoff is over-waiting.
"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # import winnow from the repo root
import winnow

# A known-good employer to page against. Heap (E1234... ) — any id with many pages works;
# we just need a real review POST that the limiter counts. Resolved live so it's not stale.
PROBE_EMPLOYER = 40772          # Glassdoor itself — large, many pages, always resolvable
PROBE_NAME = "Glassdoor"


def main():
    ap = argparse.ArgumentParser(description="Find the review-endpoint rate-limit shape.")
    ap.add_argument("--rps", type=float, default=0.5,
                    help="Requests per second to send (default 0.5 = one per 2s)")
    ap.add_argument("--max", type=int, default=80,
                    help="Stop after this many requests if no wall is hit (default 80)")
    ap.add_argument("--employer", type=int, default=PROBE_EMPLOYER)
    ap.add_argument("--name", default=PROBE_NAME)
    args = ap.parse_args()

    interval = 1.0 / args.rps
    s = winnow.new_session()
    dpid = winnow.resolve_dynamic_profile_id(s, args.employer, args.name)
    print(f"probe: {args.rps} req/s (every {interval:.1f}s), up to {args.max} reqs, "
          f"E{args.employer} dpid {dpid}")
    print(f"{'#':>3}  {'t+s':>6}  {'status':>6}  note")

    t0 = time.time()
    page = 1
    for i in range(1, args.max + 1):
        elapsed = time.time() - t0
        try:
            reviews, _ = winnow.fetch_page(s, args.employer, dpid, page)
            print(f"{i:>3}  {elapsed:6.1f}  {'200':>6}  +{len(reviews)} reviews (page {page})")
            page += 1
        except winnow.RateLimited as e:
            rpm = i / (elapsed / 60) if elapsed > 0 else float("inf")
            print(f"{i:>3}  {elapsed:6.1f}  {e.status:>6}  *** WALL ***")
            print()
            print(f"  hit the wall on request #{i} after {elapsed:.1f}s "
                  f"=> ~{rpm:.1f} req/min sustained")
            print(f"  limiter headers: {e.hints or '(none sent — limiter hides its rules)'}")
            ra = e.hints.get("retry-after")
            if ra:
                print(f"  Retry-After = {ra}s  -> "
                      + ("SHORT: looks per-minute; backoff is over-waiting"
                         if float(ra) < 120 else
                         "LONG: confirms per-window model"))
            else:
                print("  no Retry-After -> shape still ambiguous; use req/min above + "
                      "re-probe at a slower --rps to find the sustainable rate")
            return 0
        except Exception as e:
            print(f"{i:>3}  {elapsed:6.1f}  {'ERR':>6}  {type(e).__name__}: {str(e)[:60]}")
        time.sleep(interval)

    print(f"\nno wall in {args.max} requests over {time.time()-t0:.0f}s "
          f"=> sustainable at {args.rps} req/s ({args.rps*60:.0f}/min). "
          f"Re-probe faster to find the ceiling.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
