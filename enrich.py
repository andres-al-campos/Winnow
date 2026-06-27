#!/usr/bin/env python3
"""
Company description enrichment — answers "what does this company actually do?"

Glassdoor's overview has only coarse sector/industry buckets and no real description, and its
`website` field is flaky, so descriptions come from a firmographic source:

    primary  : People Data Labs Company Enrichment  (GET /v5/company/enrich, X-Api-Key)
    fallback : the company's own website meta-description (keyless, only if we have a domain)

PDL's free tier is 100 company lookups/month — comfortably above the gated candidate volume,
since only in-band survivors get enriched. Both layers are best-effort: if neither yields
anything, describe() returns None and discovery proceeds with sector/industry only.

Set the key once:  export PDL_API_KEY=...   (or put it in a .env file)
Sign up: https://www.peopledatalabs.com/signup  ·  key: https://dashboard.peopledatalabs.com
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from curl_cffi import requests as curl

PDL_URL = "https://api.peopledatalabs.com/v5/company/enrich"


# --------------------------------------------------------------------------- #
# key loading
# --------------------------------------------------------------------------- #

def _load_key() -> str | None:
    key = os.environ.get("PDL_API_KEY")
    if key:
        return key.strip()
    env = Path(".env")
    if env.exists():
        for line in env.read_text().splitlines():
            if line.startswith("PDL_API_KEY"):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


# --------------------------------------------------------------------------- #
# primary: People Data Labs
# --------------------------------------------------------------------------- #

def from_pdl(name: str, website: str | None, key: str) -> dict | None:
    """Look up a company by name (or website) and return its description + firmographics.

    Confirmed schema: response carries `summary`, `industry`, `employee_count`, `founded`,
    `display_name`, `website`. `status == 200` means a confident match; 404 = no match.
    """
    params = {"min_likelihood": 5}
    if website:
        params["website"] = website
    else:
        params["name"] = name
    try:
        r = curl.get(PDL_URL, params=params, headers={"X-Api-Key": key},
                     timeout=20, impersonate="chrome")
        if r.status_code != 200:
            return None
        d = r.json()
        if d.get("status") != 200:
            return None
        summary = d.get("summary")
        if not summary:
            return None
        return {
            "description": summary.strip()[:300],
            "descriptionSource": "pdl",
            "pdlIndustry": d.get("industry"),
            "pdlEmployeeCount": d.get("employee_count"),
            "pdlFounded": d.get("founded"),
            "pdlWebsite": d.get("website"),
        }
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# fallback: company website meta-description
# --------------------------------------------------------------------------- #

_META_DESC = re.compile(
    r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)', re.I)
_OG_DESC = re.compile(
    r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)', re.I)


def from_website(website: str | None) -> dict | None:
    """Only used when we have a real domain (e.g. PDL returned one but no summary, or
    Glassdoor's website field was populated). We do NOT guess domains — a wrong guess
    yields a confident-wrong description, worse than a blank."""
    if not website:
        return None
    url = website if website.startswith("http") else "https://" + website
    try:
        r = curl.get(url, timeout=12, impersonate="chrome")
        if r.status_code != 200:
            return None
        m = _META_DESC.search(r.text) or _OG_DESC.search(r.text)
        if not m:
            return None
        import html
        return {"description": html.unescape(m.group(1).strip())[:300],
                "descriptionSource": "website"}
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# public seam
# --------------------------------------------------------------------------- #

def describe(name: str, website: str | None = None) -> dict:
    """Best-effort firmographics. Returns at least {description, descriptionSource}."""
    blank = {"description": None, "descriptionSource": None}
    key = _load_key()
    if key:
        hit = from_pdl(name, website, key)
        if hit:
            return hit
        # PDL may have returned a real website even without a summary — use it for the fallback.
    # Fallback only with a known domain (never a guess).
    hit = from_website(website)
    return hit or blank


if __name__ == "__main__":
    import sys, json
    n = sys.argv[1] if len(sys.argv) > 1 else "Indeed"
    site = sys.argv[2] if len(sys.argv) > 2 else None
    print(f"PDL key present: {bool(_load_key())}")
    print(json.dumps(describe(n, website=site), indent=2))
