#!/usr/bin/env python3
"""
Winnow tracker — weekly hiring-velocity panel.

Re-fetches the CURRENT open roles for each company on the watchlist and appends one timestamped
snapshot to snapshots/, keyed per listing on listingId. Run repeatedly (weekly), the snapshots
form a panel: differencing two weeks reconstructs opened reqs (new listingIds) and closed reqs
(vanished listingIds) — the open→close events Glassdoor's live jobs endpoint never exposes directly.

Unlike discover.py (which snapshots whatever a discovery query surfaced), this tracks a FIXED set
of employerIds, so successive snapshots are comparable — a true panel, not a moving query.

    uv run python track.py                         # snapshot every company in watchlist.json
    uv run python track.py --employer-id 100561 --name Indeed   # ad-hoc, no watchlist edit
    uv run python track.py --watchlist my.json

Per-listing normalizedJobTitle is stored so a future "compatible roles" filter can split the count
by role category without re-collecting. Endpoint shapes confirmed live (VERIFY.md probe run 3+).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import winnow
from discover import JOBS_URL, SNAP_DIR, _role_from_listing

WATCHLIST = Path("watchlist.json")
PACE = 1.5             # polite delay between employer fetches
MAX_PAGES = 10         # safety cap; a single mid-size employer rarely exceeds a few pages of roles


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


def fetch_open_roles(s, employer_id: int, verbose=True) -> list[dict]:
    """Every CURRENT open role for one employer, via the employer-scoped jobs filter.
    Confirmed live (VERIFY.md probe run 3+): filterParams employerId scopes the query to exactly
    that company (Indeed id=100561 → only 'Indeed, Inc.' listings)."""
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
            if lid in seen:        # employer-scoped pages can overlap; dedup on listingId
                continue
            seen.add(lid)
            roles.append(role)
            new += 1
        if new == 0:               # all-overlap page → we've seen the whole set
            break
        time.sleep(PACE)
    return roles


def snapshot(s, watchlist: list[dict], verbose=True) -> Path:
    """One panel snapshot across the whole watchlist. Same on-disk format as discover.py's
    snapshots (so a single differ reads both), with source='track' to mark it a true panel point."""
    ts = datetime.now(timezone.utc)
    rows = []
    for c in watchlist:
        eid, name = int(c["employerId"]), c.get("name", str(c["employerId"]))
        try:
            roles = fetch_open_roles(s, eid)
        except Exception as e:
            if verbose:
                print(f"  E{eid} {name}: fetch failed ({e}); skipped this week")
            continue
        for r in roles:
            if not r.get("listingId"):
                continue
            rows.append({
                "listingId": r["listingId"],
                "employerId": eid,
                "name": name,
                "title": r.get("title"),
                "normalized": r.get("normalized"),   # the seam for a future compatible-roles filter
                "ageInDays": r.get("ageInDays"),
            })
        if verbose:
            print(f"  E{eid} {name:<40} {len(roles)} open roles")
        time.sleep(PACE)

    SNAP_DIR.mkdir(exist_ok=True)
    snap = {
        "capturedAt": ts.isoformat(),
        "source": "track",
        "watchlistSize": len(watchlist),
        "listings": rows,
    }
    path = SNAP_DIR / f"{ts.strftime('%Y%m%dT%H%M%SZ')}-track.json"
    path.write_text(json.dumps(snap, indent=2, ensure_ascii=False))
    return path


def main():
    ap = argparse.ArgumentParser(description="Weekly hiring-velocity snapshot of the watchlist.")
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

    print(f"Tracking {len(watchlist)} companies → snapshot")
    s = winnow.new_session()
    path = snapshot(s, watchlist)
    total = len(json.loads(path.read_text())["listings"])
    print(f"\n→ {path} ({total} open listings across {len(watchlist)} companies)")
    print("  Difference successive snapshots to get opened/closed reqs over time.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
