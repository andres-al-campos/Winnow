#!/usr/bin/env python3
"""
Winnow discovery — Stage A + Stage B (SPEC §3).

Stage A: query Glassdoor's jobs endpoint for SWE roles in a location (or nationally), aggregate
         by employer -> {employerId, name, openRoles, roles[]}. Retains EVERY role (title,
         normalized title, short description fragment, ageInDays) so fit and hiring activity are
         judgeable as the search broadens.
Stage B: one cheap overview GET per employer -> size band + review count + sector/website + HQ.
         Gate to the three Glassdoor size bands overlapping 100-1000 employees.
         Do NOT drop on review count -- keep all, flag low-confidence (< Dunbar's 150).
         Optional --hq-in <City, ST> gates to true-local (HQ), since "hiring in X" != "X company".
         Derives hiring velocity (recency mix + rate + spread) and HQ timezone per company.

Emits a candidate list to candidates.json for the human checkpoint. The approved list then
feeds the review scrape (winnow.py).

    uv run python discover.py                                # Austin (default)
    uv run python discover.py --national                    # drop the location filter
    uv run python discover.py --location "Denver"
    uv run python discover.py --keyword "backend engineer" --pages 5 --sort roles
    uv run python discover.py --sort tz                      # earlier-than-Central HQs first
    uv run python discover.py --national --hq-in "Austin, TX"   # national search, Austin HQ only

All endpoint shapes confirmed live (see VERIFY.md, probe runs 2 and 3).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

import winnow   # reuse session/decoding helpers + the slugify
import enrich    # pluggable "what does this company do" descriptions

BASE = winnow.BASE
JOBS_URL = f"{BASE}/job-search-next/bff/jobSearchResultsQuery"
LOCATION_URL = f"{BASE}/findPopularLocationAjax.htm"

AUSTIN_LOCATION_ID = 1139761          # Austin, TX (US) — confirmed; locationType "C"/"CITY"
DUNBAR = 150                          # below this, flag the analysis as low-confidence

# The three Glassdoor size bands that overlap the 100-1000 target. Glassdoor's exact strings.
KEEP_BANDS = {"51 to 200", "201 to 500", "501 to 1000"}
ALL_BANDS = ["1 to 50", "51 to 200", "201 to 500", "501 to 1000",
             "1001 to 5000", "5001 to 10000", "10000+"]


# --------------------------------------------------------------------------- #
# Stage A — jobs discovery
# --------------------------------------------------------------------------- #

def resolve_location(s, term: str) -> int:
    r = s.get(LOCATION_URL, params={"maxLocationsToReturn": 5, "term": term}, timeout=20)
    hits = winnow._json(r)
    if not hits:
        raise LookupError(f"No Glassdoor location matched '{term}'.")
    return int(hits[0]["locationId"])


TITLES_AT_CHECKPOINT = 5   # how many representative titles to print; ALL roles are retained


def stage_a(s, keyword: str, location_id: int | None, pages: int, verbose=True) -> dict[int, dict]:
    """Aggregate listings by employer, retaining every role for fit + velocity. Returns
    {employerId: {name, openRoles, roles:[{title, normalized, fragment, ageInDays}]}}.

    All roles are kept (not capped): the velocity proxies need every posting's age, and the
    cap only ever bit on big companies the size gate drops anyway (measured: at a cap of 8, the
    43% of listings lost were all 10000+-headcount giants). Checkpoint still shows just a few.

    location_id=None drops the location filter (national search). Confirmed live: omitting the
    location keys entirely → 200; passing locationType:"" → 400 (see VERIFY.md probe run 3)."""
    employers: dict[int, dict] = {}
    total = None
    for pg in range(1, pages + 1):
        payload = {
            "keyword": keyword,
            "numJobsToShow": 30,
            "pageNumber": pg,
            "filterParams": [],
        }
        if location_id is not None:
            payload["locationId"] = location_id
            payload["locationType"] = "CITY"
        r = s.post(JOBS_URL, json=payload, timeout=25)
        jl = winnow._json(r)["data"]["jobListings"]
        total = jl.get("totalJobsCount", total)
        listings = jl.get("jobListings", [])
        for item in listings:
            jv = item.get("jobview", {})
            header = jv.get("header", {})
            emp = header.get("employer") or {}
            eid = emp.get("id")
            name = emp.get("name") or header.get("employerNameFromSearch")
            if not eid or not name:
                continue
            rec = employers.setdefault(int(eid), {"name": name, "openRoles": 0, "roles": []})
            rec["openRoles"] += 1
            rec["roles"].append(_role_from_listing(header, jv.get("job", {})))
        if verbose:
            print(f"  page {pg}: {len(listings)} listings | {len(employers)} distinct employers so far")
        if not listings:
            break
        time.sleep(1.2)
    if verbose:
        scope = f"loc {location_id}" if location_id is not None else "nationwide"
        print(f"  total '{keyword}' jobs ({scope}): {total}")
    return employers


def _role_from_listing(header: dict, job: dict) -> dict:
    """Pull the fit + recency signal out of one listing: title, normalized title, a short
    fragment, and how many days ago it was posted. Fields confirmed live (VERIFY.md probe run 3):
    header.jobTitleText / normalizedJobTitle / ageInDays (100% covered, 1-551 range);
    job.descriptionFragmentsText is a list of short strings."""
    frags = job.get("descriptionFragmentsText") or []
    fragment = next((f.strip() for f in frags if isinstance(f, str) and f.strip()), None)
    return {
        "listingId": job.get("listingId"),   # stable per-req key; the anchor for velocity-over-time
        "title": header.get("jobTitleText"),
        "normalized": header.get("normalizedJobTitle"),
        "fragment": fragment,
        "ageInDays": header.get("ageInDays"),
    }


# --------------------------------------------------------------------------- #
# derived signals — hiring velocity + timezone
# --------------------------------------------------------------------------- #

def hiring_velocity(roles: list[dict]) -> dict:
    """Derive a hiring-activity picture from the postings' ages. Glassdoor exposes only LIVE
    jobs (every listing comes back expired=False — no closed/expired reqs, no per-company hiring
    history; confirmed live, VERIFY.md probe run 3). So this is 'how active is hiring right now',
    not a true open→close velocity. Three cuts:
      - recency mix: how many open roles posted in the last 7 / 30 / 90 days
      - rolesPerWeek: openRoles over the span from oldest to newest posting (a crude rate)
      - spread: oldest / newest posting age, so a tight burst reads differently than stale reqs
    """
    ages = [r["ageInDays"] for r in roles if isinstance(r.get("ageInDays"), int)]
    n = len(roles)
    if not ages:
        return {"posted7": 0, "posted30": 0, "posted90": 0,
                "oldestDays": None, "newestDays": None, "rolesPerWeek": None}
    oldest, newest = max(ages), min(ages)
    # span from first to last posting; floor at 1 week so a single-day burst isn't divide-by-zero
    span_weeks = max((oldest - newest) / 7.0, 1.0)
    return {
        "posted7": sum(1 for a in ages if a <= 7),
        "posted30": sum(1 for a in ages if a <= 30),
        "posted90": sum(1 for a in ages if a <= 90),
        "oldestDays": oldest,
        "newestDays": newest,
        "rolesPerWeek": round(n / span_weeks, 1),
    }


# US state/abbrev → hours offset from Central (negative = west/earlier, positive = east/later).
# Coarse on purpose: state granularity, standard offsets, ignores the AZ/DST nuance. Enough to
# rank "earlier than me" vs "later than me" for someone on Central time.
_TZ_OFFSET_FROM_CENTRAL = {
    # Pacific (-2)
    "CA": -2, "WA": -2, "OR": -2, "NV": -2,
    # Mountain (-1)
    "AZ": -1, "CO": -1, "UT": -1, "NM": -1, "MT": -1, "ID": -1, "WY": -1,
    # Central (0)
    "TX": 0, "IL": 0, "MN": 0, "WI": 0, "MO": 0, "IA": 0, "AR": 0, "LA": 0,
    "OK": 0, "KS": 0, "NE": 0, "MS": 0, "AL": 0, "TN": 0, "ND": 0, "SD": 0,
    # Eastern (+1)
    "NY": 1, "NJ": 1, "PA": 1, "MA": 1, "CT": 1, "RI": 1, "NH": 1, "VT": 1, "ME": 1,
    "MD": 1, "DC": 1, "VA": 1, "WV": 1, "OH": 1, "MI": 1, "IN": 1, "KY": 1,
    "NC": 1, "SC": 1, "GA": 1, "FL": 1, "DE": 1,
}


def tz_offset(hq: str | None) -> int | None:
    """Hours from Central for an HQ string like 'Austin, TX'. None if state unknown.
    Negative = earlier (west) than Central, the direction the user prefers."""
    if not hq or "," not in hq:
        return None
    state = hq.rsplit(",", 1)[1].strip().upper()
    return _TZ_OFFSET_FROM_CENTRAL.get(state)


# --------------------------------------------------------------------------- #
# Stage B — metadata gate
# --------------------------------------------------------------------------- #

_SIZE_RE = re.compile(r'"size"\s*:\s*"([^"]+)"')
_SECTOR_RE = re.compile(r'"sector"\s*:\s*"([^"]+)"')
_INDUSTRY_RE = re.compile(r'"industry"\s*:\s*"([^"]+)"')
_WEBSITE_RE = re.compile(r'"website"\s*:\s*"([^"]+)"')
# HQ rides the same overview blob (next to profileId/size). Confirmed reliable; the separate
# "headquarters" field is flaky A/B page-shell variance — use "location" (VERIFY.md probe run 3).
_HQ_RE = re.compile(r'"profileId"\s*:\s*\d+\s*,\s*"location"\s*:\s*"([^"]+)"')
_HQ_FALLBACK_RE = re.compile(r'"location"\s*:\s*"([^"]+)"')


def _band(size_str: str | None) -> str | None:
    """'201 to 500 Employees' -> '201 to 500'. None if unrecognized."""
    if not size_str:
        return None
    norm = size_str.replace(" Employees", "").strip()
    return norm if norm in ALL_BANDS else None


def _size_from_overview(s, employer_id: int, name: str) -> dict:
    """Overview page is the only source of the headcount band. Slug is cosmetic; the
    EI_IE<id> resolves regardless, but keep the slug clean (no commas) so it doesn't 404."""
    slug = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-")
    page = winnow._decode(s.get(f"{BASE}/Overview/Working-at-{slug}-EI_IE{employer_id}.htm", timeout=20))

    def first(rx):
        m = rx.search(page)
        return m.group(1) if m else None

    size = first(_SIZE_RE)
    hq = first(_HQ_RE) or first(_HQ_FALLBACK_RE)
    return {"sizeBand": _band(size), "sizeRaw": size,
            "sector": first(_SECTOR_RE), "industry": first(_INDUSTRY_RE),
            "website": first(_WEBSITE_RE), "hq": hq}


def _count_from_bff(s, employer_id: int) -> int | None:
    """Authoritative review count from the reviews BFF itself (more reliable than the
    overview HTML, and it's the exact number Stage C gates against). employerId doubles
    as dynamicProfileId here — the endpoint accepts it."""
    block = winnow._json(
        s.post(winnow.REVIEWS_URL, json=winnow._payload(employer_id, employer_id, 1), timeout=25)
    )["data"]["employerReviews"]
    return block.get("filteredReviewsCount") or block.get("allReviewsCount")


def fetch_metadata(s, employer_id: int, name: str) -> dict:
    meta = _size_from_overview(s, employer_id, name)
    # Only spend the BFF call on companies that pass the size gate — saves requests.
    if meta["sizeBand"] in KEEP_BANDS:
        meta["reviewCount"] = _count_from_bff(s, employer_id)
    else:
        meta["reviewCount"] = None
    return meta


def _hq_matches(hq: str | None, want: str) -> bool:
    """True-local gate. Loose substring on a normalized 'city, st' so 'Austin' and 'Austin, TX'
    both match an HQ of 'Austin, TX'. Unknown HQ (None) never matches — fails closed."""
    if not hq:
        return False
    h = hq.lower()
    return all(part.strip() in h for part in want.lower().split(",") if part.strip())


def stage_b(s, employers: dict[int, dict], sort_by: str = "reviews",
            hq_in: str | None = None, us_only: bool = False, verbose=True) -> list[dict]:
    """Attach metadata, gate on size band (+ optional HQ), flag confidence. Returns kept candidates.
    sort_by: 'reviews' (most reviews first), 'roles' (most open roles), or 'tz' (HQ timezone,
    earlier/west of Central first; unknown-HQ companies sort last).
    us_only: drop any company whose HQ doesn't resolve to a US state (tz_offset is the US test)."""
    candidates = []
    for eid, rec in employers.items():
        try:
            meta = fetch_metadata(s, eid, rec["name"])
        except Exception as e:
            if verbose:
                print(f"  E{eid} {rec['name']}: metadata fetch failed ({e}); skipped")
            continue

        in_band = meta["sizeBand"] in KEEP_BANDS
        hq_ok = _hq_matches(meta.get("hq"), hq_in) if hq_in else True
        us_ok = (tz_offset(meta.get("hq")) is not None) if us_only else True
        keep = in_band and hq_ok and us_ok
        rc = meta["reviewCount"]
        confidence = "low" if (rc is not None and rc < DUNBAR) else ("ok" if rc else "unknown")

        if verbose:
            if not in_band:
                mark = "drop"
            elif not hq_ok:
                mark = "drop-hq"      # right size, wrong HQ — only when --hq-in is set
            elif not us_ok:
                mark = "drop-intl"    # right size, non-US HQ — only when --us-only is set
            else:
                mark = "KEEP"
            print(f"  [{mark}] E{eid} {rec['name']:<40} "
                  f"{meta['sizeRaw'] or '?':<22} hq={meta.get('hq') or '?':<18} reviews={rc} ({confidence})")

        if keep:
            desc = enrich.describe(rec["name"], website=meta.get("website"))
            hq = meta.get("hq")
            candidates.append({
                "employerId": eid,
                "name": rec["name"],
                "openRoles": rec["openRoles"],
                "roles": rec.get("roles", []),
                "velocity": hiring_velocity(rec.get("roles", [])),
                "sizeBand": meta["sizeBand"],
                "hq": hq,
                "tzOffsetFromCentral": tz_offset(hq),
                "reviewCount": rc,
                "confidence": confidence,
                "sector": meta["sector"],
                "industry": meta["industry"],
                "description": desc["description"],
                "descriptionSource": desc["descriptionSource"],
                "website": meta["website"],
            })
            if verbose and desc["description"]:
                print(f"         ↳ {desc['descriptionSource']}: {desc['description'][:90]}")
        time.sleep(1.2)
    _sort_candidates(candidates, sort_by)
    return candidates


def _sort_candidates(candidates: list[dict], sort_by: str) -> None:
    """In-place sort for the checkpoint. 'tz' puts earlier-than-Central HQs first (unknown last);
    'roles'/'reviews' are simple descending counts."""
    if sort_by == "tz":
        # earlier (more negative offset) first; unknown HQ → +inf so it sinks to the bottom
        candidates.sort(key=lambda c: (c["tzOffsetFromCentral"] is None,
                                       c["tzOffsetFromCentral"] if c["tzOffsetFromCentral"] is not None else 0))
        return
    key = (lambda c: c["openRoles"]) if sort_by == "roles" else (lambda c: c["reviewCount"] or 0)
    candidates.sort(key=key, reverse=True)


# --------------------------------------------------------------------------- #
# checkpoint + emit
# --------------------------------------------------------------------------- #

def _tz_label(offset: int | None) -> str:
    """' (CT)' / ' (CT−1h)' / ' (CT+1h)' for the checkpoint, from a Central-relative offset."""
    if offset is None:
        return ""
    if offset == 0:
        return " (CT)"
    return f" (CT{'−' if offset < 0 else '+'}{abs(offset)}h)"


def representative_titles(roles: list[dict], n: int = TITLES_AT_CHECKPOINT) -> list[str]:
    """A few distinct role titles for the checkpoint — dedup on normalized title so we show
    variety ('Backend Engineer', 'Platform Engineer') rather than five near-identical postings."""
    seen, out = set(), []
    for r in roles:
        title = r.get("title")
        if not title:
            continue
        key = (r.get("normalized") or title).lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(title)
        if len(out) >= n:
            break
    return out


def print_checkpoint(candidates: list[dict]):
    print("\n" + "=" * 78)
    print(f"HUMAN CHECKPOINT — {len(candidates)} candidates in the 100-1000 band")
    print("=" * 78)
    for i, c in enumerate(candidates, 1):
        flag = "  ⚠ thin" if c["confidence"] == "low" else ""
        print(f"\n{i:>2}. {c['name']}{flag}")
        hq = f" | HQ {c['hq']}{_tz_label(c.get('tzOffsetFromCentral'))}" if c.get("hq") else ""
        print(f"    E{c['employerId']} | {c['reviewCount']} reviews | {c['openRoles']} open roles | "
              f"{c['sizeBand']} employees{hq}")
        print(f"    {c.get('sector') or '?'} › {c.get('industry') or '?'}")
        v = c.get("velocity") or {}
        if v.get("newestDays") is not None:
            rate = f"{v['rolesPerWeek']}/wk" if v.get("rolesPerWeek") is not None else "?"
            print(f"    velocity: {v['posted7']} in 7d, {v['posted30']} in 30d, {v['posted90']} in 90d "
                  f"| {rate} | freshest {v['newestDays']}d, oldest {v['oldestDays']}d")
        titles = representative_titles(c.get("roles", []), TITLES_AT_CHECKPOINT)
        if titles:
            print(f"    hiring: {', '.join(titles)}")
        if c.get("description"):
            print(f"    \"{c['description'][:140]}\" ({c['descriptionSource']})")
    print("\n" + "-" * 78)
    print(f"⚠ thin = fewer than {DUNBAR} reviews (Dunbar); analysis is lower-confidence, not excluded.")
    n_desc = sum(1 for c in candidates if c.get("description"))
    if n_desc < len(candidates):
        print(f"{len(candidates) - n_desc} companies have no description "
              f"(set PDL_API_KEY for better coverage — see .env.example).")
    print("\nReview candidates.json, remove any you don't want, then run the scrape per company:")
    print("    uv run python winnow.py --employer-id <id> --name <Name>")


SNAP_DIR = Path("snapshots")     # timestamped discovery snapshots; the seed for velocity-over-time


def write_snapshot(args, candidates: list[dict]) -> Path:
    """Append-only record of one discovery run, keyed per listing on listingId so a future
    differ can reconstruct opened/closed reqs across weeks. Costs nothing extra — the data is
    already in hand. We don't yet difference these (cadence + which companies to track are still
    open questions); we just stop throwing the history away so it's there when those are decided.
    See VERIFY.md 'velocity-over-time (deferred)' for the design notes."""
    from datetime import datetime, timezone
    SNAP_DIR.mkdir(exist_ok=True)
    ts = datetime.now(timezone.utc)
    rows = []
    for c in candidates:
        for r in c.get("roles", []):
            if not r.get("listingId"):
                continue
            rows.append({
                "listingId": r["listingId"],
                "employerId": c["employerId"],
                "name": c["name"],
                "title": r.get("title"),
                "normalized": r.get("normalized"),
                "ageInDays": r.get("ageInDays"),
            })
    snap = {
        "capturedAt": ts.isoformat(),
        "query": {"keyword": args.keyword,
                  "location": "national" if args.national else args.location,
                  "pages": args.pages, "usOnly": args.us_only, "hqIn": args.hq_in},
        "companies": len(candidates),
        "listings": rows,
    }
    path = SNAP_DIR / f"{ts.strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps(snap, indent=2, ensure_ascii=False))
    return path


def main():
    ap = argparse.ArgumentParser(description="Discover + gate SWE companies (Stage A+B).")
    ap.add_argument("--keyword", default="software engineer", help="Job search keyword")
    ap.add_argument("--location", default="Austin", help="Location term (default Austin)")
    ap.add_argument("--national", action="store_true",
                    help="Drop the location filter — search nationwide (overrides --location)")
    ap.add_argument("--hq-in", default=None, metavar="CITY, ST",
                    help="True-local gate: keep only companies HQ'd here (e.g. 'Austin, TX'). "
                         "Useful with --national, since 'hiring in X' != 'X company'.")
    ap.add_argument("--sort", choices=["reviews", "roles", "tz"], default="reviews",
                    help="Checkpoint order: 'reviews' (default), 'roles' (most open roles), or "
                         "'tz' (HQ timezone, earlier/west of Central first; unknown HQ last)")
    ap.add_argument("--us-only", action="store_true",
                    help="Drop companies whose HQ doesn't resolve to a US state (excludes foreign "
                         "and unknown-HQ companies)")
    ap.add_argument("--pages", type=int, default=5, help="Job result pages to scan (30 listings each)")
    args = ap.parse_args()

    s = winnow.new_session()

    if args.national:
        loc_id = None
        scope = "nationwide"
    else:
        loc_id = AUSTIN_LOCATION_ID
        if args.location.lower() != "austin":
            loc_id = resolve_location(s, args.location)
        scope = f"{args.location} (loc {loc_id})"
    print(f"Stage A — '{args.keyword}' jobs {scope}, {args.pages} pages")
    employers = stage_a(s, args.keyword, loc_id, args.pages)

    gate = f"keep bands: {sorted(KEEP_BANDS)}" + (f"; HQ in '{args.hq_in}'" if args.hq_in else "") \
           + ("; US HQ only" if args.us_only else "")
    print(f"\nStage B — metadata gate on {len(employers)} employers ({gate})")
    candidates = stage_b(s, employers, sort_by=args.sort, hq_in=args.hq_in, us_only=args.us_only)

    Path("candidates.json").write_text(json.dumps(candidates, indent=2, ensure_ascii=False))
    snap = write_snapshot(args, candidates)
    print_checkpoint(candidates)
    print(f"\n→ candidates.json ({len(candidates)} companies)")
    print(f"→ {snap} (timestamped snapshot for future velocity-over-time)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
