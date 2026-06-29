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
  4. Coherence    — per-review star↔dropdown agreement, + the spread between the
                    recommend / CEO-approve / outlook rates (padded-positive tell).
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


def two_star_pct(hist: dict) -> float:
    """Share of 2-star reviews. The popup authenticity score keys on 2★ specifically
    (the quiet-dissatisfaction band that padding suppresses), not 1+2★."""
    total = sum(hist.values())
    if not total:
        return 0.0
    return hist[2] / total


def distribution_score(jaggedness):
    """Momus popup's Distribution score: 100 / jaggedness. HIGHER = better.

    Pure curve smoothness — 'can I trust this average?', separate from whether the
    average is good. A smooth (low-jaggedness) curve scores high; a U-shaped/spiky
    one scores low. Popup bands: >35 Excellent, >15 Good, >10 Fair, else Poor.
    Reference: SonarSource 63.2, Ironclad 29.0. None if the curve was too sparse.
    """
    if not jaggedness:                   # None or 0
        return None
    return 100 / jaggedness


def authenticity(jaggedness, two_pct: float):
    """Momus popup's Authenticity score: 100 / (jaggedness × 2-star%). HIGHER = better.

    This is the formula the live extension shows (../Momus/content/content.js) — not
    the CSV penalty version. Penalized only when the curve is BOTH jagged AND carries
    real 2★ dissatisfaction; a smooth curve with little 2★ scores high. Popup bands:
    >10 Good ('reviews appear genuine'), >4 Fair, else Poor. Reference: Ironclad 13.7,
    SonarSource 8.1. None if the curve was too sparse or there are no 2★ reviews.
    """
    if not jaggedness or not two_pct:    # None/0 → undefined (no 2★ = nothing to penalize)
        return None
    # 2★ share enters as a PERCENTAGE number (e.g. 2.1), matching the popup's scale,
    # so authenticity lands in the popup's ~2-34 band rather than 100× too large.
    return 100 / (jaggedness * two_pct * 100)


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
# cohort axis — the signals Glassdoor's per-reviewer metadata makes possible and
# Momus (Google reviews) never could. Built ONLY on 100%-coverage fields
# (isCurrentJob, lengthOfEmployment, date) so the headline trust read can't go null.
# --------------------------------------------------------------------------- #

def _avg_rating(reviews):
    v = [r["ratingOverall"] for r in reviews if isinstance(r.get("ratingOverall"), (int, float))]
    return mean(v) if v else None


def leaver_gap(reviews) -> dict:
    """Average rating from people who LEFT vs those still there (isCurrentJob, 100%).

    Leavers always rate lower (you don't quit a place you love), so the baseline gap
    is ~+1.0 to +1.3. The signal is the DEVIATION: an unusually wide gap = the average
    is propped up by current staff (who face soft review pressure); an unusually narrow
    gap = even the people who left still rate it high = the hardest number to fake.
    Also splits leavers by tenure: long-tenure leavers who still rate high = left on
    good terms, a strong sign. Momus could never compute this (no per-reviewer status).
    """
    cur = [r for r in reviews if r.get("isCurrentJob") is True]
    ex = [r for r in reviews if r.get("isCurrentJob") is False]
    cur_a, ex_a = _avg_rating(cur), _avg_rating(ex)
    gap = round(cur_a - ex_a, 2) if (cur_a is not None and ex_a is not None) else None

    # tenure split among leavers (lengthOfEmployment is 100%, in years; 0 = <1yr)
    short = [r for r in ex if isinstance(r.get("lengthOfEmployment"), (int, float))
             and r["lengthOfEmployment"] < 2]
    long = [r for r in ex if isinstance(r.get("lengthOfEmployment"), (int, float))
            and r["lengthOfEmployment"] >= 2]
    return {
        "currentAvg": _rd(cur_a, 2), "currentN": len(cur),
        "exAvg": _rd(ex_a, 2), "exN": len(ex),
        "gap": gap,
        "shortLeaverAvg": _rd(_avg_rating(short), 2), "shortLeaverN": len(short),
        "longLeaverAvg": _rd(_avg_rating(long), 2), "longLeaverN": len(long),
    }


def trajectory(reviews) -> dict:
    """Is the company rising or sliding? Recent-half vs older-half average (date, 100%).

    A single average is a lagging blend that hides direction — a 4.2 sliding from 4.7
    and a 4.2 climbing from 3.8 read identically. Sort by date, split in half, compare.
    Most companies trend slightly down as they mature (~-0.3 norm), so the signal is
    the deviation: a steep drop is a collapse in progress; a RISE is rare and strong.
    """
    dated = sorted((r for r in reviews if r.get("date")), key=lambda r: r["date"])
    if len(dated) < 10:
        return {"trend": None, "olderAvg": None, "recentAvg": None, "_note": "too few dated reviews"}
    h = len(dated) // 2
    older_a, recent_a = _avg_rating(dated[:h]), _avg_rating(dated[h:])
    trend = round(recent_a - older_a, 2) if (older_a is not None and recent_a is not None) else None
    return {"trend": trend, "olderAvg": _rd(older_a, 2), "recentAvg": _rd(recent_a, 2)}


def subrating_cohort_gap(reviews, min_n: int = 8) -> dict:
    """Per-dimension current-vs-ex gap — where the leaver disagreement blows open.

    For each of the 6 sub-ratings, how much higher do current staff rate it than
    leavers? Names the wound: leadership/career gaps run widest (the subjective things
    you only see clearly once you've left), comp/WLB narrowest (visible facts everyone
    agrees on). On the 90%-coverage subRatings field, so GUARDED: returns sufficient=
    False when either cohort has < min_n rated reviews for a dimension. Detail-only
    (watchlist), never headline.
    """
    cur = [r for r in reviews if r.get("isCurrentJob") is True]
    ex = [r for r in reviews if r.get("isCurrentJob") is False]

    def sub_avg(rs, key):
        v = [(r.get("subRatings") or {}).get(key) for r in rs]
        v = [x for x in v if isinstance(x, (int, float))]
        return (mean(v), len(v)) if v else (None, 0)

    gaps, widest = {}, None
    for key in _SUB_KEYS:
        ca, cn = sub_avg(cur, key)
        ea, en = sub_avg(ex, key)
        if ca is None or ea is None or cn < min_n or en < min_n:
            gaps[key] = None
            continue
        g = round(ca - ea, 2)
        gaps[key] = g
        if widest is None or g > gaps[widest]:
            widest = key
    sufficient = any(v is not None for v in gaps.values())
    return {"gaps": gaps, "widest": widest, "sufficient": sufficient,
            "exN": len(ex), "currentN": len(cur)}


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


# Field-value polarity: does a dropdown answer point POSITIVE (+1), NEGATIVE (-1),
# or neither (None = a deliberate non-answer, NEUTRAL/NO_OPINION)? Blanks (the field
# is absent) are skipped entirely — silence isn't a contradiction.
_POLARITY = {
    "recommendToFriend": {"POSITIVE": 1, "NEGATIVE": -1},
    "ceoApproval": {"APPROVE": 1, "DISAPPROVE": -1, "NO_OPINION": 0},
    "businessOutlook": {"POSITIVE": 1, "NEGATIVE": -1, "NEUTRAL": 0},
}
_COH_FIELDS = ("recommendToFriend", "ceoApproval", "businessOutlook")


def per_review_agreement(reviews) -> "tuple[float|None,int]":
    """Layer 1: does each review's own star direction agree with its own dropdowns?

    For each review, take the star's direction (4-5★ = positive, 1-2★ = negative;
    3★ is ambivalent and excluded) and the polarity of each FILLED side-channel.
    A field agrees if its sign matches the star's; NEUTRAL/NO_OPINION (polarity 0)
    counts as half-agreement (didn't contradict, didn't confirm); blanks are skipped.
    Review score = mean agreement over its filled fields. Company = mean over reviews
    that filled >=1 field and aren't 3★. Higher = the four dials move together.

    This is the layer that survives the apartment test: each reviewer sets these
    independently, so no single 'rate us' email can manufacture agreement at scale.
    """
    scores = []
    for r in reviews:
        v = r.get("ratingOverall")
        if not isinstance(v, (int, float)):
            continue
        s = round(v)
        if s == 3:                       # ambivalent star — no clean direction to match
            continue
        star_dir = 1 if s >= 4 else -1
        agrees = []
        for f in _COH_FIELDS:
            pol = _POLARITY[f].get(r.get(f))
            if pol is None:              # blank or unknown value — skip
                continue
            if pol == 0:
                agrees.append(0.5)       # explicit no-opinion: neither confirms nor contradicts
            else:
                agrees.append(1.0 if pol == star_dir else 0.0)
        if agrees:
            scores.append(mean(agrees))
    if not scores:
        return None, 0
    return mean(scores), len(scores)


def coherence(reviews, star_avg: float) -> dict:
    """Two layers.

    Layer 1 — per-review agreement: do each review's star and its own dropdowns
    point the same way? (Catches the lazy fake that maxes the star and leaves the
    side-channels blank/careless.) Reported as `agreement` (0-1, higher=better).

    Layer 2 — aggregate spread + gap: the three positive shares should bunch
    together AND track the star average. A wide SPREAD between recommend/CEO/outlook,
    or a big GAP to the star, is the padded-positive tell (one watched dial inflated,
    the others left honest) — invisible to the smooth-curve distribution score.
    """
    agreement, agreement_n = per_review_agreement(reviews)

    rec, rec_n = _pct(reviews, "recommendToFriend", {"POSITIVE"})
    ceo, ceo_n = _pct(reviews, "ceoApproval", {"APPROVE"})
    out, out_n = _pct(reviews, "businessOutlook", {"POSITIVE"})
    star_share = (star_avg - 1) / 4 if star_avg else None

    def gap(p):
        return None if (p is None or star_share is None) else round(p - star_share, 3)

    rates = [p for p in (rec, ceo, out) if p is not None]
    spread = round(max(rates) - min(rates), 3) if len(rates) >= 2 else None

    return {
        "agreement": _rd(agreement), "agreementN": agreement_n,
        "starShare": round(star_share, 3) if star_share is not None else None,
        "recommendPositive": _rd(rec), "recommendN": rec_n, "recommendGap": gap(rec),
        "ceoApprove": _rd(ceo), "ceoN": ceo_n, "ceoGap": gap(ceo),
        "outlookPositive": _rd(out), "outlookN": out_n, "outlookGap": gap(out),
        "spread": spread,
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
    two = two_star_pct(hist)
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
            "twoStarPct": _rd(two),
            "distributionScore": _rd(distribution_score(jag), 1),
            "authenticity": _rd(authenticity(jag, two), 1),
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
        "leaverGap": leaver_gap(reviews),
        "trajectory": trajectory(reviews),
        "subratingCohortGap": subrating_cohort_gap(reviews),
    }


# --------------------------------------------------------------------------- #
# report
# --------------------------------------------------------------------------- #

def _fmt(x, pct=False, dash="—"):
    if x is None:
        return dash
    return f"{x:.0%}" if pct else f"{x}"


# The gut-check verdict, driven by the THREE signals that stayed legible across the
# whole 2.9-4.7 range (12 companies): the star average, the recommend rate, the
# coherence spread, and the keyword composite. The Momus popup scores
# (distribution/authenticity) are NOT used here — on real high-rated companies they
# overflow (100/jaggedness → 1019 on a smooth curve) and anti-correlate (auth 6.7 on
# Zapier, the cleanest). They're kept in the report as detail, just off the headline.
HIGH_AVG = 4.4       # the magical-outlier average floor
HIGH_RECOMMEND = 0.85  # a genuine outlier carries the side-channels with the star
WIDE_SPREAD = 0.15   # gap between recommend/CEO/outlook that trips the incoherence flag
GREEN_OUTLIER = 8    # keyword composite (of 10) a real outlier clears


def _verdict(avg, recommend, spread, green, low_conf):
    """One-line read from the signals that work, in priority order."""
    if avg is None:
        return ""
    if low_conf:
        return "   ← too few reviews to trust the curve; lean on recommend% + keywords"
    if spread is not None and spread > WIDE_SPREAD:
        return "   ← ⚠ INCOHERENT: the dropdowns disagree with each other (propped-up tell)"
    if (avg >= HIGH_AVG and recommend is not None and recommend >= HIGH_RECOMMEND
            and green is not None and green >= GREEN_OUTLIER):
        return "   ← ★ MAGICAL OUTLIER: high average, side-channels + topics all agree"
    if avg >= HIGH_AVG:
        return "   ← high average, but recommend%/keywords don't fully corroborate"
    return ""


def report(a: dict) -> str:
    L = []
    co = a.get("company")
    name = (co.get("name") if isinstance(co, dict) else co) or "?"
    window = f" (most-recent {a['analyzedWindow']} of {a['totalAvailable']})" if a.get("analyzedWindow") else ""
    L.append(f"{name}  —  {a['reviewCount']} reviews{window}")

    # The gut-check window, up top: the three signals that read clean across the whole
    # 2.9-4.7 range — avg, recommend%+spread, keyword composite. (The Momus popup scores
    # moved down to NATURALNESS; they overflow/anti-correlate on real high-rated companies.)
    n = a["naturalness"]
    c = a["coherence"]
    k = a["keywords"]
    rec = c.get("recommendPositive")
    spread = c.get("spread")
    green = k.get("green")
    verdict = _verdict(a.get("averageRating"), rec, spread, green, n.get("lowConfidence"))
    L.append("")
    L.append(f"  ★ avg rating        {_fmt(a['averageRating'])}      (higher = better){verdict}")
    L.append(f"  👍 recommend         {_fmt(rec, pct=True)}     (would-recommend rate; spread {_fmt(spread, pct=True)} between the 3 dials)")
    L.append(f"  🟢 keywords          {k['compositeGreen']} green     (salient topics colored by reviewer star)")

    # TRUST LINE — can I believe this average? The cohort signals on 100%-coverage
    # fields: what leavers say vs current staff, and which way the rating is moving.
    lg = a["leaverGap"]
    tj = a["trajectory"]
    trend = tj.get("trend")
    if trend is None:
        traj_str = "—"
    else:
        arrow = ("↑↑" if trend > 0.3 else "↑" if trend > 0.1 else
                 "↓↓" if trend < -0.3 else "↓" if trend < -0.1 else "→")
        traj_str = f"{trend:+.2f} {arrow}  ({_fmt(tj.get('olderAvg'))} → {_fmt(tj.get('recentAvg'))})"
    traj_flag = "   ⚠ SLIDING" if (trend is not None and trend < -0.6) else (
        "   ★ RISING" if (trend is not None and trend > 0.1) else "")
    gap = lg.get("gap")
    gap_flag = ("   ⚠ propped by current staff" if (gap is not None and gap > 1.5) else
                "   ★ leavers still rate it high" if (gap is not None and gap < 1.0) else "")
    L.append(f"  🚪 leavers say       {_fmt(lg.get('exAvg'))} vs {_fmt(lg.get('currentAvg'))} current   "
             f"(gap {_fmt(gap)}; n={lg.get('exN')} left){gap_flag}")
    L.append(f"  📈 trajectory        {traj_str}{traj_flag}")

    h = a["distribution"]
    bars = "  ".join(f"{s}★ {h[s]}" for s in range(5, 0, -1))
    L.append(f"  histogram           {bars}")

    L.append("")
    flag = "  ⚠ LOW CONFIDENCE" if n.get("lowConfidence") else ""
    L.append(f"  NATURALNESS{flag}")
    if n.get("lowConfidence"):
        L.append(f"    {n['_lowConfidenceNote']} — trust recommend% + keyword sentiment instead")
    # Momus popup scores — kept for reference, demoted off the headline (overflow/anti-correlate on real data).
    L.append(f"    distribution      {_fmt(n['distributionScore'])}   (Momus 100/jag; HIGHER=smoother — overflows on a very smooth curve)")
    L.append(f"    authenticity      {_fmt(n['authenticity'])}   (Momus 100/(jag×2★%); HIGHER=better — noisy on high-rated companies)")
    L.append(f"    jaggedness        {_fmt(n['jaggedness'])}   (curve SD; low=smooth/natural, high=jagged/gamed)")
    L.append(f"    low-star %        {_fmt(n['lowStarPct'], pct=True)}   (share of 1-2★)")
    L.append(f"    two-star %        {_fmt(n['twoStarPct'], pct=True)}   (authenticity's penalty band)")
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
    spread = c.get("spread")
    spread_flag = "   ⚠ WIDE — one dial inflated, others honest" if (spread is not None and spread > 0.15) else ""
    L.append("")
    L.append(f"  COHERENCE  agreement {_fmt(c.get('agreement'), pct=True)}   (per-review: does each star match its own dropdowns? higher=better, n={c.get('agreementN')})")
    L.append(f"    recommend +       {_fmt(c['recommendPositive'], pct=True)}   gap {_fmt(c['recommendGap'])}   (n={c['recommendN']})")
    L.append(f"    CEO approve       {_fmt(c['ceoApprove'], pct=True)}   gap {_fmt(c['ceoGap'])}   (n={c['ceoN']})")
    L.append(f"    outlook +         {_fmt(c['outlookPositive'], pct=True)}   gap {_fmt(c['outlookGap'])}   (n={c['outlookN']})")
    L.append(f"    spread            {_fmt(spread, pct=True)}   (gap between the three rates; tight=corroborating){spread_flag}")

    k = a["keywords"]
    L.append("")
    L.append(f"  KEYWORD SENTIMENT {k['compositeGreen']} green   (salient topics, colored by reviewer star)")
    for t in k["top"]:
        mark = {"green": "●", "red": "●", "neutral": "○"}[t["color"]]
        L.append(f"    {mark} {t['term']:16s} {_fmt(t['greenShare'], pct=True):>4}  "
                 f"hi={t['hi']:<3} lo={t['lo']:<3}  in-pros {_fmt(t['prosShare'], pct=True):>4}  {t['color']}")

    # Sub-rating cohort gap — the nuanced "what do leavers disagree about" detail.
    # Guarded on the 90%-coverage subRatings field; watchlist-grade, not headline.
    sg = a["subratingCohortGap"]
    L.append("")
    if not sg.get("sufficient"):
        L.append(f"  SUB-RATING COHORT GAP   — too few sub-rated reviews per cohort to judge")
    else:
        widest = sg.get("widest")
        L.append(f"  SUB-RATING COHORT GAP (current minus ex; widest = what leavers most disagree on)")
        _SHORT = {"workLifeBalance": "work-life bal", "cultureAndValues": "culture",
                  "careerOpportunities": "career growth", "compensationAndBenefits": "compensation",
                  "seniorLeadership": "leadership", "diversityAndInclusion": "diversity"}
        for key in _SUB_KEYS:
            g = sg["gaps"].get(key)
            star = "  ← widest" if key == widest else ""
            L.append(f"    {_SHORT[key]:<14} {_fmt(g):>6}{star}")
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
