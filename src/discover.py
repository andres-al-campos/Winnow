#!/usr/bin/env python3
"""
Winnow discovery — Stage A + Stage B (SPEC §3).

Discovery's only job is to WINNOW the population down to companies inside the filter — it finds
companies, nothing more. Hiring activity over time is measured later by track.py on the curated
watchlist; reviews are read by winnow.py. Don't front-load either into discovery.

Stage A: query Glassdoor's jobs endpoint (a location, or nationally) and harvest the distinct
         employer ids off the postings -> {employerId: name}. The jobs are discarded; they're just
         how Glassdoor lets us find companies (there's no 'list companies' endpoint). A broad
         multi-keyword sweep unions employers, because one keyword saturates on the same megacorps.
Stage B: one cheap overview GET per employer -> size band + review count + sector/industry + HQ.
         Gate to the three Glassdoor size bands overlapping 100-1000 employees; optional
         --us-only / --tz-max-offset / --hq-in. Keep all on review count, flag low-confidence
         (< Dunbar's 150). Every gated company (kept OR dropped) is recorded in a dated scan
         ledger (postings/scanned.json) so a deeper sweep skips it today.

Emits an accumulating candidates.json for the human checkpoint. Curate the keepers into
watchlist.json, then track.py / winnow.py take over.

    uv run python discover.py                                   # Austin, gate 10 new (default)
    uv run python discover.py --national --us-only --tz-max-offset 0   # US, Central-or-west
    uv run python discover.py --limit 50                        # gate the next 50 new companies
    uv run python discover.py --sort tz                         # earlier-than-Central HQs first
    uv run python discover.py --national --hq-in "Austin, TX"   # national search, Austin HQ only

All endpoint shapes confirmed live (see VERIFY.md, probe runs 2 and 3).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from curl_cffi.requests.exceptions import RequestException  # transient network errors (timeout/reset)

import winnow   # reuse session/decoding helpers + the slugify
import enrich    # pluggable "what does this company do" descriptions

BASE = winnow.BASE
JOBS_URL = f"{BASE}/job-search-next/bff/jobSearchResultsQuery"
LOCATION_URL = f"{BASE}/findPopularLocationAjax.htm"

# THE filter — single source of truth for discovery + analysis (ref/filter.json). Defines what a
# candidate IS (size bands, geo, sort, excluded industries) and the analysis thresholds. Edit the
# file, not the code. Loaded once; CLI flags override per-run. Falls back to baked-in defaults if
# the file is missing so the module still imports.
FILTER_FILE = Path(__file__).resolve().parent.parent / "ref" / "filter.json"
_FILTER_DEFAULTS = {
    "discovery": {"size_bands": ["51 to 200", "201 to 500", "501 to 1000"],
                  "us_only": True, "tz_max_offset": 0, "sort": "rating"},
    "analysis": {"min_reviews": 50, "max_reviews": 350},
    "exclude_industries": [],
}


def load_filter(path: Path = FILTER_FILE) -> dict:
    """The whole filter config. Missing file → baked-in defaults (filter effectively off for industries)."""
    if not path.exists():
        return _FILTER_DEFAULTS
    cfg = json.loads(path.read_text())
    # shallow-merge so a partial file still gets every key
    out = {k: dict(v) if isinstance(v, dict) else v for k, v in _FILTER_DEFAULTS.items()}
    for k, v in cfg.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        else:
            out[k] = v
    return out


FILTER = load_filter()

AUSTIN_LOCATION_ID = 1139761          # Austin, TX (US) — confirmed; locationType "C"/"CITY"
DUNBAR = 150                          # below this, flag the analysis as low-confidence

# Stage A throttle recovery (deep national sweeps WILL get blocked — Glassdoor serves a non-JSON
# body under load). Mirror winnow.py: re-bootstrap + back off + retry the same page, then give up
# on that keyword rather than crash the sweep.
STAGE_A_THROTTLE_RETRIES = 3
STAGE_A_THROTTLE_PAUSE = 20           # seconds, multiplied by attempt number

# Backfill tolerates far more than a page-crawl: it's a long unattended sweep of thousands of single
# companies, and a lone failure just means "skip, retry next run" — cheap. Only a CONSECUTIVE streak
# signals real rate-limiting. Give up after this many in a row (not cumulative — reset on any success).
BACKFILL_MAX_CONSEC = 8
BACKFILL_FAIL_PAUSE = 15              # seconds, multiplied by the current consecutive-failure streak

# The Glassdoor size bands that overlap the target. From the filter file (ref/filter.json).
KEEP_BANDS = set(FILTER["discovery"]["size_bands"])
ALL_BANDS = ["1 to 50", "51 to 200", "201 to 500", "501 to 1000",
             "1001 to 5000", "5001 to 10000", "10000+"]

CANDIDATES = Path("var") / "ledgers" / "candidates.json"
CANDIDATES.parent.mkdir(exist_ok=True)

# Dated scan ledger: employerId -> {name, gatedOn, kept, sizeBand, hq, sector, reviewCount}.
# Lives next to track.py's interval store (postings/ is already gitignored). It is discovery
# bookkeeping — "who did the sweep already gate today" — NOT the curated watchlist.json. A company
# gated today (kept OR dropped) is skipped by today's sweep so depth goes to NEW companies.
SCAN_LEDGER = Path("data") / "postings" / "scanned.json"

# Permanent ignore list: companies dropped for a reason that's structural GIVEN the current filter
# (wrong size band, known-foreign HQ under us_only). Unlike the dated ledger (which only skips for
# today), these ids are skipped on sight across runs/days — no point re-fetching Amazon to confirm
# it's still > 1000. But "structural" is relative to filter.json's gates (size_bands, us_only): if
# either changes, entries dropped FOR THAT REASON are stale and must be re-checked, not skipped
# forever. _GATES fingerprints the gate values the file was built under; load_ignore() compares that
# fingerprint to the live filter and purges only the entries whose specific gate moved.
IGNORE_LIST = Path("data") / "postings" / "ignored.json"

# reason -> the filter.json key(s) whose value must stay identical for that reason's entries to
# still be valid. tz isn't here: its drops are already non-permanent (see stage_a_graph/gate_jobs).
_GATE_KEYS = {"size": ("size_bands",), "foreign": ("us_only",)}


def _today() -> str:
    """UTC date string (matches track.py's run-log convention)."""
    return datetime.now(timezone.utc).date().isoformat()


def load_ledger(path: Path = SCAN_LEDGER) -> dict:
    return json.loads(path.read_text()) if path.exists() else {}


def save_ledger(ledger: dict, path: Path = SCAN_LEDGER) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(ledger, indent=2, ensure_ascii=False))


def _current_gate_fingerprint(disc: dict) -> dict:
    """{gate_key: current value} for every structural gate, straight off ref/filter.json."""
    return {"size_bands": sorted(disc.get("size_bands") or []), "us_only": disc.get("us_only", False)}


def load_ignore(path: Path = IGNORE_LIST, disc: dict | None = None) -> dict:
    """The permanent ignore set, self-pruned against the CURRENT filter's structural gates.

    Stored under "_gates" is the fingerprint the file was last built/verified under. If a gate's
    value has since changed (e.g. us_only flipped, or size_bands widened), every entry whose
    `gate` matches that key is stale — dropped for a reason that's no longer even a rule — so it's
    removed here and the id becomes re-checkable on the next sweep. A same-filter repeat run is a
    single dict comparison and does nothing.
    """
    if not path.exists():
        return {}
    data = json.loads(path.read_text())
    stored_gates = data.pop("_gates", None)
    disc = disc if disc is not None else FILTER["discovery"]
    current_gates = _current_gate_fingerprint(disc)
    if stored_gates == current_gates:
        return data
    changed_reasons = {r for r, keys in _GATE_KEYS.items()
                       if any(stored_gates is None or stored_gates.get(k) != current_gates.get(k)
                              for k in keys)}
    pruned = {eid: rec for eid, rec in data.items() if rec.get("reason") not in changed_reasons}
    removed = len(data) - len(pruned)
    if removed:
        print(f"  ignore list: filter changed ({', '.join(sorted(changed_reasons))}) — "
              f"releasing {removed} stale entr{'y' if removed == 1 else 'ies'} for re-check")
    pruned["_gates"] = current_gates
    save_ignore(pruned, path)
    pruned.pop("_gates", None)
    return pruned


def save_ignore(ignore_set: dict, path: Path = IGNORE_LIST) -> None:
    path.parent.mkdir(exist_ok=True)
    to_write = dict(ignore_set)
    to_write.setdefault("_gates", _current_gate_fingerprint(FILTER["discovery"]))
    path.write_text(json.dumps(to_write, indent=2, ensure_ascii=False))


def gated_today(ledger: dict, today: str) -> set[int]:
    """Employer ids already gated in today's ledger — skipped on sight during the sweep."""
    return {int(eid) for eid, rec in ledger.items() if rec.get("gatedOn") == today}


# --------------------------------------------------------------------------- #
# Stage A — jobs discovery
# --------------------------------------------------------------------------- #

def resolve_location(s, term: str) -> int:
    r = s.get(LOCATION_URL, params={"maxLocationsToReturn": 5, "term": term}, timeout=20)
    hits = winnow._json(r)
    if not hits:
        raise LookupError(f"No Glassdoor location matched '{term}'.")
    return int(hits[0]["locationId"])


# Broad "builds software" net. These are a net to surface distinct EMPLOYERS, not to match a
# perfect role — a great org matters more than the exact title (see project notes). Seniority
# variants are omitted on purpose: they surface the same companies with different listings.
DEV_KEYWORDS = [
    "software engineer", "software developer", "backend engineer", "full stack engineer",
    "frontend engineer", "data engineer", "platform engineer", "sde",
]


def stage_a_sweep(s, keywords: list[str], location_id: int | None, pages: int,
                  known_today: set[int] | None = None, verbose=True) -> dict[int, str]:
    """Run Stage A for each keyword and UNION the discovered employers. Discovery's ONLY job is
    to surface companies inside the filter — the jobs endpoint is just how Glassdoor lets us find
    employer ids (there's no 'list companies' endpoint). We harvest {employerId: name} and discard
    the postings; hiring activity is measured later by track.py on the curated watchlist, not here.

    One keyword saturates on the same ~20 megacorps, so the mid-size companies only surface under
    varied terms — hence the union. `known_today` (employer ids already gated today, from the
    scan ledger) are skipped on sight so depth goes toward NEW companies, not re-reading giants."""
    merged: dict[int, str] = {}
    for kw in keywords:
        if verbose:
            print(f"\n  ── sweep keyword: '{kw}' ──")
        part = stage_a(s, kw, location_id, pages, known_today=known_today, verbose=verbose)
        merged.update(part)        # {id: name}; later keywords just add ids we hadn't seen
        if verbose:
            print(f"  ── union now {len(merged)} distinct new employers ──")
    return merged


def stage_a(s, keyword: str, location_id: int | None, pages: int,
            known_today: set[int] | None = None, verbose=True) -> dict[int, str]:
    """Harvest distinct employer ids from one keyword's job-search pages. Returns {employerId: name}.
    The postings themselves are discarded — discovery only needs the company, not the jobs.

    `known_today`: ids already gated in today's scan ledger; skipped so we don't re-discover the
    same megacorps page after page. A genuinely-exhausted search returns data.jobListings=null with
    an `errors` block (confirmed live) — distinct from a throttle (empty list, no errors).

    location_id=None drops the location filter (national search). Confirmed live: omitting the
    location keys entirely → 200; passing locationType:"" → 400 (see VERIFY.md probe run 3)."""
    known_today = known_today or set()
    employers: dict[int, str] = {}
    total = None
    pg = 1
    throttles = 0
    while pg <= pages:
        payload = {"keyword": keyword, "numJobsToShow": 30, "pageNumber": pg, "filterParams": []}
        if location_id is not None:
            payload["locationId"] = location_id
            payload["locationType"] = "CITY"
        try:
            jl = _job_page(s, payload)
        except _Throttled as t:
            # Malformed/empty body before the real end = throttle (like winnow.py). Re-bootstrap +
            # back off, retry the SAME page. Give up on THIS keyword after a few — never crash the
            # whole sweep, and keep every employer harvested so far.
            if throttles >= STAGE_A_THROTTLE_RETRIES:
                if verbose:
                    print(f"  page {pg}: still throttled after {throttles} retries ({t}); "
                          f"stopping '{keyword}' early (kept {len(employers)} employers)")
                break
            throttles += 1
            wait = STAGE_A_THROTTLE_PAUSE * throttles
            if verbose:
                print(f"  page {pg}: suspected throttle ({t}); re-bootstrap + retry in {wait}s "
                      f"({throttles}/{STAGE_A_THROTTLE_RETRIES})")
            time.sleep(wait)
            s = winnow.new_session()
            continue
        if jl is None:             # exhausted (null + errors block) — genuinely no more results
            if verbose:
                print(f"  page {pg}: end of results (jobListings=null)")
            break
        total = jl.get("totalJobsCount", total)
        listings = jl.get("jobListings", [])
        for item in listings:
            header = item.get("jobview", {}).get("header", {})
            emp = header.get("employer") or {}
            eid = emp.get("id")
            name = emp.get("name") or header.get("employerNameFromSearch")
            if not eid or not name:
                continue
            eid = int(eid)
            if eid in known_today:     # already gated today (kept OR dropped) — skip, no re-fetch
                continue
            employers.setdefault(eid, name)
        if verbose:
            print(f"  page {pg}: {len(listings)} listings | {len(employers)} new employers so far")
        if not listings:
            break
        pg += 1
        time.sleep(1.2)
    if verbose:
        scope = f"loc {location_id}" if location_id is not None else "nationwide"
        print(f"  total '{keyword}' jobs ({scope}): {total}")
    return employers


class _Throttled(Exception):
    """A jobs page came back unparseable / not the expected shape before the real end of results —
    treated as a throttle (back off + re-bootstrap + retry), not a crash."""


def _job_page(s, payload: dict):
    """One jobs-search POST. Returns the jobListings object, or None for a genuine end-of-results
    (data.jobListings=null + errors). Raises _Throttled on a non-JSON / malformed body (the silent
    block Glassdoor serves under load), so the caller can recover instead of crashing the sweep."""
    try:
        r = s.post(JOBS_URL, json=payload, timeout=25)
    except RequestException as e:
        raise _Throttled(f"network error on jobs search: {type(e).__name__}") from e
    try:
        body = winnow._json(r)
    except Exception as e:
        raise _Throttled(f"HTTP {getattr(r, 'status_code', '?')}, unparseable body") from e
    data = body.get("data")
    if not isinstance(data, dict) or "jobListings" not in data:
        raise _Throttled(f"HTTP {getattr(r, 'status_code', '?')}, no data.jobListings")
    return data["jobListings"]      # may be None (genuine end) — caller distinguishes


def _role_from_listing(header: dict, job: dict) -> dict:
    """Pull the fit + recency signal out of one listing: title, normalized title, a short
    fragment, posting age, location, and the sponsored flag. Fields confirmed live (VERIFY.md
    probe runs 3+): header.jobTitleText / normalizedJobTitle / ageInDays (100% covered, 1-551) /
    locationName / isSponsoredJob; job.descriptionFragmentsText is a list of short strings.
    loc + sponsored ride the velocity tracker (track.py): location flags metro expansion, sponsored
    is a weak repost-churn correlate. Both are free here and impossible to backfill later."""
    frags = job.get("descriptionFragmentsText") or []
    fragment = next((f.strip() for f in frags if isinstance(f, str) and f.strip()), None)
    return {
        "listingId": job.get("listingId"),   # stable per-req key; the anchor for velocity-over-time
        "title": header.get("jobTitleText"),
        "normalized": header.get("normalizedJobTitle"),
        "fragment": fragment,
        "ageInDays": header.get("ageInDays"),
        "loc": header.get("locationName"),
        "sponsored": bool(header.get("isSponsoredJob")),
    }


# --------------------------------------------------------------------------- #
# Graph discovery — the company DIRECTORY (browse-companies), not job postings
# --------------------------------------------------------------------------- #
# Structurally better than Stage A: Glassdoor's own company directory, queried directly. One POST
# returns 10 companies WITH size + HQ + all 7 ratings — no per-company overview fetch. The size
# filter runs server-side (corpus 955k → 260k at 51-1000), so we page a quarter-million, not a
# million. Everything the server CAN'T filter (US-only, timezone) is done in code off the free HQ
# field. Full request shape + the hard-won caveats are in VERIFY.md ("browse-companies CRACKED").

GRAPH_URL = f"{BASE}/graph"

# /graph is gated harder than the BFF: a normal session POST gets an empty-body 403 across every
# impersonation profile. The gate is a PRESENCE check on `gd-csrf-token` — the value is irrelevant
# (the page itself sends the literal string "undefined" and gets 200). See VERIFY.md.
GRAPH_HEADERS = {
    "content-type": "application/json",
    "apollographql-client-name": "company-explorer-next",
    "apollographql-client-version": "1.52.0",
    "gd-csrf-token": "undefined",
    "referer": f"{BASE}/Explore/browse-companies.htm",
}

# Size band → its inclusive employee-count range, for the EMPLOYEES_COUNT server filter. We send
# ONE range spanning the kept bands (51-1000); the three KEEP_BANDS strings then guard the result
# (the server filter is a soft bias that leaks ~20% out-of-band — see below).
_BAND_BOUNDS = {"51 to 200": (51, 200), "201 to 500": (201, 500), "501 to 1000": (501, 1000)}

# Server EMPLOYEES_COUNT range = the span of the KEEP_BANDS we actually want, so narrowing the
# bands in ref/filter.json (e.g. to just 201-500) tightens the server request too instead of
# over-fetching 51-1000 and discarding in code.
_KEPT_BOUNDS = [_BAND_BOUNDS[b] for b in KEEP_BANDS if b in _BAND_BOUNDS]
SIZE_LO = min(lo for lo, _ in _KEPT_BOUNDS) if _KEPT_BOUNDS else 51
SIZE_HI = max(hi for _, hi in _KEPT_BOUNDS) if _KEPT_BOUNDS else 1000

# Only ask for what we gate/keep on. Fields beyond the page's default selection (size, headquarters,
# the 6 sub-ratings) are exposed by the schema — confirmed by probing (VERIFY.md).
_GRAPH_QUERY = (
    "query EmployerSearchRG($employerSearchInput: EmployerSearchInput) { "
    "employerSearchRG(employerSearchInput: $employerSearchInput) { "
    "employerResults { employer { id shortName size headquarters "
    "primaryIndustry { industryName } "
    "ratings { overallRating careerOpportunitiesRating compensationAndBenefitsRating "
    "cultureAndValuesRating diversityAndInclusionRating seniorManagementRating "
    "workLifeBalanceRating } } } numOfPagesAvailable numOfRecordsAvailable } }"
)

GRAPH_IN_BAND = {f"{b} Employees" for b in KEEP_BANDS}   # exact `size` strings we keep

# Industries to skip during discovery (services/extrovert-heavy, legal, marketing, defense,
# gov-embedded, healthcare, gambling — see ref/filter.json for the rules). This is a SOFT
# crawl-budget bias, not a verdict: a stellar company in an excluded sector is still a find,
# so the gate logs to the ledger and can be turned off with --no-industry-filter.
def load_excluded_industries() -> set[str]:
    """Industry labels to skip in discovery, from the filter file."""
    return set(FILTER.get("exclude_industries", []))


def graph_search(s, page: int, lo: int = 51, hi: int = 1000,
                 min_rating: float | None = None,
                 industries: list[int] | None = None) -> dict:
    """One EmployerSearchRG POST → the raw employerSearchRG block (employerResults +
    numOfRecordsAvailable + numOfPagesAvailable). Size + optional rating floor are filtered
    server-side via stackable range filters; industries filter server-side too. min_rating sets
    a RATING_OVERALL floor — the magical-outlier shortlist IS this pool. Raises _Throttled on an
    empty/unparseable body so the pager can back off + retry (same contract as the jobs path)."""
    ranges = [{"filterType": "EMPLOYEES_COUNT", "minInclusive": lo, "maxInclusive": hi}]
    if min_rating is not None:
        ranges.append({"filterType": "RATING_OVERALL", "minInclusive": min_rating, "maxInclusive": 5})
    payload = [{
        "operationName": "EmployerSearchRG",
        "variables": {"employerSearchInput": {
            "employerName": "",
            "employerSearchRangeFilters": ranges,
            "industries": [{"id": i} for i in (industries or [])],
            "location": None, "pageRequested": page,
            "sectors": [], "jobTitle": "", "sGocIds": [],
        }},
        "query": _GRAPH_QUERY,
    }]
    try:
        r = s.post(GRAPH_URL, json=payload, headers=GRAPH_HEADERS, timeout=30)
    except RequestException as e:
        # A transient network failure (timeout, reset) before any body — treat it like a throttle so
        # the pager re-bootstraps + retries the same page instead of one hung request killing the run.
        raise _Throttled(f"network error on /graph: {type(e).__name__}") from e
    try:
        body = winnow._json(r)
    except Exception as e:
        raise _Throttled(f"HTTP {getattr(r, 'status_code', '?')}, unparseable /graph body") from e
    try:
        rg = body[0]["data"]["employerSearchRG"]
    except (KeyError, IndexError, TypeError) as e:
        raise _Throttled(f"HTTP {getattr(r, 'status_code', '?')}, no employerSearchRG in body") from e
    # A present-but-null employerSearchRG is the same silent block, just shaped as JSON null rather
    # than a missing key — treat it as a throttle so the pager backs off + retries instead of crashing.
    if rg is None:
        raise _Throttled(f"HTTP {getattr(r, 'status_code', '?')}, employerSearchRG is null")
    return rg


def _graph_candidate(emp: dict) -> dict:
    """Shape one directory result into the candidate dict the checkpoint/emit expects. HQ → tz; the
    7 ratings ride along as the multi-dimensional signal the analysis engine wants. No description
    on first pass (winnow first, enrich survivors) — the field stays present-but-empty for the merge."""
    hq = emp.get("headquarters")
    size_raw = emp.get("size")
    ind = (emp.get("primaryIndustry") or {}).get("industryName")
    return {
        "employerId": int(emp["id"]),
        "name": emp.get("shortName"),
        "sizeBand": _band(size_raw),
        "sizeRaw": size_raw,
        "hq": hq,
        "tzOffsetFromCentral": tz_offset(hq),
        "reviewCount": None,                 # not in the search response; backfilled later if needed
        "confidence": "unknown",
        "sector": None,
        "industry": ind,
        "ratings": emp.get("ratings"),       # overall + 6 sub-ratings — the winnow signal
        "description": None,
        "descriptionSource": None,
        "website": None,
    }


def stage_a_graph(s, pages: int, limit: int | None = None, us_only: bool = False,
                  tz_max_offset: int | None = None, tz_min_offset: int | None = None,
                  min_rating: float | None = None,
                  known: set[int] | None = None,
                  ledger: dict | None = None, today: str | None = None,
                  ignore_set: dict | None = None, excluded: set[str] | None = None,
                  checkpoint=None, verbose=True) -> list[dict]:
    """Walk the company directory, gate each card in code, accumulate keepers.

    Server already filtered size to 51-1000 (soft — it leaks ~20% out-of-band, so we re-check the
    `size` string). US-only and timezone have NO server filter (location is decorative — VERIFY.md),
    so they're applied here off the free HQ field, same rules as the jobs Stage B: unknown HQ gets
    the benefit of the doubt; only KNOWN-foreign is dropped by --us-only.

    `pages` bounds the crawl (10 cards/page). `limit` stops after N keepers. `known`/`ignore_set`
    skip ids already gated today / permanently ignored. Throttle-resilient: back off + re-bootstrap
    + retry the same page, like the jobs sweep."""
    known = known or set()
    excluded = excluded or set()
    ignore_ids = {int(k) for k in ignore_set} if ignore_set else set()
    candidates: list[dict] = []
    seen = scanned = leaked = excluded_n = 0
    kept_count = throttles = 0
    pg = 1
    while pg <= pages:
        if limit is not None and kept_count >= limit:
            if verbose:
                print(f"  → reached --limit {limit} keepers; stopping the crawl")
            break
        try:
            rg = graph_search(s, pg, lo=SIZE_LO, hi=SIZE_HI, min_rating=min_rating)
        except _Throttled as t:
            if throttles >= STAGE_A_THROTTLE_RETRIES:
                if verbose:
                    print(f"  page {pg}: still throttled after {throttles} retries ({t}); stopping")
                break
            throttles += 1
            wait = STAGE_A_THROTTLE_PAUSE * throttles
            if verbose:
                print(f"  page {pg}: suspected throttle ({t}); re-bootstrap + retry in {wait}s "
                      f"({throttles}/{STAGE_A_THROTTLE_RETRIES})")
            time.sleep(wait)
            s = winnow.new_session()
            continue
        results = rg.get("employerResults") or []
        if pg == 1:
            if verbose:
                print(f"  corpus in band: {rg.get('numOfRecordsAvailable'):,} companies "
                      f"({rg.get('numOfPagesAvailable'):,} pages)")
            winnow.report_status("discover", state="starting", page=pg, pages=pages,
                                  corpus=rg.get("numOfRecordsAvailable"), kept=0)
        for res in results:
            emp = res.get("employer") or {}
            if not emp.get("id"):
                continue
            seen += 1
            eid = int(emp["id"])
            if eid in known or eid in ignore_ids:    # already gated today / permanently ignored
                continue
            # Server size filter is soft — drop the out-of-band + Unknown/null leaks. This same
            # check IS the "exclude if no employee count" gate (Unknown/null fails it).
            if emp.get("size") not in GRAPH_IN_BAND:
                leaked += 1
                continue
            # Server RATING_OVERALL filter is soft too (same leak as size) — re-check in code so
            # a sub-floor company (e.g. ★3.9 under a 4.0 floor) can't slip into the candidate pool.
            if min_rating is not None:
                ov = (emp.get("ratings") or {}).get("overallRating")
                if ov is None or ov < min_rating:
                    leaked += 1
                    continue
            # Soft industry filter: skip excluded sectors to spend crawl budget on the target pool.
            # Logged to the ledger (not the permanent ignore list — it's a preference, not structural).
            industry = (emp.get("primaryIndustry") or {}).get("industryName")
            if industry in excluded:
                excluded_n += 1
                if verbose:
                    print(f"  [drop-sector] E{eid} {emp.get('shortName'):<38} ({industry})")
                if ledger is not None and today is not None:
                    ledger[str(eid)] = {"name": emp.get("shortName"), "gatedOn": today,
                                        "kept": False, "reason": "industry", "industry": industry,
                                        "source": "graph"}
                continue
            scanned += 1
            cand = _graph_candidate(emp)
            status = hq_status(cand["hq"])           # 'us' | 'unknown' | 'foreign'
            off = cand["tzOffsetFromCentral"]
            us_ok = (not us_only) or status != "foreign"
            tz_ok = (status != "us") or (
                ((tz_max_offset is None) or off <= tz_max_offset)
                and ((tz_min_offset is None) or off >= tz_min_offset))
            keep = us_ok and tz_ok

            reason, permanent = None, False
            if not keep:
                if not us_ok:
                    reason, permanent = "foreign", True
                elif not tz_ok:
                    reason, permanent = "tz", False   # filter-dependent, not structural — re-checkable if the band widens

            if verbose:
                mark = {"foreign": "drop-intl", "tz": "drop-tz"}.get(reason, "KEEP")
                rat = (cand["ratings"] or {}).get("overallRating")
                print(f"  [{mark}] E{eid} {cand['name']:<38} {cand['sizeRaw'] or '?':<22} "
                      f"hq={cand['hq'] or '?':<22} ★{rat}")

            if keep:
                kept_count += 1
                candidates.append(cand)
            if permanent and ignore_set is not None:
                ignore_set[str(eid)] = {"name": cand["name"], "reason": reason,
                                        "sizeBand": cand["sizeBand"], "hq": cand["hq"],
                                        "firstSeen": today}
            elif ledger is not None and today is not None:
                ledger[str(eid)] = {
                    "name": cand["name"], "gatedOn": today, "kept": keep, "reason": reason,
                    "sizeBand": cand["sizeBand"], "hq": cand["hq"], "source": "graph",
                }
            if limit is not None and kept_count >= limit:
                break
        if not results:
            if verbose:
                print(f"  page {pg}: empty result set — end of directory")
            break
        pg += 1
        if pg % 10 == 0:
            if checkpoint is not None:
                checkpoint(candidates)   # flush every ~10 pages so a hard crash loses nothing
            winnow.report_status("discover", state="scanning", page=pg, pages=pages,
                                  kept=len(candidates), scanned=scanned)
        time.sleep(1.2)
    if verbose:
        print(f"\n  scanned {scanned} in-band cards ({leaked} out-of-band leaks dropped), "
              f"kept {len(candidates)}")
    winnow.report_status("discover", state="done", page=pg, pages=pages,
                          kept=len(candidates), scanned=scanned)
    return candidates


# --------------------------------------------------------------------------- #
# HQ timezone
# --------------------------------------------------------------------------- #

# US state/abbrev → hours offset from Central (negative = west/earlier, positive = east/later).
# Coarse on purpose: state granularity, standard offsets, ignores the AZ/DST nuance. Enough to
# rank "earlier than me" vs "later than me" for someone on Central time.
_TZ_OFFSET_FROM_CENTRAL = {
    # Alaska (-3) / Hawaii (-4)
    "AK": -3, "HI": -4,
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


def hq_status(hq: str | None) -> str:
    """Three-way HQ classification used by the gates so 'unknown' gets the benefit of the doubt
    while 'known foreign' can still be excluded:
      'us'      — resolves to a US state (tz_offset is not None)
      'unknown' — no usable HQ string at all (missing, or no 'City, REGION' shape)
      'foreign' — has a 'City, REGION' shape but REGION isn't a US state (e.g. 'Bengaluru, India')
    """
    if tz_offset(hq) is not None:
        return "us"
    if not hq or "," not in hq:
        return "unknown"
    return "foreign"


# --------------------------------------------------------------------------- #
# Stage B — metadata gate
# --------------------------------------------------------------------------- #

_SIZE_RE = re.compile(r'"size"\s*:\s*"([^"]+)"')
_SECTOR_RE = re.compile(r'"sector"\s*:\s*"([^"]+)"')
_INDUSTRY_RE = re.compile(r'"industry"\s*:\s*"([^"]+)"')
# The company's real site lives in the page's schema.org Organization JSON-LD block, keyed "url" —
# NOT a top-level "website" field (that key doesn't exist on the page; the old regex always missed).
_LD_JSON_RE = re.compile(
    r'<script id="organization-ld-json"[^>]*>(\{.*?\})</script>', re.S)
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
    website = None
    m = _LD_JSON_RE.search(page)
    if m:
        try:
            website = json.loads(m.group(1)).get("url")
        except json.JSONDecodeError:
            website = None
    return {"sizeBand": _band(size), "sizeRaw": size,
            "sector": first(_SECTOR_RE), "industry": first(_INDUSTRY_RE),
            "website": website, "hq": hq}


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


def stage_b(s, employers: dict[int, str], sort_by: str = "reviews",
            hq_in: str | None = None, us_only: bool = False,
            tz_max_offset: int | None = None, limit: int | None = None,
            ledger: dict | None = None, today: str | None = None,
            ignore_set: dict | None = None, verbose=True) -> list[dict]:
    """Gate each employer on size band (+ optional HQ/US/TZ), flag review confidence, enrich kept
    ones with a description. `employers` is {employerId: name}. Returns kept candidates.

    sort_by: 'reviews' (most reviews first) or 'tz' (HQ timezone, earlier/west of Central first).
    us_only: drop any company with a KNOWN-foreign HQ (unknown HQ kept — benefit of the doubt).
    tz_max_offset: keep only US HQs at most this many hours EAST of Central (offset <= N).
    limit: stop after this many KEEPERS (companies that PASS the gate) are found this run — the
    'find 50 candidates' knob. Dropped companies don't count against it (but are still ledgered,
    so they aren't re-gated today). At ~84% drop, limit=50 means gating ~300 companies (~20 min).
    ledger/today: the dated scan ledger; every gated company (kept OR dropped) is recorded so the
    next sweep skips it today. A throttle/error mid-gate leaves the company unrecorded (retried)."""
    candidates = []
    kept_count = 0
    for eid, name in employers.items():
        if limit is not None and kept_count >= limit:
            if verbose:
                print(f"  → reached --limit {limit} keepers; stopping the gate")
            break
        try:
            meta = fetch_metadata(s, eid, name)
        except Exception as e:
            if verbose:
                print(f"  E{eid} {name}: metadata fetch failed ({e}); skipped (not recorded — retried next run)")
            continue

        off = tz_offset(meta.get("hq"))
        status = hq_status(meta.get("hq"))     # 'us' | 'unknown' | 'foreign'
        in_band = meta["sizeBand"] in KEEP_BANDS
        hq_ok = _hq_matches(meta.get("hq"), hq_in) if hq_in else True
        # Unknown HQ gets the benefit of the doubt — kept, not silently dropped (winnow the whole
        # pile). Only a KNOWN-foreign HQ is excluded by --us-only; the TZ gate only judges US HQs.
        us_ok = (not us_only) or status != "foreign"
        tz_ok = (tz_max_offset is None) or status != "us" or off <= tz_max_offset
        keep = in_band and hq_ok and us_ok and tz_ok
        rc = meta["reviewCount"]
        confidence = "low" if (rc is not None and rc < DUNBAR) else ("ok" if rc else "unknown")

        # Drop reason + whether it's PERMANENT (a structural fact that won't change → ignore the id
        # forever, never re-fetch) vs SOFT (re-checkable later, whether because we couldn't resolve
        # HQ or because the drop depends on a filter.json value that might change).
        # A wrong size band or a KNOWN-foreign HQ are structural. A too-far tz offset is only
        # "too far" relative to the CURRENT tz_max_offset — widen the band later and it's no longer
        # a drop, so it can't be permanent.
        reason, permanent = None, False
        if not keep:
            if not in_band:
                reason, permanent = "size", True
            elif not hq_ok:
                reason, permanent = "hq", False        # --hq-in is a soft, query-specific gate
            elif not us_ok:
                reason, permanent = "foreign", True
            elif not tz_ok:
                reason, permanent = "tz", False

        if verbose:
            mark = {"size": "drop", "hq": "drop-hq", "foreign": "drop-intl",
                    "tz": "drop-tz"}.get(reason, "KEEP")
            print(f"  [{mark}] E{eid} {name:<40} "
                  f"{meta['sizeRaw'] or '?':<22} hq={meta.get('hq') or '?':<18} reviews={rc} ({confidence})")

        if keep:
            kept_count += 1
        # A permanent structural drop → the persistent ignore set, skipped on sight forever (Amazon
        # won't shrink to 51-1000; a foreign HQ won't move). Everything else (kept, soft drops) goes
        # to today's dated ledger so it isn't re-fetched today but stays re-checkable later.
        if permanent and ignore_set is not None:
            ignore_set[str(eid)] = {"name": name, "reason": reason,
                                    "sizeBand": meta["sizeBand"], "hq": meta.get("hq"),
                                    "firstSeen": today}
        elif ledger is not None and today is not None:
            ledger[str(eid)] = {
                "name": name, "gatedOn": today, "kept": keep, "reason": reason,
                "sizeBand": meta["sizeBand"], "hq": meta.get("hq"),
                "sector": meta.get("sector"), "reviewCount": rc,
            }

        if keep:
            desc = enrich.describe(name, website=meta.get("website"))
            hq = meta.get("hq")
            candidates.append({
                "employerId": eid,
                "name": name,
                "sizeBand": meta["sizeBand"],
                "sizeRaw": meta.get("sizeRaw"),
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


def backfill_counts(s, candidates: list[dict], limit: int | None = None,
                    verbose=True) -> int:
    """Fill in reviewCount for backlog candidates the /graph path left null.

    The directory search returns the 7 ratings but not the review count (see _graph_candidate),
    so companies discovered that way carry reviewCount=None. This walks them and backfills the
    count from the reviews BFF — one cheap call per company, ~150-600x cheaper than a full scrape,
    the same number Stage C gates against. Skips companies whose sizeBand isn't a keeper (they'd be
    gated on size anyway — no point spending the call). Mutates candidates in place, writing
    candidates.json after each fill so a throttle or kill loses at most one company; a resumed run
    picks up the remaining nulls automatically. `limit` caps how many are backfilled this run (the
    'do a chunk in the background' knob). Returns the number filled."""
    todo = [c for c in candidates
            if c.get("reviewCount") is None and c.get("sizeBand") in KEEP_BANDS]
    total = len(todo)
    if limit is not None:
        todo = todo[:limit]
    if verbose:
        print(f"Backfill — {total} in-band candidates missing reviewCount"
              + (f"; doing {len(todo)} this run (--limit {limit})" if limit else "")
              + f"\n  ~{len(todo) * 1.4 / 60:.0f} min at 1.2s/company (writes candidates.json as it goes)")
    # CONSECUTIVE failures (reset on any success) are the real rate-limit signal — a lone bad company
    # (malformed profile, transient blip) should be skipped and left null, not counted toward a global
    # give-up budget. Only a back-to-back run of failures means we're actually throttled; then back off
    # + re-bootstrap, and give up only after BACKFILL_MAX_CONSEC in a row. Skips are cheap (the next run
    # retries every still-null company), so we tolerate a lot before stopping.
    filled = consec_fail = 0
    winnow.report_status("backfill", state="starting", total=len(todo), i=0, filled=0)
    for c in todo:
        eid, name = c["employerId"], c.get("name") or "?"
        try:
            c["reviewCount"] = _count_from_bff(s, int(eid))
        except Exception as e:
            consec_fail += 1
            if consec_fail >= BACKFILL_MAX_CONSEC:
                if verbose:
                    print(f"  E{eid} {name}: {consec_fail} failures in a row ({type(e).__name__}) — "
                          f"likely rate-limited; stopping (filled {filled}, re-run to resume)")
                break
            # Back off proportionally to the streak + re-bootstrap the session, then move on to the NEXT
            # company (this one stays null and gets retried next run). A short streak barely pauses.
            wait = BACKFILL_FAIL_PAUSE * consec_fail
            if verbose:
                print(f"  E{eid} {name}: fetch failed ({type(e).__name__}); skip + "
                      f"re-bootstrap, {wait}s pause ({consec_fail}/{BACKFILL_MAX_CONSEC} in a row)")
            time.sleep(wait)
            s = winnow.new_session()
            continue
        consec_fail = 0
        rc = c["reviewCount"]
        conf = "low" if (rc is not None and rc < DUNBAR) else ("ok" if rc else "unknown")
        c["confidence"] = conf
        filled += 1
        if verbose:
            print(f"  E{eid} {name:<40} reviews={rc} ({conf})")
        CANDIDATES.write_text(json.dumps(candidates, indent=2, ensure_ascii=False))
        winnow.report_status("backfill", state="filling", total=len(todo), i=filled,
                             filled=filled, company=name, reviews=rc)
        time.sleep(1.2)
    winnow.report_status("backfill", state="done", total=len(todo), i=filled, filled=filled)
    return filled


def _sort_candidates(candidates: list[dict], sort_by: str) -> None:
    """In-place sort for the checkpoint. 'tz' puts earlier-than-Central HQs first (unknown last);
    'rating' is descending overall star (graph path); 'reviews' is descending review count."""
    if sort_by == "tz":
        # earlier (more negative offset) first; unknown HQ → +inf so it sinks to the bottom
        candidates.sort(key=lambda c: (c["tzOffsetFromCentral"] is None,
                                       c["tzOffsetFromCentral"] if c["tzOffsetFromCentral"] is not None else 0))
        return
    if sort_by == "rating":
        candidates.sort(key=lambda c: (c.get("ratings") or {}).get("overallRating") or 0, reverse=True)
        return
    candidates.sort(key=lambda c: c["reviewCount"] or 0, reverse=True)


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


def _tz_band_label(lo: int | None, hi: int | None) -> str:
    """One-line description of the HQ-timezone band for the gate banner."""
    if lo is None and hi is None:
        return ""
    if lo is not None and hi is not None:
        return f"; HQ offset {lo}..{hi}h from Central"
    if hi is not None:
        return f"; HQ offset <= {hi}h from Central"
    return f"; HQ offset >= {lo}h from Central"


def _ratings_label(ratings: dict | None) -> str:
    """Compact ratings line for the graph path: '★3.9 (cul 4.1 wlb 3.7 ...)'. The sub-ratings are
    the multi-dimensional signal the analysis will lean on — show them at the checkpoint."""
    if not ratings:
        return "no ratings"
    overall = ratings.get("overallRating")
    subs = [
        ("cul", ratings.get("cultureAndValuesRating")),
        ("wlb", ratings.get("workLifeBalanceRating")),
        ("comp", ratings.get("compensationAndBenefitsRating")),
        ("car", ratings.get("careerOpportunitiesRating")),
        ("mgmt", ratings.get("seniorManagementRating")),
        ("dei", ratings.get("diversityAndInclusionRating")),
    ]
    detail = " ".join(f"{k} {v}" for k, v in subs if v is not None)
    return f"★{overall}" + (f" ({detail})" if detail else "")


def print_checkpoint(candidates: list[dict]):
    print("\n" + "=" * 78)
    print(f"HUMAN CHECKPOINT — {len(candidates)} candidates in the 100-1000 band")
    print("=" * 78)
    for i, c in enumerate(candidates, 1):
        flag = "  ⚠ thin" if c["confidence"] == "low" else ""
        print(f"\n{i:>2}. {c['name']}{flag}")
        hq = f" | HQ {c['hq']}{_tz_label(c.get('tzOffsetFromCentral'))}" if c.get("hq") else ""
        size = c.get("sizeRaw") or c.get("sizeBand")
        # Lead with whichever signal this candidate carries: review count (jobs path) or the
        # overall rating (graph path, where review count isn't fetched on first pass).
        rc = c.get("reviewCount")
        lead = f"{rc} reviews" if rc is not None else _ratings_label(c.get("ratings"))
        print(f"    E{c['employerId']} | {lead} | {size}{hq}")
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


def _run_graph(s, args, today, ledger, ignore_set, known):
    """Directory-discovery path (--graph). Pages browse-companies, gates in code, accumulates to
    candidates.json. No keyword sweep, no per-company overview fetch — the search response already
    carries size + HQ + ratings."""
    excluded = set() if args.no_industry_filter else load_excluded_industries()
    min_rating = args.min_rating
    gate = f"keep bands: {sorted(KEEP_BANDS)}" \
           + (f"; ★>={min_rating}" if min_rating is not None else "") \
           + ("; US HQ only" if args.us_only else "") \
           + (_tz_band_label(args.tz_min_offset, args.tz_max_offset)) \
           + (f"; skipping {len(excluded)} industries" if excluded else "")
    skip = []
    if known:
        skip.append(f"{len(known)} gated today")
    if ignore_set:
        skip.append(f"{len(ignore_set)} permanently ignored")
    print(f"Graph discovery — company directory, up to {args.pages} pages "
          f"(10 companies/page), {args.limit} keepers ({gate})"
          + (f" [skipping {', '.join(skip)}]" if skip else ""))

    def _merge_and_save(new: list[dict]) -> list[dict]:
        """Merge this run's keepers into candidates.json by id (don't clobber prior sweeps), sorted."""
        existing = {str(c["employerId"]): c for c in _load_candidates()}
        for c in new:
            existing[str(c["employerId"])] = c
        merged = list(existing.values())
        _sort_candidates(merged, args.sort)
        CANDIDATES.write_text(json.dumps(merged, indent=2, ensure_ascii=False))
        return merged

    def _checkpoint(new_so_far: list[dict]) -> None:
        """Flush progress mid-crawl so a long overnight run survives a hard crash with nothing lost."""
        save_ledger(ledger)
        save_ignore(ignore_set)
        _merge_and_save(new_so_far)

    new_candidates = stage_a_graph(
        s, pages=args.pages, limit=args.limit, us_only=args.us_only,
        tz_max_offset=args.tz_max_offset, tz_min_offset=args.tz_min_offset,
        min_rating=min_rating, known=known,
        ledger=ledger, today=today, ignore_set=ignore_set, excluded=excluded,
        checkpoint=_checkpoint)
    save_ledger(ledger)
    save_ignore(ignore_set)
    candidates = _merge_and_save(new_candidates)

    print_checkpoint(candidates)
    print(f"\n→ candidates.json ({len(candidates)} total; +{len(new_candidates)} new this run)")
    print(f"  scan ledger: {SCAN_LEDGER} ({len(ledger)} gated) | "
          f"ignore list: {IGNORE_LIST} ({len(ignore_set)} permanent)")
    print("  Curate a watchlist.json from these, then track velocity over time: track.py")
    return 0


def _maybe_analyze(rc: int, args) -> int:
    """With --then-analyze, chain the full batch scrape+analyze pass so discovery → analysis is
    one command. Only runs if discovery itself succeeded (rc 0)."""
    if not getattr(args, "then_analyze", False):
        return rc
    if rc != 0:
        print(f"\n⚠ discovery returned {rc}; skipping --then-analyze. "
              "Fix the discovery error above, then rerun (or run batch.py directly).")
        return rc
    print("\n" + "=" * 78)
    print("→ --then-analyze: full scrape + analyze pass over candidates.json (winnow.py + analyze.py)")
    print("=" * 78)
    import batch
    return batch.main(["--html"])


def main():
    ap = argparse.ArgumentParser(description="Discover + gate SWE companies (Stage A+B).")
    ap.add_argument("--keyword", default=None,
                    help="Single job-search keyword (overrides the default broad dev sweep)")
    ap.add_argument("--keywords", nargs="+", default=None, metavar="KW",
                    help="Explicit keyword list to sweep + union (default: broad dev sweep)")
    ap.add_argument("--location", default="Austin", help="Location term (default Austin)")
    ap.add_argument("--national", action="store_true",
                    help="Drop the location filter — search nationwide (overrides --location)")
    ap.add_argument("--hq-in", default=None, metavar="CITY, ST",
                    help="True-local gate: keep only companies HQ'd here (e.g. 'Austin, TX'). "
                         "Useful with --national, since 'hiring in X' != 'X company'.")
    ap.add_argument("--sort", choices=["reviews", "tz", "rating"], default=None,
                    help="Checkpoint order: 'reviews' (most-to-judge first), 'tz' (HQ timezone, "
                         "earlier/west of Central first; unknown HQ last), or 'rating' (overall "
                         "star, high first). Default: 'rating' for --graph, else 'reviews'.")
    ap.add_argument("--us-only", action="store_true", default=None,
                    help="Drop companies with a known-foreign HQ. Unknown/unresolved HQs get the "
                         "benefit of the doubt and are KEPT. For --graph, defaults from ref/filter.json "
                         "(discovery.us_only); pass --no-us-only to override.")
    ap.add_argument("--no-us-only", action="store_false", dest="us_only",
                    help="Override the filter file: keep known-foreign HQs too.")
    ap.add_argument("--tz-max-offset", type=int, default=None, metavar="N",
                    help="Keep only US HQs at most N hours EAST of Central (offset <= N). "
                         "0 = Central or west, no east coast; +1 = through Eastern. Unknown-HQ kept. "
                         "For --graph, defaults from ref/filter.json (discovery.tz_max_offset).")
    ap.add_argument("--tz-min-offset", type=int, default=None, metavar="N",
                    help="Keep only US HQs at least N hours from Central (offset >= N; west = negative). "
                         "-1 = drop Pacific (-2) and further west. Pairs with --tz-max-offset to make a "
                         "band. For --graph, defaults from ref/filter.json (discovery.tz_min_offset).")
    ap.add_argument("--pages", type=int, default=None, metavar="N",
                    help="Hard ceiling on pages to scan. Jobs path: 30 listings/page (default 5). "
                         "Graph path: 10 companies/page — defaults high enough that --limit drives, "
                         "so you rarely need this. Set it to cap a deep crawl.")
    ap.add_argument("--limit", type=int, default=10, metavar="N",
                    help="Stop after N KEEPERS (companies passing the gate) this run (default 10). "
                         "At ~84%% drop, N=50 gates ~300 companies (~20 min). Run again for the "
                         "next N — the scan ledger skips ones already gated today.")
    ap.add_argument("--rescan", action="store_true",
                    help="Ignore the scan ledger — re-gate companies even if gated today.")
    ap.add_argument("--graph", action="store_true",
                    help="Discover from Glassdoor's company DIRECTORY (browse-companies) instead of "
                         "job postings. Server-filters size to 51-1000; US-only/timezone applied in "
                         "code off the free HQ field. One POST = 10 companies WITH ratings, no "
                         "per-company fetch. --pages bounds the crawl (10 companies/page).")
    ap.add_argument("--no-industry-filter", action="store_true",
                    help="Disable the discovery industry exclude list (ref/filter.json). "
                         "By default --graph skips services/legal/marketing/defense/healthcare/etc. "
                         "to spend crawl budget on the target pool.")
    ap.add_argument("--min-rating", type=float, default=None, metavar="R",
                    help="Server-side RATING_OVERALL floor for --graph (e.g. 4.5). The magical-outlier "
                         "shortlist IS this pool. Defaults from ref/filter.json (discovery.min_rating); "
                         "pass 0 to disable.")
    ap.add_argument("--then-analyze", action="store_true",
                    help="After discovery, run the full batch scrape+analyze pass over the updated "
                         "candidates.json — the whole pipeline (filter → candidates → hiring gate → "
                         "scrape → analyze → winnow.html) in one command. Writes the dashboard.")
    ap.add_argument("--backfill-counts", action="store_true",
                    help="Backfill reviewCount for existing candidates the /graph path left null "
                         "(count-only, one cheap BFF call each, ~1.2s/company). No new discovery. "
                         "Skips out-of-band companies. Writes candidates.json incrementally so it's "
                         "resumable; pair with --limit N to do a chunk (e.g. in the background).")
    args = ap.parse_args()

    # Backfill mode: no discovery, just fill reviewCount on the existing backlog. Runs before any
    # of the graph/jobs default-wrangling below (none of it applies).
    if args.backfill_counts:
        s = winnow.new_session()
        candidates = _load_candidates()
        limit = args.limit if args.limit != 10 else None   # --limit defaults to 10; treat unset as all
        filled = backfill_counts(s, candidates, limit=limit)
        print(f"\n→ candidates.json ({len(candidates)} total; +{filled} counts backfilled this run)")
        remaining = sum(1 for c in candidates
                        if c.get("reviewCount") is None and c.get("sizeBand") in KEEP_BANDS)
        if remaining == 0:
            floor = FILTER.get("analysis", {}).get("min_reviews", DUNBAR)   # pipeline's low-confidence floor
            ready = sum(1 for c in candidates if (c.get("reviewCount") or 0) >= floor)
            print(f"\n✓ BACKFILL COMPLETE — every in-band candidate now has a reviewCount.")
            print(f"  {ready} candidates clear the {floor}-review floor and are ready to scrape.")
        else:
            print(f"  {remaining} in-band candidates still missing reviewCount — re-run to continue")
        return 0

    # Graph mode takes its standing defaults from the filter file; flags still override (a passed
    # --sort / --no-us-only / --tz-max-offset wins). The jobs path keeps its original behavior.
    disc = FILTER["discovery"]
    if args.sort is None:
        args.sort = disc.get("sort", "rating") if args.graph else "reviews"
    if args.graph:
        if args.us_only is None:
            args.us_only = disc.get("us_only", False)
        if args.tz_max_offset is None:
            args.tz_max_offset = disc.get("tz_max_offset")
        if args.tz_min_offset is None:
            args.tz_min_offset = disc.get("tz_min_offset")
        if args.min_rating is None:
            args.min_rating = disc.get("min_rating")
        elif args.min_rating == 0:               # explicit opt-out
            args.min_rating = None
    else:
        args.us_only = bool(args.us_only)       # None → False for the jobs path
    if args.pages is None:
        # Jobs path: 5 pages (150 listings) is plenty. Graph path: let --limit drive — size the page
        # ceiling generously from the keeper target (10 cards/page, ~50% survive size+geo gates), so
        # the crawl stops on keepers, not on an arbitrary page cap. +20 pages of slack, min 50.
        args.pages = 5 if not args.graph else max(50, args.limit * 3 + 20)

    s = winnow.new_session()
    today = _today()
    ledger = load_ledger()
    ignore_set = load_ignore()
    # Permanently-ignored ids are skipped on sight in BOTH paths (structural drops never re-checked);
    # today's-ledger ids are skipped unless --rescan. --rescan still honors the permanent ignore list.
    ignore_ids = {int(k) for k in ignore_set}
    known = ignore_ids | (set() if args.rescan else gated_today(ledger, today))

    if args.graph:
        rc = _run_graph(s, args, today, ledger, ignore_set, known)
        return _maybe_analyze(rc, args)

    if args.national:
        loc_id = None
        scope = "nationwide"
    else:
        loc_id = AUSTIN_LOCATION_ID
        if args.location.lower() != "austin":
            loc_id = resolve_location(s, args.location)
        scope = f"{args.location} (loc {loc_id})"
    keywords = args.keywords or ([args.keyword] if args.keyword else DEV_KEYWORDS)
    kw_label = keywords[0] if len(keywords) == 1 else f"{len(keywords)}-keyword dev sweep"
    print(f"Stage A — {kw_label} jobs {scope}, {args.pages} pages/keyword"
          + (f" (skipping {len(known)} already gated today)" if known else ""))
    employers = stage_a_sweep(s, keywords, loc_id, args.pages, known_today=known)
    print(f"\n→ Stage A union: {len(employers)} NEW distinct employers across {len(keywords)} keyword(s)")

    gate = f"keep bands: {sorted(KEEP_BANDS)}" + (f"; HQ in '{args.hq_in}'" if args.hq_in else "") \
           + ("; US HQ only" if args.us_only else "") \
           + (f"; HQ offset <= {args.tz_max_offset}h from Central" if args.tz_max_offset is not None else "")
    print(f"\nStage B — gate {len(employers)} employers until {args.limit} keepers ({gate})")
    new_candidates = stage_b(s, employers, sort_by=args.sort, hq_in=args.hq_in,
                             us_only=args.us_only, tz_max_offset=args.tz_max_offset,
                             limit=args.limit, ledger=ledger, today=today, ignore_set=ignore_set)
    save_ledger(ledger)
    save_ignore(ignore_set)

    # Merge into candidates.json by id (incremental sweeps accumulate; don't clobber prior keepers).
    existing = {str(c["employerId"]): c for c in _load_candidates()}
    for c in new_candidates:
        existing[str(c["employerId"])] = c
    candidates = list(existing.values())
    _sort_candidates(candidates, args.sort)
    CANDIDATES.write_text(json.dumps(candidates, indent=2, ensure_ascii=False))

    print_checkpoint(candidates)
    print(f"\n→ candidates.json ({len(candidates)} total; +{len(new_candidates)} new this run)")
    print(f"  scan ledger: {SCAN_LEDGER} ({len(ledger)} companies gated; today's are skipped next run)")
    print("  Curate a watchlist.json from these, then track velocity over time: track.py")
    return _maybe_analyze(0, args)


def _load_candidates(path: Path = CANDIDATES) -> list[dict]:
    return json.loads(path.read_text()) if path.exists() else []


if __name__ == "__main__":
    sys.exit(main())
