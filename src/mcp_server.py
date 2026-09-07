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


def _pid_alive(pid) -> bool:
    """True if a process with this pid is running. A stale 'running' manifest whose worker
    died must not block new scrapes, so start_scrape checks this before refusing.

    The implementation (including the zombie check) lives in winnow so the dashboard launcher
    and this server agree about the same processes.
    """
    import winnow
    return winnow.pid_alive(pid)


def _resolve_names(names: list[str]) -> tuple[list[tuple[str, int, str]], list[str]]:
    """Map each requested name to a Glassdoor employerId, local corpus first.

    Returns (resolved, unresolved) where resolved is [(requested, eid, via)] and via is
    'local' (matched our scored table / candidate pool — free, and immune to Glassdoor
    renames like SonarSource→Sonar or a .org suffix) or 'glassdoor' (fell back to the
    typeahead for a name we've never pulled). unresolved is names with no match at all.
    """
    import re
    import winnow
    import batch

    def norm(x: str) -> str:
        x = re.sub(r"\b(inc|llc|ltd|corp|corporation|co|company|group|holdings|"
                   r"technologies|labs)\b", "", x.lower())
        x = re.sub(r"\.(org|com|io|ai|net)\b", "", x)
        return re.sub(r"[^a-z0-9]", "", x)

    local = {}
    for r in _load_batch():                       # scored table (authoritative)
        if r.get("name") and r.get("eid"):
            local.setdefault(norm(r["name"]), r["eid"])
    for eid, nm in batch._name_map().items():     # then the candidate pool
        if nm:
            local.setdefault(norm(nm), eid)

    s = None
    resolved, unresolved = [], []
    for nm in names:
        eid = local.get(norm(nm))
        if eid is not None:
            resolved.append((nm, int(eid), "local"))
            continue
        if s is None:
            s = winnow.new_session()
        try:
            resolved.append((nm, int(winnow.resolve_employer_id(s, nm)), "glassdoor"))
        except LookupError:
            unresolved.append(nm)
    return resolved, unresolved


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
    # Return the resolved company NAMES, not just a count and a log tail — they are what
    # start_scrape takes, and without them a caller can't act on what it just paid for.
    seen, companies = set(), []
    for x in (kept or []):
        nm, eid = x.get("company"), x.get("employerId")
        if nm and nm not in seen:
            seen.add(nm)
            companies.append({"name": nm, "eid": eid})
    return {"query": {"what": what, "where": where}, "api_calls_spent": spent,
            "postings_resolved": len(kept) if kept else 0,
            "companies_resolved": len(companies),
            "names": [c["name"] for c in companies],
            "companies": companies,
            "calls_left": gather.budget_left(),
            "log_tail": out.strip().splitlines()[-4:],
            "next_action": "Pass `names` to start_scrape, or call list_queued for the full "
                           "backlog including earlier gathers."}


@mcp.tool()
def list_queued(source: str = "postings", limit: int = 100,
                unscraped_only: bool = True) -> dict:
    """The companies waiting to be scraped, BY NAME — the list to hand to start_scrape.

    gather_adzuna and read_boards resolve postings to companies, but the resolved names lived
    only in a log tail, so there was no way to name them for a scrape. This returns them.

    source: 'postings' (companies with a live opening — what gather/read_boards produced) or
            'candidates' (the discovery pool batch.py walks).
    unscraped_only: drop companies whose reviews are already on disk (default True).
    Free — reads the ledgers. Names come back start_scrape-ready, most postings first.
    """
    import re, glob, collections
    on_disk = {re.search(r"employer-(\d+)", f).group(1)
               for f in glob.glob(str(ROOT / "data" / "reviews" / "employer-*.json"))}
    out = []
    if source.startswith("cand"):
        try:
            cands = json.loads((ROOT / "var" / "ledgers" / "candidates.json").read_text())
        except (json.JSONDecodeError, OSError) as e:
            return {"error": f"can't read candidates.json: {e}"}
        for e in cands:
            eid = str(e.get("employerId"))
            if unscraped_only and eid in on_disk:
                continue
            out.append({"name": e.get("name"), "eid": e.get("employerId"),
                        "reviews": e.get("reviewCount"), "industry": e.get("industry")})
    else:
        posts = gather.load_postings()
        by = collections.Counter()
        meta = {}
        for x in posts:
            eid = x.get("employerId")
            if not eid:
                continue
            if unscraped_only and str(eid) in on_disk:
                continue
            key = (x.get("company"), eid)
            by[key] += 1
            meta.setdefault(key, x.get("location"))
        for (nm, eid), n in by.most_common():
            out.append({"name": nm, "eid": eid, "postings": n, "location": meta.get((nm, eid))})
    total = len(out)
    out = out[:limit]
    return {"source": "candidates" if source.startswith("cand") else "postings",
            "unscraped_only": unscraped_only, "total": total, "returned": len(out),
            "names": [c["name"] for c in out if c.get("name")],
            "companies": out,
            "next_action": ("Pass `names` (or a slice of it) to start_scrape."
                            if out else "Nothing queued — run gather_adzuna or read_boards.")}


@mcp.tool()
def analyze_companies(names: list[str]) -> dict:
    """Look up the Winnow analysis for a named list of companies — "here are the companies,
    show their scores." Read-only and free: it never scrapes.

    Resolves each name to a Glassdoor employerId (local corpus first — free and immune to
    Glassdoor renames like SonarSource→Sonar or a .org suffix — then the typeahead) and
    buckets it:
      already_scored        — in the scored table, returned WITH omega / surplus_warmth now.
      scraped_but_unscorable— reviews on disk but no score, each with the REASON: below_rating_floor
                              (excluded by design — permanent until ref/filter.json's
                              discovery.min_rating is lowered; re-scraping is useless) or
                              below_review_floor (too thin). Check this before concluding a
                              scrape failed — a successful scrape lands here, not in the table.
      needs_scrape          — not on disk. To get a score, hand these to start_scrape, which
                              runs the (slow, ban-risky) scrape in the background and rescores
                              the corpus when done. This tool does not do that — it only reads.
      unresolved            — no Glassdoor match (bad spelling, or not a company).
    CHECK the resolved (name → eid, via) pairs — the typeahead can mis-hit a short name.
    """
    import batch

    def _why_unscorable(eid) -> dict:
        """Which gate a scraped company missed, with its number. Three gates apply in order:
        the table's published-rating floor (MIN_RATING), the review-count floor
        (analyze.MIN_REVIEWS, which sets low_confidence), and Omega's own eligibility floor on
        the RECOMPUTED histogram mean (_OMEGA_AVG_FLOOR) — which is stricter than the table
        floor, so a company can sit in the table with a blank omega."""
        try:
            d = json.loads(batch.find_scraped(eid).read_text())
        except (json.JSONDecodeError, OSError, AttributeError):
            return {"reason": "unreadable review file"}
        st = d.get("stats") or {}
        n = len(d.get("reviews") or [])
        row = rows.get(str(eid)) or {}
        # published (Glassdoor's weighted composite) exists only on the table row — the scraped
        # file carries just the recomputed histogram mean. Absent from the table, avg is all
        # there is, and it stands in for the gate the same way write_table falls back to it.
        pub = _num(row.get("published"))
        avg = _num(row.get("avg")) or st.get("averageRating")
        in_table = bool(row)
        gate = pub if pub is not None else avg
        perm = ("Re-scraping won't change it — lower the floor in ref/filter.json to include it.")
        if not in_table and batch.MIN_RATING is not None and gate is not None \
                and gate < batch.MIN_RATING:
            return {"reason": "below_rating_floor", "rating": gate, "floor": batch.MIN_RATING,
                    "reviews": n,
                    "note": f"★{gate} is under the ★{batch.MIN_RATING} table floor, so the row is "
                            f"dropped from the table entirely — not pending. {perm}"}
        import analyze
        if n < analyze.MIN_REVIEWS:
            return {"reason": "below_review_floor", "reviews": n, "floor": analyze.MIN_REVIEWS,
                    "note": f"{n} reviews is under the {analyze.MIN_REVIEWS} floor — too thin "
                            f"to score reliably (low_confidence)."}
        if avg is not None and avg < batch._OMEGA_AVG_FLOOR:
            return {"reason": "below_omega_floor", "avg": avg, "published": pub,
                    "floor": batch._OMEGA_AVG_FLOOR, "reviews": n,
                    "note": f"true histogram mean ★{avg} is under Omega's ★"
                            f"{batch._OMEGA_AVG_FLOOR} eligibility floor (stricter than the ★"
                            f"{batch.MIN_RATING} table floor), so the row exists but Omega is "
                            f"blank — not pending. {perm}"}
        return {"reason": "unscored", "reviews": n, "avg": avg, "published": pub,
                "note": "On disk and past the floors but absent from the table — try `score` "
                        "to rebuild it."}

    rows = {r.get("eid"): r for r in _load_batch()}
    resolved, unresolved = _resolve_names(names)

    def _score_of(eid):
        r = rows.get(str(eid)) or {}
        om = _num(r.get("omega"))
        return None if om is None else {
            "name": r.get("name"), "eid": eid, "omega": om,
            "surplus_warmth": _num(r.get("surplus_warmth")),
            "reviews": _num(r.get("reviews")), "industry": r.get("industry")}

    already, unscorable, need = [], [], []
    for nm, eid, how in resolved:
        hit = _score_of(eid)
        if hit is not None:
            already.append({"requested": nm, **hit})
        elif batch.find_scraped(eid) is not None:
            # Scraped but no score. WHICH floor it missed decides what the caller should do, so
            # name it: a rating miss is permanent (re-scraping changes nothing — only lowering
            # ref/filter.json discovery.min_rating surfaces it), a thin one may pass later.
            unscorable.append({"requested": nm, "eid": eid, **_why_unscorable(eid)})
        else:
            need.append({"requested": nm, "eid": eid})

    out = {
        "resolved": [{"requested": nm, "eid": eid, "via": how} for nm, eid, how in resolved],
        "unresolved": unresolved,
        "already_scored": already,
        "scraped_but_unscorable": unscorable,
        "needs_scrape": [c["requested"] for c in need],
    }
    if need:
        out["hint"] = (f"{len(need)} company(ies) have no reviews yet. Pass them to "
                       f"start_scrape to scrape in the background, then call analyze_companies "
                       f"again once it reports done.")
    return out


SCRAPE_MANIFEST = ROOT / "var" / "state" / "scrape_batch.json"


@mcp.tool()
def start_scrape(names: list[str]) -> dict:
    """Scrape a named list of companies in the BACKGROUND, fire-and-forget.

    A fresh company's scrape is slow (~1-2 min each: reviews page at ~10s, paced to dodge the
    rate limit) and can stall much longer on a Glassdoor throttle — too long to block an MCP
    call on. So this launches a DETACHED worker and returns immediately. The worker writes each
    company to disk as it finishes and rescores the whole corpus at the end. You don't wait and
    you don't babysit it: come back later and call analyze_companies (or rank) to read the
    scores, or scrape_batch_status for a progress snapshot.

    Resumable and crash-safe: a ban, network drop, or killed call loses only the company in
    flight — call start_scrape again with the same names to pick up the rest (already-scraped
    companies are skipped for free). Only one background batch runs at a time; starting a new
    one while another is live is refused (check scrape_batch_status first).

    Returns what it queued: the resolved (name→eid) pairs, any unresolved names, and any that
    are already scraped (skipped). CHECK the resolved pairs — a typeahead mis-hit would scrape
    the wrong company.
    """
    import subprocess
    import batch

    # Refuse to stack batches — one detached worker at a time keeps the rate-limit budget sane.
    # But a crashed/killed worker leaves a stale "running" manifest; check the PID is actually
    # alive before blocking, or a dead batch would lock out every future scrape.
    # A dashboard-launched batch holds the shared lock. Both scrape Glassdoor on one IP and one
    # rate-limit budget, so they must not overlap — the dashboard checks this manifest for the
    # same reason.
    import winnow
    held = winnow.lock_holder()
    if held:
        return {"error": "A batch launched from the dashboard is already running.",
                "fix": "Wait for it to finish (the dashboard's Runs tab shows its progress), "
                       "then start this scrape again.",
                "running_since": held.get("created")}
    if SCRAPE_MANIFEST.exists():
        try:
            prev = json.loads(SCRAPE_MANIFEST.read_text())
            if prev.get("state") == "running" and _pid_alive(prev.get("pid")):
                return {"error": "A background scrape is already running.",
                        "fix": "Wait for it to finish (check scrape_batch_status), or if it's "
                               "stuck, remove var/state/scrape_batch.json and retry.",
                        "running_since": prev.get("started")}
        except (json.JSONDecodeError, OSError):
            pass   # unreadable manifest — treat as no live batch, overwrite below

    resolved, unresolved = _resolve_names(names)
    queued, skipped = [], []
    for nm, eid, how in resolved:
        if batch.find_scraped(eid) is not None:
            skipped.append({"requested": nm, "eid": eid})     # already on disk
        else:
            queued.append({"name": nm, "eid": eid, "via": how, "status": "pending"})

    if not queued:
        return {"launched": False, "reason": "nothing to scrape — all resolved names already "
                "on disk or unresolved", "skipped_already_scraped": skipped,
                "unresolved": unresolved}

    manifest = {
        "state": "starting",
        "created": None,
        "companies": queued,
        "unresolved": unresolved,
        "skipped_already_scraped": [s["requested"] for s in skipped],
    }
    SCRAPE_MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    SCRAPE_MANIFEST.write_text(json.dumps(manifest, indent=2))

    # Detached: its own session so it survives this MCP call returning / Desktop closing the
    # call. stdout/stderr to a log; the manifest is the real progress channel.
    logf = open(ROOT / "var" / "logs" / "scrape_batch.out", "a")
    proc = subprocess.Popen(
        ["uv", "run", "python", str(ROOT / "src" / "scrape_batch.py"),
         "--manifest", str(SCRAPE_MANIFEST)],
        cwd=str(ROOT), stdout=logf, stderr=logf,
        start_new_session=True,          # detach from this process group
    )
    # Record the launcher pid so a later start_scrape can tell a live batch from a stale
    # "running" manifest left by a crash. (This is the `uv run` wrapper pid; the worker is
    # its child. os.kill(pid,0) staying true while either is alive is exactly what we want.)
    manifest["pid"] = proc.pid
    SCRAPE_MANIFEST.write_text(json.dumps(manifest, indent=2))
    return {
        "launched": True,
        "queued": [{"name": c["name"], "eid": c["eid"], "via": c["via"]} for c in queued],
        "skipped_already_scraped": [s["requested"] for s in skipped],
        "unresolved": unresolved,
        "note": f"Scraping {len(queued)} company(ies) in the background (~1-2 min each). "
                f"Read results later with analyze_companies; check progress with "
                f"scrape_batch_status.",
    }


@mcp.tool()
def scrape_batch_status() -> dict:
    """Progress of the background scrape started by start_scrape. Free, instant — reads the
    batch manifest. Reports overall state (starting/running/done/blocked_stopped/
    login_required_stopped/…), and each company's outcome (pending/scraped/too_thin/blocked/
    network_error/login_required). When state is done, call analyze_companies to read the fresh
    scores. No live batch → says so.

    Failed vs still-going, without guesswork: read `next_action`. state is running (working),
    stalled (alive but silent >5m — hung), died (worker gone), done (scores ready), or a
    *_stopped (rate limit / login wall). `worker_alive` and `stale_seconds` are the raw
    evidence behind that call; `scores_ready` says whether the table has the scores yet, since
    a company is on disk minutes before the rescore writes it.

    login_required_stopped is FATAL, not a rate limit: Glassdoor served an Indeed/Glassdoor
    auth wall, so the anonymous scrape path is closed and rerunning won't help — the `note`
    field explains it. (Watched for since Recruit folded Glassdoor into Indeed in 2026.)"""
    if not SCRAPE_MANIFEST.exists():
        return {"state": "none", "note": "No background scrape has been started."}
    try:
        d = json.loads(SCRAPE_MANIFEST.read_text())
    except (json.JSONDecodeError, OSError) as e:
        return {"state": "unreadable", "error": str(e)}
    from collections import Counter
    by = Counter(c.get("status") for c in d.get("companies", []))
    state = d.get("state")
    if state == "running" and not _pid_alive(d.get("pid")):
        # manifest says running but the worker is gone — it crashed or was killed mid-batch.
        state = "died"   # whatever reached disk is scored on the next start_scrape / score
    # The manifest only advances during the SCRAPE loop; the phases after it (hiring-check,
    # enrich, rescore) can run for many minutes without touching it. Read the live phase from
    # batch_status.json so a mid-rescore batch reads as working rather than as a frozen manifest.
    phase = phase_detail = None
    try:
        live = json.loads((ROOT / "var" / "state" / "batch_status.json").read_text())
        if live.get("scope") == "scrape_only":
            phase = live.get("phase")
            tot, i = live.get("total"), live.get("i")
            phase_detail = f"{phase}: {i}/{tot}" if tot and i is not None else f"{phase}: {live.get('state')}"
    except (json.JSONDecodeError, OSError):
        pass

    # A scraped company has reviews on disk but no SCORE until the rescore writes the table.
    # Report that gap explicitly — it is the usual reason analyze_companies still shows nothing.
    scraped = {c["name"] for c in d.get("companies", []) if c.get("status") == "scraped"}
    in_table = {(r.get("name") or "").lower() for r in _load_batch()}
    pending = sorted(n for n in scraped if n.lower() not in in_table)

    stale = None
    if d.get("updated"):
        from datetime import datetime, timezone
        try:
            stale = int((datetime.now(timezone.utc)
                         - datetime.fromisoformat(d["updated"])).total_seconds())
        except ValueError:
            pass

    # Every phase heartbeats well inside this: a scrape company is ~63s + a 4-9s gap, enrich
    # writes per company (LLM call capped at 60s), hiring-check and rescore every 25. A longer
    # silence from a live worker means stuck, not slow — say so instead of "still working".
    STALL_AFTER = 300

    if state == "died":
        nxt = "Worker died mid-batch. Re-run start_scrape with the same names to finish."
    elif state == "running" and stale is not None and stale > STALL_AFTER:
        state = "stalled"
        nxt = (f"No progress for {stale // 60}m"
               + (f" (last: {phase_detail})" if phase_detail else "")
               + ". The worker is alive but not advancing — likely a hung network read. "
                 "Kill the pid and re-run start_scrape with the same names; scraped companies "
                 "are kept, so it resumes.")
    elif state == "running":
        nxt = ("Still working" + (f" ({phase_detail})" if phase_detail else "")
               + ". Scores are not readable until it reports done.")
    elif state == "done":
        nxt = "Call analyze_companies (or rank) to read the fresh scores."
    else:
        nxt = "Batch stopped — see state/note."

    return {
        "state": state,
        "phase": phase,
        "worker_alive": _pid_alive(d.get("pid")),
        "stale_seconds": stale,
        "started": d.get("started"),
        "updated": d.get("updated"),
        "finished": d.get("finished"),
        "counts": dict(by),
        "companies": [{"name": c["name"], "status": c["status"],
                       **({"error": c["error"]} if c.get("error") else {})}
                      for c in d.get("companies", [])],
        "rescored": d.get("rescored"),
        "scores_ready": not pending,
        **({"scraped_pending_score": pending} if pending else {}),
        "next_action": nxt,
        **({"note": d["login_required"]} if d.get("login_required") else {}),
    }


@mcp.tool()
def scrape_reviews(limit: int | None = None) -> dict:
    """Scrape Glassdoor reviews for queued companies, then score the corpus (Omega, SW).

    SPENDS the Glassdoor rate limit: ~10s per company, and this is the step that gets
    IP-banned in large batches — it self-limits, stopping after repeated blocks rather than
    hammering. Use `limit` to scrape a small batch. Reviews are cached, so scoring is free
    to repeat afterwards with `score`.

    `limit` is a HEAD SLICE of the discovery pool, not a queue cursor: two calls with the same
    limit walk the same companies, and the second scrapes nothing new. `newly_scraped` reports
    actual new files, so a repeat reads as 0. To scrape SPECIFIC companies — anything
    gather_adzuna or read_boards resolved — get their names from list_queued and pass them to
    start_scrape instead.
    """
    import glob
    import re

    import batch

    def _on_disk():
        return {m.group(1) for f in glob.glob(str(ROOT / "data" / "reviews" / "employer-*.json"))
                if (m := re.search(r"employer-(\d+)", f))}

    # `limit` slices the FRONT of the discovery pool every call — there is no cursor. Two identical
    # calls re-walk the same companies, and a caller reading only the log tail sees the same names
    # twice and reasonably concludes the queue is stuck. Count real new files so a repeat call
    # reports 0 instead of looking like fresh work.
    before = _on_disk()
    argv = ["--html", "--profile"]   # new MCP batches get LLM profiles (fails soft w/o key)
    if limit:
        argv += ["--limit", str(limit)]
    _, out = _capture(batch.main, argv)
    newly = sorted(_on_disk() - before)
    tail = out.strip().splitlines()[-6:]
    result = {"limit": limit, "newly_scraped": len(newly), "log_tail": tail}
    if not newly:
        result["note"] = (
            "No NEW companies were scraped. `limit` takes the first N of the discovery pool "
            "(candidates.json) on every call — it is not a queue cursor — so repeating this call "
            "re-walks companies already on disk. Raise `limit` to reach further into the pool, or "
            "call list_queued for waiting companies BY NAME and hand those to start_scrape.")
        result["next_action"] = "Call list_queued to see what is actually waiting, by name."
    # The table + csv path printed after the loop would push a mid-batch STOPPED_ line out of
    # the 6-line tail, so read the terminal state from the status file instead of hoping it's
    # in the tail. A login wall is fatal and must not look like a normal completion.
    try:
        st = json.loads((ROOT / "var" / "state" / "batch_status.json").read_text()).get("state")
    except (json.JSONDecodeError, OSError):
        st = None
    if st == "STOPPED_LOGIN_REQUIRED":
        result["stopped"] = "login_required"
        result["note"] = ("Glassdoor served an Indeed/Glassdoor login wall — the anonymous scrape "
                          "path is closed. This is fatal, not a rate limit; rerunning won't help. "
                          "The scraper needs an authenticated session or a new endpoint.")
    elif st and st.startswith("STOPPED_"):
        result["stopped"] = st.removeprefix("STOPPED_").lower()   # rate_limit / ip_blocked
    return result


# --------------------------------------------------------------------------- #
# compute — local, free, recompute scores over cached reviews
# --------------------------------------------------------------------------- #

@mcp.tool()
def score(build_html: bool = True) -> dict:
    """Recompute the scored table (Omega, surplus_warmth) from reviews already on disk.

    Free — no scraping, no API. Omega is corpus-relative, so this reshuffles all scores
    whenever the set of scraped companies changes. Run after scrape_reviews, or after
    adding companies, to refresh the ranking. Rebuilds the dashboard (winnow.html) by
    default so new companies show up; pass build_html=False to skip that for a faster
    score-only run.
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
