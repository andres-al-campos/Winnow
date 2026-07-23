#!/usr/bin/env python3
"""
Boards — read a company's job board at the source, for free.

Adzuna answers "who is hiring?" across companies you haven't met yet. Once you know the
company, its own ATS answers the same question better: one request returns EVERY open
role with the full description, a structured location, and the department — no API quota,
no bot-detection interstitial, and no staleness, because the ATS board IS the recruiter's
database rather than a crawl of it.

    uv run python src/boards.py --resolve        # find each company's board, write ledger
    uv run python src/boards.py --retry          # re-try only the transient failures
    uv run python src/boards.py --report         # coverage + what went wrong where

Resolution follows redirects instead of guessing slugs. A company's /careers page nearly
always redirects to its real board, and the redirect target names both the platform and
the exact slug — which beats spelling guesses ("arlotechnologie", "frontcom") that miss
companies that plainly do have boards.

NOTHING is dropped. Every company lands in the ledger with a status explaining what
happened, because "we couldn't check" and "there is nothing there" are different facts and
only one of them is worth retrying. See STATUS below.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from curl_cffi import requests as curl

ROOT = Path(__file__).resolve().parent.parent
BOARDS = ROOT / "var" / "ledgers" / "boards.json"

DELAY = 1.0                # these are ordinary page fetches spread across many hosts
TIMEOUT = 15

# Outcome vocabulary. The split that matters is verdict vs. "not checked yet": a timeout
# and an empty board look identical if you only store a boolean, and one of them would
# permanently write off a company over a blip.
STATUS = {
    "ats":            "board found on a known ATS, jobs read",
    "careers_ldjson": "no ATS, but the careers page embeds JobPosting blocks",
    "careers_bare":   "careers page reached, nothing structured on it (often JS-rendered)",
    "no_careers":     "no careers path answered — every candidate URL 404'd",
    "blocked":        "the site refused us (403/429) — retry from elsewhere or later",
    "no_domain":      "no website recorded — nothing to resolve from",
    "fetch_failed":   "timeout / DNS / connection error — TRANSIENT, retry later",
    "name_mismatch":  "a board answered but named a different company — refused",
}
# Only these get revisited by --retry. A 404 is a settled fact: the path does not exist and
# will not start existing, so re-fetching it forever is just noise. A 403 or a timeout is
# the site declining to answer *this time*, which is a different thing and worth another go.
RETRYABLE = {"fetch_failed", "blocked"}

# Public JSON endpoints, in the order worth trying. Each entry maps a slug to a URL and a
# parser that returns (job_count, company_name_or_None). company_name is what makes a
# wrong slug detectable instead of silent.
def _gh(d):   return len(d.get("jobs") or []), None
def _lever(d): return (len(d), None) if isinstance(d, list) else (0, None)
def _ashby(d): return len(d.get("jobs") or []), (d.get("organizationName") or None)
def _workable(d): return len(d.get("results") or []), None
def _smart(d): return len(d.get("content") or []), None
def _recruitee(d): return len(d.get("offers") or []), None
def _workday(d): return int(d.get("total") or 0), None

PLATFORMS = [
    ("greenhouse",      "https://boards-api.greenhouse.io/v1/boards/{s}/jobs", _gh),
    ("ashby",           "https://api.ashbyhq.com/posting-api/job-board/{s}",   _ashby),
    ("lever",           "https://api.lever.co/v0/postings/{s}?mode=json",      _lever),
    ("workable",        "https://apply.workable.com/api/v3/accounts/{s}/jobs", _workable),
    ("smartrecruiters", "https://api.smartrecruiters.com/v1/companies/{s}/postings", _smart),
    ("recruitee",       "https://{s}.recruitee.com/api/offers/",               _recruitee),
]

# Workday doesn't fit the single-slug shape: its board lives at
# {tenant}.wd{N}.myworkdayjobs.com/{site} — three parts, none guessable, and its listing
# comes from a POST to a CXS endpoint, not a GET. So it's never slug-guessed; it's only
# reachable when a careers page redirects to a myworkdayjobs URL, which hands over all
# three parts at once. The slug we store is the compound "tenant/wdN/site".
_WORKDAY_HOST = re.compile(r"([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com", re.I)


def _workday_url(compound: str) -> str | None:
    """'tenant/wdN/site' -> the CXS jobs endpoint. None if the slug isn't the 3-part shape."""
    parts = compound.split("/")
    if len(parts) != 3:
        return None
    tenant, wd, site = parts
    return f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"


def _parse_workday_url(url: str) -> str | None:
    """Read 'tenant/wdN/site' out of a landed myworkdayjobs URL, or None if it isn't one."""
    m = _WORKDAY_HOST.search(url)
    if not m:
        return None
    tenant, wd = m.group(1).lower(), m.group(2).lower()
    parts = [p for p in urlparse(url).path.split("/") if p]
    # The site is the last non-empty path segment before any /job/... detail suffix.
    site = next((p for p in parts if p.lower() != "en-us"), None)
    if parts and parts[0].lower() == "wday":     # already a cxs URL: .../cxs/{tenant}/{site}/...
        site = parts[3] if len(parts) > 3 else None
    return f"{tenant}/{wd}/{site}" if site else None

# Board hosts as they appear in a redirect target, mapped to the platform whose API serves
# them. The slug is the first meaningful path segment.
BOARD_HOSTS = {
    "boards.greenhouse.io": "greenhouse", "job-boards.greenhouse.io": "greenhouse",
    "jobs.lever.co": "lever",
    "jobs.ashbyhq.com": "ashby",
    "apply.workable.com": "workable",
    "jobs.smartrecruiters.com": "smartrecruiters",
    "careers.smartrecruiters.com": "smartrecruiters",
}

_LDJSON_RE = re.compile(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', re.S | re.I)

# Where companies actually put their careers page. Paths first (cheapest, most common),
# then the careers.* / jobs.* subdomains, which a path-only probe misses entirely.
CAREER_PATHS = (
    "/careers", "/jobs", "/careers/jobs", "/careers/open-positions", "/join-us",
    "/work-with-us", "/company/careers", "/company/jobs", "/about/careers",
    "/about/jobs", "/en/careers", "/opportunities",
)
CAREER_SUBDOMAINS = ("careers", "jobs", "apply")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_ledger() -> dict:
    if BOARDS.exists():
        try:
            return json.loads(BOARDS.read_text())
        except json.JSONDecodeError:
            pass
    return {}


def save_ledger(led: dict) -> None:
    BOARDS.parent.mkdir(parents=True, exist_ok=True)
    BOARDS.write_text(json.dumps(led, indent=1, sort_keys=True))


def normalize_domain(website: str | None) -> str | None:
    """Glassdoor's website field arrives as 'www.x.com', 'http://x.com', 'https://x.com/'."""
    if not website:
        return None
    w = website.strip()
    if not w:
        return None
    if not w.startswith(("http://", "https://")):
        w = "https://" + w
    host = urlparse(w).netloc.lower()
    return host[4:] if host.startswith("www.") else (host or None)


def slug_candidates(name: str, domain: str | None) -> list[str]:
    """Fallback guesses, used only when the redirect didn't name a slug outright."""
    out = []
    if domain:
        out.append(domain.split(".")[0])
    n = name.lower()
    n = re.sub(r",?\s*(inc\.?|llc|ltd|corp\.?|corporation|technologies|technology|"
               r"group|company|co\.|software|systems)\s*$", "", n).strip()
    out.append(re.sub(r"[^a-z0-9]", "", n))
    out.append(re.sub(r"[^a-z0-9]", "", name.lower()))
    out.append(re.sub(r"[^a-z0-9-]", "-", n).strip("-"))
    seen, keep = set(), []
    for s in out:
        s = (s or "").lower()
        if s and len(s) > 2 and s not in seen:
            seen.add(s)
            keep.append(s)
    return keep[:4]


def _names_agree(asked: str, got: str | None) -> bool:
    """A board that answers with someone else's name means the slug collided. Compare on
    alphanumerics only — 'Owner.com' vs 'Owner', 'Quora, Inc.' vs 'Quora' are the same."""
    if not got:
        return True                       # most platforms don't echo a name; can't refute
    a = re.sub(r"[^a-z0-9]", "", asked.lower())
    b = re.sub(r"[^a-z0-9]", "", got.lower())
    return a.startswith(b) or b.startswith(a) or a in b or b in a


def fetch_platform(platform: str, slug: str, s: curl.Session) -> tuple[int, str | None] | None:
    """(job_count, company_name) from one platform's API, or None if it isn't there."""
    if platform == "workday":
        url = _workday_url(slug)
        if not url:
            return None
        try:
            r = s.post(url, json={"appliedFacets": {}, "limit": 20, "offset": 0,
                                  "searchText": ""}, timeout=TIMEOUT)
        except Exception:
            return None
        if r.status_code != 200:
            return None
        try:
            return _workday(r.json())
        except Exception:
            return None

    spec = next((p for p in PLATFORMS if p[0] == platform), None)
    if not spec:
        return None
    _, tmpl, parse = spec
    try:
        r = s.get(tmpl.format(s=slug), timeout=TIMEOUT)
    except Exception:
        return None
    if r.status_code != 200:
        return None
    try:
        return parse(r.json())
    except Exception:
        return None


def discover_via_careers(domain: str, s: curl.Session) -> tuple[tuple[str, str] | None, str]:
    """Follow the company's own careers page and read the platform+slug off where it lands.

    This is the step that beats slug guessing: the company tells you where its board is
    instead of you inferring how it spells itself — which is how ashby/frontcareers and
    greenhouse/signifyd95 turn up, neither of them guessable from the name.

    Returns ((platform, slug) or None, reason) where reason explains a miss well enough to
    classify it: 'reached' (page answered, nothing on it) vs '404' (no such path anywhere)
    vs 'blocked' vs 'error' are four different outcomes, and only two are worth retrying.
    """
    urls = [f"https://{domain}{p}" for p in CAREER_PATHS]
    urls += [f"https://{sub}.{domain}" for sub in CAREER_SUBDOMAINS]
    reached = blocked = errored = False

    for url in urls:
        try:
            r = s.get(url, timeout=TIMEOUT, allow_redirects=True)
        except Exception:
            errored = True
            continue
        if r.status_code in (403, 429):
            blocked = True
            continue
        if r.status_code != 200:
            continue                      # 404 and friends: this path just isn't the one
        reached = True

        landed = str(r.url)
        host = urlparse(landed).netloc.lower()
        if host in BOARD_HOSTS:
            parts = [p for p in urlparse(landed).path.split("/") if p]
            if parts:
                return (BOARD_HOSTS[host], parts[0]), "redirect"
        # Workday's host is per-tenant, so it can't live in BOARD_HOSTS — match it by shape.
        if _WORKDAY_HOST.search(host):
            wd = _parse_workday_url(landed)
            if wd:
                return ("workday", wd), "redirect"
        # Landed on the company's own page — it may still link out to the board.
        for h, plat in BOARD_HOSTS.items():
            m = re.search(rf"https?://{re.escape(h)}/([A-Za-z0-9_-]+)", r.text)
            if m:
                return (plat, m.group(1)), "link"
        # ...or link out to a Workday board inline.
        m = _WORKDAY_HOST.search(r.text)
        if m:
            wd = _parse_workday_url(m.group(0) if "myworkdayjobs" in m.group(0) else
                                    f"https://{m.group(0)}/")
            # Recover the site path from the surrounding text if the bare host match lost it.
            full = re.search(r"https?://[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com/[A-Za-z0-9/_-]+",
                             r.text, re.I)
            if full:
                wd = _parse_workday_url(full.group(0)) or wd
            if wd:
                return ("workday", wd), "link"
        # Or carry the postings inline as schema.org blocks.
        if _jobposting_count(r.text):
            return ("ldjson", url), "ldjson"

    if reached:
        return None, "reached"
    if blocked:
        return None, "blocked"
    if errored:
        return None, "error"
    return None, "404"


def _jobposting_count(html: str) -> int:
    """How many schema.org JobPosting blocks a page carries. Same shape gather.py parses
    off Adzuna detail pages — Google's job indexing makes it near-universal on real
    career pages, which is what makes it a usable last resort."""
    n = 0
    for blob in _LDJSON_RE.findall(html or ""):
        try:
            d = json.loads(blob.strip())
        except Exception:
            continue
        for item in (d if isinstance(d, list) else [d]):
            if not isinstance(item, dict):
                continue
            if item.get("@type") == "JobPosting":
                n += 1
            elif item.get("@type") == "ItemList":
                n += sum(1 for e in (item.get("itemListElement") or [])
                         if isinstance(e, dict) and
                         (e.get("@type") == "JobPosting" or
                          (e.get("item") or {}).get("@type") == "JobPosting"))
    return n


def resolve_one(name: str, website: str | None, s: curl.Session) -> dict:
    """Find one company's board. Always returns a record — never raises, never drops."""
    rec = {"name": name, "checked": _now(), "platform": None, "slug": None,
           "domain": None, "jobs": 0, "note": None}
    domain = normalize_domain(website)
    rec["domain"] = domain

    if not domain:
        # No domain to follow, but the name alone may still hit a board.
        for slug in slug_candidates(name, None):
            for plat, _, _ in PLATFORMS:
                got = fetch_platform(plat, slug, s)
                if got and got[0]:
                    if not _names_agree(name, got[1]):
                        rec.update(status="name_mismatch", platform=plat, slug=slug,
                                   note=f"board named {got[1]!r}")
                        return rec
                    rec.update(status="ats", platform=plat, slug=slug, jobs=got[0])
                    return rec
        rec.update(status="no_domain", note="no website recorded and no slug guess hit")
        return rec

    found, reason = discover_via_careers(domain, s)
    if found and found[0] == "ldjson":
        url = found[1]
        try:
            n = _jobposting_count(s.get(url, timeout=TIMEOUT).text)
        except Exception:
            n = 0
        rec.update(status="careers_ldjson", platform="ldjson", slug=url, jobs=n)
        return rec
    if found:
        plat, slug = found
        got = fetch_platform(plat, slug, s)
        if got and got[0]:
            if not _names_agree(name, got[1]):
                rec.update(status="name_mismatch", platform=plat, slug=slug,
                           note=f"board named {got[1]!r}")
                return rec
            rec.update(status="ats", platform=plat, slug=slug, jobs=got[0],
                       note=f"via {reason}")
            return rec

    # The careers page didn't name a board — fall back to spelling guesses.
    for slug in slug_candidates(name, domain):
        for plat, _, _ in PLATFORMS:
            got = fetch_platform(plat, slug, s)
            if got and got[0]:
                if not _names_agree(name, got[1]):
                    continue                 # wrong company; keep looking
                rec.update(status="ats", platform=plat, slug=slug, jobs=got[0],
                           note="via slug guess")
                return rec

    # No board anywhere. Which KIND of no matters: a page that answered and simply had
    # nothing structured on it is settled, while a refusal or a timeout is the site
    # declining to answer this time and deserves another attempt later.
    # `reason` describes how the careers page went. When it names a board (redirect/link)
    # but we reach here, the board was found and then its API gave us nothing — a real
    # outcome of its own, not a careers-page failure.
    outcomes = {
        "reached":  ("careers_bare", "page fetched, no ATS and no ld+json (often JS-rendered)"),
        "blocked":  ("blocked", "403/429 from the careers page"),
        "error":    ("fetch_failed", "timeout or connection error"),
        "404":      ("no_careers", f"none of {len(CAREER_PATHS)} paths / "
                                   f"{len(CAREER_SUBDOMAINS)} subdomains answered"),
        "redirect": ("careers_bare", "careers page pointed at a board that returned no jobs"),
        "link":     ("careers_bare", "careers page linked a board that returned no jobs"),
        "ldjson":   ("careers_bare", "ld+json block present but held no JobPosting"),
    }
    status, note = outcomes.get(reason, ("careers_bare", f"unhandled reason {reason!r}"))
    rec.update(status=status, note=note)
    return rec


def resolve(companies: list[dict], *, retry_only: bool = False,
            verbose: bool = True) -> dict:
    """Resolve boards for companies [{eid, name, website}], updating the ledger in place.

    Resumable: a company with a settled status is skipped, so a run interrupted halfway
    costs nothing to repeat. --retry revisits only the transient failures.
    """
    led = load_ledger()
    s = curl.Session(impersonate="chrome120")
    todo = []
    for c in companies:
        prev = led.get(str(c["eid"]))
        if prev is None:
            todo.append(c)                       # never checked
        elif prev.get("status") in RETRYABLE:
            todo.append(c)                       # checked, but not settled
        elif retry_only:
            continue                             # --retry touches nothing else
        # a settled status is left alone; re-resolving it would cost a fetch to learn
        # what the ledger already says

    if verbose:
        print(f"{len(companies)} companies | {len(todo)} to check "
              f"({len(companies) - len(todo)} already settled)")

    for i, c in enumerate(todo, 1):
        rec = resolve_one(c["name"], c.get("website"), s)
        rec["eid"] = c["eid"]
        led[str(c["eid"])] = rec
        if verbose:
            tag = rec["status"]
            extra = f" {rec['platform']}/{rec['slug']} ({rec['jobs']} jobs)" if rec.get("platform") else ""
            print(f"  [{i}/{len(todo)}] {c['name'][:34]:36}{tag}{extra}")
        if i % 10 == 0:
            save_ledger(led)              # checkpoint; a crash keeps what it learned
        time.sleep(DELAY)

    save_ledger(led)
    return led


def report(led: dict | None = None) -> int:
    led = led if led is not None else load_ledger()
    if not led:
        print("No board ledger yet. Run --resolve first.")
        return 1
    from collections import Counter
    by = Counter(r.get("status") for r in led.values())
    total = len(led)
    print(f"\n{total} companies in the board ledger\n")
    for st, n in by.most_common():
        print(f"  {n:4}  {st:16}{STATUS.get(st, '')}")
    reach = [r for r in led.values() if r.get("status") in ("ats", "careers_ldjson")]
    jobs = sum(r.get("jobs", 0) for r in reach)
    print(f"\n  {len(reach)}/{total} reachable ({100*len(reach)//max(total,1)}%), "
          f"{jobs} jobs readable with no API quota")
    plats = Counter(r.get("platform") for r in reach)
    print(f"  platforms: {dict(plats)}")
    retry = [r for r in led.values() if r.get("status") in RETRYABLE]
    if retry:
        print(f"\n  {len(retry)} transient failures — re-run with --retry:")
        for r in retry[:10]:
            print(f"      {r['name'][:34]:36}{r.get('note')}")
    mism = [r for r in led.values() if r.get("status") == "name_mismatch"]
    if mism:
        print(f"\n  {len(mism)} refused on a name mismatch (a wrong slug is worse than a miss):")
        for r in mism:
            print(f"      {r['name'][:34]:36}{r.get('note')}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--resolve", action="store_true", help="find boards for scored companies")
    ap.add_argument("--retry", action="store_true", help="re-try only transient failures")
    ap.add_argument("--report", action="store_true", help="coverage and failure breakdown")
    ap.add_argument("--limit", type=int, help="cap how many companies to check this run")
    args = ap.parse_args()

    if args.report or not (args.resolve or args.retry):
        return report()

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import csv
    csv_path = ROOT / "var" / "state" / "batch.csv"
    if not csv_path.exists():
        print(f"No {csv_path.relative_to(ROOT)} — build the table first "
              f"(uv run python src/batch.py --rescore-only).", file=sys.stderr)
        return 1
    rows = list(csv.DictReader(csv_path.open()))
    companies = [{"eid": r["eid"], "name": r["name"], "website": r.get("website")}
                 for r in rows if r.get("eid")]
    if args.limit:
        companies = companies[:args.limit]
    led = resolve(companies, retry_only=args.retry)
    print()
    return report(led)


if __name__ == "__main__":
    raise SystemExit(main())
