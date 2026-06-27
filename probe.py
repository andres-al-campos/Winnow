#!/usr/bin/env python3
"""
Throwaway diagnostic. Walks the Glassdoor BFF acquisition chain against the LIVE
endpoints and reports, per step, whether reality matches the spec (see VERIFY.md).

This is NOT production code. Its only job is to retire (or expose) the assumptions in
SPEC.md §2 and §5 before any real collector is built. Read its output against VERIFY.md.

Usage:
    uv run python probe.py "Indeed"
    uv run python probe.py "Indeed" --dump   # also write raw responses to ./probe_out/
"""

import sys
import re
import json
import argparse
from pathlib import Path

BASE = "https://www.glassdoor.com"

# --- tiny PASS/FAIL reporting -------------------------------------------------

class Report:
    def __init__(self):
        self.rows = []

    def record(self, code, label, detail=""):
        self.rows.append((code, label, detail))
        mark = {"PASS": "\033[32mPASS\033[0m",
                "FAIL": "\033[31mFAIL\033[0m",
                "WARN": "\033[33mMISMATCH\033[0m",
                "INFO": "info"}[code]
        line = f"  [{mark}] {label}"
        if detail:
            line += f"\n         → {detail}"
        print(line)

    def summary(self):
        n_fail = sum(1 for c, *_ in self.rows if c == "FAIL")
        n_warn = sum(1 for c, *_ in self.rows if c == "WARN")
        print("\n" + "=" * 70)
        if n_fail == 0 and n_warn == 0:
            print("ALL CLEAR — spec's endpoint assumptions hold. Build the real schema from observed JSON.")
        else:
            print(f"{n_fail} FAIL, {n_warn} MISMATCH. Update SPEC.md §5 from reality before building.")
        print("=" * 70)
        return n_fail


def header(title):
    print(f"\n\033[1m{title}\033[0m")


# --- dump helper --------------------------------------------------------------

DUMP_DIR = Path("probe_out")

def dump(name, content):
    if not DUMP:
        return
    DUMP_DIR.mkdir(exist_ok=True)
    p = DUMP_DIR / name
    p.write_text(content if isinstance(content, str) else json.dumps(content, indent=2))
    print(f"         (raw → {p})")


# --- the probe ----------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("company", nargs="?", default="Indeed",
                    help="Company name to resolve (default: Indeed)")
    ap.add_argument("--dump", action="store_true", help="Write raw responses to ./probe_out/")
    args = ap.parse_args()

    global DUMP
    DUMP = args.dump

    try:
        from curl_cffi import requests as curl
    except ImportError:
        print("curl_cffi not installed. Run: uv venv && uv pip install -e .")
        sys.exit(2)

    rep = Report()

    # === A. Session bootstrap ===
    header("A. Session bootstrap")

    # A1 — confirm plain requests is blocked (best-effort; skip if requests missing)
    try:
        import requests as plain
        try:
            r = plain.get(BASE, timeout=15, headers={"user-agent": "Mozilla/5.0"})
            if r.status_code in (403, 429) or "cf-" in str(r.headers).lower():
                rep.record("PASS", "A1 plain requests is rejected (Cloudflare fingerprinting confirmed)",
                           f"status {r.status_code}")
            else:
                rep.record("WARN", "A1 plain requests was NOT blocked",
                           f"status {r.status_code} — maybe Cloudflare relaxed, or curl_cffi unnecessary")
        except Exception as e:
            rep.record("PASS", "A1 plain requests failed (consistent with fingerprint block)", str(e)[:120])
    except ImportError:
        rep.record("INFO", "A1 skipped (plain `requests` not installed)")

    # A2/A3 — curl_cffi bootstrap
    s = curl.Session(impersonate="chrome")
    s.headers.update({
        "accept": "*/*", "origin": BASE, "referer": BASE + "/",
        "sec-fetch-dest": "empty", "sec-fetch-mode": "cors", "sec-fetch-site": "same-origin",
    })
    try:
        r = s.get(BASE, timeout=20)
        if r.status_code == 200:
            rep.record("PASS", "A2 curl_cffi homepage GET → 200")
        else:
            rep.record("FAIL", "A2 curl_cffi homepage GET non-200", f"status {r.status_code}")
        cookies = list(s.cookies.keys())
        if cookies:
            rep.record("PASS", "A3 cookies set by homepage visit", ", ".join(cookies[:8]))
        else:
            rep.record("FAIL", "A3 no cookies set — bootstrap insufficient")
    except Exception as e:
        rep.record("FAIL", "A2 homepage GET raised", str(e)[:160])
        return rep.summary()

    # === B. name → employerId via typeahead ===
    header("B. ID resolution: name → employerId")
    employer_id = None
    typeahead = (f"{BASE}/searchsuggest/typeahead?numSuggestions=8&source=GD_V2"
                 f"&version=NEW&rf=full&fallback=token&input={args.company}")
    try:
        r = s.get(typeahead, timeout=20)
        if r.status_code == 200:
            rep.record("PASS", "B1 typeahead → 200 JSON")
        else:
            rep.record("FAIL", "B1 typeahead non-200", f"status {r.status_code}")
        body = r.json()
        dump("typeahead.json", body)
        # B2 — find employerId; the JSON path is a guess, so search defensively
        eid, path = _find_employer_id(body)
        if eid:
            employer_id = eid
            rep.record("PASS", "B2 employerId found", f"id={eid} at path: {path}")
        else:
            rep.record("WARN", "B2 no employerId found at any obvious path",
                       "inspect probe_out/typeahead.json — the spec's field name is likely wrong")
    except Exception as e:
        rep.record("FAIL", "B1 typeahead raised / non-JSON", str(e)[:160])

    if not employer_id:
        rep.record("INFO", "Stopping after B — supply a known employerId to probe C/D manually")
        return rep.summary()

    # === C. overview page → dynamicProfileId + metadata ===
    header("C. Overview page → dynamicProfileId + metadata")
    dynamic_profile_id = None
    slug = re.sub(r"[^A-Za-z0-9]+", "-", args.company).strip("-")
    overview = f"{BASE}/Overview/Working-at-{slug}-EI_IE{employer_id}.htm"
    try:
        r = s.get(overview, timeout=20)
        html = r.text
        dump("overview.html", html)
        if r.status_code == 200:
            rep.record("PASS", "C1 overview page → 200 HTML", overview)
        else:
            rep.record("WARN", "C1 overview non-200 (slug may be wrong; data may still embed)",
                       f"status {r.status_code}")
        # C2 — dynamicProfileId
        m = re.search(r'"dynamicProfileId"\s*:\s*(\d+)', html)
        if m:
            dynamic_profile_id = int(m.group(1))
            rep.record("PASS", "C2 dynamicProfileId via regex", str(dynamic_profile_id))
        else:
            m2 = re.search(r'"profileId"\s*:\s*(\d+)', html)
            if m2:
                dynamic_profile_id = int(m2.group(1))
                rep.record("WARN", "C2 dynamicProfileId missing; used profileId fallback", str(dynamic_profile_id))
            else:
                rep.record("FAIL", "C2 neither dynamicProfileId nor profileId found in HTML")
        # C3 — expectedTotalReviews (the completeness anchor). Try a few patterns.
        total = _find_total_reviews(html)
        if total:
            rep.record("PASS", "C3 expectedTotalReviews found (completeness anchor)", str(total))
        else:
            rep.record("FAIL", "C3 no total review count found — §6 checksum has no anchor",
                       "search probe_out/overview.html for the review count manually")
        # C4 — corroborating metadata (best-effort presence check)
        present = [k for k, pat in {
            "ceo": r'"ceo"', "domain": r'"website"|"domain"',
            "sector": r'"sector"', "hq": r'"headquarters"|"hq"',
            "size": r'"size"|"employeeCount"|"numberOfEmployees"',
        }.items() if re.search(pat, html, re.I)]
        rep.record("INFO", "C4 metadata fields detected in HTML", ", ".join(present) or "none of the obvious keys")
    except Exception as e:
        rep.record("FAIL", "C1 overview raised", str(e)[:160])

    if not dynamic_profile_id:
        rep.record("INFO", "Stopping before D — no dynamicProfileId to query reviews with")
        return rep.summary()

    # === D. reviews BFF — the critical endpoint ===
    header("D. Reviews BFF (the critical endpoint)")
    reviews_url = f"{BASE}/bff/employer-profile-mono/employer-reviews"
    payload = {
        "applyDefaultCriteria": True,
        "employerId": employer_id,
        "dynamicProfileId": dynamic_profile_id,
        "employmentStatuses": ["REGULAR", "PART_TIME"],
        "overallRating": None,
        "pageSize": 10,
        "page": 1,
        "sort": "DATE",
        "language": "eng",
    }
    try:
        r = s.post(reviews_url, json=payload, timeout=25)
        if r.status_code == 200:
            rep.record("PASS", "D1 reviews POST → 200")
        else:
            rep.record("FAIL", "D1 reviews POST non-200", f"status {r.status_code} — body: {r.text[:200]}")
        body = r.json()
        dump("reviews_page1.json", body)
        # D2 — locate the reviews array (confirm the path)
        reviews, path = _find_reviews_array(body)
        if reviews is not None:
            rep.record("PASS", "D2 reviews array located", f"{len(reviews)} reviews at path: {path}")
        else:
            rep.record("FAIL", "D2 could not find reviews array",
                       "inspect probe_out/reviews_page1.json — spec path 'data.employerReviews.reviews' may be stale")
            return rep.summary()
        # D6 — field-shape check on the first review
        if reviews:
            _check_review_shape(reviews[0], rep)
    except Exception as e:
        rep.record("FAIL", "D1 reviews POST raised / non-JSON", str(e)[:200])

    # D3 — confirm overallRating must be null (a non-null value should 400)
    try:
        bad = dict(payload, overallRating=5)
        r = s.post(reviews_url, json=bad, timeout=25)
        if r.status_code == 400:
            rep.record("PASS", "D3 non-null overallRating → 400 (filter client-side, as spec says)")
        elif r.status_code == 200:
            rep.record("WARN", "D3 server accepted overallRating=5 (server-side filter may now work!)",
                       "spec assumed this 400s — re-check if you want server-side rating filters")
        else:
            rep.record("INFO", "D3 non-null overallRating → unexpected status", f"status {r.status_code}")
    except Exception as e:
        rep.record("INFO", "D3 probe raised", str(e)[:120])

    return rep.summary()


# --- defensive extractors (the whole point: don't trust one fixed path) -------

def _walk(obj, want_key, pred=None, path="$"):
    """Yield (value, path) for every key == want_key anywhere in a nested dict/list."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{path}.{k}"
            if k == want_key and (pred is None or pred(v)):
                yield v, p
            yield from _walk(v, want_key, pred, p)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk(v, want_key, pred, f"{path}[{i}]")


def _find_employer_id(body):
    for key in ("employerId", "id", "employer_id"):
        for v, p in _walk(body, key, pred=lambda x: isinstance(x, int) and x > 0):
            return v, p
    return None, None


def _find_total_reviews(html):
    for pat in (r'"reviewCount"\s*:\s*(\d+)',
                r'"reviewsCount"\s*:\s*(\d+)',
                r'"totalReviewCount"\s*:\s*(\d+)',
                r'"countReviews"\s*:\s*(\d+)'):
        m = re.search(pat, html)
        if m:
            return int(m.group(1))
    return None


def _find_reviews_array(body):
    # preferred (spec) path first
    try:
        v = body["data"]["employerReviews"]["reviews"]
        if isinstance(v, list):
            return v, "data.employerReviews.reviews (spec path)"
    except (KeyError, TypeError):
        pass
    # fall back: any "reviews" key whose value is a list of dicts with a reviewId-ish field
    for v, p in _walk(body, "reviews", pred=lambda x: isinstance(x, list)):
        if v and isinstance(v[0], dict):
            return v, p
    return None, None


def _check_review_shape(rv, rep):
    keys = set(rv.keys())
    expected = {
        "reviewId": ("reviewId", "id"),
        "ratingOverall": ("ratingOverall", "rating", "overallRating"),
        "pros": ("pros",), "cons": ("cons",), "advice": ("advice", "adviceManagement"),
        "summary": ("summary", "headline"),
        "jobTitle": ("jobTitle",), "location": ("location",),
        "recommendToFriend": ("recommendToFriend",),
        "ceoApproval": ("ceoApproval", "approveOfCeo"),
        "businessOutlook": ("businessOutlook", "outlook"),
        "lengthOfEmployment": ("lengthOfEmployment", "tenure"),
    }
    found, missing = [], []
    for canonical, aliases in expected.items():
        hit = next((a for a in aliases if a in keys), None)
        (found if hit else missing).append(hit or canonical)
    rep.record("PASS" if not missing else "WARN",
               "D6 review field presence",
               f"found: {', '.join(found)}")
    if missing:
        rep.record("WARN", "D6 missing/renamed fields", ", ".join(missing) + "  (inspect raw JSON)")
    # jobTitle/location object-vs-string check
    for f in ("jobTitle", "location"):
        if f in rv:
            kind = type(rv[f]).__name__
            rep.record("INFO", f"D6 {f} is a {kind}",
                       "extract .text / .name" if kind == "dict" else "already a string")
    # null-vs-zero check for a sub-rating
    sample = {k: rv[k] for k in keys if "rating" in k.lower() or "WorkLife" in k}
    if sample:
        rep.record("INFO", "D7 rating-ish raw values (watch empty-string vs 0)",
                   json.dumps({k: sample[k] for k in list(sample)[:6]}))


if __name__ == "__main__":
    sys.exit(main())
