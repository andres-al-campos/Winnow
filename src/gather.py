#!/usr/bin/env python3
"""
Gather — job postings as the front door to Winnow.

Discovery asks "who is good?" (Glassdoor directory, size + rating, no role attached).
Gather asks "who is hiring me?" (Adzuna postings, role + place + pay, no quality signal).
Both hand the SAME engine a company keyed by Glassdoor employerId. Gather first, then winnow.

    uv run python src/gather.py                      # fetch, filter, resolve, queue
    uv run python src/gather.py --no-fetch           # re-run off cache, zero API calls
    uv run python src/gather.py --dry-run            # local filters only, print rejects
    uv run python src/gather.py --report             # tiered read of the scored rows

Gather NEVER builds its own table. Omega is a corpus-relative z-score computed at
table-build time (batch.py:_attach_omega), and surplus_warmth fits a regression line
across the eligible pool — score 29 Adzuna companies alone and you get numbers that
LOOK like Omega but are relative to those 29. So gather resolves companies, writes them
into candidates.json with a source tag, and lets the existing batch path score everything
together against the full corpus.

Two budgets, kept apart on purpose:
  Adzuna  — 1000 calls/month, free tier. Every response is cached to disk BEFORE parsing,
            so re-analysis is free forever. A persisted monthly counter refuses to overrun.
  Glassdoor — the rate-limited scrape (~10s/company). Gated behind --scrape; the default
            run stops at the queue so you can look before spending it.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from curl_cffi import requests as curl

sys.path.insert(0, str(Path(__file__).resolve().parent))

import boards    # noqa: E402  — ATS board reader (Greenhouse/Lever/Ashby/Workday/...)
import discover  # noqa: E402  — tz_offset, load_filter, excluded industries
import hiring    # noqa: E402  — role classification (ROLES, classify)
import winnow    # noqa: E402  — resolve_employer_id, new_session

ROOT = Path(__file__).resolve().parent.parent
ADZUNA_BASE = "https://api.adzuna.com/v1/api"

FILTER = discover.load_filter()
CFG = FILTER.get("gather", {})

CANDIDATES = ROOT / "var" / "ledgers" / "candidates.json"
POSTINGS = ROOT / CFG.get("postings_ledger", "var/ledgers/postings.json")
RAW_DIR = ROOT / "var" / "caches" / "adzuna"          # raw responses, persisted before parsing
RESOLVE_CACHE = ROOT / "var" / "caches" / "adzuna_resolve.json"
BUDGET_FILE = ROOT / "var" / "state" / "adzuna_budget.json"
REJECT_LOG = ROOT / "var" / "logs" / "gather_rejects.log"

RESOLVE_TTL_DAYS = 30      # negatives only; a shell today may have a page next quarter
PAGE_SIZE = 50             # Adzuna's max, and what the budget math assumes

DETAIL_DIR = ROOT / "var" / "caches" / "adzuna_detail"   # enrichment HTML, cached forever
# Politeness delay between detail-page fetches. These are ordinary web requests, NOT API
# calls — they cost nothing against the monthly quota, but they DO have a rate ceiling:
# 62 fetches at ~1.8s ran clean, then a second batch shortly after tripped a bot-detection
# interstitial partway through. 4s is a deliberate step back from a limit whose real shape
# (per-hour? per-session?) is unmeasured.
DETAIL_DELAY = (3.5, 5.0)
BLOCK_BACKOFF = 60         # seconds to wait after an interstitial before trying again
BLOCK_GIVE_UP = 3          # consecutive blocks that end the run rather than hammer on
BOARD_TIMEOUT = 20         # per-request ceiling when walking an ATS board


# --------------------------------------------------------------------------- #
# credentials — read ONCE per process
# --------------------------------------------------------------------------- #

_CREDS: tuple[str, str] | None = None


def credentials() -> tuple[str, str]:
    """(app_id, app_key) from env, else the macOS Keychain. Memoized.

    Called lazily so analysis-only runs (--no-fetch, --report) never touch the Keychain
    at all. The module-level memo is what keeps a run to ONE prompt per key: reading the
    Keychain at import time, or per call, re-prompts every time the module is loaded.
    """
    global _CREDS
    if _CREDS is not None:
        return _CREDS
    aid = os.environ.get("ADZUNA_APP_ID")
    key = os.environ.get("ADZUNA_APP_KEY")
    if not (aid and key):
        try:
            import keyring
            aid = aid or keyring.get_password("winnow", "adzuna_app_id")
            key = key or keyring.get_password("winnow", "adzuna_app_key")
        except Exception:
            pass
    if not (aid and key):
        sys.exit(
            "No Adzuna credentials. Either export ADZUNA_APP_ID and ADZUNA_APP_KEY, or "
            "store them in the Keychain:\n"
            "  security add-generic-password -s winnow -a adzuna_app_id  -w <your-app-id>\n"
            "  security add-generic-password -s winnow -a adzuna_app_key -w <your-app-key>\n"
            "Free keys (1000 calls/month): https://developer.adzuna.com/signup"
        )
    _CREDS = (aid, key)
    return _CREDS


# --------------------------------------------------------------------------- #
# budget — persisted per calendar month, not per process
# --------------------------------------------------------------------------- #

def _budget() -> dict:
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    if BUDGET_FILE.exists():
        try:
            b = json.loads(BUDGET_FILE.read_text())
            if b.get("month") == month:
                return b
        except (json.JSONDecodeError, OSError):
            pass
    return {"month": month, "calls": 0}


def budget_left() -> int:
    return max(0, int(CFG.get("monthly_call_budget", 800)) - _budget()["calls"])


def _spend(n: int = 1) -> None:
    b = _budget()
    b["calls"] += n
    BUDGET_FILE.parent.mkdir(parents=True, exist_ok=True)
    BUDGET_FILE.write_text(json.dumps(b, indent=2))


# --------------------------------------------------------------------------- #
# fetch — cache to disk BEFORE parsing (winnow.py's RAW_DIR pattern)
# --------------------------------------------------------------------------- #

def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")


def _cache_path(country: str, what: str, where: str, page: int) -> Path:
    return RAW_DIR / f"{country}_{_slug(what)}_{_slug(where)}_p{page}.json"


def fetch_page(what: str, where: str, page: int, *, country: str = "us",
               max_days_old: int | None = None, allow_network: bool = True,
               verbose: bool = True) -> dict | None:
    """One page of Adzuna results. Returns the parsed envelope, or None if unavailable.

    Cache-first: a page already on disk is never re-fetched, so re-running the pipeline
    (or developing against it) costs nothing. The raw body is written before json.loads
    so a later-added field can be re-parsed without spending the call again.
    """
    path = _cache_path(country, what, where, page)
    if path.exists():
        try:
            if verbose:
                print(f"    p{page} cached")
            return json.loads(path.read_text())
        except json.JSONDecodeError:
            pass          # corrupt cache — fall through and re-fetch
    if not allow_network:
        return None
    if budget_left() <= 0:
        sys.exit(
            f"Adzuna monthly call budget exhausted ({CFG.get('monthly_call_budget', 800)} "
            f"calls this month). Wait for the calendar month to roll over, raise "
            f"gather.monthly_call_budget in ref/filter.json, or re-run with --no-fetch "
            f"to work from what's already cached."
        )

    aid, key = credentials()
    params = {"app_id": aid, "app_key": key, "what": what, "where": where,
              "results_per_page": PAGE_SIZE, "content-type": "application/json"}
    if max_days_old:
        params["max_days_old"] = max_days_old
    r = curl.get(f"{ADZUNA_BASE}/jobs/{country}/search/{page}", params=params, timeout=30)
    _spend(1)
    if r.status_code != 200:
        print(f"    p{page} HTTP {r.status_code} — {r.text[:160]}", file=sys.stderr)
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(r.content)                     # persist BEFORE parsing
    if verbose:
        print(f"    p{page} fetched ({budget_left()} calls left this month)")
    try:
        return json.loads(r.content)
    except json.JSONDecodeError:
        print(f"    p{page} unparseable JSON (raw kept at {path})", file=sys.stderr)
        return None


# --------------------------------------------------------------------------- #
# normalization
# --------------------------------------------------------------------------- #

# Full state names -> 2-letter codes. discover.tz_offset keys on codes ("Austin, TX");
# Adzuna gives full names in location.area[1] ("Texas"), so nothing lines up without this.
# Lives here, not in discover.py: discover never sees a full state name (Glassdoor HQ
# strings arrive pre-abbreviated), so this is a job-board concern, not a discovery one.
_STATE_CODE = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
    "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI",
    "wyoming": "WY", "district of columbia": "DC", "washington dc": "DC",
}

# Work arrangement. Adzuna has no field for this, and truncates the description to exactly
# 500 chars, so the answer is often simply absent — hence a THREE-valued read with
# "unknown" as an honest majority rather than a default. Precedence onsite > hybrid >
# remote: an explicit onsite/in-office mention is a firm constraint, while a "remote" in a
# truncated boilerplate header ("Remote to Start") is weak evidence.
_ONSITE_RX = re.compile(
    r"\b(on[- ]?site|onsite|in[- ]office|in the office|local candidates only|must be local)\b", re.I)
_HYBRID_RX = re.compile(r"\bhybrid\b", re.I)
_REMOTE_RX = re.compile(
    r"\b(fully[- ]?remote|100%\s*remote|work from home|wfh|remote[- ]first|telecommut\w*|remote)\b", re.I)

_SENIORITY_RX = re.compile(
    r"^(sr\.?|jr\.?|senior|junior|lead|principal|staff|associate|entry[- ]level)\s+", re.I)
_SUFFIX_RX = re.compile(r"[,\s]+(inc|llc|l\.l\.c|corp|corporation|ltd|co|plc|gmbh)\.?$", re.I)


def remote_status(title: str, description: str) -> str:
    """'onsite' | 'hybrid' | 'remote' | 'unknown' — never guesses, never defaults."""
    blob = f"{title or ''} {description or ''}"
    if _ONSITE_RX.search(blob):
        return "onsite"
    if _HYBRID_RX.search(blob):
        return "hybrid"
    if _REMOTE_RX.search(blob):
        return "remote"
    return "unknown"


def norm_name(name: str) -> str:
    """Company name -> resolution-cache key. Lowercased, trimmed, corporate suffix dropped,
    so 'Insight Global, Inc.' and 'Insight Global ' collapse onto one key (and one call)."""
    n = (name or "").strip().lower()
    n = _SUFFIX_RX.sub("", n)
    return re.sub(r"\s+", " ", n).strip()


def norm_title(title: str) -> str:
    """Title -> dedup/exclude key. Seniority prefix stripped and bracketed asides dropped,
    so 'Sr. Software Engineer [On-Site]' and 'Software Engineer' share a dedup identity."""
    t = (title or "").lower()
    t = re.sub(r"[\[(].*?[\])]", " ", t)          # "[On-Site]", "(Local Candidates only)"
    t = re.sub(r"\s*-\s*\d+\s*$", "", t)          # trailing req numbers: "... - 69326"
    t = re.sub(r"[^a-z0-9+#./ ]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    prev = None
    while prev != t:                               # "Sr. Principal Engineer" -> "engineer"
        prev, t = t, _SENIORITY_RX.sub("", t)
    return t


def role_tier(title: str, roles: dict | None = None) -> str | None:
    """hiring.classify for a source with no normalizedJobTitle.

    classify()'s exclude check is `norm in roles["exclude"]` — an EXACT match against
    Glassdoor's canonical normalizedJobTitle (hiring.py:79-83). Adzuna has no such field,
    so passing normalized=None makes norm "" and skips the exclude list ENTIRELY, while
    poison_domains still fires (it checks raw too). That partial failure is why a probe of
    50 Austin titles read 49 core and looked fine.

    So apply exclude here against a normalized-ish raw title, then delegate. Wrapping
    rather than changing classify() is deliberate: the exact-match semantic is correct for
    Glassdoor ("engineer" must kill the bare title without killing "software engineer"),
    and classify() feeds the hiring.json cache the scrape gate reads — a semantic change
    there would silently invalidate a built cache with no version key to catch it.
    """
    roles = roles if roles is not None else hiring.ROLES
    t = norm_title(title)
    if t in roles["exclude"]:
        return None
    return hiring.classify(t, title, roles)


def normalize_posting(job: dict, query: dict) -> dict | None:
    """One Adzuna result -> one posting record. None if it lacks an identity."""
    company = (job.get("company") or {}).get("display_name")
    adzuna_id = job.get("id")
    if not company or not adzuna_id:
        return None
    loc = job.get("location") or {}
    area = loc.get("area") or []
    state = area[1] if len(area) > 1 else None
    code = _STATE_CODE.get((state or "").lower())
    # area[2] is the county. Adzuna geo-expands a city query across its whole metro, so the
    # SAME opening comes back under "Austin", "Tarrytown" and "Balcones" — all Travis County.
    # The county is what makes those one job instead of three. Missing on ~6% of results.
    county = area[2] if len(area) > 2 else None
    city = area[-1] if area else None
    hq = f"{city}, {code}" if city and code else None
    title = job.get("title") or ""
    desc = job.get("description") or ""
    return {
        "adzuna_id": str(adzuna_id),
        "title": title,
        "title_norm": norm_title(title),
        "company": company,
        "employerId": None,                 # filled by resolve_companies; never persisted null
        "location": loc.get("display_name"),
        "county": county,
        "state": state,
        "state_code": code,
        "tz_offset_from_central": discover.tz_offset(hq),
        "latitude": job.get("latitude"),
        "longitude": job.get("longitude"),
        # Adzuna sends the STRING "1"/"0" here, not a bool — truthiness on the raw value
        # would mark all 50 of a 45/50 sample as predicted.
        "salary_is_predicted": str(job.get("salary_is_predicted")) == "1",
        "salary_min": job.get("salary_min"),
        "salary_max": job.get("salary_max"),
        "contract_time": job.get("contract_time"),
        "contract_type": job.get("contract_type"),
        "category": (job.get("category") or {}).get("label"),
        "is_remote": remote_status(title, desc),
        "created": job.get("created"),
        "url": job.get("redirect_url"),
        # 500 chars is all Adzuna gives in search; full text is fetched later, for survivors only.
        "description_snippet": desc,
        "matched_what": query.get("what"),
        "matched_where": query.get("where"),
        "gathered_on": datetime.now(timezone.utc).date().isoformat(),
    }


# --------------------------------------------------------------------------- #
# local filters — free, run before anything costs a call
# --------------------------------------------------------------------------- #

def load_exclude_companies() -> set[str]:
    path = ROOT / CFG.get("exclude_companies_file", "ref/exclude_companies.json")
    if not path.exists():
        return set()
    try:
        return {norm_name(n) for n in json.loads(path.read_text()).get("exclude", [])}
    except (json.JSONDecodeError, OSError):
        return set()


def _days_old(created: str | None) -> float | None:
    if not created:
        return None
    try:
        d = datetime.fromisoformat(created.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - d).total_seconds() / 86400


# --------------------------------------------------------------------------- #
# enrichment — the full posting, free of the API quota
# --------------------------------------------------------------------------- #

_JOBPOSTING_RE = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.S)


def _parse_jobposting(html: str) -> dict | None:
    """Pull the schema.org JobPosting block out of an Adzuna detail page.

    Parsing structured data rather than markup: if Adzuna redesigns, this returns None
    (loud, counted as needs_review) instead of silently yielding garbage text.
    """
    for block in _JOBPOSTING_RE.findall(html):
        try:
            d = json.loads(block)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(d, dict) and d.get("@type") == "JobPosting":
            return d
    return None


class Blocked(Exception):
    """Adzuna served its bot-detection interstitial instead of the posting."""


def _is_interstitial(html: str) -> bool:
    """Adzuna's rate-limit page returns HTTP 200 with a real-looking body, so status
    codes don't catch it. It carries no JobPosting block and mentions robots; a genuine
    posting page always has the ld+json block. Detecting this matters because the
    alternative is caching a refusal under a real posting id and never retrying it."""
    return "application/ld+json" not in html and "robot" in html.lower()


def enrich_posting(p: dict, s: curl.Session | None = None, *,
                   allow_network: bool = True) -> bool:
    """Fetch + parse one posting's detail page. Mutates p. True if enriched.

    Adzuna's search API truncates descriptions to exactly 500 chars. The detail page
    carries the whole thing (median 6.6k, min 1.2k across a 57-posting sample) plus
    fields the API has no equivalent for: jobLocationType (the only trustworthy remote
    signal), applicantLocationRequirements, employer-stated salary, and validThrough.

    This is a plain web fetch, NOT an API call — it never touches the monthly budget.
    """
    DETAIL_DIR.mkdir(parents=True, exist_ok=True)
    cached = DETAIL_DIR / f"{p['adzuna_id']}.html"
    if cached.exists():
        html = cached.read_text()
    elif not allow_network:
        return False
    else:
        s = s or curl.Session(impersonate="chrome120")
        try:
            r = s.get(p["url"], timeout=30)
        except Exception:
            return False
        if r.status_code != 200:
            return False
        html = r.text
        # Validate BEFORE caching. Unlike the API (where a 200 is always data), a 200 here
        # can be a refusal — caching one would poison this posting's id permanently, since
        # the cache is read first and would keep returning the block page forever.
        if _is_interstitial(html):
            raise Blocked(p["adzuna_id"])
        cached.write_text(html)
        time.sleep(random.uniform(*DETAIL_DELAY))

    jp = _parse_jobposting(html)
    if not jp:
        return False                     # expired/delisted pages carry no block

    desc = jp.get("description") or ""
    # jobLocationType is one-way: schema.org defines TELECOMMUTE but has no ONSITE value,
    # so PRESENCE asserts remote and ABSENCE means unstated — never "definitely onsite".
    p["remote_confirmed"] = jp.get("jobLocationType") == "TELECOMMUTE"
    alr = jp.get("applicantLocationRequirements")
    if isinstance(alr, dict):
        alr = [alr]
    p["applicant_locations"] = [a.get("name") for a in alr if isinstance(a, dict)] if alr else []
    p["description_full"] = desc
    p["valid_through"] = jp.get("validThrough")
    p["direct_apply"] = jp.get("directApply")
    p["employment_type"] = jp.get("employmentType")
    bs = (jp.get("baseSalary") or {}).get("value") or {}
    if bs.get("minValue") or bs.get("maxValue"):
        p["real_salary_min"] = bs.get("minValue")
        p["real_salary_max"] = bs.get("maxValue")
        p["real_salary_unit"] = bs.get("unitText")
    p["enriched_on"] = datetime.now(timezone.utc).date().isoformat()
    return True


def enrich_postings(postings: list[dict], *, allow_network: bool = True,
                    verbose: bool = True) -> int:
    """Enrich every posting in place. Returns the count that failed."""
    if not postings:
        return 0
    s = curl.Session(impersonate="chrome120")
    failed = blocks = 0
    for i, p in enumerate(postings, 1):
        try:
            if not enrich_posting(p, s, allow_network=allow_network):
                failed += 1
        except Blocked:
            blocks += 1
            if blocks >= BLOCK_GIVE_UP:
                if verbose:
                    print(f"    blocked {blocks}x — stopping enrichment at {i}/{len(postings)}. "
                          f"The rest stay needs_review; re-run later to pick them up "
                          f"(nothing is lost, and no API calls were spent).")
                failed += len(postings) - i + 1
                break
            if verbose:
                print(f"    rate-limited at {i}/{len(postings)} — waiting {BLOCK_BACKOFF}s")
            time.sleep(BLOCK_BACKOFF)
            failed += 1
        if verbose and i % 25 == 0:
            print(f"    ...{i}/{len(postings)} enriched ({failed} unavailable)")
    if verbose:
        print(f"  enriched {len(postings) - failed}/{len(postings)} "
              f"({failed} unavailable -> needs_review)")
    return failed


# --------------------------------------------------------------------------- #
# fit filter — can I actually take this job?
# --------------------------------------------------------------------------- #

_EARTH_MI = 3958.8
_REMOTE_TEXT = re.compile(r"\bremote\b|\bwork from home\b|\btelecommut", re.I)


def _miles_from(lat1, lon1, lat2, lon2) -> float | None:
    """Great-circle distance in miles. None if either point is missing."""
    if None in (lat1, lon1, lat2, lon2):
        return None
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * _EARTH_MI * math.asin(math.sqrt(h))


def mark_reachability(postings: list[dict]) -> dict:
    """Annotate each ENRICHED posting with whether you could actually take the job.

    This does NOT filter. It runs after the Glassdoor gate and the review scrape, by
    which point an unreachable posting has already cost what it was going to cost —
    rejecting it here would save nothing and would hide a job from the report. So it
    labels, and the report shows the label.

    Four labels, in descending confidence:
      remote-confirmed  jobLocationType == TELECOMMUTE (the employer's own structured data)
      remote-stated     "remote" in the full description — said in prose, tag omitted
      local             within home_radius_miles of home
      too-far           neither remote nor commutable — shown, flagged, not hidden

    remote-stated is not redundant with remote-confirmed. schema.org defines TELECOMMUTE
    but has no ONSITE value, so the tag's ABSENCE means "unstated", never "onsite" — two
    Dallas postings titled "- Remote" and "(Remote U.S.)" carried no tag at all.

    Postings whose detail page never loaded stay unlabelled (needs_review): "couldn't
    check" is not a verdict, and a large needs_review count means enrichment is blocked.
    """
    home = CFG.get("home") or {}
    hlat, hlon = home.get("lat"), home.get("lon")
    radius = CFG.get("home_radius_miles")
    tally = {"remote_confirmed": 0, "remote_stated": 0, "local": 0,
             "too_far": 0, "needs_review": 0}

    for p in postings:
        if not p.get("enriched_on"):
            tally["needs_review"] += 1
            p["reach"] = None
            continue
        dist = _miles_from(hlat, hlon, p.get("latitude"), p.get("longitude"))
        if dist is not None:
            p["miles_from_home"] = round(dist, 1)
        if p.get("remote_confirmed"):
            p["reach"] = "remote-confirmed"
            tally["remote_confirmed"] += 1
        elif _REMOTE_TEXT.search(f"{p.get('title', '')} {p.get('description_full') or ''}"):
            p["reach"] = "remote-stated"
            tally["remote_stated"] += 1
        elif dist is None or radius is None or dist <= radius:
            p["reach"] = "local"
            tally["local"] += 1
        else:
            p["reach"] = "too-far"
            tally["too_far"] += 1
    return tally


def filter_local(postings: list[dict], excluded: set[str],
                 log: list[str] | None = None) -> tuple[list[dict], dict]:
    """Apply every free filter, in cheapest-first order. Returns (kept, reject tally).

    Every rejection is logged with the normalized title that produced it — the classifier
    is a lexicon over an open set and WILL mis-tier things; the log is what makes that
    visible instead of silent.
    """
    max_days = CFG.get("max_days_old")
    sal_min = CFG.get("salary_min")
    real_only = CFG.get("require_real_salary", False)
    tally = {"role_tier": 0, "stale": 0, "salary": 0, "excluded_company": 0, "kept": 0}
    kept = []
    for p in postings:
        tier = role_tier(p["title"])
        if tier is None:
            tally["role_tier"] += 1
            if log is not None:
                log.append(f"REJECT role_tier      | {p['title'][:60]!r} "
                           f"| norm={p['title_norm']!r} | {p['company']}")
            continue
        age = _days_old(p.get("created"))
        if max_days is not None and age is not None and age > max_days:
            tally["stale"] += 1
            if log is not None:
                log.append(f"REJECT stale {age:>5.0f}d   | {p['title'][:60]!r} | {p['company']}")
            continue
        if real_only and p["salary_is_predicted"]:
            tally["salary"] += 1
            if log is not None:
                log.append(f"REJECT predicted-pay  | {p['title'][:60]!r} | {p['company']}")
            continue
        if sal_min is not None:
            top = p.get("salary_max") or p.get("salary_min")
            if top is not None and top < sal_min:
                tally["salary"] += 1
                if log is not None:
                    log.append(f"REJECT salary {top:>9.0f} | {p['title'][:60]!r} | {p['company']}")
                continue
        if norm_name(p["company"]) in excluded:
            tally["excluded_company"] += 1
            if log is not None:
                log.append(f"REJECT excluded-co    | {p['company']}")
            continue
        p["role_tier"] = tier
        kept.append(p)
        tally["kept"] += 1
    return kept, tally


# --------------------------------------------------------------------------- #
# resolution — name -> employerId, cached, negatives too
# --------------------------------------------------------------------------- #

def _load_resolve_cache() -> dict:
    if not RESOLVE_CACHE.exists():
        return {}
    try:
        return json.loads(RESOLVE_CACHE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _fresh(entry: dict) -> bool:
    """Positives never expire; negatives do — a shell today may have a page next quarter."""
    if entry.get("employerId") is not None:
        return True
    try:
        seen = datetime.fromisoformat(entry["resolvedOn"]).date()
    except (KeyError, ValueError):
        return False
    return (datetime.now(timezone.utc).date() - seen) < timedelta(days=RESOLVE_TTL_DAYS)


def resolve_companies(names: set[str], s=None, verbose: bool = True,
                      allow_network: bool = True) -> dict[str, dict]:
    """{norm_name: {employerId, matched, status}} — one typeahead call per uncached name.

    Dedup happens on the RESOLVED id, never on the name: 'Renesas' and 'Renesas
    Electronics' are two names for employerId 16160, and name-level dedup would queue the
    same company twice — paying the ~10s scrape twice to learn the same thing.
    """
    cache = _load_resolve_cache()
    todo = [n for n in sorted(names) if not (n in cache and _fresh(cache[n]))]
    if todo and allow_network and s is None:
        s = winnow.new_session()
    if verbose and todo:
        print(f"  resolving {len(todo)} uncached names ({len(names) - len(todo)} from cache)")
    for i, n in enumerate(todo, 1):
        if not allow_network:
            break
        try:
            eid = winnow.resolve_employer_id(s, n)
            cache[n] = {"employerId": eid, "matched": n, "status": "ok",
                        "resolvedOn": datetime.now(timezone.utc).date().isoformat()}
            if verbose:
                print(f"    [{i}/{len(todo)}] {n[:40]:<40} -> {eid}")
        except LookupError:
            cache[n] = {"employerId": None, "status": "no_match",
                        "resolvedOn": datetime.now(timezone.utc).date().isoformat()}
            if verbose:
                print(f"    [{i}/{len(todo)}] {n[:40]:<40} -> no Glassdoor match")
        except Exception as e:
            if verbose:
                print(f"    [{i}/{len(todo)}] {n[:40]:<40} -> {type(e).__name__} (not cached)")
            continue
        RESOLVE_CACHE.parent.mkdir(parents=True, exist_ok=True)
        RESOLVE_CACHE.write_text(json.dumps(cache, indent=1, sort_keys=True))
        time.sleep(random.uniform(1.0, 2.0))
    return {n: cache[n] for n in names if n in cache}


# --------------------------------------------------------------------------- #
# Glassdoor gate — the filters Adzuna can't express
# --------------------------------------------------------------------------- #

def gate_companies(eids: dict[int, str], s=None, verbose: bool = True,
                   allow_network: bool = True) -> dict[int, dict]:
    """{employerId: metadata} for companies that pass size / industry / rating.

    Adzuna has no employee-count, industry or rating field, so the filters that define a
    Winnow candidate can only run AFTER resolution — on Glassdoor's own data. Without this
    a gathered company goes to the scrape queue on the strength of a job posting alone:
    batch's gated_out() checks only the hiring cache, never size or industry, so a 90k-person
    conglomerate that posted one Austin role would be scraped like a 200-person startup.

    Reuses discover.fetch_metadata, which already spends the review-count call only on
    companies that clear the size band.
    """
    if not allow_network:
        return {}
    if s is None:
        s = winnow.new_session()
    excluded = discover.load_excluded_industries()
    min_rating = FILTER.get("discovery", {}).get("min_rating")
    kept: dict[int, dict] = {}
    tally = {"size": 0, "industry": 0, "rating": 0, "error": 0, "kept": 0}
    for i, (eid, name) in enumerate(sorted(eids.items()), 1):
        try:
            meta = discover.fetch_metadata(s, eid, name)
        except Exception as e:
            tally["error"] += 1
            if verbose:
                print(f"    [{i}/{len(eids)}] {name[:34]:<34} {type(e).__name__} — skipped")
            continue
        band, industry = meta.get("sizeBand"), meta.get("industry")
        rating = (meta.get("ratings") or {}).get("overallRating")
        if band not in discover.KEEP_BANDS:
            tally["size"] += 1
            reason = f"size {band or 'unknown'}"
        elif industry and industry in excluded:
            tally["industry"] += 1
            reason = f"industry {industry}"
        elif min_rating is not None and rating is not None and rating < min_rating:
            tally["rating"] += 1
            reason = f"rating {rating}"
        else:
            kept[eid] = meta
            tally["kept"] += 1
            reason = None
        if verbose:
            print(f"    [{i}/{len(eids)}] {name[:34]:<34} "
                  + (f"gated — {reason}" if reason else f"KEEP ({band}, {meta.get('reviewCount')} reviews)"))
        time.sleep(random.uniform(1.0, 2.0))
    if verbose:
        print(f"  gate: {tally['kept']} kept (size -{tally['size']}, industry -{tally['industry']}, "
              f"rating -{tally['rating']}, errors -{tally['error']})")
    return kept


# --------------------------------------------------------------------------- #
# ledger
# --------------------------------------------------------------------------- #

def load_postings() -> list[dict]:
    if not POSTINGS.exists():
        return []
    try:
        return json.loads(POSTINGS.read_text())
    except (json.JSONDecodeError, OSError):
        return []


def save_postings(rows: list[dict]) -> None:
    POSTINGS.parent.mkdir(parents=True, exist_ok=True)
    POSTINGS.write_text(json.dumps(rows, indent=1, ensure_ascii=False))


def _dedup_key(p: dict) -> tuple:
    """Second dedup axis. adzuna_id alone is not enough: aggregators re-list the same
    opening under a fresh id, which would inflate a company's apparent demand.

    The geo component is the METRO (county), not the raw location string. Adzuna's geo
    expansion splits one Travis County opening across "Austin" / "Tarrytown" / "Balcones",
    so keying on the display name kept 5 same-job pairs as 10 postings. County collapses
    those. A confirmed-remote job drops geo entirely — it's the same US-wide opening no
    matter which city it was indexed under.

    Deliberately conservative: two genuinely different teams hiring the same title in the
    same county DO merge here. That error costs you a same-employer, same-metro job you'd
    reach anyway; the opposite error (merging Austin with Seattle) silently deletes a real
    opening you'd never learn existed. Prefer the duplicate over the deletion.
    """
    if p.get("remote_confirmed"):
        return (p.get("employerId"), p.get("title_norm"), "REMOTE")
    # county is missing on ~6% of results; fall back to the raw string rather than
    # collapsing every unknown-county posting for a company onto one key.
    geo = p.get("county") or p.get("location")
    return (p.get("employerId"), p.get("title_norm"), geo)


def merge_postings(existing: list[dict], incoming: list[dict]) -> tuple[list[dict], int, int]:
    """Merge on adzuna_id AND (employerId, title_norm, location). Returns (rows, new, seen)."""
    today = datetime.now(timezone.utc).date().isoformat()
    by_id = {p["adzuna_id"]: p for p in existing}
    by_key = {_dedup_key(p): p for p in existing}
    new = seen = 0
    for p in incoming:
        prior = by_id.get(p["adzuna_id"]) or by_key.get(_dedup_key(p))
        if prior:
            prior["last_seen"] = today
            # Carry forward anything the incoming copy learned that the stored one lacks.
            # Enrichment runs on the in-flight record, so without this a re-run of an
            # already-seen posting throws its full text and remote status away.
            for k, v in p.items():
                if v not in (None, "", []) and prior.get(k) in (None, "", []):
                    prior[k] = v
            seen += 1
            continue
        p["first_seen"] = p["last_seen"] = today
        by_id[p["adzuna_id"]] = p
        by_key[_dedup_key(p)] = p
        new += 1
    return list(by_id.values()), new, seen


# --------------------------------------------------------------------------- #
# handoff — write into candidates.json, let the engine score against the full corpus
# --------------------------------------------------------------------------- #

def upsert_candidates(postings: list[dict], meta: dict[int, dict] | None = None,
                      verbose: bool = True) -> tuple[int, int]:
    """Queue gathered companies for the existing batch pipeline. Returns (added, updated).

    Writes the SAME shape discover.py produces, plus 'source' and 'demand'. employerId is
    always a real int here: batch's _name_map/_size_map/_industry_map key on
    str(e["employerId"]), so a null would collapse every gathered company onto the literal
    key "None" and cross-contaminate names, sizes and industries.

    `meta` is gate_companies' output. Only companies present in it are queued — if the gate
    didn't run, nothing is queued, because an ungated company has no sizeBand and would be
    scraped on the strength of a job posting alone.
    """
    by_eid: dict[int, list[dict]] = {}
    for p in postings:
        eid = p.get("employerId")
        if eid is None:
            continue
        if meta is not None and int(eid) not in meta:
            continue                      # gated out on size / industry / rating
        by_eid.setdefault(int(eid), []).append(p)

    existing = json.loads(CANDIDATES.read_text()) if CANDIDATES.exists() else []
    index = {int(c["employerId"]): c for c in existing if c.get("employerId") is not None}
    added = updated = 0
    for eid, ps in by_eid.items():
        demand = {
            "postings": len(ps),
            "core": sum(1 for p in ps if p.get("role_tier") == "core"),
            "adjacent": sum(1 for p in ps if p.get("role_tier") == "adjacent"),
            "newest": max((p.get("created") or "") for p in ps) or None,
            "titles": sorted({p["title"] for p in ps})[:6],
        }
        m = (meta or {}).get(eid) or {}
        cur = index.get(eid)
        if cur is None:
            rc = m.get("reviewCount")
            index[eid] = {
                "employerId": eid, "name": m.get("name") or ps[0]["company"],
                "sizeBand": m.get("sizeBand"), "sizeRaw": m.get("sizeRaw"),
                "hq": m.get("hq") or ps[0].get("location"),
                "tzOffsetFromCentral": (m.get("tzOffsetFromCentral")
                                        if m.get("tzOffsetFromCentral") is not None
                                        else ps[0].get("tz_offset_from_central")),
                "reviewCount": rc,
                "confidence": ("low" if (rc is not None and rc < discover.DUNBAR)
                               else ("ok" if rc else "unknown")),
                "sector": m.get("sector"), "industry": m.get("industry"),
                "ratings": m.get("ratings"),
                "description": m.get("description"),
                "descriptionSource": m.get("descriptionSource"),
                "website": m.get("website"),
                "source": "adzuna", "demand": demand,
                "discoveredOn": datetime.now(timezone.utc).date().isoformat(),
            }
            added += 1
        else:
            # Company already known from Glassdoor discovery — keep its metadata, just
            # mark that it's now hiring. "both" is the strongest signal in the pool:
            # already scored, and open to you today.
            prior = cur.get("source")
            cur["source"] = "both" if prior in (None, "glassdoor") else (prior or "adzuna")
            cur["demand"] = demand
            updated += 1
    rows = sorted(index.values(), key=lambda c: int(c["employerId"]))
    CANDIDATES.write_text(json.dumps(rows, indent=2, ensure_ascii=False))
    if verbose:
        print(f"  candidates.json: +{added} new, {updated} updated ({len(rows)} total)")
    return added, updated


# --------------------------------------------------------------------------- #
# tiered report — a read of the finished rows, not a scoring pass
# --------------------------------------------------------------------------- #

_MIN_LEAVER_N = FILTER.get("surplus_warmth", {}).get("min_leaver_n", 15)


def tier_of(row: dict) -> str:
    """'full' (Omega available) | 'partial' (weaker signals only) | 'skip' (nothing).

    A small company is un-Omega-able, not unscoreable: Omega needs leaver_n >= 15 and a
    confident review count, but work_pros_share and perk_only_pct have full coverage down
    into the 40-review band. Dropping those companies is a presentation bug, not a data limit.
    """
    def has(k):
        v = row.get(k)
        return v not in (None, "", "None")
    if has("omega"):
        return "full"
    if has("work_pros_share") or has("perk_only_pct"):
        return "partial"
    return "skip"


def trustworthy_gap(row: dict) -> bool:
    """Whether a partial-tier row's leaver_gap may be shown, using the SAME floor the full
    pipeline applies (surplus_warmth.min_leaver_n). Thin leaver pools produce bigger gaps,
    not truer ones — measured: |gap| median 1.67 at leaver_n<10 vs 1.06 at >=30."""
    try:
        return float(row.get("leaver_n") or 0) >= _MIN_LEAVER_N
    except (TypeError, ValueError):
        return False


# --------------------------------------------------------------------------- #
# pipeline
# --------------------------------------------------------------------------- #

def gather(sources: list[dict], *, max_pages: int, allow_network: bool = True,
           resolve: bool = True, enrich: bool = True, verbose: bool = True) -> list[dict]:
    """Fetch -> local filters -> enrich -> fit filter -> resolve -> dedup on employerId.

    Enrichment sits between the two filters on purpose. It costs no API quota (plain web
    fetches), and it supplies the fields the fit filter needs — so the cheap lexical
    filter runs first on 500-char data, then the expensive-to-reach truth arrives, and
    only postings that survive BOTH cost a Glassdoor typeahead.
    """
    country = CFG.get("country", "us")
    max_days = CFG.get("max_days_old")
    excluded = load_exclude_companies()
    raw: list[dict] = []

    for q in sources:
        what, where = q.get("what", ""), q.get("where", "")
        if verbose:
            print(f"\n  {what!r} in {where!r}")
        for page in range(1, max_pages + 1):
            env = fetch_page(what, where, page, country=country, max_days_old=max_days,
                             allow_network=allow_network, verbose=verbose)
            if not env:
                break
            results = env.get("results") or []
            for j in results:
                p = normalize_posting(j, q)
                if p:
                    raw.append(p)
            if len(results) < PAGE_SIZE:
                break

    if verbose:
        print(f"\n  {len(raw)} postings fetched")

    log: list[str] = []
    kept, tally = filter_local(raw, excluded, log)
    if verbose:
        print(f"  local filters: {tally['kept']} kept "
              f"(role_tier -{tally['role_tier']}, stale -{tally['stale']}, "
              f"salary -{tally['salary']}, excluded-co -{tally['excluded_company']})")
    if log:
        REJECT_LOG.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with REJECT_LOG.open("a") as fh:
            fh.write(f"\n=== {stamp} ===\n" + "\n".join(log) + "\n")
        if verbose:
            print(f"  {len(log)} rejections logged -> {REJECT_LOG.relative_to(ROOT)}")

    if not resolve:
        return kept

    names = {norm_name(p["company"]) for p in kept}
    if verbose:
        print(f"\n  {len(names)} distinct company names from {len(kept)} postings")
    resolved = resolve_companies(names, allow_network=allow_network, verbose=verbose)
    for p in kept:
        entry = resolved.get(norm_name(p["company"])) or {}
        p["employerId"] = entry.get("employerId")

    with_id = [p for p in kept if p.get("employerId") is not None]
    eids = {p["employerId"] for p in with_id}
    if verbose:
        unresolved = len(kept) - len(with_id)
        print(f"  {len(with_id)} postings resolved to {len(eids)} distinct companies"
              + (f" ({unresolved} postings dropped — no Glassdoor match)" if unresolved else ""))
    return with_id


def _names_for(postings: list[dict]) -> dict[int, str]:
    """{employerId: display name} for the gate, one entry per company."""
    out: dict[int, str] = {}
    for p in postings:
        if p.get("employerId") is not None:
            out.setdefault(int(p["employerId"]), p["company"])
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Gather job postings, queue their companies for Winnow.")
    ap.add_argument("--what", help="ad-hoc query, overrides filter.json sources")
    ap.add_argument("--where", help="ad-hoc location, overrides filter.json sources")
    ap.add_argument("--max-pages", type=int, default=CFG.get("max_pages_per_query", 4),
                    help="pages per query (1 page = 1 API call = up to 50 postings)")
    ap.add_argument("--no-fetch", action="store_true",
                    help="work only from cached responses — zero Adzuna calls")
    ap.add_argument("--no-resolve", action="store_true", help="skip employerId resolution")
    ap.add_argument("--no-enrich", action="store_true",
                    help="skip detail-page enrichment and the fit filter (no API cost either way)")
    ap.add_argument("--no-gate", action="store_true",
                    help="skip the size/industry/rating gate (queues nothing — postings only)")
    ap.add_argument("--dry-run", action="store_true",
                    help="local filters only; write nothing, resolve nothing")
    ap.add_argument("--report", action="store_true",
                    help="tiered read of batch.csv joined to the postings ledger")
    ap.add_argument("--budget", action="store_true", help="show the monthly call budget and exit")
    ap.add_argument("--enrich", action="store_true",
                    help="fetch full posting text for QUEUED companies' postings, then label "
                         "reachability (web scrape, rate-limited, costs no API calls)")
    ap.add_argument("--boards", action="store_true",
                    help="read live openings from every resolved ATS board into the postings "
                         "ledger — born enriched, no API calls (run src/boards.py --resolve first)")
    args = ap.parse_args()

    if args.budget:
        b = _budget()
        print(f"Adzuna calls this month ({b['month']}): {b['calls']} used, "
              f"{budget_left()} left of {CFG.get('monthly_call_budget', 800)}")
        return 0

    if args.boards:
        return read_boards()

    if args.enrich:
        return enrich_queued()

    if args.report:
        return report()

    if args.what or args.where:
        sources = [{"what": args.what or "software engineer", "where": args.where or "austin, tx"}]
    else:
        sources = CFG.get("sources") or []
    if not sources:
        sys.exit("No sources. Add gather.sources to ref/filter.json, or pass --what/--where.")

    print(f"=== gather === {len(sources)} quer{'y' if len(sources) == 1 else 'ies'}, "
          f"<= {args.max_pages} pages each, {budget_left()} Adzuna calls left this month")

    postings = gather(sources, max_pages=args.max_pages,
                      allow_network=not args.no_fetch,
                      resolve=not (args.no_resolve or args.dry_run),
                      enrich=not args.no_enrich)
    if args.dry_run:
        print("\n(dry run — nothing written)")
        return 0

    existing = load_postings()
    rows, new, seen = merge_postings(existing, postings)
    save_postings(rows)
    print(f"\n  postings.json: +{new} new, {seen} already seen ({len(rows)} total)")

    if args.no_resolve:
        return 0
    if args.no_gate:
        print("\n  --no-gate: nothing queued (an ungated company has no size band and would\n"
              "  be scraped on the strength of a posting alone). Postings were still saved.")
        return 0

    names = _names_for(postings)
    print(f"\n  gating {len(names)} companies on size / industry / rating "
          f"(Glassdoor data — Adzuna has none of these)")
    meta = gate_companies(names)
    upsert_candidates(postings, meta)
    print("\nQueued. Nothing has been scraped — reviews cost ~10s/company and are\n"
          "rate-limited. Run `uv run python src/batch.py` when you're ready to spend it.")
    return 0


# --------------------------------------------------------------------------- #
# boards as a source — read live openings straight off a company's ATS
# --------------------------------------------------------------------------- #

def _board_posting(eid: int, company: str, *, title: str, location: str | None,
                   url: str, desc: str, remote_hint: bool | None,
                   platform: str) -> dict:
    """One ATS job -> a posting record in the same shape gather uses everywhere else.

    The id is 'board:{url}', not an Adzuna id: these openings never went through Adzuna,
    but merge_postings keys on `adzuna_id`, and the board URL is unique and stable per
    opening — so it dedups a re-run against itself and never collides with a real id.
    """
    rs = remote_status(title, desc)
    if remote_hint and rs == "unknown":
        rs = "remote"                        # the ATS flagged it remote; trust that over silence
    return {
        "adzuna_id": f"board:{url}",
        "title": title,
        "title_norm": norm_title(title),
        "company": company,
        "employerId": eid,                   # known up front — this came FROM a scored company
        "location": location,
        "county": None, "state": None, "state_code": None,
        "tz_offset_from_central": None,
        "latitude": None, "longitude": None,
        "salary_is_predicted": False,
        "salary_min": None, "salary_max": None,
        "contract_time": None, "contract_type": None,
        "category": None,
        "is_remote": rs,
        "created": None,
        "url": url,
        "description_snippet": desc[:500],
        # Born enriched: the board handed us the full text, so the Adzuna detail fetch that
        # enrich_queued runs is unnecessary for this posting. enriched_on set = "skip me".
        "description_full": desc or None,
        "enriched_on": (datetime.now(timezone.utc).date().isoformat() if desc else None),
        "source_board": platform,
        "matched_what": None, "matched_where": None,
        "gathered_on": datetime.now(timezone.utc).date().isoformat(),
    }


def _fetch_board_jobs(rec: dict, s: curl.Session) -> list[dict]:
    """Every live opening at one resolved company, as posting records. [] on a *transient*
    failure — a board that stopped answering or sent junk JSON is not a reason to crash the
    merge. A bug in our own parsing (NameError, wrong key) is NOT transient and must not be
    hidden as an empty board, so only network/decode errors are caught."""
    plat, slug, eid, co = rec["platform"], rec["slug"], int(rec["eid"]), rec["name"]
    out: list[dict] = []
    try:
        if plat == "greenhouse":
            d = s.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true",
                      timeout=BOARD_TIMEOUT).json()
            for j in d.get("jobs", []):
                content = _html_to_text(j.get("content") or "")
                out.append(_board_posting(eid, co, title=j.get("title", ""),
                    location=(j.get("location") or {}).get("name"),
                    url=j.get("absolute_url", ""), desc=content, remote_hint=None, platform=plat))
        elif plat == "lever":
            d = s.get(f"https://api.lever.co/v0/postings/{slug}?mode=json", timeout=BOARD_TIMEOUT).json()
            for j in d:
                out.append(_board_posting(eid, co, title=j.get("text", ""),
                    location=(j.get("categories") or {}).get("location"),
                    url=j.get("hostedUrl", ""), desc=j.get("descriptionPlain") or "",
                    remote_hint=(j.get("workplaceType") == "remote"), platform=plat))
        elif plat == "ashby":
            d = s.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", timeout=BOARD_TIMEOUT).json()
            for j in d.get("jobs", []):
                out.append(_board_posting(eid, co, title=j.get("title", ""),
                    location=j.get("location"), url=j.get("jobUrl", ""),
                    desc=j.get("descriptionPlain") or "",
                    remote_hint=j.get("isRemote"), platform=plat))
        elif plat == "workday":
            url = boards._workday_url(slug)
            host = url.split("/wday/")[0]
            # Workday rejects limit>20 with a 400, so page through in 20s. total tells us
            # when to stop; cap the walk so a huge board (a university has hundreds) doesn't
            # run forever.
            offset, total = 0, None
            while offset < (total if total is not None else 1) and offset < 600:
                d = s.post(url, json={"appliedFacets": {}, "limit": 20, "offset": offset,
                                      "searchText": ""}, timeout=BOARD_TIMEOUT).json()
                total = d.get("total") or 0
                batch = d.get("jobPostings") or []
                if not batch:
                    break
                for j in batch:
                    path = j.get("externalPath", "")
                    out.append(_board_posting(eid, co, title=j.get("title", ""),
                        location=j.get("locationsText"), url=f"{host}{path}",
                        desc="", remote_hint=None, platform=plat))
                offset += len(batch)
        elif plat == "recruitee":
            d = s.get(f"https://{slug}.recruitee.com/api/offers/", timeout=BOARD_TIMEOUT).json()
            for j in d.get("offers", []):
                out.append(_board_posting(eid, co, title=j.get("title", ""),
                    location=j.get("location"),
                    url=j.get("careers_url", ""), desc=_html_to_text(j.get("description") or ""),
                    remote_hint=bool(j.get("remote")), platform=plat))
        elif plat == "smartrecruiters":
            d = s.get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                      timeout=BOARD_TIMEOUT).json()
            for j in d.get("content", []):
                loc = j.get("location") or {}
                out.append(_board_posting(eid, co, title=j.get("name", ""),
                    location=f"{loc.get('city','')}, {loc.get('region','')}".strip(", "),
                    url="", desc="", remote_hint=loc.get("remote"), platform=plat))
    except (curl.RequestsError, json.JSONDecodeError, ValueError):
        return []                            # transient: no board answer, or unparseable body
    return out


_TAG_RX = re.compile(r"<[^>]+>")
_WS_RX = re.compile(r"\n{3,}")


def _html_to_text(html: str) -> str:
    """Greenhouse content is HTML-escaped HTML. Cheap de-tag — good enough for the fit
    filter and the snippet; we're not rendering it."""
    import html as _h
    t = _h.unescape(html or "")
    t = _TAG_RX.sub(" ", t)
    t = re.sub(r"[ \t]+", " ", t)
    return _WS_RX.sub("\n\n", t).strip()


def read_boards(verbose: bool = True) -> int:
    """Pull live openings from every resolved board and merge them into the postings ledger.

    This is the company-first arm of the pipeline. Adzuna finds companies you don't know;
    boards read the openings at companies you already scored. A board posting arrives with
    full text and a known employerId, so it needs no API quota and no detail fetch — it's
    the cheap complement to Adzuna, covering ~37% of the resolved corpus for free.
    """
    led = boards.load_ledger()
    resolved = [r for r in led.values()
                if r.get("status") in ("ats", "careers_ldjson") and r.get("platform")
                and r.get("slug") and r.get("eid") is not None
                and r["platform"] != "ldjson"]        # ldjson has no list API to walk
    if verbose:
        print(f"{len(resolved)} resolved boards in the ledger")
    if not resolved:
        return 0

    s = curl.Session(impersonate="chrome120")
    incoming: list[dict] = []
    for i, rec in enumerate(resolved, 1):
        jobs = _fetch_board_jobs(rec, s)
        incoming.extend(jobs)
        if verbose and i % 25 == 0:
            print(f"  ...{i}/{len(resolved)} boards read ({len(incoming)} jobs)")
        time.sleep(0.3)

    existing = load_postings()
    merged, new, seen = merge_postings(existing, incoming)
    save_postings(merged)
    if verbose:
        print(f"\n{len(incoming)} openings read from {len(resolved)} boards "
              f"-> {new} new, {seen} already known (no API calls, no detail fetches)")
    return 0


def enrich_queued() -> int:
    """Enrich postings belonging to companies that already cleared the gate, then label
    reachability across the whole ledger.

    This is a SEPARATE step, not part of the sweep, because the two costs are unrelated:
    the sweep is bounded by a monthly API quota, enrichment by a scraping rate limit that
    bites at a few dozen fetches. Wiring them together meant one blocked the other.

    Running it after the gate is what makes it affordable at all — gating is per-company
    and kills ~90% of them, so a 40-posting sweep leaves a handful of postings to enrich
    instead of 40. Resumable by construction: anything not enriched stays in the ledger
    and the next run picks it up.
    """
    postings = load_postings()
    if not postings:
        sys.exit(f"No postings yet — run gather first (nothing in {POSTINGS.relative_to(ROOT)}).")
    cands = json.loads(CANDIDATES.read_text()) if CANDIDATES.exists() else []
    queued = {int(c["employerId"]) for c in cands
              if c.get("employerId") is not None and c.get("source") in ("adzuna", "both")}
    todo = [p for p in postings
            if p.get("employerId") is not None and int(p["employerId"]) in queued
            and not p.get("enriched_on")]

    print(f"{len(postings)} postings in the ledger | {len(queued)} companies past the gate")
    if todo:
        print(f"enriching {len(todo)} postings at those companies "
              f"(web fetches, no API calls)\n")
        enrich_postings(todo, allow_network=True, verbose=True)
    else:
        print("nothing to enrich — every queued company's postings already have full text.")

    tally = mark_reachability(postings)
    save_postings(postings)
    print(f"\nreachability across the ledger: "
          f"remote-confirmed {tally['remote_confirmed']}, "
          f"remote-stated {tally['remote_stated']}, local {tally['local']}, "
          f"too-far {tally['too_far']}, needs_review {tally['needs_review']}")
    return 0


def report() -> int:
    """Join the postings ledger to batch.csv and print the three tiers."""
    import csv
    table = ROOT / "var" / "state" / "batch.csv"
    if not table.exists():
        sys.exit(f"No {table.relative_to(ROOT)} — run batch.py first to score the corpus.")
    rows = {r["name"]: r for r in csv.DictReader(table.open())}
    postings = load_postings()
    if not postings:
        sys.exit(f"No postings yet — run gather first (nothing in {POSTINGS.relative_to(ROOT)}).")

    # Only companies that made it into the candidate pool are reportable. postings.json
    # keeps every resolved posting, including the ones the size/industry/rating gate
    # rejected — a 10000+ conglomerate that posted an Austin role is not a Winnow
    # candidate and shouldn't take up a line here.
    cands = json.loads(CANDIDATES.read_text()) if CANDIDATES.exists() else []
    queued = {int(c["employerId"]): c for c in cands
              if c.get("employerId") is not None and c.get("source") in ("adzuna", "both")}
    name_of = {eid: c.get("name") for eid, c in queued.items()}

    by_eid: dict[int, list[dict]] = {}
    gated = 0
    for p in postings:
        eid = p.get("employerId")
        if eid is None:
            continue
        if int(eid) not in queued:
            gated += 1
            continue
        by_eid.setdefault(int(eid), []).append(p)

    tiers: dict[str, list] = {"full": [], "partial": [], "skip": []}
    for eid, ps in by_eid.items():
        row = rows.get(name_of.get(eid) or "")
        tiers[tier_of(row) if row else "skip"].append((eid, ps, row))

    def _f(r, k):
        try:
            return float(r.get(k))
        except (TypeError, ValueError, AttributeError):
            return None

    def _job_line(p):
        """One opening, with whatever enrichment has established about it."""
        reach = {"remote-confirmed": "REMOTE", "remote-stated": "remote?",
                 "local": "local", "too-far": "TOO FAR"}.get(p.get("reach"), "?")
        bits = [f"{p['title'][:44]}", f"[{reach}]"]
        if p.get("reach") == "local" and p.get("miles_from_home") is not None:
            bits[-1] = f"[local {p['miles_from_home']:.0f}mi]"
        if p.get("real_salary_min"):
            bits.append(f"${int(float(p['real_salary_min'])) // 1000}k+")
        return "      · " + "  ".join(bits)

    tiers["full"].sort(key=lambda t: -(_f(t[2], "omega") or -9))
    print(f"\n=== FULL READ — Omega available ({len(tiers['full'])}) ===")
    for eid, ps, row in tiers["full"]:
        om, sw = _f(row, "omega"), _f(row, "surplus_warmth")
        print(f"  Ω {om:+.2f}  SW {sw:+.2f}  {row['name'][:32]:<32} {len(ps)} open")
        for p in ps[:4]:
            print(_job_line(p))

    print(f"\n=== PARTIAL READ — no Omega, real signals ({len(tiers['partial'])}) ===")
    for eid, ps, row in tiers["partial"]:
        wps, perk = _f(row, "work_pros_share"), _f(row, "perk_only_pct")
        gap = _f(row, "leaver_gap") if trustworthy_gap(row) else None
        bits = []
        if wps is not None:
            bits.append(f"work-pros {wps:.0%}")
        if perk is not None:
            bits.append(f"perk {perk:.0%}")
        bits.append(f"gap {gap:+.2f}" if gap is not None else "gap n/a (thin leaver pool)")
        print(f"  {row['name'][:32]:<32} {' · '.join(bits)}  "
              f"{len(ps)} open — {ps[0]['title'][:34]}")

    print(f"\n=== QUEUED, NOT YET SCORED ({len(tiers['skip'])}) ===")
    for eid, ps, row in tiers["skip"][:20]:
        c = queued.get(eid) or {}
        rc = c.get("reviewCount")
        why = ("not scraped yet" if rc else "no review count")
        print(f"  {(name_of.get(eid) or f'E{eid}')[:32]:<32} "
              f"{len(ps)} open · {rc or '?'} reviews — {why}")
    if len(tiers["skip"]) > 20:
        print(f"  ... and {len(tiers['skip']) - 20} more")
    if gated:
        print(f"\n({gated} postings belong to companies the size/industry/rating gate "
              f"rejected — kept in the ledger, not shown here.)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
