#!/usr/bin/env python3
"""
Winnow — Glassdoor review collector.

Given a company name (or employerId), pulls ALL of its Glassdoor reviews via the
undocumented BFF JSON endpoints, proves completeness against the API's own stated total,
and writes one clean Glassdoor-native JSON file to data/<slug>.json.

    uv run python winnow.py "Indeed"
    uv run python winnow.py --employer-id 100561 --name Indeed
    uv run python winnow.py "Indeed" --max-pages 3      # quick smoke test

All endpoint shapes here are confirmed live (see VERIFY.md, probe run 1).
"""

from __future__ import annotations

import argparse
import gzip
import html
import json
import os
import random
import re
import subprocess
import sys
import time
import unicodedata
import zlib
from datetime import datetime, timezone
from pathlib import Path

import brotli
import zstandard
from curl_cffi import requests as curl

BASE = "https://www.glassdoor.com"
REVIEWS_URL = f"{BASE}/bff/employer-profile-mono/employer-reviews"
TYPEAHEAD_URL = f"{BASE}/searchsuggest/typeahead"

PAGE_SIZE = 50          # confirmed working; 1/3 the requests of pageSize 10
TOLERANCE = 5           # completeness slack (mid-scrape drift, filter skew)
THROTTLE_PAUSE = 12 * 60        # seconds to wait when we suspect a throttle (empty page)
MAX_THROTTLE_RETRIES = 4
# Rate limit MEASURED (probe_ratelimit.py / probe_recovery.py, 2026-06-29): the review
# endpoint is an IP-scoped TOKEN BUCKET, capacity ~20 requests, refill ~6 req/min
# (~1 token/10s). NOT a per-window "wait 15 min" limit (the old assumption) and NOT a
# sustainable rate you can pace under indefinitely — 7.7/min still drained it. Fresh
# sessions don't reset it; Retry-After comes back '0' (uninformative). So: pace at the
# refill rate to avoid the wall, and when walled, a SHORT pause (a few tokens' worth)
# clears it — not minutes.
PACE_MIN, PACE_MAX = 9.0, 12.0  # ~6 req/min — at/below the measured refill rate
# Walled = bucket empty. Refill is ~1 token/10s, so a short rest restores enough to
# resume; escalate only mildly in case reputation degraded. Was [15m,20m,30m] (≈150x
# the measured recovery) before the probe corrected it.
RATE_LIMIT_BACKOFF = [90, 150, 300]

DATA_DIR = Path("data") / "reviews"
RAW_DIR = Path("data") / "raw"           # raw API responses, persisted before parsing

# --------------------------------------------------------------------------- #
# pipeline status — one file both progress.sh and any script can read to answer
# "what's running right now, across ALL phases (discover / hiring-check / scrape)"
# --------------------------------------------------------------------------- #

STATUS_FILE = Path("var") / "state" / "batch_status.json"
PHASE_LOG = Path("var") / "state" / "phase_history.json"   # last-completed snapshot per phase
RUN_PHASE_LOG = Path("var") / "state" / "run_phase_history.json"   # same, for a scrape-only batch
RUNS_DIR = Path("var") / "state" / "runs"   # append-only, one file per run — the ledger the UI reads
BATCH_LOCK = Path("var") / "state" / "batch.lock"   # one scraper at a time, across every launcher

# A lock whose pid isn't recorded yet is treated as live for this long. The launcher can only
# write the pid AFTER Popen returns, so there is a brief window where the lock exists with no pid;
# without this grace period a second click in that window would read it as stale and steal it.
LOCK_PID_GRACE = 60

# The pipeline runs in this order; progress.sh uses it to show finished phases as
# a checklist ("discover done, hiring-check done, now scraping") rather than just
# whatever the current STATUS_FILE happens to hold.
PHASES = ("discover", "hiring-check", "scraping", "enrich", "rescore")

# Scope of the CURRENT process's run, stamped onto every report_status write.
# A background MCP batch (scrape_batch.py) sets this once to "scrape_only" so EVERY phase it
# triggers — including the hiring-check and enrich/rescore inside --rescore-only — is tagged,
# not just the scrape loop's own writes. Without it a downstream phase writes an untagged
# status and progress.sh mistakes a background batch for a foreground pipeline run.
RUN_SCOPE: str | None = None


def set_run_scope(scope: str | None) -> None:
    """Tag every subsequent report_status write from this process with `scope`."""
    global RUN_SCOPE
    RUN_SCOPE = scope


def pid_alive(pid) -> bool:
    """True if a process with this pid is running.

    A finished-but-unreaped child stays killable as a zombie, so signal 0 alone reports a dead
    worker as alive — hence the `ps` state check. Lives here rather than in a caller because both
    the MCP server and the dashboard launcher need the same answer about the same processes.
    """
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)   # signal 0 = existence check, doesn't touch the process
    except (OSError, ValueError, TypeError):
        return False
    try:
        st = subprocess.run(["ps", "-o", "stat=", "-p", str(int(pid))],
                            capture_output=True, text=True, timeout=3).stdout.strip()
        return not st.startswith("Z")
    except (OSError, ValueError, subprocess.SubprocessError):
        return True            # can't tell — signal 0 said alive, so believe it


def _read_lock() -> dict:
    try:
        return json.loads(BATCH_LOCK.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def lock_holder() -> dict | None:
    """The live batch holding the lock, or None if free / the holder is gone.

    Scrapers share one Glassdoor rate-limit budget and one IP. Two at once is how that IP gets
    blocked, so every launcher — the dashboard, the MCP server — asks this first.
    """
    if not BATCH_LOCK.exists():
        return None
    info = _read_lock()
    pid = info.get("pid")
    if pid:
        return info if pid_alive(pid) else None
    # No pid yet: the launcher is between Popen and recording it. Live only inside the grace
    # window — an older pid-less lock means the launcher died before it could write one.
    try:
        age = time.time() - BATCH_LOCK.stat().st_mtime
    except OSError:
        return None
    return info if age < LOCK_PID_GRACE else None


def acquire_lock(payload: dict) -> bool:
    """Claim the batch lock, or return False if another batch holds it.

    O_EXCL create is atomic, so two launches racing (a double-clicked button) are decided by the
    kernel rather than by a read-then-write check, which both would pass.
    """
    BATCH_LOCK.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):         # one retry, to reclaim a lock left by a dead batch
        try:
            fd = os.open(BATCH_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            if lock_holder() is not None:
                return False   # genuinely held
            BATCH_LOCK.unlink(missing_ok=True)   # stale — the holder died; reclaim it
            continue
        except OSError:
            return False
        with os.fdopen(fd, "w") as fh:
            json.dump(payload, fh)
        return True
    return False


def update_lock(**fields) -> None:
    """Merge fields into the held lock — used to record the pid once Popen returns."""
    info = _read_lock()
    info.update(fields)
    try:
        BATCH_LOCK.write_text(json.dumps(info))
    except OSError:
        pass


def release_lock() -> None:
    BATCH_LOCK.unlink(missing_ok=True)


def report_status(phase: str, **fields) -> None:
    """Overwrite STATUS_FILE with the current state of the given PHASE.

    Read this one file to know what's running right now, and PHASE_LOG for what
    already finished — the two together are what progress.sh renders.
    """
    fields["phase"] = phase
    fields.setdefault("scope", RUN_SCOPE)   # explicit scope= wins; else the process-wide run scope
    if fields.get("scope") is None:
        fields.pop("scope")                 # keep foreground status files byte-identical to before
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    fields["updated"] = now
    # Preserve the run's start time across the phase's updates: 'starting' stamps it,
    # later 'filling'/'scanning' writes carry the same STATUS_FILE's 'started' forward
    # (as long as the phase hasn't changed), so progress.sh can show "batch started HH:MM".
    started = now if fields.get("state") == "starting" else None
    prev = {}
    if STATUS_FILE.exists():
        try:
            prev = json.loads(STATUS_FILE.read_text())
        except (json.JSONDecodeError, OSError):
            prev = {}
    if started is None and prev.get("phase") == phase and prev.get("started"):
        started = prev["started"]
    # run_started spans the WHOLE run, unlike 'started' which resets at each phase boundary.
    # A multi-phase batch (scrape → hiring-check → enrich → rescore) would otherwise report the
    # newest phase's age as the batch's age — the "batch started 1m ago" on a 13-minute run.
    if fields.pop("new_run", False):
        fields["run_started"] = now                 # first phase of a new run — reset the clock
    else:
        fields["run_started"] = prev.get("run_started") or started or now
    fields["started"] = started or now
    STATUS_FILE.parent.mkdir(exist_ok=True)
    STATUS_FILE.write_text(json.dumps(fields, indent=2))
    # phase_history.json records the phases of a real foreground pipeline run, so progress.sh can
    # tick off the ones already finished. A scope="scrape_only" batch (MCP start_scrape) has no
    # such pipeline — writing its 'done' here would leave a stale "scraped this run" count that the
    # NEXT foreground run shows until its own scrape phase overwrites it. Skip the history write.
    if fields.get("state") in ("done", "STOPPED_RATE_LIMIT"):
        # A scrape-only batch keeps its OWN history file. It still must not touch the shared one
        # (a stale "scraped this run" would haunt the next foreground panel), but progress.sh
        # needs some record of the phases this batch already finished — otherwise its own
        # completed scrape renders as "not run yet this session".
        log_path = RUN_PHASE_LOG if fields.get("scope") == "scrape_only" else PHASE_LOG
        history = {}
        if log_path.exists():
            try:
                history = json.loads(log_path.read_text())
            except (json.JSONDecodeError, OSError):
                history = {}
        history[phase] = fields
        log_path.write_text(json.dumps(history, indent=2))
    _record_run(fields)


def _record_run(fields: dict) -> None:
    """Append this status write into the run's own ledger file (var/state/runs/<run_started>.json).

    Everything else here is CURRENT state: batch_status.json is overwritten each write, and both
    history files are keyed by phase, so the next run erases the last one. That is why a batch is
    undiagnosable an hour later — the evidence is gone. This keeps one file per run, written from
    the first status onward (not at completion), so a run that CRASHES is still on disk with its
    last phase intact; a finish-time write would lose exactly the runs worth investigating.
    """
    run_id = fields.get("run_started")
    if not run_id:
        return
    path = RUNS_DIR / (run_id.replace(":", "").replace(" ", "-").replace("-", "") + ".json")
    try:
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        run = {}
        if path.exists():
            try:
                run = json.loads(path.read_text())
            except (json.JSONDecodeError, OSError):
                run = {}
        run.setdefault("run_started", run_id)
        run.setdefault("scope", fields.get("scope") or "pipeline")
        run["updated"] = fields.get("updated")
        run["state"] = fields.get("state")
        run["phase"] = fields.get("phase")
        # argv is a property of the RUN, not of the phase that happened to report it, so hoist
        # it to the root once. Only dashboard launches set it; a CLI batch leaves it absent.
        if fields.get("argv"):
            run.setdefault("argv", fields["argv"])
        # Per-phase snapshot, so the ledger shows the whole arc of the run, not just its last write.
        phases = run.setdefault("phases", {})
        phases[fields["phase"]] = {k: v for k, v in fields.items() if k != "scope"}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(run, indent=2))
        tmp.replace(path)          # atomic — a reader never sees a half-written ledger
    except OSError:
        pass                       # the ledger is observability; never break a batch over it


# --------------------------------------------------------------------------- #
# session + transport
# --------------------------------------------------------------------------- #

def new_session() -> curl.Session:
    """Fresh impersonated session with the cookies the BFF needs."""
    s = curl.Session(impersonate="chrome120")
    s.headers.update({
        "accept": "*/*",
        "origin": BASE,
        "referer": BASE + "/",
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "content-type": "application/json",
        "x-requested-with": "XMLHttpRequest",
    })
    s.get(BASE, timeout=20)   # populates gdsid, gdId, asst, __cf_bm
    return s


def _decode(resp) -> str:
    """curl_cffi sometimes hands back compressed bytes it won't auto-inflate."""
    raw = resp.content
    for fn in (
        lambda x: x,
        lambda x: zstandard.ZstdDecompressor().decompress(x),
        brotli.decompress,
        gzip.decompress,
        lambda x: zlib.decompress(x, -15),
    ):
        try:
            return fn(raw).decode("utf-8")
        except Exception:
            continue
    raise ValueError("could not decode response body (unknown content-encoding)")


def _json(resp) -> dict:
    return json.loads(_decode(resp))


# --------------------------------------------------------------------------- #
# ID resolution
# --------------------------------------------------------------------------- #

def resolve_employer_id(s: curl.Session, name: str) -> int:
    """name -> employerId via the EMPLOYER_SEARCH typeahead (GD_V2 returns nothing)."""
    r = s.get(TYPEAHEAD_URL, params={
        "numSuggestions": 8, "source": "EMPLOYER_SEARCH",
        "version": "NEW", "rf": "full", "input": name,
    }, timeout=20)
    results = _json(r)
    if not isinstance(results, list) or not results:
        raise LookupError(
            f"No Glassdoor company matched '{name}'. "
            f"Check the spelling, or pass --employer-id directly (find it in the company's "
            f"Glassdoor URL, e.g. .../Reviews/<Name>-Reviews-E<ID>.htm)."
        )
    companies = [r for r in results if r.get("category") == "company"]
    if not companies:
        raise LookupError(
            f"'{name}' returned suggestions but none were companies. "
            f"Try the company's exact Glassdoor name, or pass --employer-id."
        )
    best = next((c for c in companies if c.get("directHit")), companies[0])
    return int(best["employerId"])


def overview_firmographics(s: curl.Session, employer_id: int, name: str) -> dict:
    """Pull the company's real website + industry from its Glassdoor overview page.

    Keyed by employerId, so it can't drift to a namesake the way a name→domain search can:
    two companies both named 'Column' resolve to different employerIds, and this returns the
    website Glassdoor recorded for THIS one (columnit.com, not the bank or the legal-notice
    publisher). The enrich profile tier prefers this over Clearbit/web-search when it's present.

    Returns {"website": <bare domain or None>, "industry": <str or None>}. Never raises —
    a blocked/blank page yields empty fields and the caller falls back to its own resolution."""
    slug = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-")
    try:
        r = s.get(f"{BASE}/Overview/Working-at-{slug}-EI_IE{employer_id}.htm", timeout=20)
        page = _decode(r)
    except Exception:
        return {"website": None, "industry": None}

    def grab(pats):
        for p in pats:
            m = re.search(p, page)
            if m:
                return m.group(1).strip()
        return None

    # The overview embeds employer JSON with quotes escaped (\\"website\\":\\"…\\"); match either
    # the escaped or the plain form so this survives Glassdoor toggling its serialization.
    web = grab([r'\\+"website\\+"\s*:\s*\\+"([^"\\]+)', r'"website"\s*:\s*"([^"\\]+)'])
    ind = grab([r'\\+"industryName\\+"\s*:\s*\\+"([^"\\]+)', r'"industryName"\s*:\s*"([^"\\]+)'])
    if web:
        web = web.removeprefix("http://").removeprefix("https://").removeprefix("www.").rstrip("/")
        if "." not in web or " " in web:      # 'View site' / junk — not a domain
            web = None
    return {"website": web, "industry": ind}


def resolve_dynamic_profile_id(s: curl.Session, employer_id: int, name: str) -> int:
    """employerId -> dynamicProfileId from the overview page.

    Falls back to profileId, then to employerId itself — the reviews endpoint has
    accepted all three in testing, but we prefer the real value when present.
    """
    slug = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-")
    r = s.get(f"{BASE}/Overview/Working-at-{slug}-EI_IE{employer_id}.htm", timeout=20)
    page = _decode(r)
    for pat in (r'"dynamicProfileId"\s*:\s*"?(\d+)"?', r'"profileId"\s*:\s*"?(\d+)"?'):
        m = re.search(pat, page)
        if m:
            return int(m.group(1))
    return employer_id   # last resort; reviews endpoint tolerates it


# --------------------------------------------------------------------------- #
# reviews fetch
# --------------------------------------------------------------------------- #

def _payload(employer_id: int, dynamic_profile_id: int, page: int,
             employment_statuses: list[str] | None = ["REGULAR", "PART_TIME"]) -> dict:
    # Full arg set confirmed required (a shorter body 400s). See VERIFY.md.
    # employment_statuses=None sends [] — Glassdoor's own "all employment types" value,
    # confirmed live: an empty list lifts the REGULAR+PART_TIME restriction server-side
    # rather than 400ing, so this is the accepted way to reach CONTRACTOR/INTERN/etc. too.
    return {
        "worldwideFilter": False,
        "useRowProfileTldForRatings": False,
        "textSearch": "",
        "sort": "DATE",
        "reviewCategories": [],
        "preferredTldId": 0,
        "pageSize": PAGE_SIZE,
        "page": page,
        "overallRating": None,          # MUST be null; server-side rating filter 400s
        "onlyCurrentEmployees": False,
        "mlHighlightSearch": None,
        "location": None,
        "language": "eng",
        "jobTitle": None,
        "goc": None,
        "enableKeywordSearch": True,
        "employmentStatuses": employment_statuses or [],
        "employerId": employer_id,
        "dynamicProfileId": dynamic_profile_id,
        "defaultLanguage": "eng",
        "applyDefaultCriteria": True,
    }


class RateLimited(Exception):
    """Glassdoor's edge/WAF rate limit — a 429 (or the HTML 'Security' page) served
    UPSTREAM of the review API. Distinct from the empty-page in-company throttle:
    this kills the request before any JSON, so it needs a global back-off + retry,
    not a same-page resume. Surfaced so collect_reviews can wait it out under --retry.

    Carries `status` and any rate-limit `hints` (Retry-After / X-RateLimit-* headers)
    so the driver can LOG the limiter's own rules instead of us guessing the shape
    (per-window vs per-minute). See QUESTIONS.md Q3."""

    # Header names that, if present, reveal the limiter's shape directly.
    HINT_HEADERS = ("retry-after", "x-ratelimit-limit", "x-ratelimit-remaining",
                    "x-ratelimit-reset", "ratelimit-limit", "ratelimit-remaining",
                    "ratelimit-reset", "x-rate-limit-limit", "x-rate-limit-reset")

    def __init__(self, msg, status=None, hints=None):
        super().__init__(msg)
        self.status = status
        self.hints = hints or {}


class LoginRequired(Exception):
    """Glassdoor served an Indeed/Glassdoor auth wall where the review JSON should be —
    the anonymous scrape path is closed for this endpoint. FATAL, not retryable: a fresh
    anonymous session (what the 403 path re-bootstraps) can't pass a login gate, so retrying
    just burns requests. Distinct from a 403 expired-session and a 429 rate limit so the
    driver stops with a clear cause instead of looping. Watched for since Recruit folded
    Glassdoor into Indeed (July 2026) with a connected-account requirement (Apr 2026)."""


# Markers of a sign-in wall in a redirect target or an HTML body where JSON is expected.
# Kept specific: matched only against a redirect Location or a non-JSON body, never the
# reviews JSON itself (a review could legitimately contain the word "login").
_LOGIN_URL_MARKERS = ("/profile/login", "/login.htm", "account/signin", "indeed.com/account",
                      "secure.indeed.com", "/auth")
_LOGIN_BODY_MARKERS = ('data-test="auth-wall"', "authwall", "Sign in to continue",
                      "Log In to continue", "you must be logged in", "loginModal")


def _looks_like_login(r, body: str) -> bool:
    """True when the response is an auth wall, not review data. Two shapes: a redirect to a
    login/SSO path (final URL or Location header), or an HTML body carrying a login marker
    where the reviews BFF should have returned JSON. Only inspects non-JSON responses — a
    200 that parses as review JSON is never a wall, whatever words it contains."""
    url = (getattr(r, "url", "") or "").lower()
    loc = ""
    try:
        loc = (dict(getattr(r, "headers", {}) or {}).get("Location", "") or "").lower()
    except Exception:
        loc = ""
    if any(m in url or m in loc for m in _LOGIN_URL_MARKERS):
        return True
    head = body[:4000]
    return any(m in head for m in _LOGIN_BODY_MARKERS)


def fetch_page(s: curl.Session, employer_id: int, dynamic_profile_id: int, page: int,
                employment_statuses: list[str] | None = ["REGULAR", "PART_TIME"]):
    """Return (reviews_list, employerReviews_block). Raises on hard HTTP failure."""
    r = s.post(REVIEWS_URL,
               json=_payload(employer_id, dynamic_profile_id, page, employment_statuses),
               timeout=30)
    body = _safe(r)
    # Auth wall FIRST — an Indeed/Glassdoor login gate often arrives as a 403 or a 200-with-
    # login-HTML, either of which the branches below would misread as an expired session or a
    # decode failure and retry uselessly. A wall is fatal, so catch it before those.
    if _looks_like_login(r, body):
        raise LoginRequired(f"page {page}: Glassdoor returned a login wall (status {r.status_code})")
    if r.status_code == 403:
        raise PermissionError("403")
    # 429, or a 200/4xx HTML "Security" interstitial — both are the edge rate limit.
    if r.status_code == 429 or "Security |" in body or "<title>Security" in body:
        # Scrape any rate-limit hint headers off the response before raising — these tell
        # us whether the limiter is per-window or per-minute, which our backoff is guessing.
        hdrs = {k.lower(): v for k, v in dict(getattr(r, "headers", {}) or {}).items()}
        hints = {h: hdrs[h] for h in RateLimited.HINT_HEADERS if h in hdrs}
        raise RateLimited(f"page {page}: edge rate limit ({r.status_code})",
                          status=r.status_code, hints=hints)
    if r.status_code != 200:
        raise RuntimeError(f"reviews POST page {page} returned {r.status_code}: {body}")
    block = _json(r)["data"]["employerReviews"]
    return block.get("reviews", []), block


def _safe(resp) -> str:
    try:
        return _decode(resp)[:200]
    except Exception:
        return f"<{len(resp.content)} undecodable bytes>"


# --------------------------------------------------------------------------- #
# field cleaning
# --------------------------------------------------------------------------- #

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def clean_text(value):
    """Strip HTML, unescape entities, collapse whitespace. Empty -> None."""
    if not value:
        return None
    text = _WS.sub(" ", html.unescape(_TAG.sub(" ", value))).strip()
    return text or None


def _num(value):
    """Numeric rating -> int if whole, float otherwise.

    Glassdoor ratings are 1-5. Missing ones come back as None, "", or 0/0.0 — all
    mean "not given" and must become None, never a literal 0 (a 0 poisons averages).
    """
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        if value == 0:
            return None
        return int(value) if float(value).is_integer() else value
    return None


def _date(iso):
    """'2026-06-24T17:56:57.077' -> '2026-06-24'."""
    if not iso:
        return None
    return str(iso)[:10]


def _obj_field(value, key):
    """jobTitle.text / location.name — value may be a dict, a string, or None."""
    if isinstance(value, dict):
        return value.get(key)
    return value or None


def normalize_review(rv: dict) -> dict:
    """Map a raw API review to the Glassdoor-native output schema."""
    return {
        "reviewId": str(rv.get("reviewId")) if rv.get("reviewId") is not None else None,
        "date": _date(rv.get("reviewDateTime")),
        "ratingOverall": _num(rv.get("ratingOverall")),
        "subRatings": {
            "workLifeBalance": _num(rv.get("ratingWorkLifeBalance")),
            "cultureAndValues": _num(rv.get("ratingCultureAndValues")),
            "diversityAndInclusion": _num(rv.get("ratingDiversityAndInclusion")),
            "careerOpportunities": _num(rv.get("ratingCareerOpportunities")),
            "compensationAndBenefits": _num(rv.get("ratingCompensationAndBenefits")),
            "seniorLeadership": _num(rv.get("ratingSeniorLeadership")),
        },
        "summary": clean_text(rv.get("summary")),
        "pros": clean_text(rv.get("pros")),
        "cons": clean_text(rv.get("cons")),
        "advice": clean_text(rv.get("advice")),
        "jobTitle": _obj_field(rv.get("jobTitle"), "text"),
        "location": _obj_field(rv.get("location"), "name"),
        "employmentStatus": rv.get("employmentStatus"),
        "isCurrentJob": rv.get("isCurrentJob"),
        "lengthOfEmployment": rv.get("lengthOfEmployment"),
        "recommendToFriend": rv.get("ratingRecommendToFriend"),   # raw POSITIVE/NEGATIVE/null
        "ceoApproval": rv.get("ratingCeo"),                       # raw APPROVE/DISAPPROVE/NO_OPINION/null
        "businessOutlook": rv.get("ratingBusinessOutlook"),      # raw incl. NEUTRAL; keep verbatim
    }


# --------------------------------------------------------------------------- #
# the paginator — the heart of Winnow (SPEC §6)
# --------------------------------------------------------------------------- #

class TooFewReviews(Exception):
    """Company is below the review floor — known from page 1's filteredReviewsCount,
    so we abort after ONE request instead of wasting a full scrape on thin data.
    Carries the count so the caller can log/skip it."""
    def __init__(self, count, floor):
        super().__init__(f"{count} reviews < floor {floor}")
        self.count = count
        self.floor = floor


def collect(s: curl.Session, employer_id: int, dynamic_profile_id: int,
            max_pages: int | None = None, verbose: bool = True,
            retry: int = 0, on_event=None, cap_reviews: int | None = None,
            min_reviews: int | None = None,
            employment_statuses: list[str] | None = ["REGULAR", "PART_TIME"]) -> dict:
    """Paginate all reviews with reviewId dedup, completeness proof, throttle/resume.

    cap_reviews: stop once we have at least this many of the NEWEST reviews. Reviews come
    newest-first, so this captures the full recent window the analysis uses (analyze caps
    at MAX_REVIEWS anyway), and skips the long tail — a huge company's old reviews cost
    rate-limit budget but don't move the metrics (they converge by ~350; see QUESTIONS.md).
    A cap stop is COMPLETE-for-analysis, unlike the smoke-test max_pages which is partial.

    min_reviews: if page 1 reports fewer than this, raise TooFewReviews immediately — a thin
    company costs 1 request, not ~5. Lets a batch spend its rate-limit budget on review-rich
    companies first (highest-quality data banked first when scrape time is the bottleneck).

    employment_statuses: server-side filter on the reviews query. Default matches the batch
    pipeline (REGULAR+PART_TIME). Pass None/[] to pull every review Glassdoor has regardless
    of employment status (CONTRACTOR/INTERN/etc. included) — used to diff against a filtered
    scrape when the published averageRating doesn't reconcile with the filtered histogram.

    Returns {"reviews": [...raw...], "block": <page-1 employerReviews>,
             "collection": {...self-report...}}.
    """
    RAW_DIR.mkdir(exist_ok=True)
    seen: set[str] = set()
    raw_reviews: list[dict] = []
    page = 1
    pages_fetched = 0
    throttle_events = 0
    expected = None
    page1_block = None
    capped = False

    def log(msg):
        if verbose:
            print(msg, flush=True)

    def emit(kind, **info):
        if on_event:
            on_event(kind, info)

    rate_limit_hits = 0
    while True:
        try:
            reviews, block = fetch_page(s, employer_id, dynamic_profile_id, page, employment_statuses)
        except PermissionError:
            # 403 — expired session. Re-bootstrap once and retry the same page.
            log(f"  page {page}: 403 — re-bootstrapping session and retrying")
            s = new_session()
            throttle_events += 1
            reviews, block = fetch_page(s, employer_id, dynamic_profile_id, page, employment_statuses)
        except RateLimited as e:
            # Edge rate limit. Without --retry this is fatal (old behavior). With it,
            # wait out the ~10-15min window (escalating) and retry the SAME page, so
            # a long scrape rides through Glassdoor's throttle instead of dying.
            if rate_limit_hits >= retry:
                if retry:
                    log(f"  {e} — retries exhausted ({retry}); giving up")
                raise
            rate_limit_hits += 1
            throttle_events += 1
            wait = RATE_LIMIT_BACKOFF[min(rate_limit_hits - 1, len(RATE_LIMIT_BACKOFF) - 1)]
            # If the limiter told us how long to wait, honor it instead of guessing — and
            # surface ALL its hint headers so we learn the shape (per-window vs per-minute).
            hints = getattr(e, "hints", {}) or {}
            if hints:
                log(f"  rate-limit headers: {hints}")
                emit("rate_limit_hints", hints=hints, status=getattr(e, "status", None))
                ra = hints.get("retry-after")
                try:
                    server_wait = int(float(ra))
                    if server_wait > 0:
                        wait = server_wait
                        log(f"  honoring Retry-After: {wait}s (overrides {RATE_LIMIT_BACKOFF[0]//60}m ladder)")
                except (TypeError, ValueError):
                    pass
            log(f"  {e} — retry {rate_limit_hits}/{retry}; waiting {wait//60}m{wait%60:02d}s + re-bootstrap")
            # Sleep in 30s slices so a watcher can see the countdown shrink instead of a
            # silent 15-min gap — that's the difference between "rate-limited, waiting"
            # and "hung/dead" when you check the heartbeat.
            remaining = wait
            while remaining > 0:
                emit("rate_limit_wait", page=page, hit=rate_limit_hits,
                     retry=retry, remaining_s=remaining)
                slice_s = min(30, remaining)
                time.sleep(slice_s)
                remaining -= slice_s
            s = new_session()
            continue   # retry the SAME page; seen-set prevents double counting

        if page == 1:
            page1_block = block
            # filteredReviewsCount reflects the same REGULAR+PART_TIME filter we paginate under.
            expected = block.get("filteredReviewsCount") or block.get("allReviewsCount")
            api_pages = block.get("numberOfPages")
            log(f"  expected ~{expected} reviews across ~{api_pages} pages")
            # Review-floor gate: bail after this one request if the company is too thin.
            if min_reviews and expected is not None and expected < min_reviews:
                raise TooFewReviews(expected, min_reviews)

        # persist raw before parsing, so a later-found field can be re-parsed without re-scraping
        (RAW_DIR / f"{employer_id}_p{page}.json").write_text(json.dumps(block))
        pages_fetched += 1

        new = [r for r in reviews if str(r.get("reviewId")) not in seen]
        for r in new:
            seen.add(str(r.get("reviewId")))
            raw_reviews.append(r)

        log(f"  page {page}: +{len(new)} new ({len(reviews)} returned) | total {len(seen)}/{expected}")
        emit("page", page=page, collected=len(seen), expected=expected)

        complete = expected is not None and len(seen) >= expected - TOLERANCE
        if complete:
            log(f"  complete: {len(seen)} >= {expected} - {TOLERANCE}")
            break

        # Deliberate review cap: we have the full recent window the analysis will use.
        # Stop here — the older tail doesn't change the metrics and costs rate-limit budget.
        if cap_reviews and len(seen) >= cap_reviews:
            capped = True
            log(f"  cap reached: {len(seen)} >= {cap_reviews} newest (skipping older tail)")
            break

        if not reviews:
            # empty page before checksum met => throttle, not real end (SPEC §6).
            if throttle_events >= MAX_THROTTLE_RETRIES:
                log(f"  empty page and throttle retries exhausted — stopping short")
                break
            throttle_events += 1
            log(f"  page {page} empty before checksum — suspected throttle "
                f"({throttle_events}/{MAX_THROTTLE_RETRIES}); pausing {THROTTLE_PAUSE//60}m + re-bootstrap")
            time.sleep(THROTTLE_PAUSE)
            s = new_session()
            continue   # retry the SAME page; seen-set prevents double counting

        if max_pages and pages_fetched >= max_pages:
            log(f"  hit --max-pages {max_pages}; stopping (partial by request)")
            break

        page += 1
        time.sleep(random.uniform(PACE_MIN, PACE_MAX))

    if capped:
        note = (f"{len(seen)} newest of {expected} (capped at {cap_reviews}; "
                f"covers the analysis window, older tail skipped)")
    else:
        note = (f"{len(seen)} of {expected} expected "
                f"({'within tolerance' if complete else 'INCOMPLETE'})")
    return {
        "reviews": raw_reviews,
        "block": page1_block,
        "collection": {
            "scrapedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "collectedReviewCount": len(seen),
            "expectedReviewCount": expected,
            # A cap stop is complete-for-analysis: we have the full recent window.
            "complete": bool(complete or capped),
            "capped": capped,
            "completenessNote": note,
            "pagesFetched": pages_fetched,
            "throttleEvents": throttle_events,
        },
    }


# --------------------------------------------------------------------------- #
# schema assembly + emit
# --------------------------------------------------------------------------- #

def build_document(name: str, employer_id: int, dynamic_profile_id: int, result: dict) -> dict:
    block = result["block"] or {}
    reviews = [normalize_review(r) for r in result["reviews"]]
    return {
        "company": {
            "name": name,
            "employerId": employer_id,
            "dynamicProfileId": dynamic_profile_id,
            "url": f"{BASE}/Reviews/Reviews-E{employer_id}.htm",
        },
        "stats": {
            "averageRating": block.get("ratings", {}).get("overallRating")
                             if isinstance(block.get("ratings"), dict) else None,
            "expectedTotalReviews": result["collection"]["expectedReviewCount"],
            "allReviewsCount": block.get("allReviewsCount"),
            "filteredReviewsCount": block.get("filteredReviewsCount"),
            "ratedReviewsCount": block.get("ratedReviewsCount"),
        },
        "collection": result["collection"],
        "reviews": reviews,
    }


def slugify(name: str) -> str:
    # Transliterate accents first (Schrödinger -> Schrodinger) so a stripped ö doesn't leave
    # "schr-dinger"; NFKD splits the char into base + combining mark, then we drop the marks.
    decomposed = unicodedata.normalize("NFKD", name)
    ascii_name = "".join(c for c in decomposed if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")


def main():
    ap = argparse.ArgumentParser(description="Collect all of a company's Glassdoor reviews.")
    ap.add_argument("name", nargs="?", help="Company name to resolve")
    ap.add_argument("--employer-id", type=int, help="Skip name resolution; use this employerId")
    ap.add_argument("--dynamic-profile-id", type=int, help="Override dynamicProfileId")
    ap.add_argument("--max-pages", type=int, help="Stop after N pages (smoke test; yields partial)")
    ap.add_argument("--retry", type=int, default=0, metavar="N",
                    help="On a Glassdoor edge rate limit (429/Security page), wait out the "
                         "window and retry the same page up to N times (default 0 = fail fast). "
                         "Use for long scrapes that need to ride through throttling.")
    ap.add_argument("--all-employment-statuses", action="store_true",
                    help="Skip the REGULAR+PART_TIME filter and pull every review regardless "
                         "of employment status (CONTRACTOR/INTERN/etc. included too). Use to "
                         "check whether a filtered scrape's recomputed average reconciles with "
                         "Glassdoor's published averageRating.")
    args = ap.parse_args()

    if not args.name and not args.employer_id:
        ap.error("provide a company name or --employer-id")

    s = new_session()

    employer_id = args.employer_id
    name = args.name
    if employer_id is None:
        print(f"resolving '{name}' …")
        employer_id = resolve_employer_id(s, name)
        print(f"  employerId = {employer_id}")
    if name is None:
        name = f"employer-{employer_id}"

    dpid = args.dynamic_profile_id or resolve_dynamic_profile_id(s, employer_id, name)
    print(f"  dynamicProfileId = {dpid}")

    statuses = None if args.all_employment_statuses else ["REGULAR", "PART_TIME"]
    print(f"collecting reviews for {name} (E{employer_id}) "
          f"[{'all statuses' if statuses is None else '+'.join(statuses)}] …")
    result = collect(s, employer_id, dpid, max_pages=args.max_pages, retry=args.retry,
                      employment_statuses=statuses)

    doc = build_document(name, employer_id, dpid, result)
    DATA_DIR.mkdir(exist_ok=True)
    # Canonical name: employer-<id>-<slug>.json — id first so code finds it by prefix glob, slug
    # second so the directory is human-scannable. all-statuses variants get a filename suffix (still
    # a separate file, but the eid still parses as the token after 'employer-').
    slug = slugify(name)
    stem = f"employer-{employer_id}-{slug}".rstrip("-")
    if args.all_employment_statuses:
        # Diagnostic scrape (reconcile our recomputed average against Glassdoor's published one).
        # NOT a corpus member — write it OUTSIDE data/reviews/ so batch's glob never double-scores it.
        DATA_DIR.parent.mkdir(exist_ok=True)
        out = DATA_DIR.parent / f"{stem}-all-statuses.json"
    else:
        out = DATA_DIR / f"{stem}.json"
    out.write_text(json.dumps(doc, indent=2, ensure_ascii=False))

    c = result["collection"]
    mark = "✓ complete" if c["complete"] else "✗ INCOMPLETE"
    print(f"\n{mark}: {c['completenessNote']}")
    print(f"  {c['collectedReviewCount']} reviews, {c['pagesFetched']} pages, "
          f"{c['throttleEvents']} throttle events")
    print(f"  → {out}")
    return 0 if c["complete"] or args.max_pages else 1


if __name__ == "__main__":
    sys.exit(main())
