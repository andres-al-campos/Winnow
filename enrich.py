#!/usr/bin/env python3
"""
Company description enrichment — answers "what does this company actually do?"

Glassdoor's overview has only coarse sector/industry buckets and no real description, so
descriptions come from a purpose-built firmographic source:

    primary  : TheirStack  (POST /v1/companies/search, Bearer auth)
    fallback : the company's own website meta-description

Both are best-effort. If neither yields anything (no key, no page, blocked), describe()
returns None and discovery proceeds with sector/industry only — enrichment never blocks.

Set the key once:  export THEIRSTACK_API_KEY=...   (or put it in a .env file)

NOTE: the TheirStack request/response shape below follows the documented endpoint
(base https://api.theirstack.com, Bearer auth, POST /v1/companies/search). The exact
response field names are unconfirmed without a live key — the mapping in
_parse_theirstack() is marked and should be verified on the first real call (see VERIFY.md).
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from curl_cffi import requests as curl

THEIRSTACK_URL = "https://api.theirstack.com/v1/companies/search"


# --------------------------------------------------------------------------- #
# key loading
# --------------------------------------------------------------------------- #

def _load_key() -> str | None:
    key = os.environ.get("THEIRSTACK_API_KEY")
    if key:
        return key.strip()
    env = Path(".env")
    if env.exists():
        for line in env.read_text().splitlines():
            if line.startswith("THEIRSTACK_API_KEY"):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


# --------------------------------------------------------------------------- #
# primary: TheirStack
# --------------------------------------------------------------------------- #

def _parse_theirstack(payload: dict) -> str | None:
    """Pull a one-line description out of the response.

    UNCONFIRMED field names — verify against a real response and adjust. We search a few
    likely shapes defensively so a minor naming difference doesn't silently return None.
    """
    companies = payload.get("data") or payload.get("companies") or payload.get("results") or []
    if isinstance(companies, dict):
        companies = [companies]
    if not companies:
        return None
    c = companies[0]
    for key in ("description", "long_description", "short_description", "about", "summary"):
        v = c.get(key)
        if v:
            return v.strip()[:300]
    return None


def from_theirstack(name: str, domain: str | None, key: str) -> str | None:
    body = {"limit": 1}
    # prefer domain match when we have one; fall back to name search
    if domain:
        body["company_domain_or"] = [domain]
    else:
        body["company_name_or"] = [name]
    try:
        r = curl.post(
            THEIRSTACK_URL,
            json=body,
            headers={"Authorization": f"Bearer {key}", "content-type": "application/json"},
            timeout=20,
            impersonate="chrome",
        )
        if r.status_code != 200:
            return None
        return _parse_theirstack(r.json())
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# fallback: company website meta-description
# --------------------------------------------------------------------------- #

_META_DESC = re.compile(
    r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)', re.I)
_OG_DESC = re.compile(
    r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)', re.I)


def from_website(website: str | None) -> str | None:
    if not website:
        return None
    url = website if website.startswith("http") else "https://" + website
    try:
        r = curl.get(url, timeout=12, impersonate="chrome")
        if r.status_code != 200:
            return None
        html = r.text
        m = _META_DESC.search(html) or _OG_DESC.search(html)
        return m.group(1).strip()[:300] if m else None
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# public seam
# --------------------------------------------------------------------------- #

def describe(name: str, domain: str | None = None, website: str | None = None) -> dict:
    """Best-effort one-line description. Returns {description, descriptionSource}."""
    key = _load_key()
    if key:
        desc = from_theirstack(name, domain, key)
        if desc:
            return {"description": desc, "descriptionSource": "theirstack"}
    desc = from_website(website or domain)
    if desc:
        return {"description": desc, "descriptionSource": "website"}
    return {"description": None, "descriptionSource": None}


if __name__ == "__main__":
    import sys
    n = sys.argv[1] if len(sys.argv) > 1 else "Indeed"
    site = sys.argv[2] if len(sys.argv) > 2 else None
    print(f"key present: {bool(_load_key())}")
    print(describe(n, website=site))
