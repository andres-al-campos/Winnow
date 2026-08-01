"""Tests for the scoring core in analyze.py.

The engine's whole claim is that it can tell an ORGANIC review distribution from a
manipulated one. These tests hold it to that claim the only way you can without a
labelled corpus: by constructing distributions whose authenticity is known *by
construction* — a smooth monotone curve vs. a padded-and-bombed U — and asserting the
scores come out on the right side. The synthetic reviews carry only the fields each
function reads (ratingOverall, isCurrentJob, pros, subRatings, date), documented inline.

Pure computation, no network: analyze.py never touches Glassdoor, so nothing here mocks
a scraper. Run with `uv run pytest`.
"""
import math

import analyze


# --------------------------------------------------------------------------- #
# builders — synthetic review sets with a known shape
# --------------------------------------------------------------------------- #

def reviews_from_hist(hist: dict, **common) -> list[dict]:
    """Expand {star: count} into that many review dicts. `common` is merged into each
    (e.g. isCurrentJob=True) so a test can stamp a whole cohort at once."""
    out = []
    for star, n in hist.items():
        for _ in range(n):
            out.append({"ratingOverall": star, **common})
    return out


# A NATURAL curve: ratings taper smoothly from 5 down to 1. Consistent-but-not-identical
# consecutive ratios → low (not zero) jaggedness. This is what an honest, self-selected
# review pool looks like. Deliberately NOT a perfect geometric taper: a curve where every
# step is exactly ×r has jaggedness 0.0, which trips the `not jaggedness` guard in
# authenticity()/distribution_score() and returns None — a real natural curve is smooth,
# not mathematically perfect, so these counts wobble slightly around the taper.
NATURAL_HIST = {5: 150, 4: 95, 3: 55, 2: 28, 1: 12}

# A FAKED curve: a wall of 5s (padding) and a spike of 1s (bombing/real anger), hollow
# middle. The U-shape makes consecutive ratios lurch → high jaggedness. Same review
# count as NATURAL so the difference is pure shape, not sample size.
FAKED_HIST = {5: 250, 4: 8, 3: 6, 2: 6, 1: 40}


# --------------------------------------------------------------------------- #
# histogram — the foundation every other signal reads
# --------------------------------------------------------------------------- #

def test_histogram_counts_each_star():
    h = analyze.histogram(reviews_from_hist({5: 3, 3: 2, 1: 1}))
    assert h == {1: 1, 2: 0, 3: 2, 4: 0, 5: 3}


def test_histogram_ignores_out_of_range_and_missing():
    reviews = [
        {"ratingOverall": 5},
        {"ratingOverall": 0},        # out of range
        {"ratingOverall": 6},        # out of range
        {"ratingOverall": None},     # missing
        {"foo": "bar"},              # no rating key
    ]
    assert sum(analyze.histogram(reviews).values()) == 1


def test_histogram_rounds_fractional_ratings():
    # Glassdoor occasionally hands back a .0 float; rounding must land it in a bucket.
    h = analyze.histogram([{"ratingOverall": 4.0}, {"ratingOverall": 5.0}])
    assert h == {1: 0, 2: 0, 3: 0, 4: 1, 5: 1}


# --------------------------------------------------------------------------- #
# jaggedness — the core naturalness signal. LOWER = smoother = more organic.
# --------------------------------------------------------------------------- #

def test_jaggedness_lower_for_natural_than_faked():
    natural = analyze.curve_jaggedness(NATURAL_HIST)
    faked = analyze.curve_jaggedness(FAKED_HIST)
    assert natural is not None and faked is not None
    # The whole thesis in one assertion: the manipulated U-curve is measurably jaggeder.
    assert natural < faked


def test_jaggedness_none_when_too_sparse():
    # Needs >=3 valid consecutive ratios; zeros break the chain.
    assert analyze.curve_jaggedness({1: 0, 2: 0, 3: 5, 4: 0, 5: 0}) is None


def test_jaggedness_smooth_curve_near_zero():
    # A perfectly geometric taper (each step half the last) has constant ratios → SD ~0.
    smooth = {5: 16, 4: 8, 3: 4, 2: 2, 1: 1}
    assert analyze.curve_jaggedness(smooth) < 0.01


# --------------------------------------------------------------------------- #
# derived distribution scores — direction matters (HIGHER = better for both)
# --------------------------------------------------------------------------- #

def test_distribution_score_higher_for_smoother_curve():
    nat = analyze.distribution_score(analyze.curve_jaggedness(NATURAL_HIST))
    fake = analyze.distribution_score(analyze.curve_jaggedness(FAKED_HIST))
    assert nat > fake


def test_authenticity_higher_for_natural():
    nat_jag = analyze.curve_jaggedness(NATURAL_HIST)
    fake_jag = analyze.curve_jaggedness(FAKED_HIST)
    nat = analyze.authenticity(nat_jag, analyze.two_star_pct(NATURAL_HIST))
    fake = analyze.authenticity(fake_jag, analyze.two_star_pct(FAKED_HIST))
    assert nat > fake


def test_authenticity_none_without_two_star():
    # No 2★ = nothing to penalize = undefined, by the popup's definition.
    assert analyze.authenticity(0.5, 0.0) is None


def test_authenticity_none_for_perfectly_geometric_curve():
    # Edge case worth pinning: a curve where every step is EXACTLY ×r has jaggedness 0.0,
    # which the `not jaggedness` guard reads as falsy → authenticity None. Such a curve is a
    # mathematical idealization, not something real reviews produce, so returning None (rather
    # than a spurious "infinitely authentic") is the safe call. Documented so it isn't
    # "fixed" into dividing by zero.
    geometric = {5: 160, 4: 80, 3: 40, 2: 20, 1: 10}   # each step exactly halves
    assert analyze.curve_jaggedness(geometric) == 0.0
    assert analyze.authenticity(analyze.curve_jaggedness(geometric),
                                analyze.two_star_pct(geometric)) is None


def test_low_star_pct_and_two_star_pct():
    h = {5: 50, 4: 30, 3: 10, 2: 6, 1: 4}   # total 100
    assert math.isclose(analyze.low_star_pct(h), 0.10)   # (6+4)/100
    assert math.isclose(analyze.two_star_pct(h), 0.06)   # 6/100


def test_pct_helpers_safe_on_empty():
    empty = {s: 0 for s in range(1, 6)}
    assert analyze.low_star_pct(empty) == 0.0
    assert analyze.two_star_pct(empty) == 0.0
    assert analyze.middle_mass_pct(empty) == 0.0


# --------------------------------------------------------------------------- #
# leaver_gap — ex-employee vs current-employee average (the Glassdoor-only signal).
# gap = exAvg - currentAvg; nearer 0 is better (even leavers still rate it high).
# --------------------------------------------------------------------------- #

def test_leaver_gap_sign_and_magnitude():
    # Current staff rate 5, leavers rate 3 → gap = 3 - 5 = -2.0 (propped-up average).
    reviews = (reviews_from_hist({5: 20}, isCurrentJob=True)
               + reviews_from_hist({3: 20}, isCurrentJob=False))
    g = analyze.leaver_gap(reviews)
    assert g["currentAvg"] == 5.0
    assert g["exAvg"] == 3.0
    assert g["gap"] == -2.0
    assert g["currentN"] == 20 and g["exN"] == 20


def test_leaver_gap_narrow_when_leavers_still_happy():
    # The hard-to-fake case: leavers rate nearly as high as current staff → a narrow gap.
    # Current avg 5.0, leaver avg 4.9 → gap -0.1, far narrower than the -2.0 propped-up case.
    reviews = (reviews_from_hist({5: 20}, isCurrentJob=True)
               + reviews_from_hist({5: 18, 4: 2}, isCurrentJob=False))
    g = analyze.leaver_gap(reviews)
    assert -0.5 < g["gap"] <= 0   # much narrower than the -2.0 propped-up case


def test_leaver_gap_none_without_both_cohorts():
    # gap is undefined if nobody has left (or nobody is current) — no comparison to draw.
    only_current = reviews_from_hist({5: 10}, isCurrentJob=True)
    assert analyze.leaver_gap(only_current)["gap"] is None


# --------------------------------------------------------------------------- #
# perk_only_pct — % of 4-5★ Pros that name a perk and NO substance. HIGHER = hollower.
# --------------------------------------------------------------------------- #

def _pos_reviews(pros_texts):
    return [{"ratingOverall": 5, "pros": t} for t in pros_texts]


def test_perk_only_pct_all_perk_no_substance():
    # Every Pro names only pay/perks, none names mission/growth/people → 100%.
    perky = ["great pay and free lunch"] * analyze._PERK_MIN_POS
    assert analyze.perk_only_pct(_pos_reviews(perky)) == 100.0


def test_perk_only_pct_substance_excludes():
    # A Pro naming a perk AND substance ("mission") is NOT perk-only.
    subst = ["good pay but also a real mission and great people"] * analyze._PERK_MIN_POS
    assert analyze.perk_only_pct(_pos_reviews(subst)) == 0.0


def test_perk_only_pct_none_below_threshold():
    # Below _PERK_MIN_POS qualifying Pros the proportion is too noisy → None.
    thin = _pos_reviews(["great pay"] * (analyze._PERK_MIN_POS - 1))
    assert analyze.perk_only_pct(thin) is None


# --------------------------------------------------------------------------- #
# subrating_variance — genuine 5★ reviews vary across sub-ratings; astroturf mashes
# every sub-rating to 5. LOWER variance among 5★ = more suspicious.
# --------------------------------------------------------------------------- #

def test_subrating_variance_zero_when_all_maxed():
    # All six sub-ratings pinned to 5 → within-review spread 0 (the lazy-astroturf tell).
    subs = {k: 5 for k in analyze._SUB_KEYS}
    reviews = [{"ratingOverall": 5, "subRatings": dict(subs)} for _ in range(10)]
    assert analyze.subrating_variance(reviews) == 0.0


def test_subrating_variance_positive_when_mixed():
    # A genuine 5★ that's great on culture but meh on comp has real spread.
    subs = {"cultureAndValues": 5, "compensationAndBenefits": 2,
            "workLifeBalance": 4, "careerOpportunities": 3}
    reviews = [{"ratingOverall": 5, "subRatings": dict(subs)} for _ in range(10)]
    assert analyze.subrating_variance(reviews) > 0.5


# --------------------------------------------------------------------------- #
# the completeness GATE — a partial scrape must be refused, not scored.
# --------------------------------------------------------------------------- #

def _complete_doc(reviews):
    return {"company": "TestCo", "reviews": reviews,
            "collection": {"complete": True},
            "stats": {"averageRating": 4.0}}


def test_analyze_refuses_incomplete_scrape():
    doc = {"company": "TestCo", "reviews": reviews_from_hist(NATURAL_HIST),
           "collection": {"complete": False, "completenessNote": "stopped at page 3"}}
    try:
        analyze.analyze(doc)
        assert False, "expected NotComplete on a partial scrape"
    except analyze.NotComplete:
        pass


def test_analyze_refuses_when_no_collection_record():
    doc = {"company": "TestCo", "reviews": reviews_from_hist(NATURAL_HIST)}
    try:
        analyze.analyze(doc)
        assert False, "expected NotComplete when there's no collection record"
    except analyze.NotComplete:
        pass


# --------------------------------------------------------------------------- #
# end-to-end — the whole engine, natural vs faked, on complete docs.
# --------------------------------------------------------------------------- #

def test_analyze_end_to_end_ranks_natural_over_faked():
    nat = analyze.analyze(_complete_doc(reviews_from_hist(NATURAL_HIST)))
    fake = analyze.analyze(_complete_doc(reviews_from_hist(FAKED_HIST)))
    # The engine's core output: naturalness.jaggedness lower (better) for the organic curve.
    assert nat["naturalness"]["jaggedness"] < fake["naturalness"]["jaggedness"]
    assert nat["naturalness"]["authenticity"] > fake["naturalness"]["authenticity"]


def test_analyze_reports_true_mean_not_published():
    # averageRating is the unweighted mean over the histogram, independent of the
    # published composite Glassdoor ships in stats.averageRating.
    reviews = reviews_from_hist({5: 1, 3: 1, 1: 1})   # true mean = 3.0
    doc = _complete_doc(reviews)
    doc["stats"]["averageRating"] = 4.7               # a very different published number
    out = analyze.analyze(doc)
    assert out["averageRating"] == 3.0
    assert out["publishedRating"] == 4.7


def test_analyze_caps_to_analyzed_window():
    # More than MAX_REVIEWS reviews → the analyzed window is capped and reported as such.
    n = analyze.MAX_REVIEWS + 50
    reviews = [{"ratingOverall": 5, "date": f"2024-01-{(i % 28) + 1:02d}"} for i in range(n)]
    out = analyze.analyze(_complete_doc(reviews))
    assert out["totalAvailable"] == n
    assert out["reviewCount"] == analyze.MAX_REVIEWS
    assert out["analyzedWindow"] == analyze.MAX_REVIEWS


def test_analyze_low_confidence_below_min_reviews():
    # Fewer than MIN_REVIEWS → the jaggedness curve is flagged unreliable, not trusted silently.
    reviews = reviews_from_hist({5: 3, 4: 2, 3: 2, 2: 1, 1: 1})   # well under MIN_REVIEWS
    out = analyze.analyze(_complete_doc(reviews))
    assert out["naturalness"]["lowConfidence"] is True
