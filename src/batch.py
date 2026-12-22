#!/usr/bin/env python3
"""Winnow's batch runner — sift the whole pile.

Takes the candidate pool (candidates.json from discover.py), scrapes every company's
complete reviews and scores them, then emits ONE comparable table — all companies
through the Winnow lens, so the outliers fall out. This is the scale at which the
signals stop describing and start ranking.

Designed to run long and unattended:
  - rides Glassdoor's edge rate limit via winnow.collect(retry=...), so a 429 pauses
    the batch instead of killing it,
  - resumable: skips any company whose data/<id>.json already exists (and, with
    --skip-scored, whose analysis is already on disk), so a crash/throttle loses nothing,
  - a polite randomized gap between companies to spread the request load.

Usage:
    uv run python batch.py                      # scrape+score the whole pool, write batch.csv
    uv run python batch.py --limit 100          # first 100 only
    uv run python batch.py --rescore-only        # skip scraping; just (re)build the table from data/
    uv run python batch.py --sort trajectory     # order the table by a column
"""

import argparse
import csv
import json
import random
import sys
import time
from datetime import datetime, timezone, date
from pathlib import Path

import winnow
import analyze
import hiring

VAR_DIR = Path("var")
# var/ is everything DERIVED from data/ (the scraped corpus). Grouped by kind:
#   caches/  — regenerable from data/ (scores, idf, dbs, descriptions)
#   state/   — run/process state (status, phase history, csv, pid)
#   ledgers/ — accumulated work-tracking (candidates, hiring, thin, watchlist)
#   logs/    — append-only logs
CACHES_DIR = VAR_DIR / "caches"
STATE_DIR = VAR_DIR / "state"
LEDGERS_DIR = VAR_DIR / "ledgers"
for _d in (VAR_DIR, VAR_DIR / "logs", CACHES_DIR, STATE_DIR, LEDGERS_DIR):
    _d.mkdir(exist_ok=True)
CANDIDATES = LEDGERS_DIR / "candidates.json"
DATA_DIR = Path("data") / "reviews"
OUT_CSV = STATE_DIR / "batch.csv"
# Companies that fell below the review floor on page 1. A thin scrape leaves NO review file (it
# bails before writing), so without this ledger every thin company is re-probed (1 request) every
# run — hundreds of wasted requests against the rate limit. Keyed eid -> {count, checkedOn}; the
# gate re-checks one only after THIN_RECHECK_DAYS, since reviews accrue slowly (a company at 40 this
# month won't cross 120 next week).
THIN_LEDGER = LEDGERS_DIR / "thin.json"
THIN_RECHECK_DAYS = 30
PROGRESS_LOG = VAR_DIR / "logs" / "batch_progress.log"  # append-only, timestamped — tail -f this
SCORE_CACHE = CACHES_DIR / "score_cache.json"  # eid -> {review_mtime, filter_mtime, analysis} —
FILTER_FILE = Path(__file__).resolve().parent.parent / "ref" / "filter.json"
                                                # analyze.analyze() is real work (permutation tests,
                                                # keyword salience); every run rescored EVERY company
                                                # unconditionally, cached or not — this skips it when
                                                # neither the review file nor filter.json has changed.
# analyze.py's own mtime — part of the cache key so a scoring-code change invalidates cached scores.
ANALYZE_MTIME = Path(analyze.__file__).stat().st_mtime


def _filter_section(key: str) -> dict:
    """One section of ref/filter.json ({} if absent/unreadable, so callers fall back to defaults).
    Scoring tunables live in the filter, not the code — same rule as the candidate definition."""
    if not FILTER_FILE.exists():
        return {}
    try:
        return json.loads(FILTER_FILE.read_text()).get(key) or {}
    except (json.JSONDecodeError, OSError):
        return {}


_SW_CFG = _filter_section("surplus_warmth")


def _now() -> str:
    return time.strftime("%H:%M:%S")


def log(msg: str) -> None:
    """Print AND append to PROGRESS_LOG, so a backgrounded run is always watchable."""
    line = f"{_now()}  {msg}"
    print(line, flush=True)
    with PROGRESS_LOG.open("a") as f:
        f.write(line + "\n")


def status(**fields) -> None:
    """Overwrite STATUS_FILE with the scraping phase's current state — what the driver is
    doing right now. Read this one file (via winnow.report_status's shared STATUS_FILE) to
    know: working / waiting-on-rate-limit / done / dead, alongside the discover/hiring-check
    phases that write the same file under their own phase name."""
    winnow.report_status("scraping", **fields)

# Polite gap between companies (seconds). Below the per-page pace; the point is to not
# hammer back-to-back. The rate-limit backoff (winnow --retry) handles the hard wall.
GAP_MIN, GAP_MAX = 4.0, 9.0

# Consecutive 403s that trip the IP-block circuit breaker. A stale session 403s once
# then recovers (winnow re-bootstraps); a run of them means the IP itself is blocked, and
# continuing only hardens a temporary ban. Mirrors discover.py's BACKFILL_MAX_CONSEC.
# 10 = 3.3× the worst consecutive-403 streak ever seen in a healthy run (3, per the
# overnight logs), so false stops are effectively impossible, and a real ban stops after
# ~10 wasted requests instead of thousands.
MAX_CONSEC_403 = 10


def load_candidates():
    if not CANDIDATES.exists():
        sys.exit(f"No {CANDIDATES} — run discover.py first to build the pool.")
    return json.loads(CANDIDATES.read_text())


def eid_of(path: Path) -> str:
    """employerId from a review filename. Files are `employer-<id>-<slug>.json` (slug optional),
    so the id is the token between the first and second dash: 'employer-785-barrister' -> '785'."""
    return path.stem.split("-")[1]


def find_scraped(employer_id: int) -> Path | None:
    """The on-disk review file for an id, or None. Matches `employer-<id>-*.json` AND the legacy
    slugless `employer-<id>.json`, so old and new naming both resolve. Prefers the canonical
    (id + slug) file if several exist."""
    hits = sorted(DATA_DIR.glob(f"employer-{employer_id}-*.json")) \
        + sorted(DATA_DIR.glob(f"employer-{employer_id}.json"))
    return hits[0] if hits else None


def scraped_path(employer_id: int, name: str | None = None) -> Path:
    """Canonical WRITE path for a company: `employer-<id>-<slug>.json` (id first for code lookup,
    slug second for eyeballing the directory). Reuses an existing file's name if already scraped."""
    existing = find_scraped(employer_id)
    if existing is not None:
        return existing
    slug = winnow.slugify(name) if name else ""
    stem = f"employer-{employer_id}-{slug}".rstrip("-")
    return DATA_DIR / f"{stem}.json"


# Scrape this many of the NEWEST reviews per company — a margin over the analysis window
# (analyze caps at max_reviews=350; metrics converge by ~350, so the older tail is wasted
# rate-limit budget). Reno: 1121 reviews / 426s -> ~400 / ~90s with identical scores.
# Newest reviews to scrape per company, from ref/filter.json (analysis.scrape_cap).
# >= max_reviews: the recent headline uses max_reviews; lifetime trajectory uses the full
# scraped set, so this carries the depth for the long-arc fit. None = scrape full history.
SCRAPE_CAP = analyze.FILTER.get("scrape_cap", (analyze.MAX_REVIEWS or 350) + 50)
REVIEW_FLOOR = analyze.MIN_REVIEWS    # skip thin companies after 1 request, not a full scrape

# The discovery rating floor (ref/filter.json discovery.min_rating). The server's RATING_OVERALL
# filter is soft and leaks sub-floor companies; discovery now re-checks in code, but the table
# also drops any sub-floor leakers already on disk so the artifact always matches the filter.
def _min_rating() -> float | None:
    f = analyze.FILTER_FILE
    if f.exists():
        return json.loads(f.read_text()).get("discovery", {}).get("min_rating")
    return None
MIN_RATING = _min_rating()

# Which hiring tier the pre-scrape gate accepts. "core" = only companies hiring a core role get
# scraped (job-seeker default); "core_adjacent" = core OR adjacent (wider — for building a research
# corpus, where an adjacent opening still marks a live, relevant company worth analyzing).
def _gate_tier() -> str:
    f = analyze.FILTER_FILE
    if f.exists():
        return json.loads(f.read_text()).get("roles", {}).get("gate_tier", "core")
    return "core"
GATE_TIER = _gate_tier()


class SkippedThin(Exception):
    """Company fell below the review floor on page 1 — scraped 1 request, skipped."""
    def __init__(self, count):
        super().__init__(f"{count} reviews")
        self.count = count


def scrape_one(s, employer_id: int | None, name: str, retry: int, on_event=None,
               min_reviews: int = REVIEW_FLOOR) -> Path | None:
    """Scrape one company to data/employer-<id>.json (reusing winnow's pieces).
    Returns the path on a complete scrape, None on failure (logged, not raised —
    one bad company shouldn't sink the batch). Raises SkippedThin if below min_reviews
    (the SCRAPE floor; the CONFIDENCE floor stays at analyze.MIN_REVIEWS regardless, so a
    below-120 company scraped via a lower --thin-floor is scored but carries lowConfidence).

    If employer_id is None (e.g., Adzuna-sourced candidate), resolve it via Glassdoor typeahead.
    """
    # Lazy employer ID resolution for non-Glassdoor sources (Adzuna, etc.)
    if employer_id is None:
        try:
            employer_id = winnow.resolve_employer_id(s, name)
        except LookupError as e:
            print(f"    ✗ couldn't resolve employerId for '{name}': {e}")
            return None

    out = scraped_path(employer_id, name)
    if out.exists():
        return out
    try:
        dpid = winnow.resolve_dynamic_profile_id(s, employer_id, name)
        result = winnow.collect(s, employer_id, dpid, retry=retry, verbose=False,
                                on_event=on_event, cap_reviews=SCRAPE_CAP,
                                min_reviews=min_reviews)
    except winnow.LoginRequired:
        raise   # auth wall — fatal; re-raise past the broad catch so the caller stops with a clear cause
    except winnow.RateLimited:
        raise   # let the caller decide; retries are exhausted inside collect
    except winnow.TooFewReviews as e:
        raise SkippedThin(e.count)   # 1-request skip; caller logs + moves on
    except PermissionError:
        # 403 that survived winnow's re-bootstrap. In isolation a stale session; in a
        # run-long streak it's an IP-level block (even a plain browser request 403s).
        # Re-raise so the caller can count consecutive 403s and stop plowing into a ban.
        raise
    except Exception as e:
        print(f"    ✗ scrape failed: {type(e).__name__}: {str(e)[:120]}")
        return None
    if not result["collection"]["complete"]:
        print(f"    ✗ incomplete: {result['collection']['completenessNote']}")
        return None
    doc = winnow.build_document(name or f"employer-{employer_id}", employer_id, dpid, result)
    DATA_DIR.mkdir(exist_ok=True)
    out.write_text(json.dumps(doc, indent=2, ensure_ascii=False))
    return out


def _name_map():
    """employerId -> display name, from the candidate pool (scrapes save placeholder names)."""
    if not CANDIDATES.exists():
        return {}
    return {str(e["employerId"]): e.get("name") for e in json.loads(CANDIDATES.read_text())
            if e.get("name")}


def _size_map():
    """employerId -> human-readable size band ('201 to 500 Employees'), from the candidate pool.

    Only captured at discovery time (discover.py's /graph scrape) — the review scrape itself
    doesn't carry it, so this is the only place it's available."""
    if not CANDIDATES.exists():
        return {}
    return {str(e["employerId"]): e.get("sizeRaw") for e in json.loads(CANDIDATES.read_text())
            if e.get("sizeRaw")}


def _industry_map():
    """employerId -> industry name, from the candidate pool. Like size, only discovery captures it
    (the review scrape carries a placeholder company dict), so the batch table's industry column and
    the meta-analysis academic filter both source it here rather than from the review file."""
    if not CANDIDATES.exists():
        return {}
    return {str(e["employerId"]): e.get("industry") for e in json.loads(CANDIDATES.read_text())
            if e.get("industry")}


DESC_CACHE = CACHES_DIR / "descriptions.json"  # employerId -> {description, source}; keyless enrich, cached


def _describe_map() -> dict:
    """employerId -> {description, source}, from the on-disk cache (no network)."""
    if not DESC_CACHE.exists():
        return {}
    try:
        return json.loads(DESC_CACHE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _prior_omega_by_name() -> dict:
    """company name -> omega, read from the PRIOR batch.csv. Used by --profile-top to pick the
    'top' set for profiling. omega isn't in the score cache (it's corpus-relative, recomputed each
    build), so the last table is the only place it's persisted. A name missing here (never scored,
    or thin/low-confidence) maps to None, which --profile-top treats as 'include'."""
    if not OUT_CSV.exists():
        return {}
    out = {}
    try:
        import csv as _csv
        for row in _csv.DictReader(OUT_CSV.open()):
            try:
                out[row["name"]] = float(row["omega"])
            except (KeyError, ValueError, TypeError):
                out[row["name"]] = None
    except OSError:
        return {}
    return out


def enrich_descriptions(eid_names: dict, force: bool = False, want_profile: bool = False) -> dict:
    """Fill the description cache for the given {employerId: name} via the enrich chain.

    One lookup per company that isn't cached yet (or all, with force). Coverage is partial — the
    genuinely obscure mid-size companies often stay blank, which is honest (a wrong description
    never beats a blank one). The result is cached to DESC_CACHE so the dashboard reads it with
    zero network calls; only NEW companies cost a fetch next time.

    want_profile turns on the LLM profile tier (what/mission/culture). It re-visits companies that
    are cached WITHOUT a profile (to upgrade them), on top of the not-cached-yet ones — so a plain
    keyless entry from a prior run gets a profile on the first --profile pass. A company that
    already carries a profile is skipped unless force. The tier fails soft: no key / call error
    degrades to the keyless result rather than crashing the batch.
    """
    import enrich
    cache = _describe_map()

    def needs_visit(eid, nm):
        if not nm:
            return False
        if force or eid not in cache:
            return True
        # cached: re-visit only to add a profile we don't have yet
        return want_profile and not (cache.get(eid) or {}).get("profile")

    todo = [(eid, nm) for eid, nm in eid_names.items() if needs_visit(eid, nm)]
    if not todo:
        return cache
    how = "LLM profile + keyless fallback" if want_profile else "keyless"
    log(f"enriching {len(todo)} description{'s' if len(todo) != 1 else ''} ({how}; cached after)")
    winnow.report_status("enrich", state="starting", total=len(todo), i=0, hits=0)
    hits = profs = 0
    for i, (eid, nm) in enumerate(todo, 1):
        try:
            eid_int = int(eid) if str(eid).isdigit() else None
            d = enrich.describe(nm, want_profile=want_profile, employer_id=eid_int)
        except Exception as e:                       # a single lookup failing must not sink the batch
            d = {"description": None, "descriptionSource": f"error: {e}"}
        cache[eid] = {"description": d.get("description"), "source": d.get("descriptionSource"),
                      "domain": d.get("domain"), "profile": d.get("profile")}
        if cache[eid]["description"]:
            hits += 1
        if cache[eid]["profile"]:
            profs += 1
        if i % 25 == 0:
            DESC_CACHE.write_text(json.dumps(cache, indent=1))   # checkpoint so a crash keeps progress
        winnow.report_status("enrich", state="enriching", total=len(todo), i=i,
                             hits=hits, company=nm)
    DESC_CACHE.write_text(json.dumps(cache, indent=1))
    winnow.report_status("enrich", state="done", total=len(todo), i=len(todo), hits=hits)
    tail = f", {profs} with full profiles" if want_profile else ""
    log(f"  descriptions found for {hits}/{len(todo)} (rest blank — obscure or no clean match){tail}")
    return cache


def _read_score_cache() -> dict:
    if SCORE_CACHE.exists():
        try:
            return json.loads(SCORE_CACHE.read_text())
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def _read_thin_ledger() -> dict:
    if THIN_LEDGER.exists():
        try:
            return json.loads(THIN_LEDGER.read_text())
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def _thin_fresh(entry: dict) -> bool:
    """True if a thin-skip record is recent enough to trust (don't re-probe yet)."""
    if not entry:
        return False
    try:
        checked = date.fromisoformat(entry.get("checkedOn", ""))
    except ValueError:
        return False
    return (date.today() - checked).days < THIN_RECHECK_DAYS


def score_one(path: Path, names: dict | None = None, descs: dict | None = None,
              hires: dict | None = None, score_cache: dict | None = None,
              sizes: dict | None = None, industries: dict | None = None) -> dict | None:
    """Run the analysis engine; flatten the bits the batch table needs.

    analyze.analyze() is real per-company work (permutation tests, keyword salience) — not just a
    dict lookup — so it's cached by (review file mtime, filter.json mtime): unchanged inputs mean
    an unchanged score. desc/hire fields are NOT cached here since they're refreshed independently
    (e.g. a hiring-cache re-check shouldn't need a rescore to show up).
    """
    doc = json.loads(path.read_text())
    eid = eid_of(path)
    co = doc.get("company")
    # the real name lives in candidates.json (names), not the slug in the data file — resolve it first
    # so the keyword salience can strip the company's own name from its top terms.
    nm = (names or {}).get(eid) or (co.get("name") if isinstance(co, dict) else co) or path.stem

    review_mtime = path.stat().st_mtime
    filter_mtime = FILTER_FILE.stat().st_mtime if FILTER_FILE.exists() else 0
    # Also key on analyze.py's own mtime: a change to the scoring code (e.g. keyword extraction)
    # must invalidate the cache, or --rescore-only serves stale scores that ignore the fix.
    code_mtime = ANALYZE_MTIME
    cache = score_cache if score_cache is not None else {}
    cached = cache.get(eid)
    if (cached and cached.get("review_mtime") == review_mtime
            and cached.get("filter_mtime") == filter_mtime and cached.get("name") == nm
            and cached.get("code_mtime") == code_mtime):
        a = cached["analysis"] if cached["analysis"] is not None else None
        if a is None:
            return None
    else:
        try:
            a = analyze.analyze(doc, company_name=nm)
        except analyze.NotComplete:
            a = None
        cache[eid] = {"review_mtime": review_mtime, "filter_mtime": filter_mtime,
                      "code_mtime": code_mtime, "name": nm, "analysis": a,
                      "analyzed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        if a is None:
            return None

    n, c, k = a["naturalness"], a["coherence"], a["keywords"]
    lg, tj = a["leaverGap"], a["trajectory"]
    co_dict = co if isinstance(co, dict) else {}
    desc = (descs or {}).get(eid) or {}
    hire = (hires or {}).get(eid) or {}
    return {
        "name": nm,
        "eid": eid,
        "file": path.name,   # exact review filename (id + slug) so the browser fetches without globbing
        "distribution": a.get("distribution"),   # {1..5: count} over the analyzed window
        "industry": (industries or {}).get(eid) or co_dict.get("industry") or co_dict.get("industryName"),
        "size": (sizes or {}).get(eid),   # e.g. "201 to 500 Employees" — only known from discover.py's pool
        "description": desc.get("description"),    # keyless enrich, cached (blank when no clean match)
        "profile": desc.get("profile"),            # LLM what/mission/culture (when --profile ran); always shown if cached
        # Glassdoor's own record (schema.org url, scoped to this exact employerId — no name-matching
        # ambiguity) wins; Clearbit's name-matched guess is the fallback for the few Glassdoor misses.
        "website": desc.get("glassdoor_domain") or desc.get("domain"),
        # middle tier of the website → wikipedia → search fallback chain: only set when the
        # description itself came from wikipedia, so we know a real article exists for this name.
        "wiki": True if desc.get("source") == "wikipedia" else None,
        # hiring: relevant open roles right now (employerId-scoped jobs call, cached). The point of
        # the whole exercise — a great company you can't join is a dead end.
        "hire_core": hire.get("core"),
        "hire_adjacent": hire.get("adjacent"),
        "hire_total": hire.get("total"),
        "hire_titles": (hire.get("coreTitles") or []) + (hire.get("adjacentTitles") or []),
        "hire_all": hire.get("allTitles") or [],   # every open title + tier, relevant ones first
        "reviews": a["reviewCount"],
        "low_confidence": n.get("lowConfidence", False),  # < analyze.MIN_REVIEWS — scores are noisy
        "avg": a["averageRating"],
        "published": a.get("publishedRating"),  # Glassdoor's own number — the filter gate
        # computed average minus Glassdoor's published composite; positive = our number is HIGHER
        # than Glassdoor's, negative = LOWER. Computed avg is the reference.
        # Precomputed here so the table can sort by it (the JS gdDelta() only formats the cell).
        "gd_delta": (round(a["averageRating"] - a["publishedRating"], 2)
                     if a["averageRating"] is not None and a.get("publishedRating") is not None else None),
        "recommend": c.get("recommendPositive"),
        "ceo": c.get("ceoApprove"),
        "outlook": c.get("outlookPositive"),
        "spread": c.get("spread"),
        "keywords_green": k.get("green"),
        "work_pros_share": k.get("workProsShare"),   # mean pros-share of non-perk top keywords
        "keywords": [{"term": t["term"], "color": t["color"], "prosShare": t.get("prosShare"),
                      "starColor": t.get("starColor"), "reviews": t.get("reviews")} for t in (k.get("top") or [])],
        "leaver_avg": lg.get("exAvg"),
        "current_avg": lg.get("currentAvg"),
        "leaver_gap": lg.get("gap"),
        "leaver_n": lg.get("exN"),         # former-employee pool size — gates surplus_warmth stability
        "leaver_under1yr_pct": lg.get("under1yrPct"),   # % of dated leavers gone in <1yr (context, not a demerit)
        "perk_only_pct": a.get("perkOnlyPct"),   # % of 4-5* Pros that are perk-only (see analyze.py)
        # trajectory is now a regression slope (stars/yr) gated by significance.
        # traj_sig flags whether to trust it; non-significant ones grey out in the UI.
        "trajectory": tj.get("slopePerYear"),
        "traj_sig": bool(tj.get("significant")),
        "traj_p": tj.get("p"),
        "traj_span": tj.get("spanYears"),
        "traj_life": (tj.get("lifetime") or {}).get("slopePerYear"),
        "traj_life_sig": bool((tj.get("lifetime") or {}).get("significant")),
        "jaggedness": n.get("jaggedness"),
        "two_star_pct": n.get("twoStarPct"),
        "burst_flagged": a["burstUniformity"]["flagged"],
        "burst_count": a["burstUniformity"]["burstCount"],
        # per-flagged-burst evidence (week, member review ids, similarity) for the drill-down card
        "burst_flagged_detail": a["burstUniformity"].get("flaggedBursts") or [],
        "length_ratio": (a["lengthByStar"] or {}).get("ratio"),
        "length_percentile": (a["lengthByStar"] or {}).get("percentile"),
        "length_band": (a["lengthByStar"] or {}).get("band"),
        "avg_words": a.get("avgWordCount"),           # liveness; corpus percentile attached below
        "words_percentile": None,                     # filled by _attach_liveness (corpus-relative)
        "negpos_ratio": (a.get("negPosLengthRatio") or {}),   # liveness axis 2; {} if ungated (<10 pos/neg)
        "clustering_cv": a["fivestarPanel"].get("clusteringCV"),
        "current_employee_pct": a["fivestarPanel"].get("currentEmployeePct"),
        "subrating_variance": a["fivestarPanel"].get("subRatingVariance"),
        "subrating_gap_widest": a["subratingCohortGap"].get("widest"),
        "subrating_gap_value": ((a["subratingCohortGap"].get("gaps") or {}).get(a["subratingCohortGap"].get("widest"))
                                 if a["subratingCohortGap"].get("sufficient") else None),
        # monthly stacked-bar + dual-EMA series for the temporal trust widget (detail page only;
        # not a CSV column — too large, and the table view doesn't render charts).
        # Temporal is lazy-loaded via /temporal/{eid} endpoint — not embedded in the main HTML payload.
        # "temporal": a.get("temporal"),
    }


# Sort keys: which direction is "better" (for the default ranking). Higher-is-better
# columns sort descending; the gap/trajectory are nuanced so we sort by their raw value.
_NUMERIC = ("avg", "gd_delta", "recommend", "keywords_green", "leaver_avg", "leaver_gap",
            "surplus_warmth", "omega", "trajectory", "spread", "reviews", "hire_core", "hire_adjacent", "hire_total")


def _is_academia(industry) -> bool:
    i = (industry or "").lower()
    return any(w in i for w in ("college", "universit", "school", "education",
                                "research & development"))


def _fit_line(pairs):
    """OLS y = a + b*x over (x, y) pairs. Returns (a, b) or None if degenerate."""
    n = len(pairs)
    if n < 8:                       # too few to fit a stable line for a group
        return None
    mx = sum(x for x, _ in pairs) / n
    my = sum(y for _, y in pairs) / n
    sxx = sum((x - mx) ** 2 for x, _ in pairs)
    if sxx == 0:
        return None
    b = sum((x - mx) * (y - my) for x, y in pairs) / sxx
    return (my - b * mx, b)


# surplus_warmth: leaver_gap residual off a perk_only_pct line, fit SEPARATELY for academia and
# everyone-else (the confound test showed academia is its own universe — warm at exit despite high
# perk-talk — while the other sectors are one cold cluster where sector adds nothing). Positive =
# leavers rate the company WARMER than its perk-density predicts = the outlier we're hunting. Gated:
# needs a real leaver pool (leaver_n) so a thin-ex-pool gap doesn't ride noise to the top. The floor
# is deliberately LOW: leaver share runs -0.54 against the star, so the better a company is the fewer
# leavers it produces, and a high absolute-count gate filters out its own best cases. See the
# surplus_warmth._note in ref/filter.json for the evidence; shrinkage below is the real defense.
_SURPLUS_MIN_LEAVER_N = _SW_CFG.get("min_leaver_n", 15)
# A residual sort surfaces small-n lottery winners: three cheerful ex-employees swing a 30-leaver
# residual far more than a 200-leaver one. So the reported SW is the raw residual SHRUNK toward zero
# by n/(n+k) (empirical Bayes). k is chosen, not guessed: the variance-components estimate (per-review
# rating noise / between-company residual signal, using the leaver-cohort SD emitted as exSD) lands
# k≈9–15, and the top-20 is rank-stable across k=15–30 (jaccard ≥0.9). We take k=25 — the conservative
# edge of that stable band — deliberately, since the metric's whole job is to distrust thin pools; at
# k=25 a company at the n=15 floor keeps ~38% of its residual and must be ~2.7x as warm-surplus to tie a
# deep pool. This matters MORE since the floor dropped to 15: shrinkage is now the main thin-pool
# defense, not a backstop behind a tall gate. Measured cost of k=25 over k=15 is ~2 rank places.
# Raw residual kept as surplus_warmth_raw for the drill-down. Deep-pool companies barely move.
_SURPLUS_SHRINK_K = _SW_CFG.get("shrink_k", 25)

# The gap alone is level-blind: a small gap over a LOW leaver base ("leavers rate it 2.9, current 3.1")
# scores the same surplus as a small gap over a warm base ("leavers 4.1, current 4.3") — but only the
# second is actually a warm company. surplus_warmth is a SURPLUS-above-a-threshold metric, so it must
# know the threshold. warm_gap docks the gap by however far the leaver level sits BELOW this floor;
# a company whose leavers clear it is untouched (max(0, ...) = 0), one below it is penalized in
# proportion to the shortfall. 3.5 = the "clears it" line (Lucasfilm sits just above; see the
# threshold sweep — the population has no natural valley, so this is a chosen floor, not a found one).
_SURPLUS_WARM_FLOOR = 3.5


def _warm_gap(r):
    """leaver_gap docked by how far the leaver LEVEL falls short of the warmth floor. Equals the raw
    gap when leavers already clear the floor. Feeds surplus_warmth so it measures surplus-above-a-bar,
    not surplus-relative-to-itself. leaver_gap/leaver_avg themselves are left UNCHANGED — this only
    reshapes the SW input."""
    la = r.get("leaver_avg")
    penalty = max(0.0, _SURPLUS_WARM_FLOOR - la) if la is not None else 0.0
    return r["leaver_gap"] - penalty


def _attach_surplus_warmth(rows):
    """Mutates rows in place, adding 'surplus_warmth' (n-shrunk) and 'surplus_warmth_raw' (residual).
    Two single-variable fits (academia / rest) over confident rows with both perk_only_pct and a
    stable leaver_gap. None where inputs missing or the leaver pool is too thin to trust the gap.
    The fit and residual use warm_gap (level-aware), not the raw gap — see _warm_gap."""
    def eligible(r):
        return (r and not r.get("low_confidence")
                and r.get("perk_only_pct") is not None
                and r.get("leaver_gap") is not None
                and (r.get("leaver_n") or 0) >= _SURPLUS_MIN_LEAVER_N)

    groups = {True: [], False: []}
    for r in rows:
        if eligible(r):
            groups[_is_academia(r.get("industry"))].append(r)
    fits = {g: _fit_line([(r["perk_only_pct"], _warm_gap(r)) for r in rs])
            for g, rs in groups.items()}

    for r in rows:
        if not r:
            continue
        r["surplus_warmth"] = None
        r["surplus_warmth_raw"] = None
        if not eligible(r):
            continue
        fit = fits.get(_is_academia(r.get("industry")))
        if fit is None:                 # group too small to fit its own line
            continue
        a, b = fit
        predicted = a + b * r["perk_only_pct"]
        resid = _warm_gap(r) - predicted
        n = r["leaver_n"]
        r["surplus_warmth_raw"] = round(resid, 2)
        r["surplus_warmth"] = round(resid * n / (n + _SURPLUS_SHRINK_K), 2)


def _attach_liveness(rows):
    """Mutates rows in place, filling 'words_percentile' — where each company's avg_words falls in
    the corpus (0 = tersest). A liveness read, not a quality one: the floor flags hollow/placeholder
    profiles (blahblah.com sits at ~0) that every fraud-detector passes because noise has no tells."""
    vals = sorted(r["avg_words"] for r in rows if r and r.get("avg_words") is not None)
    n = len(vals)
    for r in rows:
        if not r or r.get("avg_words") is None:
            continue
        below = sum(1 for v in vals if v < r["avg_words"])
        r["words_percentile"] = round(100 * below / n) if n else None


# Omega (Ω) — the composite this session converged on. Ranks on the axes that SURVIVED falsification,
# floors on the ones that only ever correlated with the average. avg is an admission ticket (>=3.8),
# never a ranking term (everything correlates with it — see the day's meta findings). SW is the trust
# spine; perk% a hype penalty (low perk = good, hence the minus); neg/pos length ratio the liveness
# tilt (orthogonal to avg, r=-0.07). Two hard docks: a terse profile (bottom-decile word count = the
# hollow-junk tell blahblah.com trips) and an inverted neg/pos ratio (<1.0 = coached-praise shape).
# trajectory is deliberately absent — it's biased by the incomplete most-recent time bucket.
#
# Weights are loaded from ref/filter.json so they're versioned and auditable.
_OMEGA_DEFAULTS = {
    "surplus_warmth": 0.60,
    "perk_only_pct": -0.20,
    "negpos_ratio": 0.20,
    "avg_floor": 3.8,
    "terse_pctl": 10,
    "terse_dock": 0.5,
    "invert_ratio": 1.0,
    "invert_dock": 0.5,
}

_OMEGA_CFG = _filter_section("omega") or _OMEGA_DEFAULTS
_OMEGA_W = {k: _OMEGA_CFG.get(k, _OMEGA_DEFAULTS[k]) for k in ("surplus_warmth", "perk_only_pct", "negpos_ratio")}
_OMEGA_AVG_FLOOR = _OMEGA_CFG.get("avg_floor", _OMEGA_DEFAULTS["avg_floor"])
_OMEGA_TERSE_PCTL = _OMEGA_CFG.get("terse_pctl", _OMEGA_DEFAULTS["terse_pctl"])
_OMEGA_INVERT_RATIO = _OMEGA_CFG.get("invert_ratio", _OMEGA_DEFAULTS["invert_ratio"])
_OMEGA_TERSE_DOCK = _OMEGA_CFG.get("terse_dock", _OMEGA_DEFAULTS["terse_dock"])
_OMEGA_INVERT_DOCK = _OMEGA_CFG.get("invert_dock", _OMEGA_DEFAULTS["invert_dock"])


def _npr(r):
    """neg/pos length ratio as a bare float, or None. Stored as a dict ({} when ungated: <10 pos/neg)."""
    d = r.get("negpos_ratio") or {}
    return d.get("ratio")


def _attach_omega(rows):
    """Mutates rows in place, adding 'omega' — the pinned composite (see _OMEGA_W). Must run AFTER
    _attach_surplus_warmth and _attach_liveness (it reads their outputs). Score is a weighted sum of
    z-scores over the ELIGIBLE pool (confident, SW present, avg>=floor), so it's corpus-relative: change
    the corpus and the numbers move — that's intended, it's a within-pool standing, not an absolute.
    A gated-out neg/pos ratio contributes z=0 (neutral) rather than dropping the company, so the ~half
    of the pool below the 10-pos/10-neg gate still gets an Omega from its SW + perk. None when ineligible."""
    def eligible(r):
        return (r and r.get("surplus_warmth") is not None
                and not r.get("low_confidence")
                and r.get("avg") is not None and r["avg"] >= _OMEGA_AVG_FLOOR)

    pool = [r for r in rows if eligible(r)]
    for r in rows:
        if r is not None:
            r["omega"] = None
    if len(pool) < 3:                    # too few to z-score meaningfully
        return

    # z-score stats per axis over the eligible pool. neg/pos uses only companies that HAVE a ratio,
    # so the mean/sd reflect the real distribution; missing rows then map to z=0 (the pool mean).
    def _get(r, k):
        return _npr(r) if k == "negpos_ratio" else r.get(k)

    stats = {}
    for k in _OMEGA_W:
        vals = [_get(r, k) for r in pool]
        vals = [v for v in vals if v is not None]
        if len(vals) < 2:
            stats[k] = (0.0, 1.0)
            continue
        mu = sum(vals) / len(vals)
        var = sum((v - mu) ** 2 for v in vals) / len(vals)
        stats[k] = (mu, (var ** 0.5) or 1.0)

    for r in pool:
        score = 0.0
        for k, w in _OMEGA_W.items():
            v = _get(r, k)
            mu, sd = stats[k]
            z = 0.0 if v is None else (v - mu) / sd     # missing → neutral
            score += w * z
        if (r.get("words_percentile") is not None
                and r["words_percentile"] <= _OMEGA_TERSE_PCTL):
            score -= _OMEGA_TERSE_DOCK
        npr = _npr(r)
        if npr is not None and npr < _OMEGA_INVERT_RATIO:
            score -= _OMEGA_INVERT_DOCK
        r["omega"] = round(score, 2)


# The CSV schema FOLLOWS the row — it is not a hand-maintained list. Add a field in
# score_one and it exports itself. The old hand-list silently dropped 14 computed fields
# (ceo, outlook, traj_p, length_percentile, ...) and, worse, a stale list reads as a
# column of empty cells — indistinguishable from "the metric found nothing" for anyone
# analysing the file. Schema drift shouldn't look like data.
_CSV_LEAD = ("name", "reviews", "low_confidence", "published", "avg", "omega",
             "surplus_warmth", "leaver_gap", "perk_only_pct")   # readable when opened; rest follows
_CSV_SKIP = ("keywords", "hire_titles", "hire_all", "burst_flagged_detail", "temporal")
# Dicts worth flattening into scalar columns rather than skipping. {row_key: {suffix: dict_key}}
_CSV_EXPAND = {"negpos_ratio": {"": "ratio", "_pos_words": "pos_words",
                                "_neg_words": "neg_words", "_pos_n": "pos_n", "_neg_n": "neg_n"}}


def _csv_cols(rows) -> list:
    """Every scalar key any row carries, lead columns first. Union, not first-row: a metric
    that is None everywhere it was cheap to skip still deserves its column."""
    seen = {}
    for r in rows:
        for k, v in r.items():
            if k in _CSV_SKIP or k in seen:
                continue
            if k in _CSV_EXPAND:
                seen[k] = True
                continue
            if v is None or isinstance(v, (str, int, float, bool)):
                seen[k] = True
    out = [c for c in _CSV_LEAD if c in seen or c == "name"]
    rest = sorted(k for k in seen if k not in _CSV_LEAD)
    cols = []
    for k in out + rest:
        cols.extend(k + sfx for sfx in _CSV_EXPAND[k]) if k in _CSV_EXPAND else cols.append(k)
    return cols


def _csv_row(r, cols) -> dict:
    row = {}
    for k, spec in _CSV_EXPAND.items():
        d = r.get(k) or {}
        for sfx, dk in spec.items():
            row[k + sfx] = d.get(dk)
    for c in cols:
        if c not in row:
            row[c] = r.get(c)
    return row


def write_table(rows, sort_key, out=OUT_CSV):
    _attach_surplus_warmth(rows)
    _attach_liveness(rows)
    _attach_omega(rows)
    rows = [r for r in rows if r]
    # Drop sub-floor leakers: Glassdoor's soft RATING_OVERALL filter lets a few sub-4.0 companies
    # slip onto disk. The table is the artifact, so it gates on the PUBLISHED rating (the filter's
    # number), not the recomputed window average. Falls back to avg when published is missing.
    if MIN_RATING is not None:
        kept = []
        for r in rows:
            gate = r.get("published")
            if gate is None:
                gate = r.get("avg")
            if gate is None or gate >= MIN_RATING:
                kept.append(r)
        dropped = len(rows) - len(kept)
        if dropped:
            print(f"  (dropped {dropped} sub-★{MIN_RATING} leaker"
                  f"{'s' if dropped != 1 else ''} — soft server filter)")
        rows = kept
    if sort_key in _NUMERIC:
        rows.sort(key=lambda r: (r.get(sort_key) is None, -(r.get(sort_key) or 0)))
    cols = _csv_cols(rows)
    with out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow(_csv_row(r, cols))
    return rows, cols


OUT_HTML = Path("winnow.html")

# Self-contained dashboard: ranked table + drill-down, data baked in as JSON. No server,
# no network — open the file in any browser. Decoupled from the scrape (the published
# artifact path), so it survives Glassdoor and never hits their API on a viewer's behalf.
_HTML_TEMPLATE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" type="image/svg+xml" href="ref/favicon.svg">
<title>Winnow — __N__ companies</title>
<style>
:root{--bg:#faf9f5;--card:#fff;--line:#e7e4dc;--ink:#1a1915;--mut:#64635d;
--good:#0f6e56;--goodbg:#e1f5ee;--bad:#a32d2d;--badbg:#fcebeb;--warn:#854f0b;--warnbg:#faeeda;--info:#0063e0;--visited:#7c5cbf;}
@media(prefers-color-scheme:dark){:root{--bg:#1a1a18;--card:#26261f;--line:#3a3a33;--ink:#ece9e0;
--mut:#aaa9a0;--good:#5dcaa5;--goodbg:#0f3a2e;--bad:#f09595;--badbg:#3a1717;--warn:#ef9f27;--warnbg:#3a2a0c;--info:#4f9dff;--visited:#b09aeb;}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;}
.triagewarn{position:sticky;top:0;z-index:10;background:var(--warnbg);color:var(--warn);font-size:13px;padding:8px 16px;text-align:center;}
.triagewarn code{background:rgba(0,0,0,.2);padding:1px 5px;border-radius:4px;}
.wrap{max-width:1520px;margin:0 auto;padding:24px;}
h1{font-size:20px;font-weight:500;margin:0 0 2px;}
.sub{color:var(--mut);font-size:13px;margin-bottom:18px;}
.bar{display:flex;align-items:center;gap:8px;margin-bottom:10px;flex-wrap:wrap;}
.bar span{font-size:13px;color:var(--mut);}
button{font:13px sans-serif;padding:4px 12px;border:0.5px solid var(--line);background:var(--card);
color:var(--ink);border-radius:8px;cursor:pointer;}
button.on{border-color:var(--ink);font-weight:500;}
.layout{display:flex;gap:16px;align-items:flex-start;}
.tablewrap{flex:1;min-width:0;overflow-x:auto;}
table{width:100%;border-collapse:collapse;font-size:13px;}
th{text-align:left;font-weight:400;color:var(--mut);padding:7px 8px;white-space:nowrap;user-select:none;}
th.sortable{cursor:pointer;}
th.sortable:hover{color:var(--ink);}
th.on{color:var(--ink);font-weight:500;}
.hint{font-size:13px;color:var(--mut);}
.tabs{display:flex;gap:2px;margin:0 0 16px;border-bottom:0.5px solid var(--line);}
.tab{padding:7px 14px;font-size:13px;color:var(--mut);text-decoration:none;border-bottom:2px solid transparent;margin-bottom:-0.5px;}
.runs{display:flex;flex-direction:column;gap:10px;}
.runcard{border:0.5px solid var(--line);border-radius:6px;padding:12px 14px;}
.runhead{display:flex;align-items:center;gap:10px;flex-wrap:wrap;font-size:13px;}
.badge{font-size:11px;padding:2px 8px;border-radius:10px;text-transform:uppercase;letter-spacing:.04em;}
.b-running{background:#1f6feb22;color:var(--info);} .b-done{background:#2ea04322;color:var(--good);}
.b-stalled{background:#d2992222;color:var(--warn);} .b-stopped{background:#f8514922;color:var(--bad);}
.b-unknown{background:#8b949e22;color:var(--mut);}
.recon{font-size:11px;color:var(--mut);border:0.5px dashed var(--line);padding:1px 6px;border-radius:8px;}
.phases{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0 0;}
.ph{font-size:11.5px;padding:2px 8px;border-radius:4px;background:var(--card,#8b949e11);color:var(--mut);}
.ph.ok{color:var(--good);} .ph.cur{color:var(--info);font-weight:600;} .ph.off{text-decoration:line-through;}
.runcard .cur{margin-top:8px;font-size:12.5px;color:#4f9dff;}
.runcard .err{margin-top:8px;font-size:12.5px;color:#f85149;}
.runcard details{margin-top:10px;font-size:12.5px;}
.runcard summary{cursor:pointer;color:var(--mut);}
table.runco{margin-top:8px;border-collapse:collapse;width:auto;}
table.runco td{padding:2px 14px 2px 0;font-size:12.5px;border:0;}
.s-scraped{color:#3fb950;} .s-too_thin{color:var(--mut);} .s-failed,.s-blocked{color:#f85149;}
.s-network_error{color:#d29922;} .s-pending{color:var(--mut);opacity:.7;}

/* launch panel — reuses .dcols/.dside from the company detail view */
.lp h3{margin:0 0 4px;font-size:13px;letter-spacing:.03em;text-transform:uppercase;color:var(--mut);}
.lp .lpnote{font-size:11.5px;color:var(--mut);line-height:1.5;margin:0 0 14px;}
.lp fieldset{border:0;padding:0;margin:0 0 14px;}
.lp label{display:flex;align-items:center;gap:7px;font-size:12.5px;margin:7px 0;cursor:pointer;}
.lp label.off{opacity:.4;cursor:not-allowed;}
.lp input[type=number]{width:74px;background:transparent;color:var(--ink);border:0.5px solid var(--line);
  border-radius:4px;padding:3px 6px;font:inherit;font-size:12.5px;}
.lp input[type=number]:disabled{opacity:.4;}
.lp .warn{font-size:11px;color:var(--warn);margin:-2px 0 6px 21px;line-height:1.45;}
.lp .argv{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11.5px;color:var(--mut);
  background:#8b949e11;border-radius:4px;padding:7px 9px;margin:0 0 10px;word-break:break-all;}
.lp button{width:100%;padding:8px;border-radius:6px;border:0.5px solid var(--line);
  background:var(--ink);color:var(--bg);font:inherit;font-size:13px;font-weight:600;cursor:pointer;}
.lp button:disabled{opacity:.45;cursor:default;}
.lp .lpmsg{font-size:12px;margin-top:9px;line-height:1.5;}
.lp .lpmsg.bad{color:#f85149;} .lp .lpmsg.good{color:#3fb950;}
.runcard .argvline{margin-top:6px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;
  font-size:11.5px;color:var(--mut);word-break:break-all;}
.tab:hover{color:var(--ink);}
.tab.on{color:var(--ink);font-weight:500;border-bottom-color:var(--ink);}
.metawrap{max-width:900px;}
.metalede{font-size:14px;line-height:1.6;color:var(--ink);margin:0 0 18px;}
.metatablewrap{overflow-x:auto;margin-bottom:6px;}
.metatable{width:auto;min-width:640px;}
.metatable th{font-size:12px;}
.metatable td{white-space:nowrap;}
.metatable .mgreen{color:var(--good);font-weight:600;}
.metatable .mred{color:var(--bad);font-weight:600;}
.metaspacer td{border-top:0.5px solid var(--line);padding:0;height:2px;}
.metanote{font-size:12px;color:var(--mut);margin:6px 0 20px;line-height:1.5;}
.metah{font-size:13px;font-weight:500;text-transform:uppercase;letter-spacing:.03em;color:var(--mut);margin:24px 0 10px;}
.metacols{display:grid;grid-template-columns:1fr 1fr;gap:24px;}
@media(max-width:720px){.metacols{grid-template-columns:1fr;}}
.metacolh{font-size:13px;font-weight:600;margin-bottom:8px;}
.metacols .kw{opacity:1;cursor:default;background:var(--card);}
.metacols .kw.gp{color:var(--good);}
.metacols .kw.bp{color:var(--bad);}
.metacols .kw.np{color:var(--ink);}
.metacols .kwpct{font-weight:600;}
td{padding:8px;border-top:0.5px solid var(--line);white-space:nowrap;}
tr.row{cursor:pointer;}
/* Keyboard focus on what a click picks: rows, sort headers, chips, bars (see keyboardable()). */
[data-kbd]:focus-visible,.cellbtn:focus-visible{outline:auto;outline-offset:-2px;}
.cellbtn{all:unset;cursor:pointer;display:inline-block;}
tr.row:hover td{background:var(--card);}
tr.sel td{background:var(--card);}
.name{font-weight:500;}
.pill{font-size:11px;padding:2px 8px;border-radius:10px;}
.g{color:var(--good);}.b{color:var(--bad);}.w{color:var(--warn);}
.mut{color:var(--mut);}.u{opacity:.6;}
.gp{background:var(--goodbg);color:var(--good);}.bp{background:var(--badbg);color:var(--bad);}.wp{background:var(--warnbg);color:var(--warn);}
.np{background:var(--line);color:var(--mut);}
.panel{width:340px;flex-shrink:0;background:var(--card);border:0.5px solid var(--line);border-radius:12px;padding:18px;position:sticky;top:16px;}
.panel h2{font-size:16px;font-weight:500;margin:0;}
.linkrow{margin-top:8px;margin-bottom:10px;padding-top:8px;border-top:0.5px solid var(--line);}
a.more{font-size:12px;color:var(--good);text-decoration:none;}
a.more:hover{text-decoration:underline;}
a.more.visited{color:var(--visited);}
h2 a.site,h1 a.site{color:var(--ink);text-decoration:none;}
h2 a.site:hover,h1 a.site:hover{color:var(--good);}
h2 a.site.visited,h1 a.site.visited{color:var(--visited);}
.starcell,.dislikecell{width:20px;text-align:center;cursor:pointer;}
.star{color:var(--line);font-size:14px;}
.star.on{color:var(--warn);}
.starcell:hover .star{color:var(--warn);opacity:.6;}
.starcell:hover .star.on{opacity:1;}
.thumb{font-size:13px;filter:grayscale(1);opacity:.35;}
.thumb.on{filter:none;opacity:1;}
.dislikecell:hover .thumb{opacity:.7;}
.dislikecell:hover .thumb.on{opacity:1;}
tr.row.disliked td{color:var(--mut);}
tr.row.disliked .name{text-decoration:line-through;}
.favtoggle.on{border-color:var(--warn);color:var(--warn);}
.tsearch{font-size:13px;padding:4px 10px;border-radius:8px;border:0.5px solid var(--line);background:var(--card);color:var(--ink);min-width:160px;}
.tsearch:focus{outline:none;border-color:var(--good);}
.panel .ind{font-size:12px;color:var(--mut);margin-bottom:8px;}
.panel .desc{font-size:13px;line-height:1.5;margin-bottom:14px;color:var(--ink);}
.profile{font-size:13px;line-height:1.5;color:var(--ink);margin-bottom:14px;max-height:340px;overflow-y:auto;}
.profile .psec{margin-bottom:10px;}
.profile .psec:last-child{margin-bottom:0;}
.profile .plab{display:block;font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:var(--mut);margin-bottom:2px;}
.profile .pconf{font-size:11px;color:var(--mut);margin-top:8px;}
.profile .pconf.low{color:var(--warn);}
.profile .pdead{font-size:13px;color:var(--mut);font-style:italic;}
.profile .pind{font-style:normal;color:var(--ink);white-space:nowrap;}
.verdictcard{font-size:14px;font-weight:600;padding:10px 12px;border-radius:8px;margin-bottom:14px;background:var(--bg);}
.row2{margin-bottom:10px;}
.row2 .l{font-size:12px;color:var(--mut);margin-bottom:2px;}
.trajrow{display:flex;gap:16px;}
.trajrow .l{font-size:11px;color:var(--mut);margin-bottom:2px;}
.kw{display:inline-flex;align-items:center;box-sizing:border-box;height:22px;font-size:11px;line-height:normal;padding:0 7px;border-radius:6px;margin:2px 2px 0 0;border:1px solid var(--line);color:var(--ink);}
.kw.gp{color:var(--good);}
.kw.bp{color:var(--bad);}
.kw.np{color:var(--mut);}
.roles{max-height:168px;overflow-y:auto;margin-bottom:2px;}
.roles:focus-visible{outline:auto;outline-offset:2px;}
.roles::-webkit-scrollbar{width:8px;}
.roles::-webkit-scrollbar-thumb{background:var(--line);border-radius:4px;}
.roles::-webkit-scrollbar-track{background:transparent;}
.empty{color:var(--mut);font-size:13px;padding:40px 0;text-align:center;}
.back{display:inline-block;color:var(--mut);text-decoration:none;font-size:13px;margin-bottom:14px;}
.back:hover{color:var(--ink);}
.detail h1{font-size:24px;margin:0 0 2px;display:flex;align-items:center;gap:10px;}
.dtriage{display:inline-flex;align-items:center;gap:2px;}
.dtriage .starcell,.dtriage .dislikecell{width:auto;cursor:pointer;line-height:1;}
.dtriage .star{font-size:18px;}
.dtriage .thumb{font-size:16px;}

.dcols{display:grid;grid-template-columns:1fr 340px;gap:18px;align-items:start;margin-top:16px;}
.dmain{display:block;min-width:0;max-height:calc(100vh - 32px);overflow-y:auto;}
.dmain>.card{margin-bottom:16px;}
.dmain>.card:last-child{margin-bottom:0;}
.dmain::-webkit-scrollbar{width:8px;}
.dmain::-webkit-scrollbar-thumb{background:var(--line);border-radius:4px;}
.dmain::-webkit-scrollbar-track{background:transparent;}
.dside{background:var(--card);border:0.5px solid var(--line);border-radius:12px;padding:14px;position:sticky;top:16px;max-height:calc(100vh - 32px);overflow-y:auto;}
.dside::-webkit-scrollbar{width:8px;}
.dside::-webkit-scrollbar-thumb{background:var(--line);border-radius:4px;}
.dside::-webkit-scrollbar-track{background:transparent;}
.card{background:var(--card);border:0.5px solid var(--line);border-radius:12px;padding:16px;}
.card.reviewcard{padding:0;}
.cardhead{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:8px;flex-wrap:wrap;}
.cardhead h3{font-size:13px;font-weight:500;color:var(--mut);text-transform:uppercase;letter-spacing:.03em;margin:0;}
.rolestoggle{font-size:12px;color:var(--good);cursor:pointer;}
.rolestoggle:hover{text-decoration:underline;}
.rolespanel{margin-top:12px;padding-top:12px;border-top:0.5px solid var(--line);}

.dgrid{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-bottom:6px;}
.dstat{background:var(--bg);border-radius:8px;padding:7px 8px;}
.dstat .l{font-size:9px;color:var(--mut);margin-bottom:2px;}
.dstat .v{font-size:14px;font-weight:500;}

.sidesection{margin:10px 0;padding-top:12px;border-top:0.5px solid var(--line);}
.sidesection h3{font-size:11px;font-weight:500;color:var(--mut);text-transform:uppercase;letter-spacing:.03em;margin:0 0 6px;}

.temporal .cardhead{margin-bottom:10px;}
.tbar:hover rect{opacity:0.9;}
.clearfilter{font-size:11px;padding:2px 8px;border-radius:6px;border:0.75px solid var(--line);background:var(--card);color:var(--ink);cursor:pointer;}
.clearfilter:hover{border-color:var(--ink);}
.burstdetail{margin-top:8px;display:flex;flex-direction:column;gap:8px;}
.burstitem{border-left:2px solid var(--bad);padding:2px 0 2px 9px;}
.burstwhen{font-size:12px;color:var(--ink);}
.burstsim{font-size:11px;color:var(--mut);margin:1px 0 4px;}
.burstshow{font-size:11px;padding:3px 9px;border-radius:6px;border:0.75px solid var(--bad);background:var(--card);color:var(--bad);cursor:pointer;}
.burstshow:hover{background:var(--badbg);}
.tempmetrics{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;margin-bottom:10px;}
.tempmetrics .dstat .v.burst{color:var(--bad);}
.tempmetrics .dstat .v.decline{color:var(--warn);}
.temphl{display:flex;gap:4px;margin-bottom:10px;}
.temphl button{font-size:11px;padding:3px 9px;border-radius:6px;border:0.75px solid var(--line);background:var(--bg);color:var(--mut);cursor:pointer;}
.temphl button.on{background:var(--good);color:#fff;border-color:var(--good);}
.tempwrap{position:relative;overflow-x:auto;border-radius:8px;}
.tempwrap::-webkit-scrollbar{height:8px;}
.tempwrap::-webkit-scrollbar-thumb{background:var(--line);border-radius:4px;}
.tempsvg{display:block;cursor:crosshair;}
.temptip{position:absolute;background:var(--bg);border:0.75px solid var(--line);border-radius:6px;padding:6px 8px;font-size:11px;line-height:1.5;color:var(--ink);pointer-events:none;white-space:nowrap;box-shadow:0 2px 8px rgba(0,0,0,.4);z-index:2;}
.temptip .tl{color:var(--mut);font-size:10px;margin-bottom:2px;}
.templegend{display:flex;gap:14px;font-size:11px;color:var(--mut);margin-top:6px;flex-wrap:wrap;}
.templegend .sw{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:4px;vertical-align:-1px;}
.templegend .ln{display:inline-block;width:14px;height:0;border-top:2px solid;margin-right:4px;vertical-align:3px;}

.verdict{border-radius:10px;padding:10px 12px;margin-bottom:10px;border:0.5px solid var(--line);background:var(--bg);}
.verdict.bp{background:var(--badbg);border-color:var(--bad);}
.verdict.wp{background:var(--warnbg);border-color:var(--warn);}
.verdict.gp{background:var(--goodbg);border-color:var(--good);}
.verdict .vlabel{font-size:14px;font-weight:600;margin-bottom:3px;}
.verdict.bp .vlabel{color:var(--bad);}
.verdict.wp .vlabel{color:var(--warn);}
.verdict.gp .vlabel{color:var(--good);}
.verdict .vdesc{font-size:11px;color:var(--mut);}
.flaglist{display:flex;flex-direction:column;gap:5px;margin-top:8px;}
.flag{font-size:11px;padding:4px 9px;border-radius:6px;}

.distchart{display:flex;flex-direction:column;gap:4px;}
.drow{display:grid;grid-template-columns:22px 1fr 50px;align-items:center;gap:5px;cursor:pointer;padding:1px 0;border-radius:6px;}
.drow:hover{background:var(--bg);}
.drow .dl{font-size:10px;color:var(--mut);text-align:right;}
.drow .dn{font-size:10px;color:var(--mut);white-space:nowrap;}
.dbar-track{background:var(--line);border-radius:4px;height:9px;overflow:hidden;}
.dbar{height:100%;border-radius:4px;min-width:2px;}
.dbar.s5,.dbar.s4{background:var(--good);}
.dbar.s3{background:var(--warn);}
.dbar.s2,.dbar.s1{background:var(--bad);}

.siglist{display:flex;flex-direction:column;gap:8px;}
.sigrow{border-left:2px solid var(--line);padding-left:8px;}
.sigrow.bad{border-left-color:var(--bad);}
.sigrow.warn{border-left-color:var(--warn);}
.sigrow.good{border-left-color:var(--good);}
.sigrow .sl{font-size:10px;color:var(--mut);margin-bottom:2px;text-transform:uppercase;letter-spacing:.02em;}
.sigrow .sv{font-size:12px;line-height:1.5;}

.reviewhead{position:sticky;top:0;background:var(--card);z-index:1;padding:16px 16px 10px;border-bottom:0.5px solid var(--line);}
.reviewbody{padding:10px 16px 16px;}
.rfilters{display:flex;gap:6px;margin-bottom:8px;flex-wrap:wrap;align-items:center;}
.rfilters button{display:inline-flex;align-items:center;height:22px;box-sizing:border-box;font-size:12px;line-height:normal;padding:0 10px;border-width:1px;}
.rfilters button.on{background:var(--line);border-color:var(--ink);}
.rsearch{margin-left:auto;font-size:12px;padding:3px 10px;border-radius:6px;border:0.75px solid var(--line);background:var(--bg);color:var(--ink);min-width:160px;}
.rsearch:focus{outline:none;border-color:var(--good);}
.kwfilters{display:flex;gap:6px;flex-wrap:wrap;}
.kwfilters .kw{cursor:pointer;background:var(--card);border-color:var(--line);}
.kwfilters .kw.on{background:var(--line);}
.kwfilters .kw.gp.on{border-color:var(--good);}
.kwfilters .kw.bp.on{border-color:var(--bad);}
.kwfilters .kw.np.on{border-color:var(--ink);}
.kwpct{margin-left:5px;opacity:0.88;font-variant-numeric:tabular-nums;font-size:10px;}
.kwbh{margin-left:2px;color:var(--good);font-weight:700;}
.kwlegend{font-size:10.5px;color:var(--mut);line-height:1.4;text-align:right;margin-top:4px;}
/* the active-filter status line: "<count> · <filters> · [clear]" */
.filterstatus{display:flex;align-items:center;gap:8px;margin-top:8px;font-size:13px;color:var(--ink);flex-wrap:wrap;}
.filterstatus b{font-weight:600;}
.fstext{color:var(--ink);}
.fscount{font-weight:600;color:var(--good);}
.review{border-top:0.5px solid var(--line);padding:12px 0;}
.review:first-child{border-top:0;}
.review .meta{font-size:12px;color:var(--mut);margin-bottom:6px;display:flex;gap:8px;align-items:center;}
.review .stars{color:var(--warn);font-weight:500;}
.review .date{color:var(--ink);font-weight:500;}
.review .txt{font-size:13px;line-height:1.6;}
.review .txt b{font-weight:500;}
.review .txt mark{background:var(--warnbg);color:var(--ink);border-radius:3px;padding:0 2px;font-weight:600;}
.review .txt .pos{color:color-mix(in srgb, var(--good) 35%, var(--ink));}
.review .txt .neg{color:color-mix(in srgb, var(--bad) 35%, var(--ink));}
.loadmore{display:block;margin:14px auto 0;font-size:12px;padding:6px 16px;border-radius:8px;background:var(--card);border:0.5px solid var(--line);color:var(--ink);cursor:pointer;}
.loadmore:hover{border-color:var(--good);color:var(--good);}
@media(max-width:820px){.dcols{grid-template-columns:1fr;}.dside{position:static;max-height:none;}.dmain{max-height:none;overflow-y:visible;}}
</style></head><body><div class="wrap">
<div id="app"></div>
</div>
<script>
const DATA = __DATA__;
// Per-company triage state (liked / disliked / visited-site / visited-detail), loaded once from
// var/caches/triage.db via the backend (src/serve.py). Keyed by eid so it survives company-name changes.
let TRIAGE={};
let favoritesOnly=false;
let tableSearch="";
// True once we've confirmed writes aren't reaching the backend (wrong server, or opened via
// file://) — surfaced as a banner so a toggle that LOOKS like it saved doesn't silently vanish
// on reload. Sticky for the session: once broken, stays flagged even if a later call succeeds.
let triageBroken=false;
function showTriageWarning(){
  if(document.getElementById("triageWarn")) return;
  const d=document.createElement("div");
  d.id="triageWarn"; d.className="triagewarn";
  d.innerHTML="⚠ likes/dislikes aren't being saved — this page isn't talking to the backend. "+
    "Open it via <code>./build.sh</code> (not a plain file or <code>python -m http.server</code>) and reload.";
  document.body.prepend(d);
}
async function loadTriage(){
  try{
    const res=await fetch("/triage");
    if(!res.ok) throw new Error("bad status "+res.status);
    TRIAGE=await res.json();
  }catch(e){ TRIAGE={}; triageBroken=true; showTriageWarning(); }
  route();  // re-render whichever view is active now that triage state is in
}
function triageOf(eid){ return TRIAGE[eid]||{liked:false,disliked:false,visited_site:false,visited_detail:false}; }
async function persistTriage(eid,field,value){
  TRIAGE[eid]={...triageOf(eid),[field]:value};
  try{
    const res=await fetch("/triage",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({eid,field,value})});
    if(!res.ok) throw new Error("bad status "+res.status);
  }catch(e){ triageBroken=true; showTriageWarning(); }
}
// liked/disliked are mutually exclusive (thumbs up XOR thumbs down) — setting one clears the other.
// Re-render whichever view is showing this toggle. The table can just re-render wholesale; the
// detail page can't — renderDetail() re-fetches temporal/review data and would blow away any
// active review filter/scroll position, so patch its two triage icons in place instead.
function refreshTriageUI(eid){
  if(currentDetailName && byName(currentDetailName)&&byName(currentDetailName).eid===eid){
    const {liked,disliked}=triageOf(eid);
    const starEl=document.querySelector(".dtriage .starcell"), thumbEl=document.querySelector(".dtriage .dislikecell");
    if(starEl){ starEl.querySelector(".star").classList.toggle("on",liked); starEl.title=liked?"liked":"mark as liked"; }
    if(thumbEl){ thumbEl.querySelector(".thumb").classList.toggle("on",disliked); thumbEl.title=disliked?"disliked":"mark as disliked"; }
  }else{
    render();
  }
}
function toggleLike(eid,evt){
  evt.stopPropagation();  // don't also trigger the row's pick()
  const next=!triageOf(eid).liked;
  persistTriage(eid,"liked",next);
  if(next) persistTriage(eid,"disliked",false);
  refreshTriageUI(eid);
}
function toggleDislike(eid,evt){
  evt.stopPropagation();
  const next=!triageOf(eid).disliked;
  persistTriage(eid,"disliked",next);
  if(next) persistTriage(eid,"liked",false);
  refreshTriageUI(eid);
}
function markVisited(eid,field){
  // Fired from links that navigate away (new tab or #company= hash) — don't force a
  // re-render here, it would blank the panel/detail view mid-navigation. The state is
  // still saved; it just shows on the NEXT render (row reselect, page reload, etc).
  if(!triageOf(eid)[field]) persistTriage(eid,field,true);
}
const fmtPct = v => v==null?"—":Math.round(v*100)+"%";
const fmtNum = v => v==null?"—":(+v).toFixed(2);
// Our computed average minus Glassdoor's published composite. Positive = Glassdoor UNDER-rates
// this company vs its own reviews (the gem this filter hunts, shown green); negative = Glassdoor
// OVER-rates it. Computed avg is the reference point, not Glassdoor.
function gdDelta(r){
  if(r.avg==null||r.published==null) return '<span class="mut">—</span>';
  const d=r.avg-r.published, s=(d>0?"+":"")+d.toFixed(2);
  const c=d>=0.15?"g":d<=-0.15?"b":"";
  return `<span class="${c}" title="avg ${r.avg} − Glassdoor ${r.published}">${s}</span>`;
}
const esc = s => (""+s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
// The About-card body: the LLM profile (what/mission/culture, expanded, scrolls within the card)
// when present, else the one-line description, else nothing. Cached profiles always render here —
// generation is gated by --profile, display never is.
function profileHtml(r){
  const p=r.profile;
  if(p&&p.siteDead){
    // Domain confirmed via Glassdoor, but the company's own site wouldn't load (dead DNS/expired
    // cert/parked). That's a finding, not a missing description — show it as a status.
    const ind=p.industry?` <span class="pind">${esc(p.industry)}</span>`:"";
    return `<div class="profile"><div class="pdead">⚠ Company website (${esc(r.website||p.domain||"")}) was unreachable — no profile could be read from it.${ind}</div></div>`;
  }
  if(p&&p.what){
    const sec=(lab,txt)=>txt?`<div class="psec"><span class="plab">${lab}</span>${esc(txt)}</div>`:"";
    const conf=p.confidence==="low"
      ? `<div class="pconf low">low confidence — thin sources; verify${(p.sources&&p.sources.length)?" ("+p.sources.map(esc).join(", ")+")":""}</div>`
      : (p.sources&&p.sources.length)?`<div class="pconf">sources: ${p.sources.map(esc).join(", ")}</div>`:"";
    return `<div class="profile">${sec("What they do",p.what)}${sec("Mission",p.mission)}${sec("Culture",p.culture)}${conf}</div>`;
  }
  return r.description?`<div class="desc">${esc(r.description)}</div>`:"";
}
// Best link for a company name to point at: its real site (Glassdoor's own record) first,
// else its Wikipedia page, else a plain Google search — always SOMEWHERE useful to click.
function siteUrl(r){
  if(r.website) return r.website.startsWith("http")?r.website:`https://${r.website}`;
  if(r.wiki) return `https://en.wikipedia.org/wiki/${encodeURIComponent(r.name.replace(/ /g,"_"))}`;
  return `https://www.google.com/search?q=${encodeURIComponent(r.name)}`;
}
const siteLabel = r => r.website?"website":r.wiki?"wikipedia":"search";
// Detail-page verdict: count how many independent trust signals point the same suspicious
// direction. A rough rule of thumb, not the final score — but it turns a data dump into a
// one-line read. Each check only fires when its underlying data is actually present (no
// signal ≠ a clean signal).
function trustFlags(r){
  const flags=[];
  if(r.leaver_gap!=null&&r.leaver_gap<-1.5) flags.push(["leavers disagree sharply with current staff","bad"]);
  // "still rate it highly" must mean the LEVEL is actually high — a small gap over a low base isn't
  // warmth (leavers at 2.9 vs current 3.1 has gap -0.2 but nobody rates it highly). Gate on leaver_avg.
  else if(r.leaver_avg!=null&&r.leaver_avg>=3.5&&r.leaver_gap!=null&&r.leaver_gap>=-1.0) flags.push(["leavers still rate it highly","good"]);
  if(r.burst_flagged) flags.push([`${r.burst_count} templated review-volume burst${r.burst_count===1?"":"s"}`,"bad"]);
  else if(r.burst_count===0) flags.push(["no review bursts detected","good"]);
  if(r.length_band&&r.length_band.startsWith("far below")) flags.push(["5★ reviews are suspiciously short","bad"]);
  if(r.current_employee_pct!=null&&r.current_employee_pct>0.9) flags.push(["5★ reviews almost all from current staff","warn"]);
  if(r.subrating_variance!=null&&r.subrating_variance<0.15) flags.push(["5★ sub-ratings look lazily maxed out","warn"]);
  // curve jaggedness: a bumpy star distribution usually means real, uncoordinated opinions —
  // an implausibly smooth one is the profile padding produces. Independent of the average itself.
  if(r.jaggedness!=null&&r.jaggedness<0.4) flags.push(["star distribution unusually smooth for this review count","warn"]);
  else if(r.jaggedness!=null&&r.jaggedness>1.5) flags.push(["star distribution has natural bumps, not overly smoothed","good"]);
  return flags;
}
function trustVerdict(r){
  const flags=trustFlags(r);
  const bad=flags.filter(f=>f[1]==="bad").length, warn=flags.filter(f=>f[1]==="warn").length;
  if(bad>=2) return ["⚠ Likely inflated","bp",`${bad} signal${bad===1?"":"s"} suggest the rating is propped up by something other than genuine satisfaction.`];
  if(bad===1||warn>=2) return ["◐ Worth a closer look","wp","Mixed signals — not clearly gamed, but not clean either."];
  if(flags.some(f=>f[1]==="good")) return ["✓ Looks clean","gp","Independent signals agree with the published rating."];
  return ["— Not enough data","","Too few reviews in some cohorts to judge naturalness confidently."];
}
// trajectory is now a regression slope in stars/YEAR (~±0.3 scale), gated by significance.
const arrow = t => t==null?"":t>0.15?"↑↑":t>0?"↑":t<-0.15?"↓↓":"↓";
const hiringRel = r => (r.hire_core||0)+(r.hire_adjacent||0);   // total roles I'd take, right now
function verdict(r){
  if(r.spread!=null&&r.spread>0.15) return ["mixed","wp"];
  // only flag sliding when the decline is statistically real
  if(r.traj_sig&&r.trajectory!=null&&r.trajectory<-0.10) return ["sliding","bp"];
  if(r.leaver_gap!=null&&r.leaver_gap<-1.5) return ["propped","bp"];
  // the target: a trustworthy company that is ALSO hiring a role I could take right now.
  // r.avg is the RAW histogram mean, which runs ~0.15 below Glassdoor's published composite in
  // this corpus (the weighting inflates). 4.25 raw ≈ the old published-4.4 bar (~top quartile).
  const great=r.avg>=4.25&&r.recommend>=0.85&&(r.leaver_gap==null||r.leaver_gap>-1.0)&&r.keywords_green>=7;
  if(great&&r.hire_core>0) return ["★ apply","gp"];
  if(great) return ["outlier","gp"];
  if(r.hire_core>0) return ["hiring","gp"];
  return ["",""];
}
// Numeric rank for sorting the verdict column: best (apply now) high, worst (propped) low, so a
// descending sort leads with the companies worth acting on. Derived from verdict()'s label.
const _VRANK={"★ apply":6,"outlier":5,"hiring":4,"":3,"mixed":2,"sliding":1,"propped":0};
function verdictRank(r){const v=verdict(r)[0];return _VRANK[v]??3;}
// Each column: [display label, sortField, defaultDir]. The header IS the sort control — click to
// sort by it, click again to flip. sortField null = not sortable (verdict is derived). defaultDir
// is the natural first click: -1 ascending (names A-Z), +1 descending (higher-is-better metrics).
const COLS=[
  ["company","name",-1],["avg","avg",1],["rec","recommend",1],
  ["leaver-gap","leaver_gap",1],["SW","surplus_warmth",1],["Ω","omega",1],["trajectory","trajectory",1],
  ["keywords","keywords_green",1],["hiring","hire_core",1],["verdict","verdict",1],["★","",0],["👎","",0],
];
let sortKey="leaver_gap", sortDir=1, selected=null;
const byName = name => DATA.find(x=>x.name===name);
function cmp(a,b,key){
  // nulls always sink to the bottom regardless of direction
  const av=a[key], bv=b[key];
  if(av==null&&bv==null)return 0;
  if(av==null)return 1; if(bv==null)return -1;
  if(typeof av==="string")return sortDir*(av<bv?-1:av>bv?1:0);
  return sortDir*(bv-av);
}
function sorted(){
  let rs=[...DATA];
  if(favoritesOnly) rs=rs.filter(r=>triageOf(r.eid).liked);
  if(tableSearch) rs=rs.filter(r=>r.name.toLowerCase().includes(tableSearch)||(r.keywords||[]).some(k=>k.term.toLowerCase().includes(tableSearch)));
  if(sortKey==="verdict"){
    // verdict is derived, not a stored field — sort by its rank (apply-now high, propped low)
    rs.sort((a,b)=>sortDir*(verdictRank(b)-verdictRank(a)));
  } else if(sortKey==="trajectory"){
    // significant trends first (the data can stand behind them), then "not established", nulls last
    rs.sort((a,b)=>{
      const as=a.traj_sig&&a.trajectory!=null, bs=b.traj_sig&&b.trajectory!=null;
      if(as!==bs)return as?-1:1;
      return cmp(a,b,"trajectory");
    });
  } else rs.sort((a,b)=>cmp(a,b,sortKey));
  return rs;
}
function headerSort(key){
  if(!key)return;                                  // verdict column isn't sortable
  if(key===sortKey){sortDir=-sortDir;}             // same column → flip direction
  else{sortKey=key; sortDir=(COLS.find(c=>c[1]===key)||[,,1])[2];}  // new column → its natural dir
  render();
}
// gap = ex - current (higher/closer-to-0 = leavers stayed warm = good; very negative = propped)
function tdGap(v){if(v==null)return "—";const c=v>-1.0?"g":v<-1.5?"b":"";return `<span class="${c}">${fmtNum(v)}</span>`;}
// surplus_warmth: leavers rate it warmer (+) or colder (−) than its perk-density predicts.
// Positive is the outlier we want; ≥+0.5 is the top-decile "compass" hit, ≤−0.5 the anti-outlier.
function tdSurplus(v){if(v==null)return "—";const c=v>=0.5?"g":v<=-0.5?"b":"";return `<span class="${c}">${v>0?"+":""}${fmtNum(v)}</span>`;}
// Ω — the pinned composite: 0.60·z(SW) − 0.20·z(perk) + 0.20·z(neg/pos ratio), minus 0.5 for a terse
// profile and 0.5 for an inverted ratio; gated to avg≥3.8. Corpus-relative, so it's a within-pool
// standing (change the pool, the numbers move). "—" for anything that misses the avg gate or lacks SW.
function tdOmega(v){if(v==null)return '<span class="mut">—</span>';const c=v>=0.6?"g":v<=-0.6?"b":"";return `<span class="${c}" title="Ω composite (avg≥3.8 gate; SW − perk + neg/pos, docked for terse/inverted)">${v>0?"+":""}${fmtNum(v)}</span>`;}
// A warm SW built partly on leavers who left FAST is worth a caveat: warmth ≠ retention. But short
// tenure is usually innocent (student workers graduate, growth-stage churn, layoffs), and the tenure
// data is coarse (Glassdoor buckets, not months), so this is a neutral footnote, never a demerit.
// Fires only when SW is warm (>=+0.3) and >40% of dated leavers were gone inside a year.
// A tiny 10-cell curve showing where a company's avg review length sits in the corpus (0 = tersest).
// The lit cell is its percentile bin; the leftmost bins are the hollow/placeholder floor.
function wordsCurve(pct){
  if(pct==null) return "";
  const lit=Math.min(9,Math.floor(pct/10));
  let s="";
  for(let i=0;i<10;i++){
    const on=i===lit;
    s+=`<span style="display:inline-block;width:5px;height:10px;margin-right:1px;vertical-align:middle;border-radius:1px;background:${on?(pct<=3?'var(--warn)':'var(--ink)'):'var(--line)'}"></span>`;
  }
  return `<span title="${pct}th percentile of corpus avg review length">${s}</span>`;
}
function swTenureFootnote(r){
  if(r.surplus_warmth==null||r.surplus_warmth<0.3) return "";
  const p=r.leaver_under1yr_pct;
  if(p==null||p<40) return "";
  return `<div class="mut" style="margin-top:3px;font-size:11px">↳ but ${Math.round(p)}% of leavers left within a year — warm exits, short tenures (graduating student staff, growth-stage churn, or layoffs?). Warmth isn't retention; check which.</div>`;
}
// SW is the raw residual shrunk toward 0 by n/(n+25) so thin leaver pools can't top the sort on a
// few cheerful ex-employees. Show the pool size, and when the raw residual was pulled down materially
// (thin pool), name it — a big residual on a small pool is a rumor until the pool deepens.
function swShrinkFootnote(r){
  const n=r.leaver_n, raw=r.surplus_warmth_raw;
  if(n==null) return "";
  let s=`<div class="mut" style="margin-top:3px;font-size:11px">↳ on ${n} leaver reviews`;
  if(raw!=null && Math.abs(raw-r.surplus_warmth)>=0.15)
    s+=`; raw residual ${raw>0?"+":""}${fmtNum(raw)}, shrunk for the thin pool`;
  return s+`.</div>`;
}
// Lead with Winnow's own computed average (the real signal); when Glassdoor's published rating
// diverges (capped companies), show it small alongside — that gap IS the signal.
function tdAvg(r){
  const p=r.published, w=r.avg;
  if(w==null) return p==null?"—":(""+p);
  if(p!=null && p!==w) return `${w} <span class="mut" title="Glassdoor's own published rating">(${p})</span>`;
  return ""+w;
}
function tdTraj(r){
  const t=r.trajectory;
  if(t==null)return "—";
  // not significant = the data can't establish a trend; show greyed "unclear", don't bold a direction
  if(!r.traj_sig)return `<span class="mut" title="p=${r.traj_p} — trend not established">~ ${(t>0?"+":"")+t.toFixed(2)}<span class="u">?</span></span>`;
  const c=t<-0.10?"b":t>0.05?"g":"";
  return `<span class="${c}" title="${r.traj_span}y, p=${r.traj_p}">${(t>0?"+":"")+t.toFixed(2)}/yr ${arrow(t)}</span>`;
}
// Open roles I could take right now: core in green (my target), adjacent muted. Blank = not checked.
function tdHire(r){
  if(r.hire_total==null)return '<span class="mut">—</span>';
  if(!r.hire_core&&!r.hire_adjacent)return '<span class="mut" title="'+r.hire_total+' open, none relevant">·</span>';
  const t=(r.hire_titles||[]).slice(0,4).join(", ");
  const core=r.hire_core?`<span class="g">${r.hire_core}c</span>`:"";
  const adj=r.hire_adjacent?`<span class="mut">${r.hire_core?" · ":""}${r.hire_adjacent}a</span>`:"";
  return `<span title="${esc(t)}">${core}${adj}</span>`;
}
function onTableSearchInput(val){ tableSearch=val.trim().toLowerCase(); render(); }
function toggleFavoritesOnly(){ favoritesOnly=!favoritesOnly; render(); }
function renderTable(){
  const rs=sorted();
  // The search input lives inside this innerHTML block, so a naive full replace on every
  // keystroke destroys and recreates it — the browser drops focus and the user has to
  // re-click before typing the next character. Save/restore focus + cursor around the
  // swap, same fix as renderReviews() already uses for its own search box.
  const activeEl=document.activeElement;
  const restoreSearch=activeEl&&activeEl.classList&&activeEl.classList.contains("tsearch");
  const selStart=restoreSearch?activeEl.selectionStart:null;
  const selEnd=restoreSearch?activeEl.selectionEnd:null;
  document.getElementById("app").innerHTML=`
<h1>Winnow</h1><div class="sub">${DATA.length} companies through the lens — sort, then click a row to drill in.</div>
${tabBar("companies")}
<div class="bar">
  <span class="hint">click a column header to sort</span>
  <input class="tsearch" type="search" placeholder="search company or keyword…" value="${esc(tableSearch)}" oninput="onTableSearchInput(this.value)">
  <button class="favtoggle${favoritesOnly?' on':''}" onclick="toggleFavoritesOnly()">★ liked only</button>
  <span style="margin-left:auto" id="count"></span>
</div>
<div class="layout">
  <div class="tablewrap"><table><thead id="thead"></thead><tbody id="tbody"></tbody></table></div>
  <div class="panel" id="panel"><div class="empty">Click a company to see its full read.</div></div>
</div>`;
  if(restoreSearch){
    const input=document.querySelector(".tsearch");
    if(input){ input.focus(); if(selStart!=null) input.setSelectionRange(selStart,selEnd); }
  }
  document.getElementById("count").textContent=rs.length+(rs.length===DATA.length?" companies":` of ${DATA.length} companies`);
  // Headers ARE the sort controls: click to sort, click again to flip; active one shows ▲/▼.
  document.getElementById("thead").innerHTML="<tr>"+COLS.map(([l,key])=>{
    if(!key)return `<th>${l}</th>`;
    const on=key===sortKey, ind=on?(sortDir>0?" ▼":" ▲"):"";
    return `<th class="sortable${on?' on':''}" onclick="headerSort('${key}')"${on?` aria-sort="${sortDir>0?'descending':'ascending'}"`:''}>${l}${ind}</th>`;
  }).join("")+"</tr>";
  document.getElementById("tbody").innerHTML=rs.map((r,i)=>{
    const [vl,vc]=verdict(r);
    const vcell=vl?`<span class="pill ${vc}">${vl}</span>`:'<span style="color:var(--mut)">clean</span>';
    const {liked,disliked}=triageOf(r.eid);
    return `<tr class="row ${selected===r.name?'sel':''}${disliked?' disliked':''}" onclick="pick('${encodeURIComponent(r.name)}')">
      <td class="name">${r.name}</td><td>${tdAvg(r)}</td><td>${fmtPct(r.recommend)}</td>
      <td>${tdGap(r.leaver_gap)}</td><td>${tdSurplus(r.surplus_warmth)}</td><td>${tdOmega(r.omega)}</td><td>${tdTraj(r)}</td>
      <td>${r.keywords_green??"—"}/10</td><td>${tdHire(r)}</td><td>${vcell}</td>
      <td class="starcell"><button class="cellbtn" onclick="toggleLike('${r.eid}',event)" title="${liked?'liked':'mark as liked'}" aria-label="Like ${r.name}" aria-pressed="${liked}"><span class="star${liked?' on':''}">★</span></button></td>
      <td class="dislikecell"><button class="cellbtn" onclick="toggleDislike('${r.eid}',event)" title="${disliked?'disliked':'mark as disliked'}" aria-label="Dislike ${r.name}" aria-pressed="${disliked}"><span class="thumb${disliked?' on':''}">👎</span></button></td></tr>`;
  }).join("");
}
function render(){ renderTable(); }

// --- tabs + meta analysis --------------------------------------------------
function tabBar(active){
  const tab=(id,label)=>`<a class="tab${active===id?' on':''}" href="#${id==='companies'?'':id}">${label}</a>`;
  return `<div class="tabs">${tab("companies","Companies")}${tab("meta","Meta analysis")}${tab("runs","Runs")}</div>`;
}
// Academic = the company is a school/university, not a normal employer. Same rule the meta prose
// leans on: industry names a college/university/education/school, OR two of its keyword chips are
// campus-life terms. Universities scrape as high-rating outliers but are their own universe — the
// meta view lets you read the corpus with and without them.
const ACAD_KW=new Set(["faculty","professors","professor","university","campus","students",
  "student worker","student workers","academic","institution","tenure","teaching","adjunct",
  "provost","beautiful campus","college","dean","semester","classroom"]);
function isAcademic(r){
  const ind=((r.industry||"")+" "+(r.sector||"")).toLowerCase();
  if(/colleg|universit|education|schools/.test(ind)) return true;
  const kws=(r.keywords||[]).map(k=>k.term);
  return kws.filter(t=>ACAD_KW.has(t)).length>=2;
}
// Size band from sizeRaw (the only size we have, from discover.py's pool). Three bands the corpus
// actually spans: 51-200 (small), 201-500 (mid), 501-1000 (large). Order the /51/ test last so
// "51 to 200" doesn't get mis-hit by the 201/501 substrings.
function sizeBucket(r){
  const s=(r.size||"").toLowerCase();
  if(/501/.test(s)) return "large";
  if(/201/.test(s)) return "mid";
  if(/51 to|101|151/.test(s)) return "small";
  return null;
}
const SIZE_LABEL={small:"51–200",mid:"201–500",large:"501–1000"};
function greenCount(r){ return (r.keywords||[]).filter(k=>k.color==="green").length; }
function redCount(r){ return (r.keywords||[]).filter(k=>k.color==="red").length; }
function mean(a){ a=a.filter(v=>v!=null); return a.length? a.reduce((x,y)=>x+y,0)/a.length : null; }
function fmt(x,d){ return x==null? "—" : x.toFixed(d==null?2:d); }

function renderMeta(){
  const rows=DATA.filter(r=>sizeBucket(r));
  const cell=(pred)=>{
    const g=rows.filter(pred);
    return {n:g.length, green:mean(g.map(greenCount)), red:mean(g.map(redCount)),
            avg:mean(g.map(r=>r.avg)), gap:mean(g.map(r=>r.leaver_gap)),
            rec:mean(g.map(r=>r.recommend))};
  };
  const small=cell(r=>sizeBucket(r)==="small");
  const mid  =cell(r=>sizeBucket(r)==="mid");
  const large=cell(r=>sizeBucket(r)==="large");
  const acad =cell(r=>isAcademic(r));

  // leaver-gap is negative (ex-employees rate lower); a SMALLER gap = warmer leavers = better,
  // so the least-negative cell is the standout. Show it with sign, greener when closer to 0.
  const gapCell=(v)=>v==null?"—":`<span class="${v>=-0.9?'mgreen':v<=-1.2?'mred':''}">${v.toFixed(2)}</span>`;
  const row=(label,c,note)=>`<tr><td class="name">${label}</td><td>${c.n}</td>`+
    `<td>${fmt(c.avg)}</td><td>${c.rec==null?"—":Math.round(c.rec*100)+"%"}</td>`+
    `<td>${gapCell(c.gap)}</td>`+
    `<td class="mgreen">${fmt(c.green,1)}</td><td class="mred">${fmt(c.red,1)}</td>`+
    `<td class="mut">${note||""}</td></tr>`;

  // top keywords per band, excluding academia — the "outside the university universe" view
  function topKw(pred,limit){
    const df={}, pros={};
    rows.filter(pred).forEach(r=>(r.keywords||[]).forEach(k=>{
      df[k.term]=(df[k.term]||0)+1;
      if(k.prosShare!=null){ (pros[k.term]=pros[k.term]||[]).push(k.prosShare); }
    }));
    return Object.entries(df).sort((a,b)=>b[1]-a[1]).slice(0,limit).map(([term,c])=>{
      const ps=pros[term]; const p=ps&&ps.length? Math.round(100*mean(ps)):null;
      const cls=p==null?"np":p>=60?"gp":p<=40?"bp":"np";
      return `<span class="kw ${cls}">${term} <span class="mut">${c}</span>${p==null?"":` <span class="kwpct">${p}%</span>`}</span>`;
    }).join("");
  }
  const smKw=topKw(r=>sizeBucket(r)==="small"&&!isAcademic(r),20);
  const mdKw=topKw(r=>sizeBucket(r)==="mid"&&!isAcademic(r),20);

  document.getElementById("app").innerHTML=`
<h1>Winnow</h1><div class="sub">Meta analysis — company size vs. the trust signals, across the whole corpus.</div>
${tabBar("meta")}
<div class="metawrap">
  <p class="metalede"><b>Company size doesn't predict quality.</b> Across all three bands the average
  is a flat ~4.0 and the leaver-gaps land close together — the size you filter on can't tell good
  from bad. The <b>51–200 band was long excluded as a presumed burnout band; the data refutes that</b>
  — at no sample size does it score worse than mid on any trust signal. (An early small sample looked
  dramatically better, but the finding regressed toward mid as the sample grew — small ≈ mid, not
  small ≫ mid.) The burnout companies exist, but they self-exclude at the rating floor before we ever
  scrape them, so the floor does the screening headcount can't. Separately, the 501–1000 band is
  inflated by <b>universities</b>: high-rated, warmest leavers, but their own universe, and they name
  the fewest green topics (the love is diffuse, not pinned to specific keywords). Takeaway: filter on
  the trust signals, not on size.</p>

  <div class="metatablewrap"><table class="metatable"><thead><tr>
    <th>segment</th><th># companies</th><th>avg rating</th>
    <th title="share of reviews that recommend the company">recommend</th>
    <th title="ex-employee avg minus current-employee avg (negative = leavers rate lower). Closer to 0 = warmer leavers = more trustworthy.">leaver-gap</th>
    <th title="mean count of green chips — ≥60% of the topic's mentions filed under Pros">green kw</th>
    <th title="mean count of red chips — ≤40% pros">red kw</th><th></th>
  </tr></thead><tbody>
    ${row("Small (51–200)",small,"not a burnout band — ≈ mid")}
    ${row("Mid (201–500)",mid)}
    ${row("Large (501–1000)",large)}
    <tr class="metaspacer"><td colspan="8"></td></tr>
    ${row("Academia only",acad,"high rating, fewest green topics")}
  </tbody></table></div>
  <div class="metanote">leaver-gap is the standout: least-negative (warmest leavers) is best, greened here.
  green / red = pros-box verdict per keyword (not star rating) — a green chip is a topic reviewers
  mostly filed under <b>Pros</b>, red mostly under <b>Cons</b>.</div>

  <h3 class="metah">What people talk about, by size (outside academia)</h3>
  <div class="metacols">
    <div><div class="metacolh">Small (51–200)</div><div class="kwfilters">${smKw}</div></div>
    <div><div class="metacolh">Mid (201–500)</div><div class="kwfilters">${mdKw}</div></div>
  </div>
  <div class="metanote">Each chip: term · # of companies it appears in · % of its mentions in Pros.</div>
</div>`;
}
function pick(enc){
  const name=decodeURIComponent(enc); selected=name;
  document.querySelectorAll("tr.row").forEach(tr=>tr.classList.remove("sel"));
  const idx=sorted().findIndex(x=>x.name===name);
  if(idx>=0) document.querySelectorAll("tr.row")[idx]?.classList.add("sel");
  const r=byName(name);
  // ★ still high requires the leaver LEVEL to clear the warmth floor (3.5), not just a small gap —
  // otherwise a low-base company with a narrow gap wears a green "still high" it hasn't earned.
  const gapFlag=r.leaver_gap==null?"":(r.leaver_avg!=null&&r.leaver_avg>=3.5&&r.leaver_gap>-1.0)?'<span class="g">★ still high</span>':r.leaver_gap<-1.5?'<span class="b">⚠ propped</span>':"";
  // trajectory shows recent + lifetime slopes; only a SIGNIFICANT slope gets a direction word
  const trendTxt=(s,sig,p)=>s==null?"—":(sig?`<b>${(s>0?"+":"")+s.toFixed(2)}★/yr</b> ${s>0?'<span class="g">rising</span>':'<span class="b">sliding</span>'}`:`<span class="mut">${(s>0?"+":"")+s.toFixed(2)}★/yr · trend not established${p!=null?` (p=${p})`:""}</span>`);
  const recentTxt=trendTxt(r.trajectory,r.traj_sig,r.traj_p);
  const lifeTxt=trendTxt(r.traj_life,r.traj_life_sig,null);
  const kws=(r.keywords||[]).slice().sort((a,b)=>(b.reviews||0)-(a.reviews||0)).slice(0,8).map(k=>{const c=k.color==="green"?"gp":k.color==="red"?"bp":"";return `<span class="kw ${c}">${k.term}</span>`;}).join("");
  const descTxt=profileHtml(r);
  const tv=trustVerdict(r);
  // open roles — show EVERY open title always (no collapse), greening the ones I'd take
  // (core/adjacent), the rest grey. Relevant titles sort first (built that way in hiring.summarize),
  // so the green leads. '—' = not checked.
  let hireTxt;
  if(r.hire_total==null) hireTxt='<span class="mut">not checked</span>';
  else if(!r.hire_total) hireTxt='<span class="mut">0 open roles</span>';
  else {
    const all=r.hire_all||[];
    const chips=all.map(o=>`<span class="kw ${o.tier?'gp':'np'}">${esc(o.t)}</span>`).join("");
    const note=`<span class="mut"> (${r.hire_core||0} core · ${r.hire_adjacent||0} adj of ${r.hire_total} open)</span>`;
    // scroll past a few rows of chips so a 40-role company can't balloon the card; green sorts first.
    hireTxt=`<div class="roles" tabindex="0" aria-label="Open roles">${chips}</div>${note}`;
  }
  const siteVisited=triageOf(r.eid).visited_site, detailVisited=triageOf(r.eid).visited_detail;
  document.getElementById("panel").innerHTML=`
    <h2><a href="${siteUrl(r)}" target="_blank" rel="noopener" class="site${siteVisited?' visited':''}" title="${siteLabel(r)}" onclick="markVisited('${r.eid}','visited_site')">${r.name} ↗</a></h2>
    <div class="linkrow"><a href="#company=${enc}" class="more${detailVisited?' visited':''}" onclick="markVisited('${r.eid}','visited_detail')">Full breakdown + reviews →</a></div>
    <div class="ind">${r.reviews} reviews${r.industry?" · "+r.industry:""}${r.size?" · "+esc(r.size):""}</div>${descTxt}
    <div class="verdictcard ${tv[1]}">${tv[0]}</div>
    <div class="row2"><div class="l">open roles</div><div>${hireTxt}</div></div>
    <div class="row2"><div class="l">leavers say</div><div>${fmtNum(r.leaver_avg)} vs ${fmtNum(r.current_avg)} current ${gapFlag}</div></div>
    <div class="row2"><div class="l">trajectory</div><div>${recentTxt}</div></div>
    <div class="row2"><div class="l">keywords ${r.keywords_green??"—"}/10 green</div><div>${kws}</div></div>`;
}

// --- detail page ----------------------------------------------------------
let reviewCache={}, reviewFilter=null, keywordFilter=null, reviewShown=100;   // reviewCache: eid -> reviews array (fetched once per session)
let temporalCache={};   // eid -> temporal payload (lazy-fetched from /temporal; the half-life toggle re-renders off this)
let searchTerm="", searchMatchIds=null, searchSeq=0;   // searchMatchIds: null=no search active, else Set of review_ids from /search
// dateFilter: null, or {label, start?, end?, ids?} — set by clicking a temporal bar (a month range)
// or a "show these reviews" button on a flagged burst (an explicit review-id set). Filters the
// review list to that slice; clicking a bar CLEARS the other filters (it's a fresh lens on the spike).
let dateFilter=null;
let tempHalfLife="2";      // current half-life preset for the temporal widget's time-EMA line
let currentDetailName=null; // company name of the open detail panel, for the half-life toggle re-render

// Temporal trust widget: stacked monthly green/red volume bars + two EMA rating lines.
// See docs/specs/temporal-widget-spec.md. Per-review EMA (dotted) is the FOIL — a burst of
// reviews in one month yanks it up as if each were an independent vote; time-EMA (solid)
// decays by elapsed days, so the same burst is worth ~one month. Their gap (emaDivergence)
// is the trust signal, not either line alone.
function temporalWidget(t,eid,rawAvg){
  if(!t||!t.months||t.months.length<1){
    return '<div class="mut" style="font-size:12px">no dated reviews to chart</div>';
  }
  const months=t.months;
  const n=months.length;
  // bucket adjacent months together so bars stay thick/legible instead of a hairline forest
  const monthsPerBar=n>240?4:n>120?3:n>60?2:1;
  const nBars=Math.ceil(n/monthsPerBar);
  const pxPerBar=Math.max(10,Math.min(16,Math.floor(900/nBars)));
  const chartW=Math.max(560,nBars*pxPerBar);
  // one shared region: bars (volume, bottom-anchored) and rating lines overlaid on top,
  // bars kept translucent so the lines stay readable wherever they cross.
  const padTop=8, padBottom=16, lineAreaH=110, axisY=padTop+lineAreaH, chartH=axisY+padBottom;
  const barMaxH=lineAreaH*0.55;   // bars only claim the lower slice of the shared area
  const timeLineFull=t.emaByHalfLife[tempHalfLife]||[];
  const perReviewFull=t.perReviewEma||[];
  const allVals=[...timeLineFull,...perReviewFull].filter(v=>v!=null);
  const vMin=Math.min(1,Math.floor(Math.min(...allVals)*2)/2||1);
  const vMax=Math.max(5,Math.ceil(Math.max(...allVals)*2)/2||5);
  const y=v=>axisY-((v-vMin)/(vMax-vMin))*lineAreaH;
  // sample the (still monthly) EMA lines at one point per bar, using each bucket's last month
  const sampleIdx=Array.from({length:nBars},(_,bi)=>Math.min(n-1,bi*monthsPerBar+monthsPerBar-1));
  const timeLine=sampleIdx.map(i=>timeLineFull[i]);
  const perReview=sampleIdx.map(i=>perReviewFull[i]);
  const x=bi=>bi*pxPerBar+pxPerBar/2;

  const buckets=Array.from({length:nBars},(_,bi)=>{
    const grp=months.slice(bi*monthsPerBar,bi*monthsPerBar+monthsPerBar);
    const green=grp.reduce((s,m)=>s+(m.green||0),0);
    const red=grp.reduce((s,m)=>s+(m.red||0),0);
    const label=monthsPerBar===1?grp[0].m:`${grp[0].m} to ${grp[grp.length-1].m}`;
    // date range for click-to-filter: this bucket spans grp[0].m .. end of grp[last].m ("YYYY-MM")
    const start=grp[0].m+"-01";
    const end=grp[grp.length-1].m+"-31";   // lexical upper bound covers any day that month
    return {green,red,label,start,end,time:timeLine[bi],perReview:perReview[bi]};
  });
  const maxVol=Math.max(1,...buckets.map(b=>b.green+b.red));

  const bars=buckets.map((b,bi)=>{
    const total=b.green+b.red;
    if(!total) return "";
    const greenH=b.green/maxVol*barMaxH;
    const redH=b.red/maxVol*barMaxH;
    const bw=Math.max(4,pxPerBar-2);
    const bx=bi*pxPerBar+1;
    let bar="";
    if(redH>0) bar+=`<rect x="${bx}" y="${axisY-redH}" width="${bw}" height="${redH}" fill="#e24b4a" opacity="0.55"/>`;
    if(greenH>0) bar+=`<rect x="${bx}" y="${axisY-redH-greenH}" width="${bw}" height="${greenH}" fill="#639922" opacity="0.55"/>`;
    // whole-bar hit target (incl. empty space above the stack) so thin bars are still clickable
    const hit=`<rect x="${bx}" y="${padTop}" width="${bw}" height="${axisY-padTop}" fill="transparent"/>`;
    return `<g class="tbar" style="cursor:pointer" onclick="setDateFilter('${eid}',{label:'${b.label}',start:'${b.start}',end:'${b.end}'})">`+
      `<title>${b.label}: ${b.green} green, ${b.red} red — click to see these reviews</title>${hit}${bar}</g>`;
  }).join("");

  const poly=(vals,color,dashed)=>{
    const pts=vals.map((v,i)=>v==null?null:`${x(i)},${y(v)}`).filter(Boolean).join(" ");
    if(!pts) return "";
    return `<polyline points="${pts}" fill="none" stroke="${color}" stroke-width="2"${dashed?' stroke-dasharray="4,3"':""}/>`;
  };

  const gridlines=[1,2,3,4,5].filter(v=>v>=vMin&&v<=vMax).map(v=>
    `<line x1="0" y1="${y(v)}" x2="${chartW}" y2="${y(v)}" stroke="var(--line)" stroke-width="1" stroke-dasharray="1,3"/>`+
    `<text x="2" y="${y(v)-3}" font-size="9" fill="var(--mut)">${v}★</text>`).join("");

  const hlBtns=[1,2,3,5].map(hl=>
    `<button class="${String(hl)===tempHalfLife?'on':''}" onclick="setTempHalfLife('${eid}',${hl})">${hl}yr</button>`).join("");

  const div=t.emaDivergence;
  const flag=t.divergenceFlag;
  const divClass=flag==="burst-suspicious"?"burst":flag==="recent-decline"?"decline":"";
  const divLabel=flag==="burst-suspicious"?"recent burst, off-trend":flag==="recent-decline"?"recent decline":"in line with history";

  window._tempBuckets=window._tempBuckets||{};
  window._tempBuckets[eid]={buckets,pxPerBar,axisY};

  return `
    <div class="tempmetrics">
      <div class="dstat"><div class="l">raw avg</div><div class="v">${fmtNum(rawAvg)}</div></div>
      <div class="dstat"><div class="l">time-EMA (${tempHalfLife}yr)</div><div class="v">${fmtNum(timeLineFull[timeLineFull.length-1])}</div></div>
      <div class="dstat"><div class="l">per-review EMA</div><div class="v">${fmtNum(perReviewFull[perReviewFull.length-1])}</div></div>
      <div class="dstat"><div class="l">divergence</div><div class="v ${divClass}">${div==null?"—":(div>0?"+":"")+div}</div></div>
    </div>
    <div class="mut" style="font-size:11px;margin-bottom:8px">${div==null?"too few dated reviews yet for a divergence read":divLabel+" — per-review EMA "+(div>0?"runs above":"runs below")+" the time-decayed trend by "+Math.abs(div).toFixed(2)+"★"}</div>
    <div class="temphl">${hlBtns}</div>
    <div class="tempwrap" onmousemove="tempScrub(event,'${eid}')" onmouseleave="tempScrubEnd('${eid}')">
      <svg class="tempsvg" width="${chartW}" height="${chartH}" viewBox="0 0 ${chartW} ${chartH}">
        ${gridlines}
        ${bars}
        ${poly(timeLine,"#2a78d6",false)}
        ${poly(perReview,"#e34948",true)}
        <line id="tempScrubLine-${eid}" x1="0" y1="${padTop}" x2="0" y2="${axisY}" stroke="var(--ink)" stroke-width="1" opacity="0" pointer-events="none"/>
      </svg>
      <div id="tempScrubTip-${eid}" class="temptip" style="display:none"></div>
    </div>
    <div class="templegend">
      <span><span class="sw" style="background:#639922"></span>4-5★ reviews</span>
      <span><span class="sw" style="background:#e24b4a"></span>1-3★ reviews</span>
      <span><span class="ln" style="border-color:#2a78d6"></span>time-EMA (recency-decayed, trustworthy)</span>
      <span><span class="ln" style="border-color:#e34948;border-top-style:dashed"></span>per-review EMA (burst-vulnerable, the foil)</span>
    </div>`;
}
function tempScrub(evt,eid){
  const d=window._tempBuckets&&window._tempBuckets[eid];
  if(!d) return;
  const wrap=evt.currentTarget;
  const svg=wrap.querySelector(".tempsvg");
  const svgRect=svg.getBoundingClientRect();
  const scale=d.buckets.length?svgRect.width/(d.buckets.length*d.pxPerBar):1;
  const xInSvg=(evt.clientX-svgRect.left)/scale;
  let bi=Math.floor(xInSvg/d.pxPerBar);
  bi=Math.max(0,Math.min(d.buckets.length-1,bi));
  const b=d.buckets[bi];
  const line=document.getElementById(`tempScrubLine-${eid}`);
  if(line){ line.setAttribute("x1",bi*d.pxPerBar+d.pxPerBar/2); line.setAttribute("x2",bi*d.pxPerBar+d.pxPerBar/2); line.setAttribute("opacity","0.5"); }
  const tip=document.getElementById(`tempScrubTip-${eid}`);
  if(!tip) return;
  tip.style.display="block";
  const wrapRect=wrap.getBoundingClientRect();
  let left=(evt.clientX-wrapRect.left)+wrap.scrollLeft+12;
  tip.innerHTML=`<div class="tl">${b.label}</div>`+
    `<div>${b.green} green · ${b.red} red</div>`+
    (b.time!=null?`<div style="color:#2a78d6">time-EMA ${fmtNum(b.time)}</div>`:"")+
    (b.perReview!=null?`<div style="color:#e34948">per-review ${fmtNum(b.perReview)}</div>`:"");
  const tipW=tip.offsetWidth||120;
  if(left+tipW>wrap.scrollLeft+wrapRect.width) left=(evt.clientX-wrapRect.left)+wrap.scrollLeft-tipW-12;
  tip.style.left=left+"px";
  tip.style.top="4px";
}
function tempScrubEnd(eid){
  const line=document.getElementById(`tempScrubLine-${eid}`);
  if(line) line.setAttribute("opacity","0");
  const tip=document.getElementById(`tempScrubTip-${eid}`);
  if(tip) tip.style.display="none";
}
function setTempHalfLife(eid,hl){
  tempHalfLife=String(hl);
  const r=byName(currentDetailName);
  if(!r) return;
  // temporal is lazy-fetched (not in DATA), so re-render off the cache loadTemporal filled.
  const t=temporalCache[r.eid];
  if(!t) return;
  document.getElementById("temporalBox").innerHTML=temporalWidget(t,r.eid,r.avg);
  scrollTempToEnd();
}

// Horizontal bar per star, 5 down to 1 — the shape every "naturalness" number is describing but
// none of them draw. Bars are click targets: clicking one is the same as the star filter button.
function distChart(dist,eid){
  if(!dist) return '<div class="mut" style="font-size:12px">no distribution data</div>';
  const stars=[5,4,3,2,1];
  const max=Math.max(1,...stars.map(s=>dist[s]||0));
  const total=stars.reduce((s,x)=>s+(dist[x]||0),0)||1;
  return `<div class="distchart">`+stars.map(s=>{
    const n=dist[s]||0, pct=n/max*100, share=Math.round(n/total*100);
    return `<div class="drow" onclick="setReviewFilter('${eid}',${s})" title="${n} reviews (${share}%)">`+
      `<span class="dl">${s}★</span><div class="dbar-track"><div class="dbar s${s}" style="width:${pct}%"></div></div>`+
      `<span class="dn">${n} <span class="mut">${share}%</span></span></div>`;
  }).join("")+`</div>`;
}
function bandColor(band){
  if(!band) return "";
  if(band.startsWith("far below")) return "b";
  if(band.startsWith("below")) return "w";
  if(band.startsWith("far above")) return "g";
  return "";
}
async function renderDetail(name){
  const r=byName(name);
  if(!r){ document.getElementById("app").innerHTML='<a href="#" class="back">← back</a><div class="empty">Unknown company.</div>'; return; }
  currentDetailName=name;
  tempHalfLife="2";
  // ★ still high requires the leaver LEVEL to clear the warmth floor (3.5), not just a small gap —
  // otherwise a low-base company with a narrow gap wears a green "still high" it hasn't earned.
  const gapFlag=r.leaver_gap==null?"":(r.leaver_avg!=null&&r.leaver_avg>=3.5&&r.leaver_gap>-1.0)?'<span class="g">★ still high</span>':r.leaver_gap<-1.5?'<span class="b">⚠ propped</span>':"";
  const trendTxt=(s,sig,p)=>s==null?"—":(sig?`<b>${(s>0?"+":"")+s.toFixed(2)}★/yr</b> ${s>0?'<span class="g">rising</span>':'<span class="b">sliding</span>'}`:`<span class="mut">${(s>0?"+":"")+s.toFixed(2)}★/yr · trend not established${p!=null?` (p=${p})`:""}</span>`);
  const recentTxt=trendTxt(r.trajectory,r.traj_sig,r.traj_p);
  const lifeTxt=trendTxt(r.traj_life,r.traj_life_sig,null);
  const descTxt=profileHtml(r);
  let hireTxt;
  if(r.hire_total==null) hireTxt='<span class="mut">not checked</span>';
  else if(!r.hire_total) hireTxt='<span class="mut">0 open roles</span>';
  else {
    const chips=(r.hire_all||[]).map(o=>`<span class="kw ${o.tier?'gp':'np'}">${esc(o.t)}</span>`).join("");
    hireTxt=`<div class="roles" style="max-height:none">${chips}</div><div class="mut" style="font-size:12px;margin-top:4px">${r.hire_core||0} core · ${r.hire_adjacent||0} adjacent of ${r.hire_total} open</div>`;
  }
  const burstHead=r.burst_count==null?"not enough reviews to check":r.burst_flagged
    ?`${r.burst_count} templated review-volume burst${r.burst_count===1?"":"s"} found`
    :`${r.burst_count} burst${r.burst_count===1?"":"s"} found, none templated`;
  // expanded evidence for each templated burst: which week, how many reviews, HOW similar they are
  // to each other vs the company's normal 5★ reviews, and a button to read exactly those reviews.
  const burstDetail=(r.burst_flagged_detail||[]).map(b=>{
    const idsJson=JSON.stringify(b.reviewIds||[]);
    const times=(b.jaccardBurst&&b.jaccardOff)?(b.jaccardBurst/b.jaccardOff).toFixed(1):null;
    const simTxt=times?`${times}× the word overlap of its normal 5★ reviews`:"unusually similar wording";
    return `<div class="burstitem"><div class="burstwhen">${b.start} → ${b.end} · <b>${b.count} reviews</b></div>`+
      `<div class="burstsim">${simTxt} (jaccard ${b.jaccardBurst} vs ${b.jaccardOff})</div>`+
      `<button class="burstshow" onclick='setDateFilter("${r.eid}",{label:"burst ${b.start}",ids:new Set(${idsJson})})'>read these ${b.count} reviews →</button></div>`;
  }).join("");
  const burstTxt=burstHead+(burstDetail?`<div class="burstdetail">${burstDetail}</div>`:"");
  const lengthTxt=r.length_ratio==null?"not enough reviews in both groups"
    :`<span class="${bandColor(r.length_band)}">${r.length_band}</span> (${r.length_percentile!=null?r.length_percentile+"th pct, ":""}5★/floor ratio ${r.length_ratio})`;
  const livenessTxt=r.avg_words==null?"no rated reviews"
    :`<b>${r.avg_words}</b> words/review · ${wordsCurve(r.words_percentile)} <span class="mut">${r.words_percentile}th pct of corpus${r.words_percentile!=null&&r.words_percentile<=3?" — terse; verify it's a real single company (see locations)":""}</span>`;
  const np=r.negpos_ratio||{}, npr=np.ratio;
  const npNote=npr==null?""
    :npr<1?" — inverted: praise out-writes grievance; verify it isn't coached"
    :npr<1.2?" — flat: negatives barely wordier than positives"
    :npr>=3?" — highly engaged: leavers write essays, hard to fake"
    :"";
  const negPosTxt=npr==null?"not enough reviews in both groups (need ≥10 each)"
    :`negatives <b>${npr}×</b> the length of positives <span class="mut">(neg ${np.neg_words}w vs pos ${np.pos_words}w · ${np.pos_n}+/${np.neg_n}−)${npNote}</span>`;
  const panelTxt=r.clustering_cv==null?"not enough 5★ reviews to check"
    :`clustering CV ${r.clustering_cv} · ${fmtPct(r.current_employee_pct)} from current staff · sub-rating var ${r.subrating_variance}`;
  const subgapTxt=r.subrating_gap_widest==null?"not enough leaver/current coverage per dimension"
    :`<b>${r.subrating_gap_widest}</b> widest current-vs-ex gap (${r.subrating_gap_value>0?"+":""}${r.subrating_gap_value})`;

  const [vlabel,vclass,vdesc]=trustVerdict(r);
  const flags=trustFlags(r);
  const flagRow=flags.length?`<div class="flaglist">${flags.map(([txt,cls])=>
    `<span class="flag ${cls==='bad'?'bp':cls==='warn'?'wp':cls==='good'?'gp':'np'}">${txt}</span>`).join("")}</div>`:"";

  markVisited(r.eid,"visited_detail");  // arriving here is itself the "full breakdown" visit
  const siteVisitedD=triageOf(r.eid).visited_site;
  const {liked:likedD,disliked:dislikedD}=triageOf(r.eid);
  document.getElementById("app").innerHTML=`
<a href="#" class="back">← back to table</a>
<div class="detail">
  <h1><a href="${siteUrl(r)}" target="_blank" rel="noopener" class="site${siteVisitedD?' visited':''}" title="${siteLabel(r)}" onclick="markVisited('${r.eid}','visited_site')">${r.name} ↗</a>
    <span class="dtriage">
      <span class="starcell" onclick="toggleLike('${r.eid}',event)" title="${likedD?'liked':'mark as liked'}"><span class="star${likedD?' on':''}">★</span></span>
      <span class="dislikecell" onclick="toggleDislike('${r.eid}',event)" title="${dislikedD?'disliked':'mark as disliked'}"><span class="thumb${dislikedD?' on':''}">👎</span></span>
    </span>
  </h1>
  <div class="ind">${r.reviews} reviews${r.industry?" · "+r.industry:""}${r.size?" · "+esc(r.size):""}</div>

  <div class="dcols">
    <div class="dmain">

      <div class="card">
        <div class="cardhead">
          <h3>About</h3>
          ${r.hire_total?`<span class="rolestoggle" onclick="toggleRoles()">${r.hire_core||0} core · ${r.hire_adjacent||0} adjacent of ${r.hire_total} open roles <span id="rolesArrow">⌄</span></span>`:""}
        </div>
        ${descTxt||'<div class="mut" style="font-size:12px">no description available</div>'}
        <div id="rolesPanel" class="rolespanel" style="display:none">${hireTxt}</div>
      </div>

      <div class="card temporal">
        <div class="cardhead"><h3>Review history</h3></div>
        <div id="temporalBox"><div class="mut" style="padding:12px">Loading review history…</div></div>
      </div>

      <div class="card reviewcard">
        <div id="reviewsBox"><div class="reviewbody"><div class="empty">Loading reviews…</div></div></div>
      </div>

    </div>

    <div class="dside">
      <div class="verdict ${vclass}">
        <div class="vlabel">${vlabel}</div>
        <div class="vdesc">${vdesc}</div>
        ${flagRow}
      </div>

      <div class="dgrid">
        <div class="dstat"><div class="l">avg rating</div><div class="v">${fmtNum(r.avg)}</div></div>
        <div class="dstat"><div class="l">gd delta</div><div class="v">${gdDelta(r)}</div></div>
        <div class="dstat"><div class="l">recommend</div><div class="v">${fmtPct(r.recommend)}</div></div>
        <div class="dstat"><div class="l">ceo approve</div><div class="v">${fmtPct(r.ceo)}</div></div>
        <div class="dstat"><div class="l">outlook</div><div class="v">${fmtPct(r.outlook)}</div></div>
        <div class="dstat"><div class="l">dial spread</div><div class="v">${fmtPct(r.spread)}</div></div>
      </div>
      <div class="mut" style="font-size:10px;margin:6px 0 10px;">dial spread: gap between recommend/CEO/outlook — high means one dial is out of step with the others</div>

      <div class="sidesection">
        <h3>Rating distribution</h3>
        ${distChart(r.distribution,r.eid)}
      </div>

      <div class="sidesection">
        <h3>Trajectory</h3>
        <div class="trajrow">
          <div><div class="l">recent</div><div>${recentTxt}</div></div>
          <div><div class="l">lifetime</div><div>${lifeTxt}</div></div>
        </div>
      </div>

      <div class="sidesection">
        <h3>Trust signals</h3>
        <div class="siglist">
          <div class="sigrow ${r.leaver_gap!=null&&r.leaver_gap<-1.5?'bad':(r.leaver_avg!=null&&r.leaver_avg>=3.5&&r.leaver_gap!=null&&r.leaver_gap>=-1.0)?'good':''}">
            <div class="sl">leavers vs. current staff</div>
            <div class="sv">${fmtNum(r.leaver_avg)} <span class="mut">vs</span> ${fmtNum(r.current_avg)} ${gapFlag}</div>
          </div>
          ${r.surplus_warmth==null?"":`<div class="sigrow ${r.surplus_warmth>=0.5?'good':r.surplus_warmth<=-0.5?'bad':''}">
            <div class="sl">surplus warmth (SW)</div>
            <div class="sv">${r.surplus_warmth>0?"+":""}${fmtNum(r.surplus_warmth)} <span class="mut">— leavers rate it ${r.surplus_warmth>=0?"warmer":"colder"} than its perk-density predicts</span>${swShrinkFootnote(r)}${swTenureFootnote(r)}</div>
          </div>`}
          <div class="sigrow ${r.burst_flagged?'bad':r.burst_count===0?'good':''}">
            <div class="sl">burst uniformity</div>
            <div class="sv">${burstTxt}</div>
          </div>
          <div class="sigrow ${r.length_band&&r.length_band.startsWith('far below')?'bad':''}">
            <div class="sl">5★ length vs own floor</div>
            <div class="sv">${lengthTxt}</div>
          </div>
          <div class="sigrow ${r.words_percentile!=null&&r.words_percentile<=3?'warn':''}">
            <div class="sl">liveness · avg review length</div>
            <div class="sv">${livenessTxt}</div>
          </div>
          <div class="sigrow ${npr!=null&&npr<1.2?'warn':''}">
            <div class="sl">liveness · neg vs pos length</div>
            <div class="sv">${negPosTxt}</div>
          </div>
          <div class="sigrow ${r.current_employee_pct!=null&&r.current_employee_pct>0.9?'warn':''}">
            <div class="sl">5★ panel</div>
            <div class="sv">${panelTxt}</div>
          </div>
          <div class="sigrow">
            <div class="sl">sub-rating cohort gap</div>
            <div class="sv">${subgapTxt}</div>
          </div>
        </div>
      </div>
    </div>
  </div>
</div>`;
  window._kws=(r.keywords||[]).slice().sort((a,b)=>(b.reviews||0)-(a.reviews||0));
  loadReviews(r);
  loadTemporal(r.eid);
}
function scrollTempToEnd(){
  const wrap=document.querySelector(".tempwrap");
  if(wrap) wrap.scrollLeft=wrap.scrollWidth;
}
function toggleRoles(){
  const p=document.getElementById("rolesPanel"), a=document.getElementById("rolesArrow");
  const open=p.style.display!=="none";
  p.style.display=open?"none":"block";
  a.textContent=open?"⌄":"⌃";
}
async function loadReviews(r){
  if(!r.eid){ document.getElementById("reviewsBox").innerHTML='<div class="empty">No review data linked for this company.</div>'; return; }
  try{
    if(!reviewCache[r.eid]){
      const res=await fetch(`data/reviews/${r.file||('employer-'+r.eid+'.json')}`);
      if(!res.ok) throw new Error(res.status);
      const doc=await res.json();
      reviewCache[r.eid]=doc.reviews||[];
    }
    reviewFilter=null; keywordFilter=null; reviewShown=100;
    searchTerm=""; searchMatchIds=null; dateFilter=null;
    renderReviews(r.eid);
  }catch(e){
    document.getElementById("reviewsBox").innerHTML='<div class="empty">Couldn\\'t load reviews (served over file://? run ./build.sh instead).</div>';
  }
}
async function loadTemporal(eid){
  if(!eid) return;
  const box=document.getElementById("temporalBox");
  try{
    if(!temporalCache[eid]){
      const res=await fetch(`/temporal?eid=${eid}`);
      if(!res.ok){
        box.innerHTML='<div class="mut" style="padding:12px">No temporal data available.</div>';
        return;
      }
      temporalCache[eid]=await res.json();
    }
    // Get the company's current avg for the widget
    const r=byName(currentDetailName);
    const rawAvg=r ? r.avg : null;
    box.innerHTML=temporalWidget(temporalCache[eid],eid,rawAvg);
    scrollTempToEnd();
  }catch(e){
    box.innerHTML='<div class="mut" style="padding:12px">Failed to load temporal data.</div>';
  }
}
function setReviewFilter(eid,star){ reviewFilter=(reviewFilter===star)?null:star; dateFilter=null; reviewShown=100; renderReviews(eid); }
function setKeywordFilter(eid,term){ keywordFilter=(keywordFilter===term)?null:term; dateFilter=null; reviewShown=100; renderReviews(eid); }
// A review matches the date filter if it's in an explicit id set (a flagged burst) OR its date
// falls in [start,end] (a clicked month bar). Dates are ISO "YYYY-MM-DD" strings — lexical compare works.
function matchesDateFilter(rv,f){
  if(f.ids) return f.ids.has(String(rv.reviewId));
  const d=rv.date; if(!d) return false;
  return (!f.start||d>=f.start)&&(!f.end||d<=f.end);
}
// Clicking a temporal bar or a burst's "show reviews" button: set the date lens and CLEAR the star/
// keyword/search filters, so you see that slice cleanly. Passing null clears the date filter.
// No auto-scroll — the status line now names exactly what's applied, so the jump is redundant.
function setDateFilter(eid,f){
  dateFilter=f;
  reviewFilter=null; keywordFilter=null; searchTerm=""; searchMatchIds=null; reviewShown=100;
  renderReviews(eid);
}
// The single "clear ✕" on the status line drops EVERY active filter at once (star, keyword, date, search).
function clearAllFilters(eid){
  reviewFilter=null; keywordFilter=null; dateFilter=null; searchTerm=""; searchMatchIds=null; reviewShown=100;
  renderReviews(eid);
}
function reviewMatchesKeyword(rv,term){
  const t=term.toLowerCase();
  return (rv.summary||"").toLowerCase().includes(t)||(rv.pros||"").toLowerCase().includes(t)||(rv.cons||"").toLowerCase().includes(t);
}
// search bar acts like an extra keyword filter, but backed by a real FTS5 query
// (server-side, var/reviews.db) instead of a JS substring check — handles multi-
// word queries as an AND match. Debounced so it doesn't fire one fetch per keystroke.
let searchDebounce=null;
function onReviewSearchInput(eid,val){
  searchTerm=val;
  clearTimeout(searchDebounce);
  searchDebounce=setTimeout(()=>runReviewSearch(eid),250);
}
async function runReviewSearch(eid){
  const term=searchTerm.trim();
  const seq=++searchSeq;
  if(!term){ searchMatchIds=null; reviewShown=100; renderReviews(eid); return; }
  try{
    const res=await fetch(`/search?eid=${encodeURIComponent(eid)}&q=${encodeURIComponent(term)}`);
    const data=await res.json();
    if(seq!==searchSeq) return;  // a newer keystroke's request already landed, drop this one
    searchMatchIds=new Set(data.reviewIds||[]);
  }catch(e){
    if(seq!==searchSeq) return;
    searchMatchIds=new Set();  // server unreachable (e.g. plain http.server, no /search) — show zero rather than silently ignoring the search
  }
  reviewShown=100;
  renderReviews(eid);
}
// "YYYY-MM-DD" -> "YYYY-MM-DD (3 months ago)" — coarse buckets (days/months/years), no
// need for anything finer since reviews aren't time-sensitive at the day level past ~a month.
function fmtAge(dateStr){
  if(!dateStr) return "";
  const then=new Date(dateStr+"T00:00:00Z"), now=new Date();
  const days=Math.round((now-then)/86400000);
  if(days<0) return dateStr;
  let age;
  if(days<1) age="today";
  else if(days<31) age=`${days} day${days===1?"":"s"} ago`;
  else if(days<365) { const m=Math.round(days/30.44); age=`${m} month${m===1?"":"s"} ago`; }
  else { const y=Math.round(days/365.25*10)/10; age=`${y} year${y===1?"":"s"} ago`; }
  return `${dateStr} (${age})`;
}
function markKeyword(text,term){
  if(!term) return esc(text);
  const t=esc(text);
  const idx=t.toLowerCase().indexOf(term.toLowerCase());
  if(idx<0) return t;
  return t.slice(0,idx)+"<mark>"+t.slice(idx,idx+term.length)+"</mark>"+t.slice(idx+term.length);
}
function renderReviews(eid){
  const all=reviewCache[eid]||[];
  const stars=[5,4,3,2,1];
  const counts=Object.fromEntries(stars.map(s=>[s,all.filter(x=>x.ratingOverall===s).length]));
  let filtered=reviewFilter==null?all:all.filter(x=>x.ratingOverall===reviewFilter);
  if(keywordFilter) filtered=filtered.filter(x=>reviewMatchesKeyword(x,keywordFilter));
  if(searchMatchIds) filtered=filtered.filter(x=>searchMatchIds.has(String(x.reviewId)));
  if(dateFilter) filtered=filtered.filter(x=>matchesDateFilter(x,dateFilter));
  const list=filtered.slice(0,reviewShown);
  const filterBtns=`<button class="${reviewFilter==null?'on':''}" onclick="setReviewFilter('${eid}',null)">all (${all.length})</button>`+
    stars.map(s=>`<button class="${reviewFilter===s?'on':''}" onclick="setReviewFilter('${eid}',${s})">${s}★ (${counts[s]||0})</button>`).join("")+
    `<input class="rsearch" type="search" placeholder="search reviews…" value="${esc(searchTerm)}" oninput="onReviewSearchInput('${eid}',this.value)">`;
  // work_pros_share: mean Pros-box share of the NON-perk top keywords. High = reviewers
  // agree the WORK topics are good (not just that nobody argues about free lunch). Blank
  // if the keyword section was all perks (<3 work terms) — nothing to say about the work.
  const _r=byName(currentDetailName);
  const wps=_r&&_r.work_pros_share;
  const wpsNote=(wps==null)?"":` · <b>work-pros ${Math.round(wps*100)}%</b> <span class="mut">(non-perk topics in Pros)</span>`;
  const kwChips=(window._kws||[]).map(k=>{
    const on=keywordFilter===k.term;
    const c=k.color==="green"?"gp":k.color==="red"?"bp":"np";
    // pct = share of this word's mentions typed in the Pros box (vs Cons). The reviewer's own
    // good/bad verdict on the topic. null = only appeared in summaries, no pros/cons box.
    const pct=(k.prosShare==null)?"":`<span class="kwpct">${Math.round(k.prosShare*100)}%</span>`;
    const bh=k.starColor==="green"?`<span class="kwbh" title="Mentioned mostly in 4-5★ reviews.">†</span>`:"";
    return `<span class="kw ${c}${on?' on':''}" onclick="setKeywordFilter('${eid}','${esc(k.term).replace(/'/g,"\\\\'")}')">${k.term}${pct}${bh}</span>`;
  }).join("");
  // active-filter status line, phrased as one sentence: "42 of 210 reviews with 5 stars and
  // “management”". Star and keyword STACK and read "reviews with X and Y"; date/search are exclusive
  // (their handlers clear the rest) and read "reviews from <month>" / "reviews matching <query>".
  // Clear resets to all-stars + no-keyword.
  let clause="";   // the "<verb> <filters>" tail after "reviews"
  if(dateFilter){
    clause=`from <b>${esc(dateFilter.label)}</b>`;
  }else if(searchMatchIds){
    clause=`matching <b>“${esc(searchTerm)}”</b>`;
  }else{
    const withParts=[];
    if(reviewFilter!=null) withParts.push(`<b>${reviewFilter} star${reviewFilter===1?"":"s"}</b>`);
    if(keywordFilter) withParts.push(`<b>“${esc(keywordFilter)}”</b>`);
    if(withParts.length) clause="with "+(withParts.length===1?withParts[0]:withParts.join(" and "));
  }
  const filterNote=clause?`<div class="filterstatus"><span class="fstext"><span class="fscount">${filtered.length}</span> <span class="mut">of ${all.length}</span> reviews ${clause}</span> `+
    `<button class="clearfilter" onclick="clearAllFilters('${eid}')">clear ✕</button></div>`:"";
  const hlTerm=keywordFilter||searchTerm;
  const rows=list.map(rv=>{
    const date=fmtAge(rv.date);
    const status=rv.isCurrentJob?"current":"former";
    const title=esc(rv.jobTitle||"");
    const txt=[rv.summary?`<b>${markKeyword(rv.summary,hlTerm)}</b>`:"",
               rv.pros?`<div class="pos">+ ${markKeyword(rv.pros,hlTerm)}</div>`:"",
               rv.cons?`<div class="neg">− ${markKeyword(rv.cons,hlTerm)}</div>`:""].filter(Boolean).join("");
    return `<div class="review"><div class="meta"><span class="stars">${rv.ratingOverall}★</span><span class="date">${date}</span><span>${status}</span><span>${title}</span></div><div class="txt">${txt}</div></div>`;
  }).join("") || '<div class="empty">No reviews in this filter.</div>';
  const more=filtered.length>list.length
    ?`<button class="loadmore" onclick="reviewShown+=100;renderReviews('${eid}')">load more (${list.length} of ${filtered.length})</button>`:"";
  const activeEl=document.activeElement;
  const restoreSearch=activeEl&&activeEl.classList&&activeEl.classList.contains("rsearch");
  const selStart=restoreSearch?activeEl.selectionStart:null;
  const selEnd=restoreSearch?activeEl.selectionEnd:null;
  document.getElementById("reviewsBox").innerHTML=
    `<div class="reviewhead"><div class="rfilters">${filterBtns}</div>`+
    (kwChips?`<div class="kwrow"><div class="kwfilters">${kwChips}</div>`+
      `<div class="kwlegend">% = appearances in <b>Pros</b> vs Cons · <span class="kwbh">†</span> mentioned mostly in 4-5★ reviews${wpsNote}</div></div>`:"")+
    `${filterNote}</div>`+
    `<div class="reviewbody">${rows}${more}</div>`;
  if(restoreSearch){
    const input=document.querySelector(".rsearch");
    if(input){ input.focus(); if(selStart!=null) input.setSelectionRange(selStart,selEnd); }
  }
}

// --- router ----------------------------------------------------------------
// --- runs -----------------------------------------------------------------
// This is progress.sh in the browser. Same data, same source: the batch writes JSON to
// var/state/runs/, this polls it. Needs ./build.sh — over file:// the fetch is blocked
// and the tab says so rather than rendering an empty list that looks like "no runs".
let RUN_TIMER=null, LAUNCH_GRACE_UNTIL=0;
function stopRunPoll(){ if(RUN_TIMER){ clearInterval(RUN_TIMER); RUN_TIMER=null; } }
const PHASES=["discover","hiring-check","scraping","enrich","rescore"];
function phasesFor(r){ return (r.phases&&r.phases.launch) ? ["launch"].concat(PHASES) : PHASES; }

function fmtAge(iso){
  if(!iso) return "";
  const t=new Date(iso.replace(" ","T"));
  if(isNaN(t)) return iso;
  const s=Math.floor((Date.now()-t.getTime())/1000);
  if(s<60) return s+"s ago";
  if(s<3600) return Math.floor(s/60)+"m ago";
  if(s<86400) return Math.floor(s/3600)+"h ago";
  return Math.floor(s/86400)+"d ago";
}

// A run is live if its newest write is recent. The batch is a separate process; it can die
// without ever writing a terminal state, so "not done" alone would show a crashed run as
// running forever. STALL mirrors the MCP server's 300s.
function runState(r){
  const done=["done","STOPPED_RATE_LIMIT","STOPPED_LOGIN_REQUIRED"].includes(r.state);
  if(done) return r.state==="done" ? "done" : "stopped";
  const t=new Date((r.updated||"").replace(" ","T"));
  if(isNaN(t)) return "unknown";
  return (Date.now()-t.getTime())/1000 > 300 ? "stalled" : "running";
}

function startRunPoll(){ if(!RUN_TIMER) RUN_TIMER=setInterval(loadRuns, 5000); }

function renderRuns(){
  document.getElementById("app").innerHTML=tabBar("runs")+`<div class="dcols">
    <div id="runsBody" class="runs"><p class="muted">Loading runs…</p></div>
    <div class="dside lp">${launchPanel()}</div></div>`;
  syncLaunchForm();
  loadRuns();
  startRunPoll();
}

// The panel mirrors serve.py's BATCH_FLAGS whitelist one-for-one. Discovery filters are
// deliberately absent: they belong to discover.py, a separate process whose --limit counts
// keepers rather than candidates, and whose size/industry bands bind at import from
// ref/filter.json with no CLI override.
function launchPanel(){
  return `<h3>Run a batch</h3>
  <p class="lpnote">Discovery filters run in a separate pass — <code>scripts/overnight.sh</code>
    or <code>src/discover.py</code>.</p>
  <fieldset>
    <label><input type="radio" name="lpmode" value="full" checked onchange="syncLaunchForm()"> Full pipeline</label>
    <label><input type="radio" name="lpmode" value="rescore" onchange="syncLaunchForm()"> Rescore only</label>
  </fieldset>
  <fieldset id="lpnums">
    <label><input type="number" id="lp_limit" min="1" max="2000" placeholder="all" oninput="syncLaunchForm()"> companies (--limit)</label>
    <label><input type="number" id="lp_retry" min="0" max="10" value="3" oninput="syncLaunchForm()"> retries (--retry)</label>
    <label><input type="number" id="lp_thin" min="20" max="1000" value="120" oninput="syncLaunchForm()"> thin floor (--thin-floor)</label>
  </fieldset>
  <fieldset>
    <label><input type="checkbox" id="lp_no_enrich" onchange="syncLaunchForm()"> Skip enrich</label>
    <label><input type="checkbox" id="lp_no_hiring" onchange="syncLaunchForm()"> Skip hiring check</label>
    <label id="lp_l_gate"><input type="checkbox" id="lp_no_hiring_gate" onchange="syncLaunchForm()"> No hiring gate</label>
    <div class="warn" id="lp_w_gate" hidden>The hiring gate normally skips ~91% of candidates. Without it this scrapes the whole pool.</div>
    <label><input type="checkbox" id="lp_profile" onchange="syncLaunchForm()"> Profile companies</label>
    <label><input type="checkbox" id="lp_profile_top" onchange="syncLaunchForm()"> Profile top only</label>
    <div class="warn" id="lp_w_prof" hidden>Spends OpenRouter credits — one LLM profile per company missing one.</div>
  </fieldset>
  <div class="argv" id="lp_argv"></div>
  <button id="lp_go" onclick="launchBatch()">Start batch</button>
  <div class="lpmsg" id="lp_msg"></div>`;
}

// batch.main() returns at the rescore branch before the scrape path ever reads --limit,
// --retry, --thin-floor or --no-hiring-gate. Greying them out is the honest version of that:
// a typed value that silently does nothing is worse than a disabled box.
const LP_SCRAPE_ONLY=["lp_limit","lp_retry","lp_thin","lp_no_hiring_gate","lp_no_hiring","lp_no_enrich"];
function lpOpts(){
  const rescore=document.querySelector("input[name=lpmode]:checked").value==="rescore";
  const o={};
  if(rescore) o.rescore_only=true;
  const num=(id,key)=>{ const v=document.getElementById(id).value.trim();
                        if(v!=="") o[key]=parseInt(v,10); };
  if(!rescore){
    num("lp_limit","limit"); num("lp_retry","retry"); num("lp_thin","thin_floor");
    for(const [id,key] of [["lp_no_enrich","no_enrich"],["lp_no_hiring","no_hiring"],
                           ["lp_no_hiring_gate","no_hiring_gate"]])
      if(document.getElementById(id).checked) o[key]=true;
  }
  for(const [id,key] of [["lp_profile","profile"],["lp_profile_top","profile_top"]])
    if(document.getElementById(id).checked) o[key]=true;
  return o;
}

function syncLaunchForm(){
  const rescore=document.querySelector("input[name=lpmode]:checked").value==="rescore";
  for(const id of LP_SCRAPE_ONLY){
    const inp=document.getElementById(id);
    inp.disabled=rescore;
    inp.closest("label").classList.toggle("off", rescore);
  }
  document.getElementById("lp_w_gate").hidden =
    rescore || !document.getElementById("lp_no_hiring_gate").checked;
  document.getElementById("lp_w_prof").hidden =
    !(document.getElementById("lp_profile").checked || document.getElementById("lp_profile_top").checked);
  // Live preview of the exact argv, so the precedence story needs no prose.
  const o=lpOpts(), a=[];
  if(o.rescore_only) a.push("--rescore-only");
  if(o.limit!=null) a.push("--limit",o.limit);
  if(o.retry!=null) a.push("--retry",o.retry);
  if(o.thin_floor!=null) a.push("--thin-floor",o.thin_floor);
  for(const [k,f] of [["no_enrich","--no-enrich"],["no_hiring","--no-hiring"],
                      ["no_hiring_gate","--no-hiring-gate"],["profile","--profile"],
                      ["profile_top","--profile-top"]]) if(o[k]) a.push(f);
  a.push("--html");
  document.getElementById("lp_argv").textContent="batch.py "+a.join(" ");
}

async function launchBatch(){
  const btn=document.getElementById("lp_go"), msg=document.getElementById("lp_msg");
  btn.disabled=true; msg.className="lpmsg"; msg.textContent="Starting…";
  try{
    const res=await fetch("/batch",{method:"POST",headers:{"Content-Type":"application/json"},
                                   body:JSON.stringify(lpOpts())});
    const body=await res.json().catch(()=>({}));
    if(!res.ok){
      msg.className="lpmsg bad";
      msg.textContent=(body.error||("HTTP "+res.status))+(body.fix?" "+body.fix:"");
    }else{
      msg.className="lpmsg good";
      // ~3s of `uv run` and imports before the worker writes its first status, so the run
      // won't be in the list on the very next poll.
      msg.textContent="Started. It'll appear on the left within a few seconds.";
      LAUNCH_GRACE_UNTIL=Date.now()+30000;
      loadRuns(); startRunPoll();
    }
  }catch(e){
    msg.className="lpmsg bad";
    msg.textContent="Couldn't reach the server. Is ./build.sh running?";
  }
  btn.disabled=false;
}

async function loadRuns(){
  const el=document.getElementById("runsBody");
  if(!el){ stopRunPoll(); return; }
  let runs=[];
  try{
    const res=await fetch("/runs.json",{cache:"no-store"});
    if(!res.ok) throw new Error(res.status);
    runs=await res.json();
  }catch(e){
    stopRunPoll();
    el.innerHTML=`<p class="muted">Can't read the run ledger.<br>Open this page via <code>./build.sh</code> (http://localhost:8765) — over <code>file://</code> the browser blocks the fetch.</p>`;
    return;
  }
  if(!runs.length){ el.innerHTML=`<p class="muted">No runs recorded yet. The next batch will appear here.</p>`; return; }
  el.innerHTML=runs.map(runCard).join("");
  // Keep polling while something is live — and for a grace period after a launch, because a
  // just-started run takes a few seconds to write its first status and a short one can be DONE
  // before the first poll. Stopping on "nothing live" alone would freeze the list right as the
  // run we just started was about to appear.
  const live=runs.some(r=>runState(r)==="running");
  if(!live && Date.now() > LAUNCH_GRACE_UNTIL) stopRunPoll();
}

function runCard(r){
  const st=runState(r);
  const badge={running:"running",done:"done",stalled:"stalled",stopped:"stopped",unknown:"?"}[st];
  const cos=r.companies||[];
  const by=cos.reduce((a,c)=>{ a[c.status]=(a[c.status]||0)+1; return a; },{});
  const counts=Object.entries(by).map(([k,v])=>`${v} ${k}`).join(" · ");
  // Phase checklist, same five phases progress.sh ticks off.
  const done=r.phases||{};
  const chk=phasesFor(r).map(ph=>{
    const f=done[ph];
    if(!f) return `<span class="ph off">${ph}</span>`;
    const cur=f.state!=="done"&&r.phase===ph&&st==="running";
    return `<span class="ph ${cur?"cur":"ok"}">${cur?"▸":"✓"} ${ph}</span>`;
  }).join("");
  const cur=st==="running"&&done[r.phase] ? (()=>{
    const f=done[r.phase];
    const bits=[];
    if(f.company) bits.push(f.company);
    if(f.i&&f.total) bits.push(`${f.i}/${f.total}`);
    if(f.scraped_this_run!=null) bits.push(`${f.scraped_this_run} scraped`);
    return bits.length?`<div class="cur">${r.phase}: ${bits.join(" · ")}</div>`:"";
  })() : "";
  const rows=cos.length? `<details><summary>${cos.length} companies${counts?" — "+counts:""}</summary>
    <table class="runco"><tbody>${cos.map(c=>
      `<tr><td>${c.name}</td><td class="s-${c.status}">${c.status}</td><td>${c.reviews??""}</td></tr>`).join("")}</tbody></table>
    ${(r.unresolved||[]).length?`<p class="muted">unresolved: ${r.unresolved.join(", ")}</p>`:""}
    ${(r.skipped_already_scraped||[]).length?`<p class="muted">already scraped: ${r.skipped_already_scraped.join(", ")}</p>`:""}
    </details>` : "";
  return `<div class="runcard">
    <div class="runhead">
      <span class="badge b-${st}">${badge}</span>
      <strong>${r.run_started||"?"}</strong>
      <span class="muted">${r.scope==="scrape_only"?"MCP batch":"pipeline"}</span>
      <span class="muted">updated ${fmtAge(r.updated)}</span>
      ${r.reconstructed?`<span class="recon" title="Assembled after the fact from files that only kept current state — not recorded live.">reconstructed</span>`:""}
    </div>
    <div class="phases">${chk}</div>
    ${r.argv?`<div class="argvline">batch.py ${r.argv}</div>`:""}
    ${cur}
    ${r.rescore_error?`<div class="err">rescore failed: ${r.rescore_error}</div>`:""}
    ${r.login_required?`<div class="err">${r.login_required}</div>`:""}
    ${rows}
  </div>`;
}

function route(){
  const h=location.hash;
  const m=h.match(/^#company=(.+)$/);
  if(m) renderDetail(decodeURIComponent(m[1]));
  else if(h==="#meta") renderMeta();
  else if(h==="#runs") renderRuns();
  else { stopRunPoll(); renderTable(); }
}
// Much of the dashboard answers a click on a row, a header, a chip or a chart bar rather
// than on a button. keyboardable() gives each such element a Tab stop, and Enter or Space
// presses it, so all of it works from the keyboard too. Rows and headers keep their table
// roles; the rest are announced as buttons.
function keyboardable(root){
  root.querySelectorAll("[onclick]:not(button):not(a):not(input):not([data-kbd])").forEach(el=>{
    el.dataset.kbd="";
    el.tabIndex=0;
    if(!/^(TR|TH|TD)$/.test(el.tagName)) el.setAttribute("role","button");
  });
}
new MutationObserver(()=>keyboardable(document)).observe(document.body,{childList:true,subtree:true});
document.addEventListener("keydown",e=>{
  if((e.key==="Enter"||e.key===" ")&&e.target.matches?.("[data-kbd]")){ e.preventDefault(); e.target.dispatchEvent(new MouseEvent("click",{bubbles:true})); }
});
window.addEventListener("hashchange", route);
route();
loadTriage();
</script></body></html>"""


def write_html(rows, out=OUT_HTML):
    rows = [r for r in rows if r]
    payload = json.dumps(rows, ensure_ascii=False)
    html = (_HTML_TEMPLATE
            .replace("__DATA__", payload)
            .replace("__N__", str(len(rows))))
    out.write_text(html)
    return out


def print_table(rows, cols):
    """Compact aligned console view of the batch."""
    def cell(r, c):
        v = r.get(c)
        if v is None:
            return "—"
        if c in ("recommend", "spread"):
            return f"{v:.0%}"
        if c == "keywords_green":
            return f"{v}/10"
        if c == "trajectory":
            return f"{v:+.2f}"
        return f"{v}"
    widths = {c: max(len(c), max((len(cell(r, c)) for r in rows), default=0)) for c in cols}
    line = "  ".join(f"{c:>{widths[c]}}" for c in cols)
    print(line)
    print("-" * len(line))
    for r in rows:
        print("  ".join(f"{cell(r, c):>{widths[c]}}" for c in cols))


def main(argv=None):
    ap = argparse.ArgumentParser(description="Scrape + score the candidate pool into one table.")
    ap.add_argument("--limit", type=int, help="Only the first N candidates")
    ap.add_argument("--retry", type=int, default=3, metavar="N",
                    help="Edge-rate-limit retries per company (default 3; passed to winnow.collect)")
    ap.add_argument("--rescore-only", action="store_true",
                    help="Skip scraping; (re)build the table from whatever's in data/")
    ap.add_argument("--coverage", action="store_true",
                    help="Report analyze-coverage: which core-hiring candidates are analyzed "
                         "(with analyzed_at) vs never analyzed. No scraping.")
    ap.add_argument("--sort", default="avg", help="Column to rank by (default avg)")
    ap.add_argument("--html", action="store_true",
                    help="Also write winnow.html — a self-contained dashboard (table + drill-down)")
    ap.add_argument("--no-enrich", action="store_true",
                    help="Skip the keyless description lookup (use only what's already cached)")
    ap.add_argument("--profile", action="store_true",
                    help="Generate LLM company profiles (what/mission/culture) for companies "
                         "missing one — needs OPENROUTER_API_KEY; fails soft to keyless without it. "
                         "Cached profiles always show regardless of this flag.")
    ap.add_argument("--profile-top", action="store_true",
                    help="Like --profile, but only for the 'top' scraped set: companies whose prior "
                         "omega is >= 0, plus thin/unscored ones (no omega). Skips the negative-omega "
                         "'distrusted' companies (good ratings, manufactured-looking distribution). "
                         "Reads omega from the prior batch.csv; implies --profile.")
    ap.add_argument("--no-hiring", action="store_true",
                    help="Skip the open-roles check (use only what's already cached)")
    ap.add_argument("--no-hiring-gate", action="store_true",
                    help="Don't skip non-hiring candidates before scraping (scrape the whole pool)")
    ap.add_argument("--thin-floor", type=int, default=REVIEW_FLOOR, metavar="N",
                    help=f"Minimum reviews to SCRAPE a company (default {REVIEW_FLOOR}). Lower it "
                         f"(e.g. 40) to scrape+score young companies below the floor; they are still "
                         f"flagged lowConfidence (the {REVIEW_FLOOR}-review confidence line is fixed). "
                         f"Useful for watching thin AI startups — scores are noisy, take with salt.")
    args = ap.parse_args(argv)

    if args.coverage:
        cands = load_candidates()
        hires = hiring.describe_map()
        cache = _read_score_cache()
        eligible = [e for e in cands if (hires.get(str(e["employerId"])) or {}).get("core")]
        analyzed, never = [], []
        for e in eligible:
            eid = str(e["employerId"])
            row = cache.get(eid) or {}
            when = row.get("analyzed_at")
            (analyzed if when else never).append((e.get("name") or eid, when,
                                                  (hires.get(eid) or {}).get("core", 0)))
        print(f"analyze coverage — {len(eligible)} candidates hiring a core role:")
        print(f"  analyzed: {len(analyzed)}   never analyzed: {len(never)}")
        if never:
            print(f"\n  NEVER ANALYZED ({len(never)}) — core-hiring but no analyzed_at:")
            for nm, _, core in sorted(never, key=lambda x: -x[2]):
                print(f"    {nm:36} core={core}")
        stale = [x for x in analyzed if x[1]]
        if stale:
            oldest = min(stale, key=lambda x: x[1])
            print(f"\n  oldest analyzed_at: {oldest[1]}  ({oldest[0]})")
        print("\n  (analyzed_at is missing for rows scored before this field existed; "
              "a rescore backfills it. Run `batch.py` to analyze the never-analyzed set.)")
        return 0

    if args.rescore_only:
        paths = sorted(DATA_DIR.glob("employer-*.json"))
        print(f"re-scoring {len(paths)} scraped companies in data/ …")
        # A foreground `batch.py --rescore-only` is its own run; a background MCP batch calls
        # main() in-process after its scrape, and set_run_scope has already tagged that run.
        if winnow.RUN_SCOPE is None:
            winnow.report_status("rescore", state="starting", total=len(paths), i=0, new_run=True)
        names = _name_map()
        eid_names = {eid_of(p): names.get(eid_of(p)) for p in paths}
        gen_names = eid_names
        if args.profile_top:
            omega = _prior_omega_by_name()
            gen_names = {eid: nm for eid, nm in eid_names.items()
                         if omega.get(nm) is None or omega.get(nm) >= 0}
            skipped = len(eid_names) - len(gen_names)
            print(f"--profile-top: profiling {len(gen_names)} top companies "
                  f"(omega≥0 or unscored); skipping {skipped} negative-omega.")
        if args.no_enrich:
            descs = _describe_map()
        elif args.profile_top:
            enrich_descriptions(gen_names, want_profile=True)  # generate only for the top set
            descs = enrich_descriptions(eid_names, want_profile=False)  # keyless-fill the rest + display
        else:
            descs = enrich_descriptions(eid_names, want_profile=args.profile)
        hires = hiring.describe_map() if args.no_hiring else hiring.fill_cache(eid_names, log=log)
        sizes = _size_map()
        industries = _industry_map()
        score_cache = _read_score_cache()
        winnow.report_status("rescore", state="scoring", total=len(paths), i=0)
        rows = []
        for _i, _p in enumerate(paths, 1):
            rows.append(score_one(_p, names, descs, hires, score_cache, sizes, industries))
            if _i % 25 == 0 or _i == len(paths):
                winnow.report_status("rescore", state="scoring", total=len(paths), i=_i)
        SCORE_CACHE.write_text(json.dumps(score_cache))
        rows, cols = write_table(rows, args.sort)
        print_table(rows, cols)
        print(f"\n→ {OUT_CSV} ({len(rows)} companies)")
        if args.html:
            print(f"→ {write_html(rows)} (open in a browser)")
        winnow.report_status("rescore", state="done", total=len(paths), i=len(paths),
                             companies=len(rows))
        return 0

    cands = load_candidates()
    if args.limit:
        cands = cands[:args.limit]
    s = winnow.new_session()
    total = len(cands)
    already = sum(1 for e in cands if find_scraped(e["employerId"]) is not None)
    PROGRESS_LOG.write_text("")  # fresh log per run
    score_cache = _read_score_cache()

    # HIRING GATE — the cheap call before the expensive one. The jobs endpoint is far more
    # forgiving than the reviews endpoint (discovery pages it at 1.2s; reviews need ~10s), so we
    # hiring-check every candidate first (1 request each, cached) and then only spend the ~63s
    # review scrape on companies actually hiring a core role. A company you can't join isn't worth
    # the scrape budget. Already-scraped companies are never gated (their data stays).
    hire_gate = not args.no_hiring_gate
    hires = {}
    if not args.no_hiring:
        hires = hiring.fill_cache({str(e["employerId"]): e.get("name") for e in cands},
                                  session=s, log=log)
    elif hire_gate:
        hires = hiring.describe_map()

    thin_ledger = _read_thin_ledger()

    def gated_out(e):
        """True if this fresh candidate should skip the expensive scrape: not hiring a relevant role,
        or known-thin and re-checked recently. GATE_TIER decides how wide 'relevant' is — 'core' only,
        or 'core_adjacent' (core OR adjacent)."""
        if find_scraped(e["employerId"]) is not None:
            return False   # already scraped — never gated, its data stays
        if _thin_fresh(thin_ledger.get(str(e["employerId"]))):
            return True     # fell below the review floor recently; don't re-probe until stale
        if not hire_gate:
            return False
        h = hires.get(str(e["employerId"])) or {}
        hiring_relevant = h.get("core") or (GATE_TIER == "core_adjacent" and h.get("adjacent"))
        return not hiring_relevant   # no relevant opening → not worth the review scrape right now

    log(f"batch start: {total} candidates ({already} already cached) | "
        f"retry={args.retry} | gap {GAP_MIN}-{GAP_MAX}s"
        + (" | hiring-gated" if hire_gate else " | no hiring gate"))
    status(state="starting", total=total, done=already, scraped_this_run=0)

    rows = []
    scraped_this_run = 0
    skipped_thin = 0
    skipped_not_hiring = 0
    consec_403 = 0   # run-long 403 streak → IP block; stop rather than hammer the ban
    for i, e in enumerate(cands, 1):
        eid = e["employerId"]
        name = e.get("name") or f"employer-{eid}"
        existed = find_scraped(eid) is not None
        if gated_out(e):
            skipped_not_hiring += 1
            h = hires.get(str(eid)) or {}
            log(f"[{i}/{total}] {name} (E{eid})  ⊘ not hiring a {GATE_TIER.replace('_', '/')} role "
                f"({h.get('total', 0)} open, 0 core) — skipping scrape")
            continue
        log(f"[{i}/{total}] {name} (E{eid}){'  · cached' if existed else ''}")
        status(state="cached" if existed else "scraping", i=i, total=total,
               company=name, employer_id=eid, scraped_this_run=scraped_this_run)

        def on_event(kind, info, _i=i, _name=name, _eid=eid):
            # Heartbeat from inside winnow.collect — keeps STATUS_FILE live so a
            # watcher can tell working/waiting/dead apart at a glance.
            if kind == "page":
                on_event._logged_wait = False  # a page landed — next wall logs its backoff afresh
                status(state="scraping", i=_i, total=total, company=_name,
                       employer_id=_eid, page=info["page"],
                       collected=info["collected"], expected=info["expected"],
                       scraped_this_run=scraped_this_run)
            elif kind == "rate_limit_hints":
                # The limiter revealed its own rules — log them so we stop guessing the shape.
                log(f"    ⓘ rate-limit headers ({info.get('status')}): {info['hints']}")
            elif kind == "rate_limit_wait":
                rem = info["remaining_s"]
                mins, secs = rem // 60, rem % 60
                # Log the wait the first time we see it (the heartbeat fires every 30s slice; we
                # only want one line in the feed, at the top of the backoff, not a line per slice).
                if not getattr(on_event, "_logged_wait", False):
                    log(f"    ⏳ rate-limited — backing off {mins}m{secs:02d}s "
                        f"(retry {info['hit']}/{info['retry']}), then re-bootstrapping")
                    on_event._logged_wait = True
                status(state="RATE_LIMITED", i=_i, total=total, company=_name,
                       employer_id=_eid, retry=f"{info['hit']}/{info['retry']}",
                       waiting=f"{mins}m{secs:02d}s left", scraped_this_run=scraped_this_run)

        try:
            path = scrape_one(s, eid, name, args.retry, on_event=on_event,
                              min_reviews=args.thin_floor)
        except winnow.LoginRequired as e:
            log(f"    ✗ {e}")
            log("    ✗ Glassdoor now requires an Indeed/Glassdoor login to read reviews — the "
                "anonymous scrape path is closed. This is fatal, not a rate limit: retrying "
                "won't help. Since Recruit folded Glassdoor into Indeed (2026), review access "
                "may now be gated. Nothing to fix in code here; the scraper needs an "
                "authenticated session or a new endpoint.")
            status(state="STOPPED_LOGIN_REQUIRED", i=i, total=total, company=name,
                   scraped_this_run=scraped_this_run)
            break
        except winnow.RateLimited:
            log("    ✗ rate limit survived all retries — stopping; rerun to resume "
                "(already-scraped companies are skipped).")
            status(state="STOPPED_RATE_LIMIT", i=i, total=total, company=name,
                   scraped_this_run=scraped_this_run)
            break
        except PermissionError:
            consec_403 += 1
            log(f"    ✗ 403 ({consec_403}/{MAX_CONSEC_403} consecutive)")
            if consec_403 >= MAX_CONSEC_403:
                log(f"    ✗ {MAX_CONSEC_403} consecutive 403s — IP is blocked, not a stale "
                    "session. Stopping so we don't harden the ban; a Glassdoor IP block "
                    "usually lifts within 24-72h. Rerun to resume (scraped companies skip).")
                status(state="STOPPED_IP_BLOCKED", i=i, total=total, company=name,
                       scraped_this_run=scraped_this_run)
                break
            if i < total:
                time.sleep(random.uniform(GAP_MIN, GAP_MAX))
            continue
        except SkippedThin as e:
            consec_403 = 0   # a response came back — not blocked
            skipped_thin += 1
            thin_ledger[str(eid)] = {"name": name, "count": e.count,
                                     "checkedOn": date.today().isoformat()}
            THIN_LEDGER.write_text(json.dumps(thin_ledger, indent=1))  # persist so next run skips it
            log(f"    ⊘ skipped: {e.count} reviews < {REVIEW_FLOOR} floor (1 request)")
            if i < total:
                time.sleep(random.uniform(GAP_MIN, GAP_MAX))
            continue
        if path:
            consec_403 = 0   # a full scrape landed — not blocked
            if not existed:
                scraped_this_run += 1
            row = score_one(path, _name_map(), score_cache=score_cache, sizes=_size_map(), industries=_industry_map())
            if row:
                rows.append(row)
                pub, rec_avg = row.get("published"), row["avg"]
                # Lead with Glassdoor's published rating (what the 4.0 filter gates on); show the
                # Winnow-recomputed window average only when it diverges (capped companies).
                if pub is not None and rec_avg is not None and pub != rec_avg:
                    avg_str = f"★{pub} (Winnow {rec_avg})"
                else:
                    avg_str = f"★{pub if pub is not None else rec_avg}"
                log(f"    ✓ {avg_str} | rec {row['recommend']} | "
                    f"leaver-gap {row['leaver_gap']} | traj {row['trajectory']}")
        if not existed and i < total:
            time.sleep(random.uniform(GAP_MIN, GAP_MAX))

    status(state="done", total=total, scraped_this_run=scraped_this_run,
           skipped_thin=skipped_thin, skipped_not_hiring=skipped_not_hiring,
           on_disk=len(list(DATA_DIR.glob("employer-*.json"))))
    if skipped_not_hiring:
        log(f"skipped {skipped_not_hiring} not hiring a core role (cheap jobs check, no scrape spent)")
    if skipped_thin:
        log(f"skipped {skipped_thin} thin companies (<{REVIEW_FLOOR} reviews, 1 request each)")

    # Always (re)build the full table from everything on disk, not just this run's rows,
    # so a resumed/partial batch still emits the complete picture.
    _nm = _name_map()
    paths = sorted(DATA_DIR.glob("employer-*.json"))
    eid_names = {eid_of(p): _nm.get(eid_of(p)) for p in paths}
    descs = _describe_map() if args.no_enrich else enrich_descriptions(eid_names, want_profile=args.profile or args.profile_top)
    hires = hiring.describe_map() if args.no_hiring else hiring.fill_cache(eid_names, log=log)
    sizes = _size_map()
    industries = _industry_map()
    all_rows = [score_one(p, _nm, descs, hires, score_cache, sizes, industries) for p in paths]
    SCORE_CACHE.write_text(json.dumps(score_cache))
    all_rows, cols = write_table(all_rows, args.sort)
    print()
    print_table(all_rows, cols)
    print(f"\n→ {OUT_CSV} ({len(all_rows)} companies)")
    if args.html:
        print(f"→ {write_html(all_rows)} (open in a browser)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
