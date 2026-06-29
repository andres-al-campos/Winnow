#!/usr/bin/env python3
"""Winnow's fakeness-detection engine.

Reads one COMPLETE Glassdoor review file (data/<slug>.json from winnow.py) and
scores it on six axes. The thesis: almost everything with a high average is faking
it, so a high star average is necessary but cheap — the rare, hard filter is whether
the distribution looks ORGANICALLY produced. A "magical outlier" passes both: a
natural statistical signature AND a genuinely high average.

The math is ported from Momus (../Momus/scripts/analyze.js) and extended with
Glassdoor-only signals the Google-Maps original never had.

Axes:
  1. Naturalness  — curve jaggedness, low-star%, authenticity (their product).
  2. 5-star panel — time-clustering CV, current-employee%, sub-rating variance.
  3. Word count   — short glowing 5s vs the honest middle (padding tell).
  4. Coherence    — % recommend / CEO-approve / positive-outlook vs the star avg.
  5. Keyword sentiment — top-10 salient terms, colored by the star of the reviews
                    they appear in (4-5 green / 1-3 red); composite N/10 green.
  6. Gate         — refuse anything without collection.complete (a partial scrape
                    distorts the histogram and would false-flag a real company).

Usage:
    uv run python analyze.py data/sonarsource.json
    uv run python analyze.py data/sonarsource.json --json analysis/sonarsource.json
"""

import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean, pstdev

DATA_DIR = Path("data")
ANALYSIS_DIR = Path("analysis")

# Analysis thresholds come from the shared filter file (ref/filter.json), so discovery and analysis
# agree on what counts. min_reviews: below it, the naturalness/jaggedness axis is low-confidence.
# max_reviews: analyze only the most-recent N (fetch is newest-first → current signature + bounded).
FILTER_FILE = Path(__file__).parent / "ref" / "filter.json"
_ANALYSIS_DEFAULTS = {"min_reviews": 50, "max_reviews": 350}


def load_analysis_filter(path: Path = FILTER_FILE) -> dict:
    cfg = dict(_ANALYSIS_DEFAULTS)
    if path.exists():
        cfg.update({k: v for k, v in json.loads(path.read_text()).get("analysis", {}).items()
                    if not k.startswith("_")})
    return cfg


FILTER = load_analysis_filter()
MIN_REVIEWS = FILTER["min_reviews"]
MAX_REVIEWS = FILTER["max_reviews"]


# --------------------------------------------------------------------------- #
# distribution math (ported from Momus analyze.js)
# --------------------------------------------------------------------------- #

def histogram(reviews) -> dict:
    """{1..5: count} over reviews that carry a 1-5 overall rating."""
    h = {s: 0 for s in range(1, 6)}
    for r in reviews:
        v = r.get("ratingOverall")
        if isinstance(v, (int, float)) and 1 <= round(v) <= 5:
            h[int(round(v))] += 1
    return h


def curve_jaggedness(hist: dict):
    """SD of consecutive star-count ratios — Momus's core naturalness signal.

    A natural distribution is a smooth curve (consistent ratios, LOW SD). A
    manipulated one (padded 5s + bombed 1s, U-shaped) lurches (HIGH SD). Needs
    >=3 valid ratios (skip any with a zero denominator); else None (too sparse).
    """
    counts = [hist[s] for s in range(1, 6)]
    ratios = []
    for prev, cur in zip(counts, counts[1:]):
        if prev > 0:
            ratios.append(cur / prev)
    if len(ratios) < 3:
        return None
    return pstdev(ratios)


def low_star_pct(hist: dict) -> float:
    """Share of 1+2-star reviews. The 'is it negative' half of authenticity."""
    total = sum(hist.values())
    if not total:
        return 0.0
    return (hist[1] + hist[2]) / total


def authenticity(jaggedness, low_pct: float):
    """The Momus authenticity score (analyze.js `authLowStar`): jaggedness × low-star%,
    in PERCENTAGE POINTS to match Momus's scale (×100, so values run ~0 to ~60+).

    LOWER = better. Penalized only when BOTH manipulated (jagged curve) AND negative
    (many low stars) — a smooth curve with few 1-stars scores near zero. This is the
    magical-outlier test as a PRODUCT, not two gates. Paired with the star average it
    IS the two-number gut check: high average + low authenticity score = the outlier.
    None if the curve was too sparse to judge. Reference: SonarSource (manipulated 2.9)
    = 58.6; Ironclad (4.5) = 20.4.
    """
    if jaggedness is None:
        return None
    return jaggedness * low_pct * 100


def middle_mass_pct(hist: dict) -> float:
    """Share of 2-4 star reviews. Momus's simple entry-point signal: more
    middle = more authentic (the honest base; extremes are where games live)."""
    total = sum(hist.values())
    if not total:
        return 0.0
    return (hist[2] + hist[3] + hist[4]) / total


# --------------------------------------------------------------------------- #
# 5-star fake panel
# --------------------------------------------------------------------------- #

def clustering_cv(reviews, star: int = 5):
    """Coefficient of variation of daily counts for one star rating.

    Groups the star's reviews by date and takes CV (sd/mean) of the per-day
    counts. A high CV = bursty = a padding push on specific days. None if too
    few dated reviews to judge.
    """
    by_date = Counter()
    for r in reviews:
        v = r.get("ratingOverall")
        if v == star and r.get("date"):
            by_date[r["date"]] += 1
    counts = list(by_date.values())
    if len(counts) < 3:
        return None
    m = mean(counts)
    if m == 0:
        return None
    return pstdev(counts) / m


def current_employee_pct(reviews, star: int = 5):
    """Share of a star's reviews written by current employees. Padding pressure
    falls on current staff, so a 5-star spike that's almost all current = a tell.
    None if the star has no reviews."""
    sub = [r for r in reviews if r.get("ratingOverall") == star]
    if not sub:
        return None
    cur = sum(1 for r in sub if r.get("isCurrentJob"))
    return cur / len(sub)


_SUB_KEYS = (
    "workLifeBalance", "cultureAndValues", "diversityAndInclusion",
    "careerOpportunities", "compensationAndBenefits", "seniorLeadership",
)


def subrating_variance(reviews, star: int = 5):
    """Mean within-review spread across the 6 sub-ratings, for one star.

    A genuine 5-star varies (great culture, meh comp); a lazy astroturf mashes
    all six to 5. LOW mean variance among 5-star reviews = suspicious. None if no
    5-star review carries >=2 sub-ratings.
    """
    spreads = []
    for r in reviews:
        if r.get("ratingOverall") != star:
            continue
        subs = r.get("subRatings") or {}
        vals = [subs[k] for k in _SUB_KEYS if isinstance(subs.get(k), (int, float))]
        if len(vals) >= 2:
            spreads.append(pstdev(vals))
    if not spreads:
        return None
    return mean(spreads)


# --------------------------------------------------------------------------- #
# word-count tell
# --------------------------------------------------------------------------- #

def _review_text(r: dict) -> str:
    return " ".join(filter(None, (r.get("pros"), r.get("cons"),
                                  r.get("summary"), r.get("advice"))))


def avg_word_count_by_star(reviews) -> dict:
    """{1..5: avg word count} over the review's combined text. Short glowing 5s
    vs a wordier honest middle is the padding tell (Momus: 5-star words < 0.5x
    middle = flag). None for a star with no reviews."""
    by_star = defaultdict(list)
    for r in reviews:
        v = r.get("ratingOverall")
        if isinstance(v, (int, float)) and 1 <= round(v) <= 5:
            by_star[int(round(v))].append(len(_review_text(r).split()))
    return {s: (round(mean(by_star[s]), 1) if by_star.get(s) else None)
            for s in range(1, 6)}


# --------------------------------------------------------------------------- #
# boolean coherence
# --------------------------------------------------------------------------- #

def _pct(reviews, field, positive) -> "tuple[float|None,int]":
    """Share of reviews whose `field` is in the `positive` set, over those that
    answered. Returns (pct, n_answered)."""
    answered = [r.get(field) for r in reviews if r.get(field)]
    if not answered:
        return None, 0
    hits = sum(1 for v in answered if v in positive)
    return hits / len(answered), len(answered)


def coherence(reviews, star_avg: float) -> dict:
    """Company-level positive shares + the gap each has to the star average.

    A 4-5 star company should also read mostly recommend/approve/positive. A big
    gap (high stars, low recommend) is an incoherence tell. star_avg is rescaled
    to 0-1 (a 4.5 avg -> 0.875) so the gap is comparable.
    """
    rec, rec_n = _pct(reviews, "recommendToFriend", {"POSITIVE"})
    ceo, ceo_n = _pct(reviews, "ceoApproval", {"APPROVE"})
    out, out_n = _pct(reviews, "businessOutlook", {"POSITIVE"})
    star_share = (star_avg - 1) / 4 if star_avg else None

    def gap(p):
        return None if (p is None or star_share is None) else round(p - star_share, 3)

    return {
        "starShare": round(star_share, 3) if star_share is not None else None,
        "recommendPositive": _rd(rec), "recommendN": rec_n, "recommendGap": gap(rec),
        "ceoApprove": _rd(ceo), "ceoN": ceo_n, "ceoGap": gap(ceo),
        "outlookPositive": _rd(out), "outlookN": out_n, "outlookGap": gap(out),
    }


# --------------------------------------------------------------------------- #
# keyword green/red axis (recovers the Google-Maps salient-keyword feature)
# --------------------------------------------------------------------------- #

# Generic intensifiers + structural words that aren't real topics. Dropped so the
# top-10 are actual subjects (management, comp, culture, leadership, balance).
_STOP = set((
    "the a an and or but to of in for on at is are was were be been being i we you "
    "they it this that with as my our their your his her them me us so very really "
    "also just get got would could should can will have has had do does did not no "
    "yes if then than too more most much many some any all out up off over under "
    "about into from by good great nice love amazing awesome excellent best better "
    "well lot lots there here what when where who how why because while during company "
    "work job place team people thing things make made way day days year years even "
    "every always never still much like one two get going go got new old big small "
    "only also able got really actually basically pretty quite often sometimes maybe"
).split())

_WORD = re.compile(r"[a-zA-Z][a-zA-Z'\-]+")
KEYWORD_MARGIN = 0.10  # within this of a 50/50 split -> neutral, not a confident color
TOP_KEYWORDS = 10


def _terms(text: str):
    return {w for w in (m.lower() for m in _WORD.findall(text or ""))
            if len(w) > 2 and w not in _STOP}


def keyword_axis(reviews) -> dict:
    """Top-N salient terms colored by the STAR of the reviews they appear in.

    Salience = document frequency across reviews. Color = share of a term's
    appearances in 4-5 star reviews (green) vs 1-3 star (red); a near-even split
    (within KEYWORD_MARGIN of 0.5) reads neutral. Composite = green count over the
    colored top-N. This is the user's exact apartment-hunt judgment, recovered.
    """
    docfreq = Counter()
    hi = Counter()       # appearances in 4-5 star reviews
    lo = Counter()       # appearances in 1-3 star reviews
    in_pros = Counter()  # appearances in a review's pros box
    in_cons = Counter()  # appearances in a review's cons box
    for r in reviews:
        v = r.get("ratingOverall")
        if not isinstance(v, (int, float)):
            continue
        bucket = hi if round(v) >= 4 else lo
        for t in _terms(_review_text(r)):
            docfreq[t] += 1
            bucket[t] += 1
        for t in _terms(r.get("pros")):
            in_pros[t] += 1
        for t in _terms(r.get("cons")):
            in_cons[t] += 1

    top = []
    green = red = neutral = 0
    for term, freq in docfreq.most_common(TOP_KEYWORDS):
        h, l = hi[term], lo[term]
        n = h + l
        share = h / n if n else 0.0
        if share > 0.5 + KEYWORD_MARGIN:
            color = "green"; green += 1
        elif share < 0.5 - KEYWORD_MARGIN:
            color = "red"; red += 1
        else:
            color = "neutral"; neutral += 1
        # box-share: where the term is voiced (pros vs cons). Usually tracks the
        # star color; a DIVERGENCE (red by star, high pros-share) is a backhanded
        # topic — only the unhappy bother to mention it, even approvingly.
        pc = in_pros[term] + in_cons[term]
        pros_share = round(in_pros[term] / pc, 3) if pc else None
        top.append({"term": term, "reviews": n, "hi": h, "lo": l,
                    "greenShare": round(share, 3), "color": color,
                    "prosShare": pros_share})

    colored = green + red
    return {
        "top": top,
        "green": green, "red": red, "neutral": neutral,
        "compositeGreen": f"{green}/{TOP_KEYWORDS}",
        # share among terms that took a side — robust to a noisy neutral block
        "greenRatioColored": round(green / colored, 3) if colored else None,
    }


# --------------------------------------------------------------------------- #
# orchestration
# --------------------------------------------------------------------------- #

def _rd(x, n=3):
    return None if x is None else round(x, n)


class NotComplete(Exception):
    """Raised when a review file isn't a complete scrape — scoring it would lie."""


def analyze(doc: dict) -> dict:
    coll = doc.get("collection") or {}
    if not coll.get("complete"):
        note = coll.get("completenessNote") or "no completeness record"
        raise NotComplete(
            f"review set is not complete ({note}). Scoring a partial scrape "
            f"distorts the histogram and would false-flag a real company. "
            f"Re-run winnow.py without --max-pages to collect the full set, then retry."
        )

    all_reviews = doc.get("reviews") or []
    # Cap to the most-recent MAX_REVIEWS: the current signature, and bounded so a huge company
    # doesn't drown the curve in stale years-old reviews. winnow.py collects newest-first, but
    # sort defensively by date desc in case the file isn't ordered.
    capped = False
    if MAX_REVIEWS and len(all_reviews) > MAX_REVIEWS:
        reviews = sorted(all_reviews, key=lambda r: r.get("date") or "", reverse=True)[:MAX_REVIEWS]
        capped = True
    else:
        reviews = all_reviews

    hist = histogram(reviews)
    total = sum(hist.values())
    star_avg = (doc.get("stats") or {}).get("averageRating")
    if (star_avg is None or capped) and total:
        # recompute over the analyzed window when we capped (the file-level avg covers all reviews)
        star_avg = round(sum(s * c for s, c in hist.items()) / total, 2)

    jag = curve_jaggedness(hist)
    low = low_star_pct(hist)
    low_confidence = total < MIN_REVIEWS    # too few reviews for the jaggedness curve to be trusted

    return {
        "company": doc.get("company"),
        "reviewCount": total,
        "totalAvailable": len(all_reviews),
        "analyzedWindow": MAX_REVIEWS if capped else None,
        "averageRating": star_avg,
        "distribution": hist,
        "naturalness": {
            "jaggedness": _rd(jag),
            "lowStarPct": _rd(low),
            "authenticity": _rd(authenticity(jag, low)),
            "middleMassPct": _rd(middle_mass_pct(hist)),
            "lowConfidence": low_confidence,
            "_lowConfidenceNote": (f"< {MIN_REVIEWS} reviews — jaggedness unreliable"
                                   if low_confidence else None),
        },
        "fivestarPanel": {
            "clusteringCV": _rd(clustering_cv(reviews)),
            "currentEmployeePct": _rd(current_employee_pct(reviews)),
            "subRatingVariance": _rd(subrating_variance(reviews)),
        },
        "wordCountByStar": avg_word_count_by_star(reviews),
        "coherence": coherence(reviews, star_avg),
        "keywords": keyword_axis(reviews),
    }


# --------------------------------------------------------------------------- #
# report
# --------------------------------------------------------------------------- #

def _fmt(x, pct=False, dash="—"):
    if x is None:
        return dash
    return f"{x:.0%}" if pct else f"{x}"


# The two-number gut check, automated: high average AND low authenticity = the outlier.
# Thresholds anchored on the two known points — SonarSource (★2.9 / 58.6, a fake) and
# Ironclad (★4.5 / 20.4, a strong-but-young real). Tune as more real companies are scored.
AUTH_CLEAN = 25      # at/below this the curve is clean (few low-stars or smooth)
AUTH_DIRTY = 45      # at/above this it's the manipulated U-shape
HIGH_AVG = 4.4       # the magical-outlier average floor


def _auth_verdict(avg, auth, low_conf):
    if auth is None or avg is None:
        return ""
    if low_conf:
        return "   ← too few reviews to trust; lean on coherence + keywords"
    if avg >= HIGH_AVG and auth <= AUTH_CLEAN:
        return "   ← ★ MAGICAL OUTLIER: high average + clean signature"
    if auth >= AUTH_DIRTY:
        return "   ← manipulated signature (U-shape / review-bombed)"
    if avg >= HIGH_AVG:
        return "   ← high average, signature not fully clean (spiky but not negative)"
    return ""


def report(a: dict) -> str:
    L = []
    co = a.get("company")
    name = (co.get("name") if isinstance(co, dict) else co) or "?"
    window = f" (most-recent {a['analyzedWindow']} of {a['totalAvailable']})" if a.get("analyzedWindow") else ""
    L.append(f"{name}  —  {a['reviewCount']} reviews{window}")

    # The two-number gut check, up top: high average + LOW authenticity score = the outlier.
    n = a["naturalness"]
    auth = n.get("authenticity")
    verdict = _auth_verdict(a.get("averageRating"), auth, n.get("lowConfidence"))
    L.append("")
    L.append(f"  ★ avg rating        {_fmt(a['averageRating'])}      (higher = better)")
    L.append(f"  ⚖ authenticity      {_fmt(auth)}     (Momus jaggedness × low-star%; LOWER = better){verdict}")
    h = a["distribution"]
    bars = "  ".join(f"{s}★ {h[s]}" for s in range(5, 0, -1))
    L.append(f"  distribution        {bars}")

    L.append("")
    flag = "  ⚠ LOW CONFIDENCE" if n.get("lowConfidence") else ""
    L.append(f"  NATURALNESS (the authenticity score's parts){flag}")
    if n.get("lowConfidence"):
        L.append(f"    {n['_lowConfidenceNote']} — trust coherence + keyword sentiment instead")
    L.append(f"    jaggedness        {_fmt(n['jaggedness'])}   (curve SD; low=smooth/natural, high=jagged/gamed)")
    L.append(f"    low-star %        {_fmt(n['lowStarPct'], pct=True)}   (share of 1-2★)")
    L.append(f"    middle-mass %     {_fmt(n['middleMassPct'], pct=True)}   (share of 2-4★; honest base)")

    p = a["fivestarPanel"]
    L.append("")
    L.append("  5★ FAKE PANEL")
    L.append(f"    clustering CV     {_fmt(p['clusteringCV'])}   (daily-count variation; high=bursty padding)")
    L.append(f"    current-employee  {_fmt(p['currentEmployeePct'], pct=True)}   (padding falls on current staff)")
    L.append(f"    sub-rating var    {_fmt(p['subRatingVariance'])}   (low=all six maxed=lazy astroturf)")

    w = a["wordCountByStar"]
    wc = "  ".join(f"{s}★ {_fmt(w[s])}" for s in range(5, 0, -1))
    L.append("")
    L.append(f"  WORD COUNT/★      {wc}   (short glowing 5★ vs wordy middle = padding)")

    c = a["coherence"]
    L.append("")
    L.append("  COHERENCE (positive share vs star-share gap)")
    L.append(f"    recommend +       {_fmt(c['recommendPositive'], pct=True)}   gap {_fmt(c['recommendGap'])}   (n={c['recommendN']})")
    L.append(f"    CEO approve       {_fmt(c['ceoApprove'], pct=True)}   gap {_fmt(c['ceoGap'])}   (n={c['ceoN']})")
    L.append(f"    outlook +         {_fmt(c['outlookPositive'], pct=True)}   gap {_fmt(c['outlookGap'])}   (n={c['outlookN']})")

    k = a["keywords"]
    L.append("")
    L.append(f"  KEYWORD SENTIMENT {k['compositeGreen']} green   (salient topics, colored by reviewer star)")
    for t in k["top"]:
        mark = {"green": "●", "red": "●", "neutral": "○"}[t["color"]]
        L.append(f"    {mark} {t['term']:16s} {_fmt(t['greenShare'], pct=True):>4}  "
                 f"hi={t['hi']:<3} lo={t['lo']:<3}  in-pros {_fmt(t['prosShare'], pct=True):>4}  {t['color']}")
    return "\n".join(L)


# --------------------------------------------------------------------------- #
# cli
# --------------------------------------------------------------------------- #

def _resolve(path_arg: str) -> Path:
    p = Path(path_arg)
    if p.exists():
        return p
    cand = DATA_DIR / f"{path_arg}.json"
    if cand.exists():
        return cand
    return p  # let the open() error speak


def main():
    ap = argparse.ArgumentParser(description="Score a complete Glassdoor review file for fakeness.")
    ap.add_argument("file", help="data/<slug>.json (or just <slug>)")
    ap.add_argument("--json", metavar="PATH", nargs="?", const="",
                    help="also write the analysis as JSON (default analysis/<slug>.json)")
    args = ap.parse_args()

    path = _resolve(args.file)
    try:
        doc = json.loads(path.read_text())
    except FileNotFoundError:
        sys.exit(f"No such file: {path}\nRun winnow.py first to collect the company's reviews.")

    try:
        a = analyze(doc)
    except NotComplete as e:
        sys.exit(f"Refusing to score {path.name}: {e}")

    print(report(a))

    if args.json is not None:
        out = Path(args.json) if args.json else ANALYSIS_DIR / f"{path.stem}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(a, indent=2, ensure_ascii=False))
        print(f"\nwrote {out}")


if __name__ == "__main__":
    main()
