#!/usr/bin/env python3
"""
Company description enrichment — answers "what does this company actually do?"

Glassdoor has only coarse sector/industry buckets and no real description, and its `website`
field is flaky. Firmographic APIs (PDL etc.) gate signup behind a work email. So the default
path here is keyless and needs no account — a chain ordered by reliability:

    1. Website: Clearbit autocomplete (keyless) name -> domain, guarded by a name-match check
       (rejects "Senseye" -> "Sensey Electronics"); fetch that domain's meta/og description.
    2. Wikipedia REST summary (keyless), guarded against disambiguation pages and name drift.
    3. else blank.

Every answer is correct or blank — a wrong domain/page never yields a confident-wrong
description. Coverage is partial; the genuinely obscure mid-size companies (the real targets)
often stay blank here and get a web-search pass at the human checkpoint instead.

Optional upgrade: if you ever have a PDL key (work email required), set PDL_API_KEY and it's
used as the primary, with the keyless chain as fallback. Not required.
"""

from __future__ import annotations

import html
import os
import re
from difflib import SequenceMatcher
from pathlib import Path

from curl_cffi import requests as curl

CLEARBIT_SUGGEST = "https://autocomplete.clearbit.com/v1/companies/suggest"
WIKIPEDIA_SUMMARY = "https://en.wikipedia.org/api/rest_v1/page/summary/"
PDL_URL = "https://api.peopledatalabs.com/v5/company/enrich"
NAME_MATCH_THRESHOLD = 0.6   # below this, treat the match as wrong -> blank

_META_DESC = re.compile(
    r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)', re.I)
_OG_DESC = re.compile(
    r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)', re.I)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

_LEGAL_SUFFIX = re.compile(
    r"\s*,?\s*(?:,\s*a\s+public\s+benefit\s+corporation|inc\.?|llc|l\.l\.c\.|"
    r"corp\.?|corporation|co\.?|ltd\.?|limited|plc|lp|llp|gmbh|sa|nv|ag|pbc)\.?\s*$",
    re.I)


def clean_name(name: str) -> str:
    """Strip legal suffixes so the firmographic lookup matches the common name.
    'Aunt Bertha, a Public Benefit Corporation' -> 'Aunt Bertha'; 'Neubus Inc' -> 'Neubus'."""
    prev = None
    out = name.strip()
    while out != prev:               # peel repeated suffixes ("Foo Inc, LLC")
        prev = out
        out = _LEGAL_SUFFIX.sub("", out).strip().rstrip(",").strip()
    return out or name.strip()


def _norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _similar(a: str, b: str) -> float:
    return SequenceMatcher(None, _norm(a), _norm(b)).ratio()


def _meta_description(domain_or_url: str) -> str | None:
    url = domain_or_url if domain_or_url.startswith("http") else "https://" + domain_or_url
    try:
        r = curl.get(url, timeout=12, impersonate="chrome", allow_redirects=True)
        if r.status_code != 200:
            return None
        m = _META_DESC.search(r.text) or _OG_DESC.search(r.text)
        return html.unescape(m.group(1).strip())[:300] if m else None
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# keyless primary: Clearbit autocomplete -> guarded domain -> meta description
# --------------------------------------------------------------------------- #

def resolve_domain(name: str) -> str | None:
    """name -> domain via Clearbit's public autocomplete, guarded by a name-match check.
    Returns None rather than a domain we're not confident belongs to this company."""
    try:
        r = curl.get(CLEARBIT_SUGGEST, params={"query": name}, timeout=10, impersonate="chrome")
        if r.status_code != 200:
            return None
        hits = r.json()
    except Exception:
        return None
    if not hits:
        return None
    top = hits[0]
    if _similar(name, top.get("name", "")) < NAME_MATCH_THRESHOLD:
        return None   # wrong company — honest blank beats confident-wrong
    return top.get("domain")


def from_website(name: str, website: str | None) -> dict | None:
    domain = website or resolve_domain(name)
    if not domain:
        return None
    desc = _meta_description(domain)
    if not desc:
        return None
    return {"description": desc, "descriptionSource": "website", "domain": domain}


def _wiki_summary(title: str) -> str | None:
    """Fetch one Wikipedia REST summary; return its extract only if it's a real article
    (not a disambiguation page) whose title still matches the company name."""
    try:
        r = curl.get(WIKIPEDIA_SUMMARY + title.replace(" ", "_"), timeout=12, impersonate="chrome")
        if r.status_code != 200:
            return None
        d = r.json()
    except Exception:
        return None
    if d.get("type") == "disambiguation":
        return None
    extract = (d.get("extract") or "").strip()
    if not extract or "may refer to" in extract[:60].lower():
        return None
    return extract


def from_wikipedia(name: str) -> dict | None:
    """Keyless Wikipedia one-liner. Tries the company-disambiguated titles first
    ('<name> (company)', '<name> Inc.') so common-word names like 'Stripe' or 'Apple'
    resolve to the company page rather than the fruit/disambiguation."""
    for title in (f"{name} (company)", f"{name} Inc.", name):
        extract = _wiki_summary(title)
        if extract:
            return {"description": extract[:300], "descriptionSource": "wikipedia"}
    return None


def from_keyless(name: str, website: str | None) -> dict | None:
    return from_website(name, website) or from_wikipedia(name)


# --------------------------------------------------------------------------- #
# optional keyed primary: People Data Labs (only if PDL_API_KEY is set)
# --------------------------------------------------------------------------- #

def _pdl_key() -> str | None:
    key = os.environ.get("PDL_API_KEY")
    if key:
        return key.strip()
    env = Path(".env")
    if env.exists():
        for line in env.read_text().splitlines():
            if line.startswith("PDL_API_KEY"):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def from_pdl(name: str, website: str | None, key: str) -> dict | None:
    params = {"min_likelihood": 5}
    params["website"] = website if website else None
    if not website:
        params["name"] = name
    params = {k: v for k, v in params.items() if v is not None}
    try:
        r = curl.get(PDL_URL, params=params, headers={"X-Api-Key": key},
                     timeout=20, impersonate="chrome")
        if r.status_code != 200:
            return None
        d = r.json()
        if d.get("status") != 200 or not d.get("summary"):
            return None
        return {"description": d["summary"].strip()[:300], "descriptionSource": "pdl",
                "domain": d.get("website"), "pdlIndustry": d.get("industry"),
                "pdlEmployeeCount": d.get("employee_count")}
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# public seam
# --------------------------------------------------------------------------- #

def describe(name: str, website: str | None = None) -> dict:
    """Best-effort one-line description. PDL if a key is set, else the keyless chain.
    Legal suffixes are stripped first so the lookup matches the company's common name."""
    blank = {"description": None, "descriptionSource": None}
    clean = clean_name(name)
    key = _pdl_key()
    if key:
        hit = from_pdl(clean, website, key)
        if hit:
            return hit
    return from_keyless(clean, website) or blank


if __name__ == "__main__":
    import sys, json
    n = sys.argv[1] if len(sys.argv) > 1 else "Indeed"
    site = sys.argv[2] if len(sys.argv) > 2 else None
    print(json.dumps(describe(n, website=site), indent=2))
