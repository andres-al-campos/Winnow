#!/usr/bin/env python3
"""Is this company hiring something I could actually take?

A great company you can't join is a dead end, so hiring is a first-class signal — and a cheap one:
one jobs call per company (employerId-scoped, confirmed live in VERIFY.md) vs a ~63s review scrape.
That makes "is it hiring my roles?" the right FIRST heuristic after the filter, before the
expensive scrape.

This module classifies a company's CURRENT open roles against the rules in ref/filter.json. Rather
than enumerating every phrasing of a software title (an ever-growing, ever-incomplete list), it
matches CONCEPTS: a title is core/adjacent if it pairs a role_token (engineer, developer, analyst,
architect, programmer, administrator) with a domain_token (software, cloud, data, infrastructure,
...) in either order — "Java Developer", "Senior Systems Engineer", "GMS Application Engineer Sr."
all match without being named individually. phrase_core/phrase_adjacent handle short titles a token
pair can't catch (e.g. "sde"). poison_domains vetoes a match even when a role+domain pair hits —
"Manufacturing Engineer" and "CNC Programmer" stay excluded without per-title entries. exclude
(exact normalized-title match) wins over everything on a tie.

Matched on Glassdoor's `normalizedJobTitle` (clean canonical titles), so the tiers stay reliable.
Results are cached (hiring.json) like descriptions so the dashboard reads them with no network.
"""

import json
import re
from pathlib import Path

import track
import winnow

FILTER_FILE = Path(__file__).resolve().parent.parent / "ref" / "filter.json"
HIRING_CACHE = Path("var") / "ledgers" / "hiring.json"   # employerId -> {core, adjacent, titles, total, checkedOn}
HIRING_CACHE.parent.mkdir(exist_ok=True)

_DEFAULT_ROLES = {
    "role_tokens": [], "core_domain_tokens": [], "adjacent_domain_tokens": [],
    "phrase_core": [], "phrase_adjacent": [], "poison_domains": [], "exclude": [],
}
_LIST_KEYS = tuple(_DEFAULT_ROLES.keys())


def load_roles(path: Path = FILTER_FILE) -> dict:
    """The role-matching rules from ref/filter.json, lowercased for matching."""
    roles = dict(_DEFAULT_ROLES)
    if path.exists():
        block = json.loads(path.read_text()).get("roles", {})
        for key in _LIST_KEYS:
            roles[key] = [t.lower() for t in block.get(key, [])]
    return roles


ROLES = load_roles()


def _has_token(text: str, tokens: list[str]) -> bool:
    """Word-boundary match, not raw substring — "process" must not hit "processing", "field" must
    not hit "battlefield"-style compounds. Tokens may themselves be multi-word phrases ("full stack",
    "site reliability"); \\b around the whole phrase still does the right thing. The token's own
    trailing "s" (if any) is made optional so both "Software Engineer" and "Software Engineers"
    match a singular role_token, and both "Systems Engineer" and "System Engineer" match a
    token that's already written plural ("systems")."""
    def pattern(tok: str) -> str:
        stem = tok[:-1] if tok.endswith("s") else tok
        # \b only fires at a word/non-word transition, so it never anchors right before a token
        # that starts with punctuation (".net" stays unmatched against "\b\.net\b" — there's no
        # word char on either side of the leading "."). Use lookaround instead of \b on that edge.
        lead = r"(?<![\w.])" if stem[:1] in ".-" else r"\b"
        return rf"{lead}{re.escape(stem)}s?\b"
    return any(re.search(pattern(tok), text) for tok in tokens)


def classify(normalized: str | None, title: str | None, roles: dict = ROLES) -> str | None:
    """Tier one posting by its normalized title: 'core' | 'adjacent' | None (irrelevant/excluded).

    Exclude wins first (a 'structural engineer' is never core just because it contains 'engineer').
    Then poison_domains vetoes (manufacturing/civil/mechanical/... anywhere in the title). Then
    exact phrase matches, then the token pair: a role_token (engineer/developer/...) co-occurring
    with a domain_token, in either order, on either the normalized or raw title.
    """
    norm = (normalized or "").lower().strip()
    raw = (title or "").lower()
    # Exclude matches the NORMALIZED title EXACTLY — normalizedJobTitle is canonical, so "engineer"
    # excludes only the bare title, not "software engineer", and "structural engineer" excludes only
    # itself. A loose substring here would let bare "engineer" wipe out every real match.
    if norm in roles["exclude"]:
        return None
    if _has_token(norm, roles["poison_domains"]) or _has_token(raw, roles["poison_domains"]):
        return None
    if _has_token(norm, roles["phrase_core"]) or _has_token(raw, roles["phrase_core"]):
        return "core"
    if _has_token(norm, roles["phrase_adjacent"]) or _has_token(raw, roles["phrase_adjacent"]):
        return "adjacent"
    has_role = _has_token(norm, roles["role_tokens"]) or _has_token(raw, roles["role_tokens"])
    if has_role:
        if _has_token(norm, roles["core_domain_tokens"]) or _has_token(raw, roles["core_domain_tokens"]):
            return "core"
        if _has_token(norm, roles["adjacent_domain_tokens"]) or _has_token(raw, roles["adjacent_domain_tokens"]):
            return "adjacent"
    return None


ALL_TITLES_CAP = 40   # don't let a 200-posting company bloat the cache; the card collapses anyway


def summarize(open_roles: list[dict], roles: dict = ROLES) -> dict:
    """Roll a company's open postings into a hiring summary: counts, the relevant titles, and EVERY
    open title with its tier (so the dashboard can show the full list, greening the relevant ones)."""
    core, adj = [], []
    # all open titles with their tier — dedup by title, keep the strongest tier seen (core>adj>None).
    rank = {"core": 2, "adjacent": 1, None: 0}
    seen: dict[str, str | None] = {}
    order: list[str] = []
    for r in open_roles:
        title = r.get("title") or r.get("normalized")
        if not title:
            continue
        tier = classify(r.get("normalized"), r.get("title"), roles)
        if title not in seen:
            seen[title] = tier
            order.append(title)
        elif rank[tier] > rank[seen[title]]:
            seen[title] = tier
        if tier == "core":
            core.append(title)
        elif tier == "adjacent":
            adj.append(title)
    core = list(dict.fromkeys(core))
    adj = list(dict.fromkeys(adj))
    # relevant titles first (core, then adjacent), then the rest — so a truncated list still leads
    # with what matters to me.
    all_titles = ([{"t": t, "tier": seen[t]} for t in order if seen[t] == "core"]
                  + [{"t": t, "tier": seen[t]} for t in order if seen[t] == "adjacent"]
                  + [{"t": t, "tier": None} for t in order if seen[t] is None])
    return {
        "core": len(core), "adjacent": len(adj),
        "total": len(open_roles),
        "coreTitles": core[:6], "adjacentTitles": adj[:6],
        "allTitles": all_titles[:ALL_TITLES_CAP],
    }


def _read_cache() -> dict:
    if not HIRING_CACHE.exists():
        return {}
    try:
        return json.loads(HIRING_CACHE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def fill_cache(eid_names: dict, session=None, force: bool = False, log=print) -> dict:
    """Fetch + cache the hiring summary for each {employerId: name} not already cached.

    One employer-scoped jobs call per company (cheap). Cached to HIRING_CACHE; only NEW companies
    cost a call next time. A single failure is recorded as an error and never sinks the batch.
    """
    cache = _read_cache()
    todo = [eid for eid in eid_names if force or eid not in cache]
    if not todo:
        return cache
    s = session or winnow.new_session()
    log(f"checking open roles for {len(todo)} compan{'ies' if len(todo) != 1 else 'y'} "
        f"(1 jobs call each; cached after)")
    winnow.report_status("hiring-check", state="starting", total=len(todo), i=0, hiring=0)
    hiring = 0
    for i, eid in enumerate(todo, 1):
        try:
            open_roles = track.fetch_open_roles(s, int(eid))
            summ = summarize(open_roles)
        except Exception as e:                       # one company failing must not stop the sweep
            cache[eid] = {"error": repr(e)[:120], "core": 0, "adjacent": 0, "total": None}
            continue
        cache[eid] = summ
        if summ["core"] or summ["adjacent"]:
            hiring += 1
        if i % 25 == 0:
            HIRING_CACHE.write_text(json.dumps(cache, indent=1))   # checkpoint
            winnow.report_status("hiring-check", state="checking", total=len(todo), i=i,
                                  company=eid_names.get(eid), hiring=hiring)
    HIRING_CACHE.write_text(json.dumps(cache, indent=1))
    log(f"  {hiring}/{len(todo)} are hiring a relevant role right now")
    winnow.report_status("hiring-check", state="done", total=len(todo), i=len(todo), hiring=hiring)
    return cache


def describe_map() -> dict:
    """employerId -> hiring summary, from the on-disk cache (no network)."""
    return _read_cache()


if __name__ == "__main__":
    # Quick check: print the hiring summary for any names passed (resolved via candidates.json).
    import sys
    cands = {c["name"]: c for c in json.loads((Path("var") / "ledgers" / "candidates.json").read_text())}
    targets = sys.argv[1:] or list(cands)[:5]
    s = winnow.new_session()
    for name in targets:
        c = cands.get(name)
        if not c:
            print(f"{name}: not in candidates.json"); continue
        summ = summarize(track.fetch_open_roles(s, c["employerId"]))
        line = f"{name:<28} {summ['total']:>3} open | core {summ['core']} · adj {summ['adjacent']}"
        if summ["coreTitles"] or summ["adjacentTitles"]:
            line += "  → " + ", ".join((summ["coreTitles"] + summ["adjacentTitles"])[:3])
        print(line)
