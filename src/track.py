#!/usr/bin/env python3
"""
Winnow tracker — hiring-velocity collection (layer 1 of 3).

Fetches each watchlist company's CURRENT open roles and folds them into a date-range interval
store (postings/<employerId>.json). Run repeatedly, the store reconstructs how each company's
hiring changed over time WITHOUT storing a snapshot per run — a posting open for 200 days is one
object with an openedOn/endedOn, not 200 copies.

This layer ONLY collects facts (which posting was open, when). It computes no metrics — count,
average age, moving averages, opened/closed are all derived later by diff.py from these facts.

    uv run python track.py                         # fold every company in watchlist.json
    uv run python track.py --employer-id 100561 --name Indeed   # ad-hoc, no watchlist edit
    uv run python track.py --watchlist my.json

Design (settled — see VERIFY.md 'Velocity-over-time'):
  - openedOn = Glassdoor's real open date (firstSeenDate − ageInDays), so a posting already open
    when we add its company doesn't read as a fresh spike.
  - endedOn is set only on a SUCCESSFUL run, and only after 2 consecutive good-run absences
    (single-run flicker / a missed run never closes anything).
  - A run where ZERO companies succeed is a no-op: nothing written, no run logged. Slight wrong
    dates beat a phantom mass-closure when Glassdoor blocks us.
  - listingId is kept inside each posting (the per-req key + audit anchor). normalized buckets the
    postings by Glassdoor's canonical job category.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import winnow
from discover import JOBS_URL, _role_from_listing

WATCHLIST = Path("var") / "ledgers" / "watchlist.json"
INTERVAL_DIR = Path("data") / "postings"
RUNS_FILE = INTERVAL_DIR / "runs.json"

PACE = 1.5                 # polite delay between employer fetches
MAX_PAGES = 10             # safety cap; a single mid-size employer rarely exceeds a few pages
FETCH_RETRIES = 3          # per-employer attempts before giving up on that company this run
RETRY_BACKOFF = 8          # seconds, multiplied by attempt number
CLOSE_GRACE_RUNS = 2       # consecutive good-run absences before a posting is marked closed


# --------------------------------------------------------------------------- #
# watchlist + fetch
# --------------------------------------------------------------------------- #

def load_watchlist(path: Path) -> list[dict]:
    """watchlist.json is a list of {employerId, name}. Curate it from candidates.json."""
    if not path.exists():
        raise FileNotFoundError(
            f"No watchlist at {path}. Create one: a JSON list of "
            f'[{{"employerId": 100561, "name": "Indeed"}}, ...] — curate it from candidates.json '
            f"(see watchlist.example.json), or pass --employer-id/--name for an ad-hoc run."
        )
    data = json.loads(path.read_text())
    if not isinstance(data, list) or not all("employerId" in c for c in data):
        raise ValueError(f"{path} must be a JSON list of objects with an 'employerId' field.")
    return data


def fetch_open_roles(s, employer_id: int) -> list[dict]:
    """Every CURRENT open role for one employer, via the employer-scoped jobs filter.
    Confirmed live (VERIFY.md probe run 3+): filterParams employerId scopes the query to exactly
    that company (Indeed id=100561 → only 'Indeed, Inc.' listings). Pages can overlap → dedup on
    listingId. Raises on transport/JSON failure so the caller's retry can catch it."""
    roles, seen = [], set()
    for pg in range(1, MAX_PAGES + 1):
        r = s.post(JOBS_URL, json={
            "keyword": "",
            "numJobsToShow": 30,
            "pageNumber": pg,
            "filterParams": [{"filterKey": "employerId", "values": str(employer_id)}],
        }, timeout=25)
        listings = winnow._json(r)["data"]["jobListings"].get("jobListings", [])
        if not listings:
            break
        new = 0
        for it in listings:
            jv = it.get("jobview", {})
            role = _role_from_listing(jv.get("header", {}), jv.get("job", {}))
            lid = role.get("listingId")
            if lid is None or lid in seen:
                continue
            seen.add(lid)
            roles.append(role)
            new += 1
        if new == 0:           # all-overlap page → we've seen the whole set
            break
        time.sleep(PACE)
    return roles


def fetch_with_retry(s, employer_id: int, name: str, verbose=True) -> list[dict] | None:
    """fetch_open_roles wrapped in retry-with-backoff + a session re-bootstrap on failure (mirrors
    winnow.py's 403 recovery). Returns the role list on success, or None if all attempts failed —
    None means 'skip this company, do not close its postings' (we simply didn't observe it)."""
    for attempt in range(1, FETCH_RETRIES + 1):
        try:
            return fetch_open_roles(s, employer_id)
        except Exception as e:
            if attempt == FETCH_RETRIES:
                if verbose:
                    print(f"  E{employer_id} {name}: fetch failed after {FETCH_RETRIES} tries "
                          f"({e}); skipped (not closed)")
                return None
            wait = RETRY_BACKOFF * attempt
            if verbose:
                print(f"  E{employer_id} {name}: attempt {attempt} failed ({e}); "
                      f"re-bootstrapping + retrying in {wait}s")
            time.sleep(wait)
            try:
                s.get(winnow.BASE, timeout=20)   # refresh cookies, like winnow's rebootstrap
            except Exception:
                pass
    return None


# --------------------------------------------------------------------------- #
# interval store — load / fold / save
# --------------------------------------------------------------------------- #

def _find_interval_file(employer_id: int) -> Path | None:
    """Existing store for this company, if any. Accepts the canonical
    `<id>-<slug>.json` and the legacy slugless `<id>.json` so old and new
    naming both resolve (like batch.py's find_scraped)."""
    hits = sorted(INTERVAL_DIR.glob(f"{employer_id}-*.json")) \
        + sorted(INTERVAL_DIR.glob(f"{employer_id}.json"))
    return hits[0] if hits else None


def _interval_write_path(employer_id: int, name: str | None) -> Path:
    """Canonical WRITE path: `<id>-<slug>.json` (id first for code lookup, slug
    second for eyeballing the directory). Reuses an existing file if present."""
    existing = _find_interval_file(employer_id)
    if existing is not None:
        return existing
    slug = winnow.slugify(name) if name else ""
    stem = f"{employer_id}-{slug}".rstrip("-")
    return INTERVAL_DIR / f"{stem}.json"


def load_intervals(employer_id: int) -> dict:
    """The per-company interval file, or a fresh empty shell."""
    p = _find_interval_file(employer_id)
    if p is not None:
        return json.loads(p.read_text())
    return {"employerId": employer_id, "name": None, "lastRun": None, "buckets": {}}


def save_intervals(store: dict) -> Path:
    INTERVAL_DIR.mkdir(exist_ok=True)
    p = _interval_write_path(store["employerId"], store.get("name"))
    p.write_text(json.dumps(store, indent=2, ensure_ascii=False))
    return p


def load_runs() -> list[dict]:
    return json.loads(RUNS_FILE.read_text()) if RUNS_FILE.exists() else []


def _good_run_dates(runs: list[dict]) -> list[str]:
    return [r["date"] for r in runs if r.get("ok")]


def fold_run(store: dict, roles: list[dict], today: str, name: str,
             prior_good_runs: list[str]) -> dict:
    """Fold one company's observed open roles into its interval store. Pure (no I/O), so it's
    unit-testable. Reconciliation rules (see module docstring):
      - present & known      → advance lastSeen
      - present & new        → add posting, openedOn = today − ageInDays
      - known, open, absent  → close (endedOn=today) only after CLOSE_GRACE_RUNS good-run absences

    prior_good_runs = good-run dates BEFORE today, newest-last; used to count consecutive absences.
    """
    store["name"] = name or store.get("name")
    by_id = {p["listingId"]: (bucket, p)
             for bucket, b in store["buckets"].items()
             for p in b["postings"]}
    seen_today = set()

    for role in roles:
        lid = role.get("listingId")
        if lid is None:
            continue
        seen_today.add(lid)
        if lid in by_id:
            _, posting = by_id[lid]
            posting["lastSeen"] = today
            if posting.get("endedOn") is not None:   # reappeared after a close → reopen, same id
                posting["endedOn"] = None
        else:
            norm = role.get("normalized") or "(uncategorized)"
            age = role.get("ageInDays")
            opened = _date_minus(today, age) if isinstance(age, int) else today
            store["buckets"].setdefault(norm, {"postings": []})["postings"].append({
                "listingId": lid,
                "openedOn": opened,
                "endedOn": None,
                "sponsored": bool(role.get("sponsored")),
                "loc": role.get("loc"),
                "lastSeen": today,
            })

    # Close postings absent long enough. "Long enough" = its lastSeen is older than the
    # CLOSE_GRACE_RUNS-th most recent good run (i.e. absent across that many good runs).
    grace_cutoff = _grace_cutoff(prior_good_runs + [today], CLOSE_GRACE_RUNS)
    for bucket, b in store["buckets"].items():
        for p in b["postings"]:
            if p.get("endedOn") is None and p["listingId"] not in seen_today:
                if grace_cutoff is not None and p["lastSeen"] < grace_cutoff:
                    p["endedOn"] = today

    store["lastRun"] = today
    return store


def _grace_cutoff(good_runs: list[str], grace: int) -> str | None:
    """The good-run date `grace` runs back (inclusive of today). A posting whose lastSeen is
    strictly older than this has been absent for >= grace consecutive good runs → closeable.
    None until we have enough good runs to judge (don't close prematurely)."""
    uniq = sorted(set(good_runs))
    if len(uniq) < grace:
        return None
    return uniq[-grace]


def _date_minus(iso_day: str, days: int) -> str:
    return (date.fromisoformat(iso_day) - timedelta(days=max(days, 0))).isoformat()


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #

def run_once(s, watchlist: list[dict], verbose=True) -> tuple[int, bool]:
    """One tracking run. Folds each successfully-fetched company; a company that fails to fetch is
    skipped (its postings are NOT closed). If ZERO companies succeed, the whole run is a no-op:
    nothing is saved and the run is NOT logged. Returns (companies_folded, run_logged)."""
    today = datetime.now(timezone.utc).date().isoformat()
    prior_good = _good_run_dates(load_runs())

    folded = 0
    for c in watchlist:
        eid, name = int(c["employerId"]), c.get("name", str(c["employerId"]))
        roles = fetch_with_retry(s, eid, name)
        if roles is None:
            continue
        store = load_intervals(eid)
        fold_run(store, roles, today, name, prior_good)
        save_intervals(store)
        folded += 1
        if verbose:
            print(f"  E{eid} {name:<40} {len(roles)} open roles folded")
        time.sleep(PACE)

    if folded == 0:
        if verbose:
            print("  no companies fetched successfully — run is a no-op (nothing closed or logged)")
        return 0, False

    # One run-log entry per DAY: the grace logic counts consecutive good-run *days*, so a same-day
    # re-run must update today's entry, not append a duplicate that would skew the count.
    runs = [r for r in load_runs() if r.get("date") != today]
    runs.append({"date": today, "ok": True, "companies": folded})
    runs.sort(key=lambda r: r["date"])
    INTERVAL_DIR.mkdir(exist_ok=True)
    RUNS_FILE.write_text(json.dumps(runs, indent=2, ensure_ascii=False))
    return folded, True


def main():
    ap = argparse.ArgumentParser(description="Fold the watchlist's open roles into the interval store.")
    ap.add_argument("--watchlist", type=Path, default=WATCHLIST,
                    help=f"Watchlist JSON (default {WATCHLIST})")
    ap.add_argument("--employer-id", type=int, action="append", dest="employer_ids",
                    help="Ad-hoc employerId to track (repeatable); bypasses the watchlist file")
    ap.add_argument("--name", action="append", dest="names",
                    help="Name for the matching --employer-id (repeatable, optional)")
    args = ap.parse_args()

    if args.employer_ids:
        names = args.names or []
        watchlist = [{"employerId": eid, "name": names[i] if i < len(names) else str(eid)}
                     for i, eid in enumerate(args.employer_ids)]
    else:
        try:
            watchlist = load_watchlist(args.watchlist)
        except (FileNotFoundError, ValueError) as e:
            print(e, file=sys.stderr)
            return 1

    print(f"Tracking {len(watchlist)} companies → interval store ({INTERVAL_DIR}/)")
    s = winnow.new_session()
    folded, logged = run_once(s, watchlist)
    if not logged:
        print("\n→ no-op run (no successful fetches). Nothing written.")
        return 1
    print(f"\n→ folded {folded} companies into {INTERVAL_DIR}/ (run logged in {RUNS_FILE.name})")
    print("  Analyze velocity over time with: uv run python diff.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
