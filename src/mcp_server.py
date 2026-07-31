#!/usr/bin/env python3
"""
Winnow MCP — drive the whole pipeline from an MCP client (e.g. Claude Desktop).

The pipeline is two questions joined at a Glassdoor employerId:
    discover / gather  — "who is hiring me?"  (Adzuna postings, ATS boards)
    scrape / score     — "who is good?"        (Glassdoor reviews -> Omega, surplus_warmth)

Tools are grouped by COST, because that's the axis a driver has to reason about:

  free      read state files, no network            budget_status, board_coverage,
                                                     rank, list_openings, pipeline_status
  cheap     web fetches, rate-limited, no API quota  resolve_boards, read_boards
  spendy    a metered resource, reported up front    gather_adzuna (API budget),
                                                     scrape_reviews (Glassdoor rate limit)
  compute   local, slow, free                        score

The driver here is a human in an MCP client who approves each call, so the spendy tools
don't re-implement a confirmation gate — they report what they will cost and honour the
existing hard caps (budget_left, BLOCK_GIVE_UP). They never silently overspend.

Every tool returns a compact summary — counts, top-N, file pointers — never a dump. A tool
that returned 4000 postings would blow the caller's context; that's what `rank` and
`list_openings` with a `limit` are for.

Run:  uv run python src/mcp_server.py         (stdio; what an MCP client launches)
"""
from __future__ import annotations

import csv
import io
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server.fastmcp import FastMCP  # noqa: E402

import boards   # noqa: E402
import gather   # noqa: E402

BATCH_CSV = ROOT / "var" / "state" / "batch.csv"

mcp = FastMCP("winnow")


# --------------------------------------------------------------------------- #
# helpers — read state, never mutate it
# --------------------------------------------------------------------------- #

def _load_batch() -> list[dict]:
    if not BATCH_CSV.exists():
        return []
    with BATCH_CSV.open() as fh:
        return list(csv.DictReader(fh))


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _capture(fn, *a, **k) -> tuple[object, str]:
    """Run a print-heavy pipeline function, returning (its return value, its stdout).
    The functions were written for a CLI; this lets a tool surface their summary line
    without the caller ever seeing the raw scroll."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        rv = fn(*a, **k)
    return rv, buf.getvalue()


# --------------------------------------------------------------------------- #
# free — read-only, safe to call any number of times
# --------------------------------------------------------------------------- #

@mcp.tool()
def budget_status() -> dict:
    """Adzuna API calls used and remaining this month. Free. Check before gather_adzuna —
    the monthly budget is the hard limit the whole pipeline is paced around."""
    left = gather.budget_left()
    cap = int(gather.CFG.get("monthly_call_budget", 800))
    return {"month": gather._budget()["month"], "calls_used": cap - left,
            "calls_left": left, "monthly_cap": cap}


@mcp.tool()
def board_coverage() -> dict:
    """ATS board resolution coverage: how many scored companies have a readable job board,
    by platform, plus the failure breakdown. Free (reads the boards ledger)."""
    led = boards.load_ledger()
    from collections import Counter
    status = Counter(r.get("status") for r in led.values())
    plat = Counter(r.get("platform") for r in led.values() if r.get("platform"))
    readable = status.get("ats", 0) + status.get("careers_ldjson", 0)
    jobs = sum(r.get("jobs") or 0 for r in led.values())
    return {
        "companies_in_ledger": len(led),
        "readable": readable,
        "readable_pct": round(readable / len(led) * 100) if led else 0,
        "total_jobs_readable": jobs,
        "by_status": dict(status),
        "by_platform": dict(plat),
        "retryable_failures": status.get("fetch_failed", 0) + status.get("blocked", 0),
    }


@mcp.tool()
def rank(limit: int = 20, by: str = "omega", min_score: float | None = None,
         industry: str | None = None) -> dict:
    """Top companies from the scored table, ranked by a score column.

    by:        'omega' (fakeness-adjusted quality, the headline) or 'surplus_warmth'
               (mission-vs-hype residual). Default 'omega'.
    min_score: only companies at or above this score.
    industry:  case-insensitive substring filter on the industry column.

    Free — reads var/state/batch.csv. Only companies with scraped reviews have a score;
    everything else is null and excluded from the ranking.
    """
    col = "surplus_warmth" if by.startswith("s") else "omega"
    rows = _load_batch()
    scored = []
    for r in rows:
        v = _num(r.get(col))
        if v is None:
            continue
        if min_score is not None and v < min_score:
            continue
        if industry and industry.lower() not in (r.get("industry") or "").lower():
            continue
        scored.append(r)
    scored.sort(key=lambda r: _num(r.get(col)) or -9e9, reverse=True)
    top = [{
        "name": r.get("name"),
        "eid": r.get("eid"),
        "omega": _num(r.get("omega")),
        "surplus_warmth": _num(r.get("surplus_warmth")),
        "reviews": _num(r.get("reviews")),
        "industry": r.get("industry"),
        "website": r.get("website"),
    } for r in scored[:limit]]
    return {"ranked_by": col, "scored_companies": len(scored), "returned": len(top),
            "companies": top}


@mcp.tool()
def list_openings(company: str | None = None, eid: int | None = None,
                  profile_fit: bool = False, us_remote: bool = False,
                  limit: int = 40) -> dict:
    """Live job openings from the postings ledger, from cache — no network.

    company:      case-insensitive substring match on company name.
    eid:          exact Glassdoor employerId (more precise than name).
    profile_fit:  keep only software/data/frontend/full-stack/product-eng titles.
    us_remote:    keep only US-eligible remote postings.
    Attaches each company's omega/surplus_warmth from the scored table when present.
    """
    import re
    posts = gather.load_postings()
    scores = {r.get("eid"): r for r in _load_batch()}
    FIT = re.compile(r"\b(software engineer|software developer|full[- ]?stack|front[- ]?end|"
                     r"frontend|data engineer|product engineer|web developer|platform engineer|"
                     r"tools? engineer|product designer|ui engineer|ux engineer)\b", re.I)
    REMOTE = re.compile(r"\bremote\b|\banywhere\b", re.I)
    NONUS = re.compile(r"argentina|brazil|chile|colombia|mexico|venezuela|poland|"
                       r"t[uü]rkiye|turkey|india|ontario|\bUK\b", re.I)

    out = []
    for p in posts:
        if eid is not None and p.get("employerId") != eid:
            continue
        if company and company.lower() not in (p.get("company") or "").lower():
            continue
        title, loc = p.get("title") or "", p.get("location") or ""
        if profile_fit and not FIT.search(title):
            continue
        if us_remote:
            if not REMOTE.search(loc):
                continue
            if NONUS.search(loc) and not re.search(r"united states|u\.s\.|\bus\b|usa", loc, re.I):
                continue
        srow = scores.get(str(p.get("employerId"))) or {}
        out.append({"title": title, "company": p.get("company"),
                    "location": loc, "url": p.get("url"),
                    "source": p.get("source_board") or "adzuna",
                    "omega": _num(srow.get("omega"))})
    out.sort(key=lambda j: (j["omega"] if j["omega"] is not None else -9e9), reverse=True)
    return {"matched": len(out), "returned": min(len(out), limit),
            "openings": out[:limit]}


@mcp.tool()
def pipeline_status() -> dict:
    """One-glance state of the whole pipeline: postings on hand, scored companies, board
    coverage, Adzuna budget. Free. The right first call to orient before doing anything."""
    posts = gather.load_postings()
    from collections import Counter
    by_src = Counter("board" if str(p.get("adzuna_id", "")).startswith("board:") else "adzuna"
                     for p in posts)
    rows = _load_batch()
    scored = sum(1 for r in rows if _num(r.get("omega")) is not None)
    cov = board_coverage()
    return {
        "postings_total": len(posts),
        "postings_by_source": dict(by_src),
        "companies_in_table": len(rows),
        "companies_scored": scored,
        "board_readable_pct": cov["readable_pct"],
        "adzuna_calls_left": gather.budget_left(),
    }


# --------------------------------------------------------------------------- #
# cheap — web fetches, rate-limited, no API quota
# --------------------------------------------------------------------------- #

@mcp.tool()
def resolve_boards(limit: int | None = None, retry: bool = False) -> dict:
    """Find ATS job boards for scored companies that don't have one yet.

    Cheap: careers-page fetches at ~1s each, no API budget. Idempotent — a settled company
    is skipped, so re-running costs nothing. retry=True revisits only transient failures
    (timeouts, 403s), never settled 404s.

    limit caps how many companies to check this run (useful to keep a call short).
    """
    led = boards.load_ledger()
    have = {str(e) for e in led}
    targets = [{"eid": int(r["eid"]), "name": r["name"], "website": r["website"]}
               for r in _load_batch()
               if (r.get("website") or "").strip()
               and (retry or str(r.get("eid")) not in have)]
    if limit:
        targets = targets[:limit]
    _, out = _capture(boards.resolve, targets, retry_only=retry, verbose=True)
    return {"checked_up_to": len(targets), "log_tail": out.strip().splitlines()[-3:],
            "coverage": board_coverage()}


@mcp.tool()
def read_boards() -> dict:
    """Read live openings from every resolved ATS board into the postings ledger.

    Free of API quota — ATS reads at ~0.3s each. 87% of openings arrive born-enriched
    (full job text already attached). Merges into the ledger, deduping against Adzuna
    postings, so the two sources compose instead of double-counting.
    """
    _, out = _capture(gather.read_boards, verbose=True)
    return {"summary": out.strip().splitlines()[-1] if out.strip() else "",
            "postings_total": len(gather.load_postings())}


# --------------------------------------------------------------------------- #
# spendy — a metered resource; cost is reported, hard caps honoured
# --------------------------------------------------------------------------- #

@mcp.tool()
def gather_adzuna(what: str, where: str = "austin, tx", max_pages: int = 2) -> dict:
    """Fetch job postings from Adzuna for one query, resolve their companies, queue them.

    SPENDS the Adzuna monthly budget: up to `max_pages` API calls (1 page = 1 call = up to
    50 postings). Refuses to run if the budget is exhausted. Check budget_status first.

    what:  role query, e.g. "data engineer". where: a city — Adzuna needs a place, there is
    no remote-only search. Results are cached to disk, so re-running the same query is free.
    """
    left = gather.budget_left()
    if left <= 0:
        return {"error": "Adzuna monthly budget exhausted.",
                "fix": "Wait for the monthly reset, or raise gather.monthly_call_budget in "
                       "ref/filter.json. No call was made.",
                "calls_left": 0}
    if max_pages > left:
        max_pages = left       # never overrun the cap, even if asked to
    sources = [{"what": what, "where": where}]
    before = gather.budget_left()
    kept, out = _capture(gather.gather, sources, max_pages=max_pages,
                         allow_network=True, resolve=True, enrich=True)
    spent = before - gather.budget_left()
    return {"query": {"what": what, "where": where}, "api_calls_spent": spent,
            "postings_resolved": len(kept) if kept else 0,
            "calls_left": gather.budget_left(),
            "log_tail": out.strip().splitlines()[-4:]}


@mcp.tool()
def analyze_companies(names: list[str], confirm_scrape: bool = False) -> dict:
    """Run the Winnow analysis on a named list of companies — "here are the companies, show
    their scores."

    Two phases, so a scrape is never a surprise:

    1. PLAN (confirm_scrape=False, the default). Resolve each name to a Glassdoor employerId
       (one cheap typeahead call each) and bucket it:
         already_scored   — in the scored table, returned WITH its omega / surplus_warmth now.
         cached_needs_score— reviews on disk but not yet scored; a free `score` will surface it.
         needs_scrape      — not on disk; requires the SPENDY Glassdoor scrape.
         unresolved        — no Glassdoor match (bad spelling, or not a company).
       Nothing is spent. The report says what scraping the `needs_scrape` set would cost.
       CHECK the resolved (name → eid) pairs here — the typeahead can mis-hit a short name.

    2. SPEND (confirm_scrape=True). Scrape every `needs_scrape` company (~10s each, the step
       that risks the Glassdoor IP ban — it stops after repeated 403s rather than hammer),
       then rescore the whole corpus and return each requested company's fresh score.

    Note omega is corpus-relative: adding companies re-z-scores everyone, so a freshly scraped
    company's score is meaningful only against the ~300 already in the corpus, and existing
    ranks shift slightly. That's why the scrape always ends with a full rescore.
    """
    import winnow
    import batch

    batch_rows = _load_batch()
    rows = {r.get("eid"): r for r in batch_rows}

    # Resolve names against the LOCAL corpus first — free, and immune to Glassdoor renames
    # (e.g. "SonarSource" is now "Sonar" on Glassdoor, so the typeahead misses it, but our
    # scored table still has it under the old name/eid). Typeahead is the fallback for names
    # we've never pulled.
    import re as _re

    def _norm(x: str) -> str:
        # fold to a comparable key: lowercase, drop a trailing corp suffix (Inc/LLC/.org/…),
        # strip non-alphanumerics. Lets "FamilySearch" match the table's "FamilySearch.org".
        x = _re.sub(r"\b(inc|llc|ltd|corp|corporation|co|company|group|holdings|"
                    r"technologies|labs)\b", "", x.lower())
        x = _re.sub(r"\.(org|com|io|ai|net)\b", "", x)
        return _re.sub(r"[^a-z0-9]", "", x)

    local_by_name = {}
    for r in batch_rows:                                    # scored table (authoritative)
        if r.get("name") and r.get("eid"):
            local_by_name.setdefault(_norm(r["name"]), r["eid"])
    for eid, nm in batch._name_map().items():               # then the candidate pool
        if nm:
            local_by_name.setdefault(_norm(nm), eid)

    s = None
    resolved, unresolved = [], []
    for nm in names:
        eid = local_by_name.get(_norm(nm))
        how = "local"
        if eid is None:
            if s is None:
                s = winnow.new_session()
            try:
                eid = winnow.resolve_employer_id(s, nm)
                how = "glassdoor"
            except LookupError:
                unresolved.append(nm)
                continue
        resolved.append((nm, int(eid), how))

    def _score_of(eid):
        r = rows.get(str(eid)) or {}
        om = _num(r.get("omega"))
        return None if om is None else {
            "name": r.get("name"), "eid": eid, "omega": om,
            "surplus_warmth": _num(r.get("surplus_warmth")),
            "reviews": _num(r.get("reviews")), "industry": r.get("industry")}

    already, cached, to_scrape = [], [], []
    for nm, eid, how in resolved:
        hit = _score_of(eid)
        if hit is not None:
            already.append({"requested": nm, **hit})
        elif batch.find_scraped(eid) is not None:
            cached.append({"requested": nm, "eid": eid})
        else:
            to_scrape.append({"requested": nm, "eid": eid})

    plan = {
        "resolved": [{"requested": nm, "eid": eid, "via": how} for nm, eid, how in resolved],
        "unresolved": unresolved,
        "already_scored": already,
        "cached_needs_score": [c["requested"] for c in cached],
        "needs_scrape": [c["requested"] for c in to_scrape],
    }

    # A free rescore surfaces the cached-but-unscored ones without spending anything.
    if cached and not to_scrape and not confirm_scrape:
        _capture(batch.main, ["--rescore-only"])
        rows = {r.get("eid"): r for r in _load_batch()}
        scored_now, unscorable = [], []
        for c in cached:
            h = _score_of(c["eid"])
            (scored_now if h is not None else unscorable).append(h or c["requested"])
        plan["cached_now_scored"] = scored_now
        if unscorable:   # scraped + analyzed, but no score (below the review/confidence floor)
            plan["scraped_but_unscorable"] = unscorable
        return {"phase": "done", **plan}

    if not confirm_scrape:
        n = len(to_scrape)
        plan["phase"] = "plan"
        plan["scrape_cost"] = {
            "companies_to_scrape": n,
            "est_seconds": n * 10,
            "risk": "Glassdoor rate limit / IP ban on large batches",
            "to_proceed": "call analyze_companies again with confirm_scrape=True",
        } if n else {"companies_to_scrape": 0, "note": "nothing to scrape"}
        return plan

    # SPEND — scrape the needs_scrape set, then rescore the whole corpus.
    scraped, failed, blocked = [], [], []
    consec_403 = 0
    for c in to_scrape:
        try:
            _, _log = _capture(batch.scrape_one, s, c["eid"], c["requested"], 3)
            path = batch.find_scraped(c["eid"])
            (scraped if path is not None else failed).append(c["requested"])
            consec_403 = 0
        except PermissionError:
            consec_403 += 1
            blocked.append(c["requested"])
            if consec_403 >= 3:
                break   # IP-level block; stop rather than plow into a ban
        except batch.SkippedThin:
            failed.append(c["requested"] + " (too few reviews)")
            consec_403 = 0
        except winnow.RateLimited:
            blocked.append(c["requested"])
            break

    _capture(batch.main, ["--rescore-only"])
    rows = {r.get("eid"): r for r in _load_batch()}
    return {
        "phase": "done",
        "scraped": scraped, "failed": failed,
        "blocked_stopped_early": blocked,
        "unresolved": unresolved,
        "scores": [h for nm, eid, how in resolved if (h := _score_of(eid)) is not None],
    }


@mcp.tool()
def scrape_reviews(limit: int | None = None) -> dict:
    """Scrape Glassdoor reviews for queued companies, then score the corpus (Omega, SW).

    SPENDS the Glassdoor rate limit: ~10s per company, and this is the step that gets
    IP-banned in large batches — it self-limits, stopping after repeated blocks rather than
    hammering. Use `limit` to scrape a small batch. Reviews are cached, so scoring is free
    to repeat afterwards with `score`.
    """
    import batch
    argv = []
    if limit:
        argv += ["--limit", str(limit)]
    _, out = _capture(batch.main, argv)
    tail = out.strip().splitlines()[-6:]
    return {"scraped_up_to": limit, "log_tail": tail}


# --------------------------------------------------------------------------- #
# compute — local, free, recompute scores over cached reviews
# --------------------------------------------------------------------------- #

@mcp.tool()
def score(build_html: bool = False) -> dict:
    """Recompute the scored table (Omega, surplus_warmth) from reviews already on disk.

    Free — no scraping, no API. Omega is corpus-relative, so this reshuffles all scores
    whenever the set of scraped companies changes. Run after scrape_reviews, or after
    adding companies, to refresh the ranking. build_html also writes the dashboard.
    """
    import batch
    argv = ["--rescore-only"] + (["--html"] if build_html else [])
    _, out = _capture(batch.main, argv)
    rows = _load_batch()
    scored = sum(1 for r in rows if _num(r.get("omega")) is not None)
    return {"companies_in_table": len(rows), "companies_scored": scored,
            "log_tail": out.strip().splitlines()[-3:]}


if __name__ == "__main__":
    mcp.run()
