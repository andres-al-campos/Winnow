#!/usr/bin/env python3
"""
Winnow discovery — Stage A + Stage B (SPEC §3).

Stage A: query Glassdoor's jobs endpoint for SWE roles in Austin, aggregate by employer
         -> {employerId, name, openRoles}.
Stage B: one cheap overview GET per employer -> size band + review count + sector/website.
         Gate to the three Glassdoor size bands overlapping 100-1000 employees.
         Do NOT drop on review count -- keep all, flag low-confidence (< Dunbar's 150).

Emits a candidate list to candidates.json for the human checkpoint. The approved list then
feeds the review scrape (winnow.py).

    uv run python discover.py
    uv run python discover.py --keyword "backend engineer" --pages 5

All endpoint shapes confirmed live (see VERIFY.md, probe run 2).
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


def stage_a(s, keyword: str, location_id: int, pages: int, verbose=True) -> dict[int, dict]:
    """Aggregate SWE listings by employer. Returns {employerId: {name, openRoles}}."""
    employers: dict[int, dict] = {}
    total = None
    for pg in range(1, pages + 1):
        r = s.post(JOBS_URL, json={
            "keyword": keyword,
            "locationId": location_id,
            "locationType": "CITY",
            "numJobsToShow": 30,
            "pageNumber": pg,
            "filterParams": [],
        }, timeout=25)
        jl = winnow._json(r)["data"]["jobListings"]
        total = jl.get("totalJobsCount", total)
        listings = jl.get("jobListings", [])
        for item in listings:
            header = item.get("jobview", {}).get("header", {})
            emp = header.get("employer") or {}
            eid = emp.get("id")
            name = emp.get("name") or header.get("employerNameFromSearch")
            if not eid or not name:
                continue
            rec = employers.setdefault(int(eid), {"name": name, "openRoles": 0})
            rec["openRoles"] += 1
        if verbose:
            print(f"  page {pg}: {len(listings)} listings | {len(employers)} distinct employers so far")
        if not listings:
            break
        time.sleep(1.2)
    if verbose:
        print(f"  total '{keyword}' jobs in area: {total}")
    return employers


# --------------------------------------------------------------------------- #
# Stage B — metadata gate
# --------------------------------------------------------------------------- #

_SIZE_RE = re.compile(r'"size"\s*:\s*"([^"]+)"')
_SECTOR_RE = re.compile(r'"sector"\s*:\s*"([^"]+)"')
_INDUSTRY_RE = re.compile(r'"industry"\s*:\s*"([^"]+)"')
_WEBSITE_RE = re.compile(r'"website"\s*:\s*"([^"]+)"')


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
    return {"sizeBand": _band(size), "sizeRaw": size,
            "sector": first(_SECTOR_RE), "industry": first(_INDUSTRY_RE),
            "website": first(_WEBSITE_RE)}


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


def stage_b(s, employers: dict[int, dict], verbose=True) -> list[dict]:
    """Attach metadata, gate on size band, flag confidence. Returns kept candidates."""
    candidates = []
    for eid, rec in employers.items():
        try:
            meta = fetch_metadata(s, eid, rec["name"])
        except Exception as e:
            if verbose:
                print(f"  E{eid} {rec['name']}: metadata fetch failed ({e}); skipped")
            continue

        in_band = meta["sizeBand"] in KEEP_BANDS
        rc = meta["reviewCount"]
        confidence = "low" if (rc is not None and rc < DUNBAR) else ("ok" if rc else "unknown")

        if verbose:
            mark = "KEEP" if in_band else "drop"
            print(f"  [{mark}] E{eid} {rec['name']:<40} "
                  f"{meta['sizeRaw'] or '?':<22} reviews={rc} ({confidence})")

        if in_band:
            desc = enrich.describe(rec["name"], website=meta.get("website"))
            candidates.append({
                "employerId": eid,
                "name": rec["name"],
                "openRoles": rec["openRoles"],
                "sizeBand": meta["sizeBand"],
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
    # most reviews first — best analysis candidates at the top of the checkpoint
    candidates.sort(key=lambda c: (c["reviewCount"] or 0), reverse=True)
    return candidates


# --------------------------------------------------------------------------- #
# checkpoint + emit
# --------------------------------------------------------------------------- #

def print_checkpoint(candidates: list[dict]):
    print("\n" + "=" * 78)
    print(f"HUMAN CHECKPOINT — {len(candidates)} candidates in the 100-1000 band")
    print("=" * 78)
    for i, c in enumerate(candidates, 1):
        flag = "  ⚠ thin" if c["confidence"] == "low" else ""
        print(f"\n{i:>2}. {c['name']}{flag}")
        print(f"    E{c['employerId']} | {c['reviewCount']} reviews | {c['openRoles']} open roles | "
              f"{c['sizeBand']} employees")
        print(f"    {c.get('sector') or '?'} › {c.get('industry') or '?'}")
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


def main():
    ap = argparse.ArgumentParser(description="Discover + gate Austin SWE companies (Stage A+B).")
    ap.add_argument("--keyword", default="software engineer", help="Job search keyword")
    ap.add_argument("--location", default="Austin", help="Location term (default Austin)")
    ap.add_argument("--pages", type=int, default=5, help="Job result pages to scan (30 listings each)")
    args = ap.parse_args()

    s = winnow.new_session()

    loc_id = AUSTIN_LOCATION_ID
    if args.location.lower() != "austin":
        loc_id = resolve_location(s, args.location)
    print(f"Stage A — '{args.keyword}' jobs in {args.location} (loc {loc_id}), {args.pages} pages")
    employers = stage_a(s, args.keyword, loc_id, args.pages)

    print(f"\nStage B — metadata gate on {len(employers)} employers (keep bands: {sorted(KEEP_BANDS)})")
    candidates = stage_b(s, employers)

    Path("candidates.json").write_text(json.dumps(candidates, indent=2, ensure_ascii=False))
    print_checkpoint(candidates)
    print(f"\n→ candidates.json ({len(candidates)} companies)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
