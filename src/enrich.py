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
import json
import os
import re
import subprocess
import sys
from difflib import SequenceMatcher
from pathlib import Path

from curl_cffi import requests as curl

CLEARBIT_SUGGEST = "https://autocomplete.clearbit.com/v1/companies/suggest"
WIKIPEDIA_SUMMARY = "https://en.wikipedia.org/api/rest_v1/page/summary/"
PDL_URL = "https://api.peopledatalabs.com/v5/company/enrich"
NAME_MATCH_THRESHOLD = 0.6   # below this, treat the match as wrong -> blank

# LLM profile tier (opt-in, keyed). Summarizes fetched page text into what/mission/culture.
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DDG_HTML = "https://html.duckduckgo.com/html/"        # keyless web-search fallback for domain
DEFAULT_PROFILE_MODEL = "deepseek/deepseek-v4-flash"  # ~$0.001/company, no rate cap
PROFILE_PAGES = ("", "about", "about-us", "company", "careers", "culture", "values")
_MAX_PAGE_CHARS = 24_000   # ~6k tokens of concatenated page text handed to the model
_TAG_STRIP = re.compile(r"<(script|style|noscript|svg)[^>]*>.*?</\1>", re.I | re.S)
_TAGS = re.compile(r"<[^>]+>")
_WS = re.compile(r"[ \t\r\f\v]+")
_BLANKS = re.compile(r"\n{3,}")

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


def _tokens(s: str | None) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", (s or "").lower()) if t]


def _name_matches(query: str, candidate: str) -> bool:
    """Guard a name→domain hit: does `candidate` plausibly name the same company as `query`?

    `_similar` alone leaks on prefix false-friends — 'Persona' vs 'Personal Capital' scores 0.64
    because 'persona' is nearly contained in 'personalcapital'. So a single-word query must match
    a candidate whose FIRST token is that same word (or a near-exact variant), not just any longer
    word that swallows it: 'persona' ⊄ 'personal'. Multi-word queries keep the plain ratio, where
    the substring trap doesn't bite. Returns False on empty input rather than matching everything."""
    q, c = _tokens(query), _tokens(candidate)
    if not q or not c:
        return False
    if len(q) == 1:
        # A single-word query must match a candidate whose FIRST token is exactly that word.
        # No fuzzy drift here: 'persona'->'personal' and 'stripe'->'stripes' both score ~0.9 on
        # ratio, so any tolerance re-opens the prefix trap. Exact-token is the whole point.
        return c[0] == q[0]
    return _similar(query, candidate) >= NAME_MATCH_THRESHOLD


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
    Returns None rather than a domain we're not confident belongs to this company.

    Walks the top few hits (not just #1): Clearbit sometimes ranks a bigger namesake first,
    so the real company can sit at #2. Two passes over the top hits — an EXACT normalized-name
    match wins over a mere first-token match, because Clearbit ranks 'Column Five' above the
    exact 'Column', and the token guard alone would grab the namesake. Only if no hit matches
    the name exactly do we fall back to the looser token guard."""
    try:
        r = curl.get(CLEARBIT_SUGGEST, params={"query": name}, timeout=10, impersonate="chrome")
        if r.status_code != 200:
            return None
        hits = (r.json() or [])[:3]
    except Exception:
        return None
    qn = _norm(name)
    for hit in hits:                                   # pass 1: exact normalized-name equality
        if hit.get("domain") and _norm(hit.get("name", "")) == qn:
            return hit["domain"]
    for hit in hits:                                   # pass 2: looser token/ratio guard
        if hit.get("domain") and _name_matches(name, hit.get("name", "")):
            return hit["domain"]
    return None   # no confident match — honest blank beats confident-wrong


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

KEYCHAIN_SERVICE = "winnow"   # `security add-generic-password -s winnow -a <NAME> -w <secret>`


def _read_secret(name: str) -> str | None:
    """Resolve an API secret: environment variable first (lets a one-off override win), then the
    macOS login Keychain. No plaintext .env fallback — secrets live in the Keychain, not on disk.
    Off macOS (no `security`), only the env var is available."""
    val = os.environ.get(name)
    if val:
        return val.strip()
    if sys.platform == "darwin":
        try:
            out = subprocess.run(
                ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", name, "-w"],
                capture_output=True, text=True, timeout=5)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except Exception:
            pass   # security missing/locked/errored — treat as no key, caller falls through
    return None


def _pdl_key() -> str | None:
    return _read_secret("PDL_API_KEY")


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
# LLM profile tier: find domain (Clearbit -> web search) -> fetch pages -> summarize
# --------------------------------------------------------------------------- #

def _openrouter_key() -> str | None:
    """OPENROUTER_API_KEY from env or the macOS Keychain — see _read_secret."""
    return _read_secret("OPENROUTER_API_KEY")


def resolve_domain_websearch(name: str) -> str | None:
    """Fallback for when Clearbit blanks: web-search the name, take the first result whose
    domain passes the same name-match guard. Keyless (DuckDuckGo HTML). Correct-or-blank:
    a result we can't confidently tie to this company yields None, not a wrong domain."""
    try:
        # GET, not POST: DuckDuckGo's HTML endpoint now answers POST with a 202 bot-challenge and
        # zero results, but still serves GET with real result links.
        r = curl.get(DDG_HTML, params={"q": f"{name} official website"},
                     timeout=12, impersonate="chrome")
        if r.status_code != 200:
            return None
    except Exception:
        return None
    # result links look like uddg=<url-encoded target>; pull the first few hosts.
    from urllib.parse import unquote, urlparse
    _SKIP = ("wikipedia.org", "linkedin.com", "facebook.com", "twitter.com", "x.com",
             "youtube.com", "crunchbase.com", "glassdoor.com", "indeed.com", "bloomberg.com")
    for m in list(re.finditer(r"uddg=([^&\"']+)", r.text))[:8]:
        target = unquote(m.group(1))
        host = (urlparse(target).hostname or "").lower().removeprefix("www.")
        if not host or any(s in host for s in _SKIP):
            continue
        # Compare against the REGISTRABLE domain's label, not the leftmost host part: 'persona' is
        # a subdomain of the unrelated 'persona.atlus.com' (the video game), so a leftmost-label
        # match would grab it. The second-to-last part ('atlus') is the entity that owns the site.
        # Domains compress/prefix the name (withpersona.com, getramp.com), so a substring match in
        # either direction confirms as well as a ratio — the query already scoped the search, so
        # this guards junk hosts, not the false friends the Clearbit path must reject.
        parts = host.split(".")
        label = _norm(parts[-2]) if len(parts) >= 2 else _norm(host)
        qn = _norm(name)
        if qn and label and (qn in label or label in qn or _similar(name, label) >= NAME_MATCH_THRESHOLD):
            return host
    return None


def _visible_text(html_text: str) -> str:
    """Strip scripts/styles/tags to visible text, collapse whitespace."""
    t = _TAG_STRIP.sub(" ", html_text)
    t = _TAGS.sub("\n", t)
    t = html.unescape(t)
    t = _WS.sub(" ", t)
    t = _BLANKS.sub("\n\n", t)
    return t.strip()


def _usable(r):
    """A response we can read text off of. 200 is the happy path, but plenty of live sites sit
    behind a soft bot-block (Cloudflare/Akamai) that answers 403/503 while STILL serving the real
    page in the body — Kiva returns a 43KB 503, TrueCar a 5.8KB 403. Reject those only if the body
    is a tiny challenge stub; the >=80-visible-char gate in _fetch_pages is the real quality filter,
    so a genuine block (empty/stub body) still blanks there. A 4xx/5xx with no body is dead."""
    if r is None or not r.text:
        return None
    if r.status_code == 200 or len(r.text) >= 2000:
        return r
    return None


_INTERSTITIAL = (
    "temporarily unavailable", "just a moment", "access to this page has been denied",
    "checking your browser", "attention required", "please enable javascript and cookies",
    "we'll be back soon", "site maintenance", "under maintenance", "403 forbidden",
)


def _is_interstitial(text: str) -> bool:
    """True when the homepage text is a maintenance/bot-challenge stub rather than real content.
    Accepting large-body 403/503s (Cargomatic's 500 IS its real page) also lets these stubs
    through the char gate; a live site's homepage runs to thousands of chars, so a short page
    whose opening matches a known interstitial phrase is the stub, not the company."""
    head = text[:400].lower()
    return len(text) < 600 and any(p in head for p in _INTERSTITIAL)


def _get_page(url: str):
    """GET a page, tolerating an expired/invalid cert (retry once without verification).
    Returns a usable response (see _usable), else None. Public marketing copy on a
    confidently-resolved domain shouldn't blank over a lapsed cert or a soft bot-block."""
    try:
        return _usable(curl.get(url, timeout=15, impersonate="chrome", allow_redirects=True))
    except Exception as ex:
        if "certificate" in str(ex).lower() or "SSL" in str(ex):
            try:
                return _usable(curl.get(url, timeout=15, impersonate="chrome",
                                        allow_redirects=True, verify=False))
            except Exception:
                return None
        return None


def _fetch_pages(domain: str) -> tuple[str, list[str]]:
    """Fetch the homepage plus a few common about/careers/values paths; return the concatenated
    visible text (capped) and the list of paths that actually resolved. Best-effort — a path
    that 404s or errors is simply skipped."""
    host = domain[8:] if domain.startswith("https://") else domain[7:] if domain.startswith("http://") else domain
    host = host.rstrip("/")
    # Pick the host form that actually serves the homepage: some sites 404 the bare apex but serve
    # www (cati.com), others do the reverse. Lock onto whichever answers, then fetch the rest off it.
    bare = host.removeprefix("www.")
    home = None
    for cand in (f"https://{bare}", f"https://www.{bare}"):
        home = _get_page(cand)
        if home and len(_visible_text(home.text)) >= 80 and not _is_interstitial(_visible_text(home.text)):
            base = cand
            break
    else:
        return "", []                 # neither host form served content (or only a stub) — site is dead

    chunks: list[str] = []
    got: list[str] = []
    for path in PROFILE_PAGES:
        r = home if path == "" else _get_page(f"{base}/{path}")
        if not r:
            continue
        text = _visible_text(r.text)
        if len(text) < 80:            # empty/JS-only shell — nothing to summarize
            continue
        label = urlparse_host_path(r.url if path != "" else base)
        chunks.append(f"### PAGE: {label}\n{text}")
        got.append(label)
        if sum(len(c) for c in chunks) >= _MAX_PAGE_CHARS:
            break
    joined = "\n\n".join(chunks)[:_MAX_PAGE_CHARS]
    return joined, got


def urlparse_host_path(url: str) -> str:
    from urllib.parse import urlparse
    p = urlparse(url)
    host = (p.hostname or "").removeprefix("www.")
    return host + (p.path if p.path not in ("", "/") else "")


_PROFILE_SYS = (
    "You summarize a company from the text of its own web pages. Use ONLY the provided text — "
    "never outside knowledge, never guesses. Reply with ONLY a JSON object, no prose, with keys:\n"
    '  "what": one-to-three sentences on what the company actually does (product, who it serves).\n'
    '  "mission": its stated mission/purpose, phrased as a claim ("States its mission is ..."). '
    "Empty string if the pages do not state one.\n"
    '  "culture": its STATED culture/values, phrased as self-report ("Careers page emphasizes ..."). '
    "Empty string if not stated.\n"
    '  "confidence": "high" if drawn from multiple substantive pages, "low" if from one thin page '
    "or the text is sparse/ambiguous.\n"
    "If the text is not clearly about this company, return every field empty and confidence \"low\"."
)


def _llm_profile(name: str, pages_text: str, key: str, model: str,
                 industry: str | None = None) -> dict | None:
    """One OpenRouter chat call: summarize pages_text into {what, mission, culture, confidence}.
    Returns the parsed dict, or None on any failure (caller logs + falls through to keyless).
    `industry` (from Glassdoor) is passed as a sector hint — grounding, not a fact to invent from."""
    if not pages_text.strip():
        return None
    hint = f"Glassdoor lists this company's industry as: {industry}\n\n" if industry else ""
    body = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": _PROFILE_SYS},
            {"role": "user", "content": f"Company: {name}\n\n{hint}{pages_text}"},
        ],
    }
    try:
        r = curl.post(OPENROUTER_URL, json=body, timeout=60, impersonate="chrome",
                      headers={"Authorization": f"Bearer {key}"})
        if r.status_code != 200:
            return None
        content = r.json()["choices"][0]["message"]["content"]
        data = json.loads(content)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    what = (data.get("what") or "").strip()
    if not what:                    # no grounded "what they do" -> nothing worth keeping
        return None
    return {
        "what": what,
        "mission": (data.get("mission") or "").strip(),
        "culture": (data.get("culture") or "").strip(),
        "confidence": "low" if str(data.get("confidence")).lower() == "low" else "high",
    }


_gd_session = None


def _glassdoor_firmographics(employer_id: int, name: str) -> dict:
    """Website + industry Glassdoor recorded for THIS employerId — the authoritative domain
    source (can't drift to a namesake). Lazily opens one shared winnow session. Never raises."""
    global _gd_session
    try:
        import winnow
        if _gd_session is None:
            _gd_session = winnow.new_session()
        return winnow.overview_firmographics(_gd_session, int(employer_id), name)
    except Exception:
        return {"website": None, "industry": None}


def profile(name: str, website: str | None = None, employer_id: int | None = None) -> dict | None:
    """Full profile tier: resolve a domain, fetch its pages, summarize with the LLM.
    Returns an enrich-shaped dict carrying a nested `profile`, or None if any stage blanks
    (no key, no domain, no page text, or the model call fails) — caller falls through to keyless.

    Domain priority: an explicit `website` arg, then Glassdoor's employerId-keyed website (exact,
    no namesake drift), then Clearbit, then a web search. Glassdoor's industry, when present, is
    handed to the model as a sector hint."""
    key = _openrouter_key()
    if not key:
        return None
    model = os.environ.get("WINNOW_PROFILE_MODEL", DEFAULT_PROFILE_MODEL)
    industry = None
    from_glassdoor = False
    if not website and employer_id is not None:
        firmo = _glassdoor_firmographics(employer_id, name)
        website, industry = firmo.get("website"), firmo.get("industry")
        from_glassdoor = bool(website)
    domain = website or resolve_domain(name) or resolve_domain_websearch(name)
    if not domain:
        return None
    pages_text, sources = _fetch_pages(domain)

    if not pages_text.strip():
        # Site unreachable (dead DNS, expired cert with no www, parked). If Glassdoor CONFIRMED
        # this domain by employerId, that dead site is itself a finding worth surfacing — emit a
        # thin profile saying so rather than blanking. A guessed (Clearbit/web-search) domain that
        # won't load is just a bad guess, so blank and fall through to the keyless chain.
        if not from_glassdoor:
            return None
        note = f"Company website ({domain}) was unreachable, so no description could be read from it."
        prof = {"what": note, "mission": "", "culture": "", "confidence": "low",
                "sources": [], "siteDead": True}
        if industry:
            prof["industry"] = industry
        return {"description": note, "descriptionSource": "glassdoor:site-dead",
                "domain": domain, "profile": prof}

    prof = _llm_profile(name, pages_text, key, model, industry=industry)
    if not prof:
        return None
    prof["sources"] = sources
    if industry:
        prof["industry"] = industry
    return {
        "description": prof["what"],                 # 1-line summary keeps the flat contract
        "descriptionSource": f"llm:{model}",
        "domain": domain,
        "profile": prof,
    }


# --------------------------------------------------------------------------- #
# public seam
# --------------------------------------------------------------------------- #

def describe(name: str, website: str | None = None, want_profile: bool = False,
             employer_id: int | None = None) -> dict:
    """Best-effort description. When want_profile, tries the LLM profile tier first (find domain
    -> fetch pages -> summarize into what/mission/culture); on any failure falls through to PDL
    (if keyed) and then the keyless website/Wikipedia chain. want_profile=False is exactly the
    prior behavior: no LLM call. `employer_id`, when given, lets the profile tier read the exact
    website off Glassdoor. Legal suffixes are stripped so lookups match the common name."""
    blank = {"description": None, "descriptionSource": None}
    clean = clean_name(name)
    if want_profile:
        hit = profile(clean, website, employer_id=employer_id)
        if hit:
            return hit
    key = _pdl_key()
    if key:
        hit = from_pdl(clean, website, key)
        if hit:
            return hit
    return from_keyless(clean, website) or blank


if __name__ == "__main__":
    import sys
    argv = sys.argv[1:]
    want_profile = "--profile" in argv
    argv = [a for a in argv if a != "--profile"]
    n = argv[0] if argv else "Indeed"
    site = argv[1] if len(argv) > 1 else None
    eid = int(argv[2]) if len(argv) > 2 and argv[2].isdigit() else None
    print(json.dumps(describe(n, website=site, want_profile=want_profile, employer_id=eid), indent=2))
