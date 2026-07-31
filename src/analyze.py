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
    uv run python analyze.py data/reviews/employer-239352-familysearch-org.json
    uv run python analyze.py data/reviews/employer-239352-familysearch-org.json --json analysis/familysearch.json
"""

import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean, pstdev

DATA_DIR = Path("data") / "reviews"
# Analysis is DERIVED from reviews (pure computation, no network) → var/, not the corpus.
# This is the manual `analyze.py --json` debug sink; the live pipeline caches analysis in
# var/score_cache.json instead.
ANALYSIS_DIR = Path("var") / "caches" / "analysis"

# Analysis thresholds come from the shared filter file (ref/filter.json), so discovery and analysis
# agree on what counts. min_reviews: below it, the naturalness/jaggedness axis is low-confidence.
# max_reviews: analyze only the most-recent N (fetch is newest-first → current signature + bounded).
FILTER_FILE = Path(__file__).resolve().parent.parent / "ref" / "filter.json"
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


def _sd_rating(reviews):
    """Population SD of the overall ratings in a cohort — feeds the empirical-Bayes shrink of
    surplus_warmth (within-company noise). None if fewer than 2 rated reviews."""
    v = [r["ratingOverall"] for r in reviews if isinstance(r.get("ratingOverall"), (int, float))]
    if len(v) < 2:
        return None
    m = sum(v) / len(v)
    return (sum((x - m) ** 2 for x in v) / len(v)) ** 0.5


# --------------------------------------------------------------------------- #
# confidence helpers — every estimate should carry "...but trust me only this much"
#
# Pure stdlib (no numpy/scipy) so the engine stays portable. Each metric is a
# different KIND of number, so each gets the right uncertainty tool:
#   mean        -> _mean_ci          (a plain error bar)
#   proportion  -> _wilson_ci        (error bar that behaves for %, near 0/100 and small n)
#   difference  -> _shrink           (pull thin-sample estimates toward a prior)
#   trend/time  -> _ols_trend        (best-fit line's slope + a p-value: is the trend real?)
# --------------------------------------------------------------------------- #

def _norm_cdf(z: float) -> float:
    """Standard-normal CDF via erf. Good enough for p-values / CIs at our n."""
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def _mean_ci(values, z: float = 1.96):
    """95% confidence interval for a mean. Returns (mean, lo, hi, half_width, n).
    Wide interval = few/scattered values = don't trust the point estimate."""
    n = len(values)
    if n < 2:
        m = values[0] if n else None
        return {"mean": m, "lo": m, "hi": m, "halfWidth": None, "n": n}
    m = mean(values)
    se = pstdev(values) / math.sqrt(n)          # standard error of the mean
    hw = z * se
    return {"mean": m, "lo": m - hw, "hi": m + hw, "halfWidth": hw, "n": n}


def _wilson_ci(successes: int, n: int, z: float = 1.96):
    """Wilson score interval for a proportion (the right error bar for a %). Stays
    sensible near 0/1 and at small n, unlike the naive p ± z·sqrt(p(1-p)/n)."""
    if n == 0:
        return {"p": None, "lo": None, "hi": None, "halfWidth": None, "n": 0}
    p = successes / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    margin = (z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / denom
    return {"p": p, "lo": center - margin, "hi": center + margin,
            "halfWidth": margin, "n": n}


def _shrink(value, n: int, prior: float, k: float = 50.0):
    """Empirical-Bayes-style shrinkage: pull a small-n estimate toward `prior`.
    estimate = (value·n + prior·k) / (n + k). k ≈ pseudo-observations of the prior:
    with n >> k the data wins; with n << k it clings to the prior. Tames the wild
    values thin samples throw off (the IMDb 'true Bayesian estimate' trick)."""
    if value is None or n <= 0:
        return None
    return (value * n + prior * k) / (n + k)


def _ols_trend(points):
    """Ordinary-least-squares line through (time_years, rating) points.

    Returns slope (stars/year), its standard error, t-stat, two-sided p, n, and the
    span in years — or None if too few points. The p-value IS the per-company
    confidence gate: p<0.05 = a real trend, high p = too scattered to claim direction.
    Far better than split-half (uses every review, converges with less data, and
    reports its own uncertainty)."""
    n = len(points)
    if n < 10:
        return None
    xs = [t for t, _ in points]
    ys = [v for _, v in points]
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:                                  # all reviews same day — no time axis
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx
    intercept = my - slope * mx
    sse = sum((y - (intercept + slope * x)) ** 2 for x, y in zip(xs, ys))
    se = math.sqrt((sse / (n - 2)) / sxx) if n > 2 and sxx > 0 else float("inf")
    t = slope / se if se > 0 else 0.0
    p = 2 * (1 - _norm_cdf(abs(t)))
    return {"slope": slope, "se": se, "t": t, "p": p, "n": n,
            "spanYears": max(xs) - min(xs)}


def _review_time_points(reviews):
    """[(time_in_years, rating)] for dated, rated reviews — the input to _ols_trend."""
    from datetime import date
    pts = []
    for r in reviews:
        d = r.get("date")
        rt = r.get("ratingOverall")
        if not d or not isinstance(rt, (int, float)):
            continue
        try:
            y, m, dd = (int(x) for x in d[:10].split("-"))
            pts.append((date(y, m, dd).toordinal() / 365.25, rt))
        except (ValueError, TypeError):
            continue
    return pts


def leaver_gap(reviews) -> dict:
    """Average rating from people who LEFT vs those still there (isCurrentJob, 100%).

    gap = exAvg - currentAvg, so HIGHER (closer to 0) is better, like every other column.
    Leavers always rate lower (you don't quit a place you love), so the baseline gap is
    ~-1.0 to -1.3. The signal is the DEVIATION: an unusually wide (more-negative) gap = the
    average is propped up by current staff (who face soft review pressure); a narrow gap
    near 0 = even the people who left still rate it high = the hardest number to fake.
    Also splits leavers by tenure: long-tenure leavers who still rate high = left on
    good terms, a strong sign. Momus could never compute this (no per-reviewer status).
    """
    cur = [r for r in reviews if r.get("isCurrentJob") is True]
    ex = [r for r in reviews if r.get("isCurrentJob") is False]
    cur_a, ex_a = _avg_rating(cur), _avg_rating(ex)
    gap = round(ex_a - cur_a, 2) if (cur_a is not None and ex_a is not None) else None

    # tenure split among leavers. lengthOfEmployment is NOT a year count — it's Glassdoor's coarse
    # tenure BUCKET code (observed values 0,1,2,4,6,9,20 → <1yr, 1-2, 3-4, 5-7, ...). The one clean,
    # unambiguous cut is bucket 0 = "left in under a year"; the rest is too coarse to rank on.
    dated = [r for r in ex if isinstance(r.get("lengthOfEmployment"), (int, float))]
    short = [r for r in dated if r["lengthOfEmployment"] < 2]
    long = [r for r in dated if r["lengthOfEmployment"] >= 2]
    # % of dated leavers who left in under a year. Pairs with a warm gap to spot the "revolving door
    # that parts on good terms" — but short tenure is often innocent (student workers graduate,
    # growth-stage churn, layoffs), so this is CONTEXT, not a demerit. See the drill-down footnote.
    under1yr_pct = round(100.0 * sum(1 for r in dated if r["lengthOfEmployment"] < 1) / len(dated), 1) \
        if dated else None
    return {
        "currentAvg": _rd(cur_a, 2), "currentN": len(cur),
        "exAvg": _rd(ex_a, 2), "exN": len(ex),
        "exSD": _rd(_sd_rating(ex), 3),   # within-cohort rating spread → empirical-Bayes shrink k
        "gap": gap,
        "shortLeaverAvg": _rd(_avg_rating(short), 2), "shortLeaverN": len(short),
        "longLeaverAvg": _rd(_avg_rating(long), 2), "longLeaverN": len(long),
        "under1yrPct": under1yr_pct, "datedLeaverN": len(dated),
    }


# perk_only_pct: the one CODE signal that tracks meaning (vs Haiku work_share -0.45), orthogonal
# to star, and self-persistent across time (early->late +0.70). Two-gate AND-NOT over 4-5* Pros:
# a Pro is "perk-only" if it names a concrete PERK and NO substance (mission/growth/people/craft/
# management). High perk-only% = praise is just the paycheck-and-snacks = the pure-narrative-absent
# / hollow trap. Lexicons frozen from the validated definition (exact-matched the original corpus).
_PERK_RX = re.compile(r"\b(" + "|".join([
    r"pay", r"salary", r"compensat", r"wage", r"income", r"money", r"bonus", r"commission",
    r"benefit", r"401k", r"retirement", r"pension", r"insurance", r"health\s?care", r"medical", r"dental",
    r"pto", r"vacation", r"time off", r"paid leave", r"sick (leave|day)", r"holiday", r"days off",
    r"free (lunch|food|snack|coffee|beer|drink|meal)", r"catered", r"cater", r"kitchen", r"snack", r"stocked",
    r"perk", r"flexib", r"remote", r"work from home", r"\bwfh\b", r"work.?life", r"balance",
    r"\bhours\b", r"schedule", r"commut", r"\bgym\b", r"discount", r"stock", r"equity", r"rsu",
    r"\beasy\b", r"chill", r"laid.?back", r"relaxed", r"low stress", r"\bpto\b", r"unlimited",
    r"parking", r"office", r"location", r"campus", r"amenit",
    # wellness/amenity vocabulary — a Haiku keyword read found the lexicon missed 41% of
    # perks it named, clustered here: the spa-day generation the original list predated.
    r"wellness", r"wellbeing", r"well.being", r"yoga", r"\bspa\b", r"meditation",
    r"massage", r"sauna", r"nap ?pod", r"foosball", r"ping.?pong", r"pong table",
    r"game room", r"pet insurance", r"stipend", r"\besop\b", r"offsite",
    r"breakfast", r"healthy food", r"free food", r"leave policy",
]) + r")", re.I)
_SUBSTANCE_RX = re.compile(r"\b(" + "|".join([
    r"mission", r"meaning", r"impact", r"purpose", r"owner", r"autonom", r"growth", r"grow\b",
    r"learn", r"challeng", r"mentor", r"develop", r"career", r"promot", r"advance",
    r"smart", r"talent", r"brilliant", r"respect", r"integrity", r"honest", r"ethic",
    r"passion", r"rewarding", r"fulfil", r"matters", r"responsibilit", r"proud", r"love (the|my) (work|job)",
    r"innovat", r"cutting edge", r"interesting (work|problem)", r"meaningful",
    r"leadership", r"manager", r"\bceo\b", r"transparen", r"communicat",
    r"people", r"team", r"colleague", r"coworker", r"culture", r"support", r"family", r"community",
    r"help", r"customer", r"client", r"product", r"quality",
]) + r")", re.I)
_PERK_MIN_POS = 30   # need this many 4-5* Pros with text for a stable proportion; else None


def perk_only_pct(reviews) -> "float | None":
    """% of 4-5* Pros that name a PERK and NO substance. None if fewer than _PERK_MIN_POS
    qualifying Pros (proportion too noisy on a thin pool). Feeds surplus_warmth downstream."""
    pos = [" ".join((r.get("pros") or "").split()) for r in reviews
           if r.get("ratingOverall") in (4, 5) and (r.get("pros") or "").strip()]
    if len(pos) < _PERK_MIN_POS:
        return None
    perk_only = sum(1 for p in pos if _PERK_RX.search(p) and not _SUBSTANCE_RX.search(p))
    return round(100.0 * perk_only / len(pos), 1)


_TRAJ_SIG = 0.05    # p below this = a real trend we'll trust on the headline


def _trend_block(reviews) -> dict:
    """One OLS trend fit on a review set → slope/yr, p, significance, span. The p-value
    is the per-company confidence gate; non-significant = 'trend not established'."""
    out = {"slopePerYear": None, "p": None, "significant": False,
           "spanYears": None, "n": 0, "direction": None, "_note": None}
    reg = _ols_trend(_review_time_points(reviews))
    if reg is None:
        out["_note"] = "too few dated reviews to fit a trend"
        return out
    slope = reg["slope"]
    out.update({"slopePerYear": round(slope, 3), "p": round(reg["p"], 4),
                "significant": reg["p"] < _TRAJ_SIG,
                "spanYears": round(reg["spanYears"], 1), "n": reg["n"]})
    if reg["p"] < _TRAJ_SIG:
        out["direction"] = "rising" if slope > 0 else "sliding"
    else:
        out["direction"] = "flat/unclear"
        out["_note"] = "trend not established (p ≥ 0.05 — too scattered to call)"
    return out


def trajectory(reviews, all_reviews=None) -> dict:
    """Is the company rising or sliding? OLS regression slope through (date, rating).

    Two windows, because they answer different questions and can disagree:
      RECENT (the headline) — fit on the analyzed window (~recent 350, ~3yr). 'Where is
        it heading NOW' — the job-seeker's question.
      LIFETIME — fit on the full review history (~up to 18yr). The whole arc. A company
        rising recently but declining long-term (or vice versa) is a real, separable story.

    The slope (stars/year) carries a p-value, so we know PER COMPANY whether the trend is
    real or just scatter — significant (p<0.05) trends get the headline, the rest read
    'trend not established'. This replaced split-half (which flipped sign as data grew;
    splitHalfTrend kept for continuity, off the headline). Regression uses every review
    and converges with far less data.
    """
    recent = _trend_block(reviews)
    out = dict(recent)   # headline = recent direction

    if all_reviews is not None and len(all_reviews) > len(reviews):
        out["lifetime"] = _trend_block(all_reviews)
    else:
        out["lifetime"] = recent   # nothing extra beyond the window

    # legacy split-half on the recent window (kept visible; never the headline now)
    dated = sorted((r for r in reviews if r.get("date")), key=lambda r: r["date"])
    if len(dated) >= 10:
        h = len(dated) // 2
        oa, ra = _avg_rating(dated[:h]), _avg_rating(dated[h:])
        if oa is not None and ra is not None:
            out["splitHalfTrend"] = round(ra - oa, 2)
            out["olderAvg"], out["recentAvg"] = _rd(oa, 2), _rd(ra, 2)
    return out


_EMA_HALF_LIVES = (1, 2, 3, 5)   # years; 2yr is the validated default (see docs/specs)
_EMA_PER_REVIEW_ALPHA = 0.1
_EMA_DIVERGENCE_FLAG = 0.6       # ~p95 / ~1.5 SD on the corpus (n=228, sweep 2026-07-03)
_EMA_DIVERGENCE_MIN_N = 10       # below this, divergence is noise — bars/lines still render


def _dated_reviews(reviews):
    """[(date, rating, isGreen)] sorted oldest→newest, for dated/rated reviews.
    isGreen: True for 4-5*, False for 1-3* — the stacked-bar color split."""
    from datetime import date
    out = []
    for r in reviews:
        d = r.get("date")
        rt = r.get("ratingOverall")
        if not d or not isinstance(rt, (int, float)):
            continue
        try:
            y, m, dd = (int(x) for x in d[:10].split("-"))
            out.append((date(y, m, dd), rt, rt >= 4))
        except (ValueError, TypeError):
            continue
    return sorted(out, key=lambda t: t[0])


def temporal_series(reviews) -> dict | None:
    """Monthly review-history series for the temporal trust widget (docs/specs/
    temporal-widget-spec.md): stacked green/red volume bars + two EMA rating lines
    whose DIVERGENCE is the trust signal, not either line alone.

    time-based EMA: decays by elapsed calendar days (lam = 0.5**(1/(H_years*365.25)),
    per-step weight lam**gap_days) — a burst of reviews crammed into one month is
    only worth ~one month of weight. Computed at each preset half-life.
    per-review EMA: fixed alpha=0.1, one step per review regardless of date — a
    same-month burst moves it as if each review were an independent vote over time.
    This is the FOIL: kept visible because per-review launders bursts that
    time-EMA doesn't, and the gap between the two is the tell (see spec §2).

    emaDivergence = final per-review EMA - final time-EMA at the 2yr half-life.
    Positive + large = a recent burst the time-decay refuses to credit (astroturf-
    suspicious). Negative + large = recent reviews are real and worse than history
    (a decline, not fraud). |divergence| > 0.6 ~ p95 on the scored corpus.

    Bars and both EMA lines are defined from the very first dated review — an EMA
    seeded with s=v on point 1 has no warm-up requirement, it's just noisier early
    on. So months/lines render for ANY history, however short. Only the divergence
    scalar (and its flag) needs a minimum n: a "burst" computed off 2 reviews isn't
    a signal, it's the entire sample. That floor is _EMA_DIVERGENCE_MIN_N, not a
    reason to hide the chart.

    Returns None only if there are zero dated reviews to plot at all.
    """
    pts = _dated_reviews(reviews)
    if not pts:
        return None

    # monthly stacked-bar buckets, chronological, gap-filled across empty months
    from collections import OrderedDict
    buckets: dict[str, dict] = OrderedDict()
    for d, _rt, is_green in pts:
        key = f"{d.year:04d}-{d.month:02d}"
        b = buckets.setdefault(key, {"green": 0, "red": 0})
        b["green" if is_green else "red"] += 1

    def _month_key(y, m):
        return f"{y:04d}-{m:02d}"

    first, last = pts[0][0], pts[-1][0]
    months = []
    y, m = first.year, first.month
    while (y, m) <= (last.year, last.month):
        key = _month_key(y, m)
        b = buckets.get(key, {"green": 0, "red": 0})
        months.append({"m": key, "green": b["green"], "red": b["red"]})
        m += 1
        if m > 12:
            m = 1
            y += 1

    # time-based EMA per half-life: walk oldest->newest, decay by elapsed days,
    # emit the running value at each month's LAST review (forward-filled below).
    def time_ema_by_month(half_life_years):
        lam = 0.5 ** (1.0 / (half_life_years * 365.25))
        s = None
        last_d = None
        by_month = {}
        for d, v, _ in pts:
            if s is None:
                s = v
            else:
                gap_days = (d - last_d).days
                w = lam ** gap_days
                s = w * s + (1 - w) * v
            last_d = d
            by_month[_month_key(d.year, d.month)] = round(s, 3)
        return by_month

    def per_review_ema_by_month():
        s = None
        by_month = {}
        for d, v, _ in pts:
            s = v if s is None else _EMA_PER_REVIEW_ALPHA * v + (1 - _EMA_PER_REVIEW_ALPHA) * s
            by_month[_month_key(d.year, d.month)] = round(s, 3)
        return by_month

    def forward_fill(by_month):
        out, last_val = [], None
        for row in months:
            v = by_month.get(row["m"], last_val)
            out.append(v)
            if v is not None:
                last_val = v
        return out

    ema_by_half_life = {str(hl): forward_fill(time_ema_by_month(hl)) for hl in _EMA_HALF_LIVES}
    per_review = forward_fill(per_review_ema_by_month())

    final_per_review = per_review[-1] if per_review else None
    final_time_2yr = ema_by_half_life["2"][-1] if ema_by_half_life["2"] else None
    divergence = (round(final_per_review - final_time_2yr, 3)
                  if final_per_review is not None and final_time_2yr is not None
                  and len(pts) >= _EMA_DIVERGENCE_MIN_N else None)

    flag = None
    if divergence is not None and abs(divergence) > _EMA_DIVERGENCE_FLAG:
        flag = "burst-suspicious" if divergence > 0 else "recent-decline"

    return {
        "months": months,
        "emaByHalfLife": ema_by_half_life,
        "perReviewEma": per_review,
        "emaDivergence": divergence,
        "divergenceFlag": flag,
    }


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


def avg_word_count(reviews) -> "float|None":
    """Mean words per review over the combined text — a liveness signal: real reviewers
    write; hollow/placeholder profiles (test entries, drive-by noise) run terse. None if
    no rated reviews. Its meaning is corpus-relative, so batch.py attaches the percentile."""
    counts = [len(_review_text(r).split()) for r in reviews
              if isinstance(r.get("ratingOverall"), (int, float))]
    return round(mean(counts), 1) if counts else None


def neg_pos_length_ratio(reviews) -> "dict|None":
    """How much wordier are the negative (1-2★) reviews than the positive (4-5★) ones.
    A second liveness axis, orthogonal to the star average (corr -0.07): the ordinary
    human shape is ~2x (a grievance is a story, praise is a shrug); 3x+ means a maximally
    alive workforce (unfaked essays); below ~1.2x, and especially inverted below 1.0x,
    is the astroturf tell — coached praise out-writing real grievance. Gated: needs >=10
    positive AND >=10 negative reviews (thin pools give wild ratios, same trap as
    leaver-gap). Returns {ratio, pos_words, neg_words, pos_n, neg_n} or None if ungated."""
    pos, neg = [], []
    for r in reviews:
        v = r.get("ratingOverall")
        if not isinstance(v, (int, float)):
            continue
        w = len(_review_text(r).split())
        if round(v) >= 4:
            pos.append(w)
        elif round(v) <= 2:
            neg.append(w)
    if len(pos) < 10 or len(neg) < 10:
        return None
    pa, na = mean(pos), mean(neg)
    if not pa:
        return None
    return {"ratio": round(na / pa, 2), "pos_words": round(pa, 1),
            "neg_words": round(na, 1), "pos_n": len(pos), "neg_n": len(neg)}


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
IDF_CACHE = Path("var") / "caches" / "keyword_idf.json"   # corpus document-frequency, built once over all data/*.json
IDF_CACHE.parent.mkdir(exist_ok=True)


_CONTRACTION = re.compile(r"'(s|t|m|re|ll|ve|d)$")  # it's, don't, i'm, they're, we'll, i've, i'd
# Negation-contraction stubs left after stripping '-t (don't->don, didn't->didn). Not real words;
# drop them so they can't seed a bigram ('don lie', 'aren expected').
_CONTRACTION_STUB = {"don", "didn", "doesn", "isn", "wasn", "aren", "weren", "won", "wouldn",
                     "couldn", "shouldn", "hasn", "haven", "hadn", "ain", "mustn", "needn"}


def _norm_word(w: str) -> str:
    """Lowercase and strip a trailing contraction/possessive ('it's'->'it', 'don't'->'don',
    'heap's'->'heap') so a stopword's contracted form is caught by the SAME stoplist as its bare
    form — 'it' is a stopword, so 'it's' should be too. Without this, contractions of stopwords
    leak into the top-10 (they aren't real topics). A bare trailing apostrophe (plural possessive,
    "employees'") is stripped too."""
    return _CONTRACTION.sub("", w.lower()).rstrip("'")


# A word contributes to bigrams only if it's a real content token: 3+ chars, not a stopword, not a
# contraction stub. Anything else (short word, stopword, stub) emits a None that breaks adjacency —
# so single-letter words like 'a'/'I' also can't be silently skipped over ('find a home' must not
# yield the bigram 'find home', which is no literal substring).
def _content(w: str) -> str | None:
    return w if (len(w) > 2 and w not in _STOP and w not in _CONTRACTION_STUB) else None


# Punctuation that ends a clause/sentence — a bigram must NOT bridge it. Without this, two words on
# opposite sides of a period/comma ('...autonomy. Toxic...') form the bigram 'autonomy toxic', a
# phrase that appears in no literal run of text, so the dashboard's substring search finds 0.
_CLAUSE_BREAK = re.compile(r"[.,;:!?()\[\]{}\"/\\|\n\r\t–—…]+")


def _tokens(text: str) -> list[str]:
    """Lowercased word tokens, in order (kept for bigram adjacency). A None is emitted for each
    stop/short word AND at every clause/sentence break, so a bigram can't bridge across one
    ('great the management' won't yield 'great management', and 'autonomy. Toxic' won't yield
    'autonomy toxic'). This keeps every bigram a literal substring of the source text."""
    out: list[str] = []
    segments = _CLAUSE_BREAK.split(text or "")
    for si, seg in enumerate(segments):
        if si:
            out.append(None)   # break adjacency across the punctuation that split these segments
        # tokenize on whitespace so EVERY word (incl. single-char 'a'/'I') becomes a slot; short/
        # stop words null out but still break adjacency, so no bigram silently skips over them.
        for raw in seg.split():
            m = _WORD.match(raw)
            out.append(_content(_norm_word(m.group())) if m else None)
    return out


def _terms(text: str) -> set[str]:
    """The salient terms in one document: unigrams + adjacent bigrams (both non-stop). A SET, so
    document-frequency counts a term once per review regardless of repeats."""
    toks = _tokens(text)
    terms = {t for t in toks if t}
    for a, b in zip(toks, toks[1:]):
        if a and b:
            terms.add(f"{a} {b}")
    return terms


def _review_terms(r: dict) -> set[str]:
    """Salient terms for one review, extracted PER FIELD (pros / cons / summary) and unioned. Never
    over the concatenated review text — otherwise a bigram forms across a field boundary (last word
    of pros + first word of cons), a phrase that appears in NO single field, so the dashboard's
    per-field substring search finds 0 reviews when you click it.

    Advice-to-management is deliberately excluded: the dashboard neither displays nor searches that
    field, so a keyword drawn only from advice is a phantom chip — it matches 0 reviews on click and
    has no pros/cons box to color it. Keep extraction to the three fields the browser actually shows."""
    terms: set[str] = set()
    for field in ("pros", "cons", "summary"):
        val = r.get(field)
        if val:
            terms |= _terms(val)
    return terms


def _cap_tally(text: str, total: Counter, capped: Counter) -> None:
    """Count, per term, how often its words appear Capitalized vs total — the proper-noun tell.
    Sentence-initial words are capitalized too, so we DON'T count a word that starts a sentence
    (follows ., !, ?, or is the very first token) to avoid false positives on real topic words."""
    raw = _WORD.findall(text or "")
    if not raw:
        return
    # mark which raw tokens are sentence-initial (preceded by sentence-ending punctuation)
    initial = [False] * len(raw)
    # crude but effective: a token is sentence-initial if the char before it in text is . ! ? or it's first
    idx = 0
    pos = 0
    for i, tok in enumerate(raw):
        j = (text or "").find(tok, pos)
        pos = j + len(tok)
        prev = (text or "")[max(0, j - 2):j].strip()
        initial[i] = (i == 0) or prev.endswith((".", "!", "?"))
    lowered = [t.lower() for t in raw]
    for i, (rawtok, low) in enumerate(zip(raw, lowered)):
        if len(low) <= 2 or low in _STOP:
            continue
        total[low] += 1
        if rawtok[0].isupper() and not initial[i]:
            capped[low] += 1


def _load_idf() -> dict:
    """Corpus document-frequency {term: #companies it appears in}, or {} if not built yet."""
    if not IDF_CACHE.exists():
        return {}
    try:
        return json.loads(IDF_CACHE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def build_idf(data_dir: Path = DATA_DIR, min_companies: int = 2) -> dict:
    """Document-frequency of every term across all scraped companies — the salience background.
    A term seen in 1 company only is dropped (min_companies): too rare to score reliably, and
    usually a proper noun. One 'document' = one company (union of its review terms)."""
    df: Counter = Counter()
    n = 0
    for f in sorted(data_dir.glob("employer-*.json")):
        try:
            doc = json.loads(f.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        reviews = doc.get("reviews") or []
        if not reviews:
            continue
        n += 1
        seen: set[str] = set()
        for r in reviews:
            seen |= _review_terms(r)   # per-field, matching keyword_axis (no cross-field bigrams)
        for t in seen:
            df[t] += 1
    idf = {"_companies": n, "df": {t: c for t, c in df.items() if c >= min_companies}}
    IDF_CACHE.write_text(json.dumps(idf, separators=(",", ":")))
    return idf


def _name_words(company_name: str | None) -> set[str]:
    """Lowercased significant words from the company name + common suffixes, to strip self-reference
    (a company's own name is its single most 'distinctive' term but says nothing about working there)."""
    if not company_name:
        return set()
    drop = {"inc", "llc", "ltd", "corp", "co", "group", "company", "technologies", "software",
            "labs", "systems", "solutions", "the"}
    words = {w for w in re.findall(r"[a-zA-Z]+", company_name.lower()) if len(w) > 2 and w not in drop}
    return words


def keyword_axis(reviews, idf: dict | None = None, company_name: str | None = None) -> dict:
    """Top-N SALIENT terms (unigrams + bigrams) colored by the STAR of the reviews they appear in.

    Salience, not raw frequency: a term's in-company document-frequency weighted by how RARE it is
    across the whole scraped corpus (idf). Bland-but-common words ('working', 'company', "it's")
    appear everywhere, so their idf weight is ~0 and they fall out on their own — no stoplist arms
    race. Distinctive topics ('burnout', 'equity', 'work life') float to the top. Bigrams compete in
    the same ranked list and only win when the pair beats its parts; overlapping ones are de-duped.

    Color = share of a term's appearances in 4-5 star reviews (green) vs 1-3 star (red); a near-even
    split (within KEYWORD_MARGIN of 0.5) reads neutral. Composite = green count over the colored top-N.
    """
    idf = idf or _load_idf()
    df_bg = idf.get("df") or {}
    n_co = idf.get("_companies") or 0
    import math
    # idf weight: log(N / df). A term in every company -> ~0; a term in few -> high. Unknown term
    # (not in the corpus background, e.g. a brand-new scrape) gets a mid weight so it isn't nuked.
    def weight(term: str) -> float:
        if not n_co:
            return 1.0                      # no corpus yet -> behave like plain frequency
        d = df_bg.get(term)
        if d is None:
            return math.log(n_co / 1.0) * 0.5   # unseen across corpus: half-credit, don't favor noise
        return math.log(n_co / (d + 0.5))

    docfreq = Counter()
    hi = Counter()       # appearances in 4-5 star reviews
    lo = Counter()       # appearances in 1-3 star reviews
    in_pros = Counter()  # appearances in a review's pros box
    in_cons = Counter()  # appearances in a review's cons box
    cap_total = Counter()    # per-word total non-sentence-initial occurrences
    cap_upper = Counter()    # ...of which were Capitalized -> proper-noun tell
    for r in reviews:
        v = r.get("ratingOverall")
        if not isinstance(v, (int, float)):
            continue
        bucket = hi if round(v) >= 4 else lo
        text = _review_text(r)
        for t in _review_terms(r):   # per-field terms — no cross-field bigrams (see _review_terms)
            docfreq[t] += 1
            bucket[t] += 1
        for t in _terms(r.get("pros")):
            in_pros[t] += 1
        for t in _terms(r.get("cons")):
            in_cons[t] += 1
        _cap_tally(text, cap_total, cap_upper)

    name_words = _name_words(company_name)

    def is_proper(term: str) -> bool:
        """A term is a proper noun (drop it) if ANY of its words is the company's own name, or is
        capitalized in >60% of its non-sentence-initial uses with enough evidence to be sure.
        Possessives count: "heap's" is the company "Heap", so strip a trailing 's before matching."""
        for w in term.split():
            bare = w[:-2] if w.endswith("'s") else w.rstrip("'")
            if w in name_words or bare in name_words:
                return True
            tot = cap_total.get(w, 0)
            if tot >= 4 and cap_upper.get(w, 0) / tot > 0.6:
                return True
        return False

    # A bigram is only kept if it appears as a LITERAL substring in some review field — the
    # dashboard's keyword→review search is substring-based, so a bigram it can't find shows 0
    # reviews on click. Rare normalizations (possessive stripping: "world's knowledge" -> the
    # bigram "world knowledge") can produce a non-literal pair; this drops those. Built once.
    haystack = "\n".join(
        (r.get(fld) or "").lower()
        for r in reviews for fld in ("pros", "cons", "summary")
    )

    def _findable(term: str) -> bool:
        return " " not in term or term in haystack

    # rank a wide candidate pool by salience = in-company docfreq * corpus-rarity weight, then drop
    # proper nouns (names/places/brands) and de-dup overlapping unigram/bigram pairs before top-N.
    scored = [(t, f * weight(t)) for t, f in docfreq.items()
              if f >= 2 and not is_proper(t) and _findable(t)]
    scored.sort(key=lambda tf: tf[1], reverse=True)
    def _stem(w: str) -> str:
        """Crude singular: drop a trailing plural 's' so 'walker'/'walkers', 'dog'/'dogs' and
        'leave'/'leaves' collapse to one slot. Just the bare '-s' (not '-es') so 'leaves'->'leave'
        matches, not 'leav'. Not linguistically perfect — only enough to kill plural twins."""
        if w.endswith("'s"):
            w = w[:-2]
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            return w[:-1]
        return w

    def _stems(term: str) -> set[str]:
        """The set of normalized sub-word stems in a term. Splits BOTH spaces and hyphens, so
        'virtual-first' (one token) and 'virtual first' (a bigram) reduce to the same {virtual,
        first} and dedup against each other."""
        return {_stem(w) for w in re.split(r"[\s\-]+", term) if w}

    def _canon(term: str) -> str:
        """A spelling-variant key: hyphens DELETED (not spaced), words stemmed, joined. Collapses
        'e-commerce'/'ecommerce' and 'full-time'/'fulltime' — the hyphen-as-nothing case that the
        space-splitting _stems can't see (it splits 'e-commerce' into {e, commerce}, which doesn't
        subset-match the single word {ecommerce})."""
        return "".join(_stem(w) for w in re.split(r"[\s\-]+", term) if w)

    # Drop a bare unigram when one of its own bigrams also makes the cut: 'pizza' next to 'free
    # pizza', 'commission' next to 'commission structure', 'wellness' next to 'employee wellness'.
    # The bigram is strictly more specific — it says the actual thing people mean — so the standalone
    # unigram is a redundant, vaguer twin. This only ever removes the unigram; it never merges two
    # bigrams, so distinct topics that happen to share a word ('employee wellness' vs 'wellness
    # industry') both survive. The freed slot goes to the next-ranked term, so the list stays full
    # and surfaces more of what reviewers actually say instead of the same topic twice.
    #
    # Done in two passes: first pick the top-N under the existing dedup, THEN drop any unigram whose
    # bigram is in that set and backfill from the remaining ranked candidates. (One pass can't do it
    # — the bigram may rank below the unigram, so we don't know to drop the unigram until both are in.)
    def _run_dedup(limit: int) -> list[str]:
        picked: list[str] = []
        taken_words: set[str] = set()   # stems already represented, so plural/hyphen twins don't double up
        taken_canon: set[str] = set()   # canonical spelling keys, so ecommerce/e-commerce don't double up
        for term, _s in scored:
            stems = _stems(term)
            # skip if every (stemmed) word is already represented by an earlier, higher-salience pick
            # — covers plural twins, hyphen-as-space variants, and bigram/unigram overlaps.
            if stems and stems <= taken_words:
                continue
            # skip a pure spelling twin of an earlier pick (hyphen deleted rather than spaced).
            canon = _canon(term)
            if canon and canon in taken_canon:
                continue
            picked.append(term)
            taken_words.update(stems)
            taken_canon.add(canon)
            if len(picked) >= limit:
                break
        return picked

    # Pull a wider slate, drop redundant bare unigrams, keep the first TOP_KEYWORDS survivors. The
    # slate is oversized so backfill has candidates to promote into the freed slots.
    slate = _run_dedup(TOP_KEYWORDS * 3)
    bigram_heads = {w for t in slate if " " in t for w in t.split()}
    chosen = [t for t in slate if not (" " not in t and t in bigram_heads)][:TOP_KEYWORDS]

    top = []
    green = red = neutral = 0
    for term in chosen:
        h, l = hi[term], lo[term]
        n = h + l
        star_share = h / n if n else 0.0     # share from 4-5★ reviews (the STAR axis)
        # box-share: of the times the term is typed, what fraction land in the Pros box vs Cons.
        # This is the reviewer EXPLICITLY sorting the topic into good/bad — the primary signal for
        # "is this topic a reason it's a good or bad place to work". Less halo-contaminated than the
        # star axis (a happy reviewer's gripe still reads 4-5★, but they still type it under Cons).
        pc = in_pros[term] + in_cons[term]
        pros_share = in_pros[term] / pc if pc else None

        # Color by the BOX axis (pros-share). Grey 40-60% = genuinely split (also where pros_share
        # is unknown, i.e. the term only appeared in summaries, not the pros/cons boxes).
        if pros_share is None:
            color = "neutral"; neutral += 1
        elif pros_share >= 0.60:
            color = "green"; green += 1
        elif pros_share <= 0.40:
            color = "red"; red += 1
        else:
            color = "neutral"; neutral += 1

        # star-axis color, kept for the divergence tell: green-by-star + red-by-box = a backhanded
        # topic (praised-review reviewers still file it as a con).
        star_color = ("green" if star_share > 0.5 + KEYWORD_MARGIN
                      else "red" if star_share < 0.5 - KEYWORD_MARGIN else "neutral")
        top.append({"term": term, "reviews": n, "hi": h, "lo": l,
                    "greenShare": round(star_share, 3), "starColor": star_color,
                    "prosShare": round(pros_share, 3) if pros_share is not None else None,
                    "color": color,
                    "backhanded": star_color == "green" and color == "red"})

    # Perk-filtered pros-share: mean prosShare over the top terms that are NOT perks.
    # Raw mean-prosShare rewards perk-stuffing — nobody files "dental"/"ping pong" under
    # Cons, so a benefits-page keyword list scores a free consensus. Dropping perk terms
    # measures agreement on the WORK only. None if <3 non-perk terms carry a box share.
    work_ps = [t["prosShare"] for t in top
               if t["prosShare"] is not None and not _PERK_RX.search(t["term"])]
    colored = green + red
    return {
        "top": top,
        "green": green, "red": red, "neutral": neutral,
        "compositeGreen": f"{green}/{TOP_KEYWORDS}",
        # share among terms that took a side — robust to a noisy neutral block
        "greenRatioColored": round(green / colored, 3) if colored else None,
        "workProsShare": round(sum(work_ps) / len(work_ps), 3) if len(work_ps) >= 3 else None,
    }


# --------------------------------------------------------------------------- #
# orchestration
# --------------------------------------------------------------------------- #

def _rd(x, n=3):
    return None if x is None else round(x, n)


class NotComplete(Exception):
    """Raised when a review file isn't a complete scrape — scoring it would lie."""


def analyze(doc: dict, company_name: str | None = None) -> dict:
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
    # Two DIFFERENT numbers, always both materialized:
    #   publishedRating — Glassdoor's own overall (a recency + current-employee weighted composite,
    #                     NOT a plain average; this is what discovery's 4.0 floor gates on).
    #   averageRating   — the true unweighted mean over the analyzed star histogram.
    # They used to be conflated: averageRating only recomputed when the scrape was capped, otherwise
    # it silently copied the published composite. Now the raw mean is always computed from the
    # histogram, so the two are never the same field wearing two names.
    published_avg = (doc.get("stats") or {}).get("averageRating")  # Glassdoor's own number (the filter gate)
    star_avg = round(sum(s * c for s, c in hist.items()) / total, 2) if total else published_avg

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
        "publishedRating": published_avg,   # Glassdoor's published overall (what discovery's 4.0 floor gates on)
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
        "avgWordCount": avg_word_count(reviews),   # liveness; percentile attached in batch.py
        "negPosLengthRatio": neg_pos_length_ratio(reviews),   # liveness axis 2; gated >=10 pos/neg
        "coherence": coherence(reviews, star_avg),
        "keywords": keyword_axis(reviews, company_name=company_name),
        "leaverGap": leaver_gap(reviews),
        "perkOnlyPct": perk_only_pct(reviews),
        # trajectory gets BOTH windows: the capped recent set (current direction) and the
        # full history (lifetime arc) — a company rising recently but declining long-term
        # is a real, separable story.
        "trajectory": trajectory(reviews, all_reviews),
        "subratingCohortGap": subrating_cohort_gap(reviews),
        "burstUniformity": _burst_uniformity(reviews),
        "lengthByStar": _length_by_star(reviews),
        # full history, not the capped window — the widget's whole point is showing shape
        # across years (a decade of 2* then a burst), which a 350-review cap would hide.
        "temporal": temporal_series(all_reviews),
    }


def _burst_uniformity(reviews) -> dict:
    """Wraps probe_burst_uniformity.analyze_reviews(): any Case 2 ("TEMPLATED")
    burst means flagged=True. Lazy import avoids a circular import — that probe
    imports helpers FROM this module at its own module level. Seeded locally so
    the permutation test is reproducible per call, matching the probe's own
    CLI (--seed, default 0) rather than relying on ambient RNG state."""
    import random
    from probe_burst_uniformity import analyze_reviews as _burst_analyze
    random.seed(0)
    bursts = _burst_analyze(reviews)
    flagged = [b for b in bursts if b["case"].startswith("Case 2")]
    # Keep the evidence for each flagged (templated) burst so the dashboard can show it: which week
    # it was, the reviews in it (by id, so the UI filters to exactly them), and HOW templated —
    # jaccard word-overlap in-burst vs the company's normal same-star reviews, and length uniformity.
    # There's no single "template string"; the tell is a cluster of near-duplicate reviews, so the UI
    # surfaces the member reviews and lets the reader see the repetition.
    def _detail(res):
        b, s = res["burst"], res["stats"]
        return {
            "start": b["window_start"].isoformat(),
            "end": b["window_end"].isoformat(),
            "count": b["count"],
            "reviewIds": [str(r.get("reviewId")) for r in b["members"] if r.get("reviewId")],
            "jaccardBurst": round(s["jaccard_burst"], 3) if s["jaccard_burst"] is not None else None,
            "jaccardOff": round(s["jaccard_off"], 3) if s["jaccard_off"] is not None else None,
        }
    return {
        "flagged": bool(flagged),
        "burstCount": len(bursts),
        "flaggedCount": len(flagged),
        "flaggedBursts": [_detail(b) for b in flagged],
    }


def _length_by_star(reviews) -> dict | None:
    """Wraps probe_length_by_star.analyze_reviews(): reports the high/floor word-count
    ratio and its percentile against the corpus cache (var/length_ratio_corpus.json),
    built separately via `probe_length_by_star.py --rebuild-corpus`. Returns None — not
    a flag — if the cache hasn't been built yet or the company doesn't have enough
    reviews in both groups; this axis never exonerates or auto-flags (see probe docstring).
    Seeded locally for the same reproducibility reason as _burst_uniformity above."""
    import random
    from probe_length_by_star import analyze_reviews as _length_analyze, _load_corpus_ratios
    random.seed(0)
    corpus = _load_corpus_ratios()
    result = _length_analyze(reviews, corpus_ratios=corpus)
    if result is None:
        return None
    return {
        "ratio": _rd(result["gap"]["ratio"]),
        "percentile": _rd(result["percentile"], 1),
        "band": result["band"],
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
GREEN_OUTLIER = 7    # keyword composite (of 10) a real outlier clears. Re-tuned 8->7 when keyword
                     # color switched from the star axis to the pros/cons BOX axis (stricter — a
                     # topic must be filed as a pro, not just appear in a happy review). Box median
                     # is 6/10 vs star's 7/10; 7 keeps 'great' at ~36% of the corpus, not 18%.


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
    L.append(f"  🟢 keywords          {k['compositeGreen']} green     (salient topics colored by pros/cons box share)")

    # TRUST LINE — can I believe this average? The cohort signals on 100%-coverage
    # fields: what leavers say vs current staff, and which way the rating is moving.
    lg = a["leaverGap"]
    tj = a["trajectory"]

    def _trend_str(blk):
        s = blk.get("slopePerYear")
        if s is None:
            return "—", ""
        if not blk.get("significant"):
            return (f"trend not established  (slope {s:+.2f}/yr, p={_fmt(blk.get('p'))}, n={blk.get('n')})", "")
        arrow = ("↑↑" if s > 0.15 else "↑" if s > 0 else "↓↓" if s < -0.15 else "↓")
        txt = f"{s:+.2f}★/yr {arrow}  (p={_fmt(blk.get('p'))}, {blk.get('spanYears')}y, n={blk.get('n')})"
        flag = "   ⚠ SLIDING" if s < -0.10 else "   ★ RISING" if s > 0.05 else ""
        return txt, flag

    traj_str, traj_flag = _trend_str(tj)               # recent (headline)
    life_str, _ = _trend_str(tj.get("lifetime") or {})  # lifetime arc
    gap = lg.get("gap")
    gap_flag = ("   ⚠ propped by current staff" if (gap is not None and gap < -1.5) else
                "   ★ leavers still rate it high" if (gap is not None and gap > -1.0) else "")
    L.append(f"  🚪 leavers say       {_fmt(lg.get('exAvg'))} vs {_fmt(lg.get('currentAvg'))} current   "
             f"(gap {_fmt(gap)}; n={lg.get('exN')} left){gap_flag}")
    L.append(f"  📈 trajectory recent {traj_str}{traj_flag}")
    L.append(f"     · lifetime       {life_str}")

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
    L.append(f"  KEYWORD SENTIMENT {k['compositeGreen']} green   (salient topics, colored by pros/cons box share)")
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
    ap.add_argument("file", nargs="?", help="data/<slug>.json (or just <slug>)")
    ap.add_argument("--json", metavar="PATH", nargs="?", const="",
                    help="also write the analysis as JSON (default analysis/<slug>.json)")
    ap.add_argument("--build-idf", action="store_true",
                    help="(Re)build the keyword salience corpus from all data/*.json, then exit")
    args = ap.parse_args()

    if args.build_idf:
        idf = build_idf()
        print(f"built {IDF_CACHE}: {idf['_companies']} companies, {len(idf['df'])} terms "
              f"(≥2 companies). Salient keywords now rank by corpus rarity.")
        return
    if not args.file:
        ap.error("file is required (or use --build-idf)")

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
