#!/usr/bin/env python3
"""Prototype: does a company have a TEMPLATED review burst — not just a busy week?

Targets one specific, documented manipulation shape: HR sends talking points, a pile
of employees post in the same ~week. That's a real pattern (see README/docs notes on
Glassdoor coaching reports), distinct from generic fakeness (the jaggedness axis) and
distinct from "company had a good month" (which looks bursty but isn't uniform).

This is NOT a fake-review detector. It only ever flags or abstains on ONE shape:
high-volume + same-star + suspiciously uniform language/length/sub-ratings, relative
to that SAME company's own ordinary chatter. A clean run means "this detector found
nothing" — never "this company is fine." Wires into nothing; prints only.

    uv run python src/probe_burst_uniformity.py --limit 15
    uv run python src/probe_burst_uniformity.py data/reviews/employer-32744.json
"""

import argparse
import json
import random
import sys
from datetime import date, timedelta
from pathlib import Path
from statistics import mean, pstdev

from scipy.stats import poisson

sys.path.insert(0, str(Path(__file__).resolve().parent))
from analyze import _terms, _review_text, subrating_variance  # noqa: E402

DATA_DIR = Path("data") / "reviews"
WINDOW_DAYS = 7
LOOKBACK_DAYS = 182          # ~26 weeks trailing, for the local Poisson baseline
MIN_LOOKBACK_REVIEWS = 5     # below this, a local rate estimate is too noisy to trust
N_PERMUTATIONS = 500
SIG_P = 0.05                 # permutation-test significance threshold for case tagging


# --------------------------------------------------------------------------- #
# Step 1: burst detection (keeps member reviews, unlike clustering_cv)
# --------------------------------------------------------------------------- #

def _parse_date(r):
    d = r.get("date")
    if not d:
        return None
    try:
        return date.fromisoformat(d)
    except ValueError:
        return None


def find_bursts(reviews, star=5, window_days=WINDOW_DAYS, p_cutoff=0.01, lookback_days=LOOKBACK_DAYS):
    """Slide a window_days window over one star's reviews; flag windows whose count
    is in the far tail of a Poisson null built from a LOCAL (trailing lookback_days,
    window itself excluded) rate, not one global mean over the company's whole
    history. A global mean is wrong for an old company whose posting rate genuinely
    changed over the years (Glassdoor itself barely existed in 2008) — every normal
    week in a denser recent era would look like a burst against a decade of sparse
    history. Early windows with no trailing data to estimate a baseline are skipped
    (not defaulted to anything). Returns a list of dicts with member reviews."""
    dated = [(d, r) for r in reviews if r.get("ratingOverall") == star and (d := _parse_date(r))]
    if len(dated) < 5:
        return []
    dated.sort(key=lambda dr: dr[0])

    bursts = []
    seen_starts = set()
    for anchor_date, _ in dated:
        if anchor_date in seen_starts:
            continue
        seen_starts.add(anchor_date)
        window_end = anchor_date + timedelta(days=window_days - 1)
        members = [r for d, r in dated if anchor_date <= d <= window_end]
        count = len(members)
        if count < 3:
            continue

        lookback_start = anchor_date - timedelta(days=lookback_days)
        trailing = [d for d, _ in dated if lookback_start <= d < anchor_date]
        if len(trailing) < MIN_LOOKBACK_REVIEWS:
            continue  # not enough trailing history yet to trust a local baseline
        baseline_rate = len(trailing) * window_days / lookback_days

        p = poisson.sf(count - 1, baseline_rate) if baseline_rate > 0 else 0.0
        if p < p_cutoff:
            bursts.append({
                "window_start": anchor_date,
                "window_end": window_end,
                "members": members,
                "count": count,
                "baseline_rate": baseline_rate,
                "poisson_p": p,
            })

    # de-overlap: keep the highest-count window per overlapping cluster of starts
    bursts.sort(key=lambda b: (-b["count"], b["window_start"]))
    kept = []
    for b in bursts:
        if any(not (b["window_end"] < k["window_start"] or b["window_start"] > k["window_end"])
               for k in kept):
            continue
        kept.append(b)
    kept.sort(key=lambda b: b["window_start"])
    return kept


# --------------------------------------------------------------------------- #
# Step 2: uniformity tells, burst members vs this company's own off-burst reviews
# --------------------------------------------------------------------------- #

def _mean_pairwise_jaccard(reviews, cap=60):
    """Mean pairwise Jaccard over _terms() sets. O(n^2); cap with a random sample
    for large groups since this is a prototype, not a production hot path."""
    term_sets = [_terms(_review_text(r)) for r in reviews]
    term_sets = [t for t in term_sets if t]
    if len(term_sets) < 2:
        return None
    if len(term_sets) > cap:
        term_sets = random.sample(term_sets, cap)
    sims = []
    for i in range(len(term_sets)):
        for j in range(i + 1, len(term_sets)):
            a, b = term_sets[i], term_sets[j]
            union = len(a | b)
            if union:
                sims.append(len(a & b) / union)
    return mean(sims) if sims else None


def _length_cv(reviews):
    lens = [len(_review_text(r).split()) for r in reviews]
    lens = [n for n in lens if n > 0]
    if len(lens) < 2:
        return None
    m = mean(lens)
    return (pstdev(lens) / m) if m else None


def _star_pct(reviews, star):
    if not reviews:
        return None
    return sum(1 for r in reviews if r.get("ratingOverall") == star) / len(reviews)


def uniformity_stats(members, offburst_same_star):
    return {
        "jaccard_burst": _mean_pairwise_jaccard(members),
        "jaccard_off": _mean_pairwise_jaccard(offburst_same_star),
        "length_cv_burst": _length_cv(members),
        "length_cv_off": _length_cv(offburst_same_star),
        "subrating_var_burst": subrating_variance(members, star=members[0]["ratingOverall"]) if members else None,
        "subrating_var_off": subrating_variance(offburst_same_star, star=members[0]["ratingOverall"]) if members else None,
        "star5_pct": _star_pct(members, 5),
    }


# --------------------------------------------------------------------------- #
# Step 3: permutation significance against the company's own noise
# --------------------------------------------------------------------------- #

def _permutation_p(same_star_reviews, window_size, observed, stat_fn, n=N_PERMUTATIONS, higher_is_suspicious=True):
    """Shuffle this company's same-star reviews into random window-sized groups,
    recompute stat_fn, and report where `observed` falls in that null distribution."""
    if observed is None or len(same_star_reviews) < window_size + 2:
        return None
    pool = list(same_star_reviews)
    hits = 0
    valid = 0
    for _ in range(n):
        sample = random.sample(pool, window_size)
        val = stat_fn(sample)
        if val is None:
            continue
        valid += 1
        if higher_is_suspicious:
            if val >= observed:
                hits += 1
        else:
            if val <= observed:
                hits += 1
    if valid < n // 4:  # too many degenerate samples to trust the null
        return None
    return hits / valid


# --------------------------------------------------------------------------- #
# Step 4: case tagging — flag, abstain, or silent. Never exonerate.
# --------------------------------------------------------------------------- #

def tag_case(stats, perm_p):
    """Direction alone (burst stat vs off-burst) is noise-prone at n=4-7 — only the
    permutation p-value says whether that direction is surprising relative to this
    company's OWN chatter. Case 2 requires BOTH the direction and significance."""
    star5_pct = stats["star5_pct"] or 0.0
    jb, jo = stats["jaccard_burst"], stats["jaccard_off"]
    lb, lo = stats["length_cv_burst"], stats["length_cv_off"]

    jaccard_sig = (jb is not None and jo is not None and jb > jo
                   and perm_p.get("jaccard") is not None and perm_p["jaccard"] < SIG_P)
    length_sig = (lb is not None and lo is not None and lb < lo
                  and perm_p.get("length_cv") is not None and perm_p["length_cv"] < SIG_P)

    if star5_pct < 0.8:
        return "Case 1 — solicited-organic (mixed stars, abstain)"
    if jaccard_sig and length_sig:
        return "Case 2 — TEMPLATED (flag)"
    return "Case 3 — all-5★ but varied language (abstain; defer to other axes)"


# --------------------------------------------------------------------------- #
# driver
# --------------------------------------------------------------------------- #

def analyze_reviews(reviews, star=5, window_days=WINDOW_DAYS, p_cutoff=0.01,
                     lookback_days=LOOKBACK_DAYS):
    """Same pipeline as analyze_company, but takes reviews already in memory —
    for callers (analyze.py) that have already loaded and capped the review set."""
    bursts = find_bursts(reviews, star=star, window_days=window_days, p_cutoff=p_cutoff,
                          lookback_days=lookback_days)
    if not bursts:
        return []

    same_star = [r for r in reviews if r.get("ratingOverall") == star]
    out = []
    for b in bursts:
        member_ids = {id(r) for r in b["members"]}
        offburst = [r for r in same_star if id(r) not in member_ids]
        stats = uniformity_stats(b["members"], offburst)

        p_jaccard = _permutation_p(same_star, b["count"], stats["jaccard_burst"],
                                    _mean_pairwise_jaccard, higher_is_suspicious=True)
        p_length = _permutation_p(same_star, b["count"], stats["length_cv_burst"],
                                   _length_cv, higher_is_suspicious=False)
        p_subrating = _permutation_p(same_star, b["count"], stats["subrating_var_burst"],
                                      lambda s: subrating_variance(s, star=star),
                                      higher_is_suspicious=False)
        perm_p = {"jaccard": p_jaccard, "length_cv": p_length, "subrating_var": p_subrating}

        out.append({
            "burst": b,
            "stats": stats,
            "perm_p": perm_p,
            "case": tag_case(stats, perm_p),
        })
    return out


def analyze_company(path: Path, star=5, window_days=WINDOW_DAYS, p_cutoff=0.01,
                     lookback_days=LOOKBACK_DAYS):
    doc = json.loads(path.read_text())
    reviews = doc.get("reviews") or []
    name = doc.get("employer", {}).get("name") or path.stem
    out = analyze_reviews(reviews, star=star, window_days=window_days, p_cutoff=p_cutoff,
                           lookback_days=lookback_days)
    return name, out


def _fmt(x, nd=3):
    return "—" if x is None else f"{x:.{nd}f}"


def print_report(name, results):
    print(f"\n{name}")
    print("=" * len(name))
    for r in results:
        b, s, pp = r["burst"], r["stats"], r["perm_p"]
        print(f"  burst {b['window_start']}–{b['window_end']}  n={b['count']}  "
              f"baseline={b['baseline_rate']:.2f}/wk  poisson_p={b['poisson_p']:.2e}")
        print(f"    %5★:            {_fmt(s['star5_pct'], 2)}")
        print(f"    jaccard:        burst {_fmt(s['jaccard_burst'])}  vs off {_fmt(s['jaccard_off'])}"
              f"  (perm p={_fmt(pp['jaccard'], 3)})")
        print(f"    length CV:      burst {_fmt(s['length_cv_burst'])}  vs off {_fmt(s['length_cv_off'])}"
              f"  (perm p={_fmt(pp['length_cv'], 3)})")
        print(f"    subrating var:  burst {_fmt(s['subrating_var_burst'])}  vs off {_fmt(s['subrating_var_off'])}"
              f"  (perm p={_fmt(pp['subrating_var'], 3)})")
        print(f"    -> {r['case']}")


def main():
    ap = argparse.ArgumentParser(description="Prototype: templated-burst uniformity detector. Prints only.")
    ap.add_argument("files", nargs="*", type=Path, help="specific review JSON files; default: scan data/reviews/")
    ap.add_argument("--limit", type=int, default=15, help="max companies to scan when no files given")
    ap.add_argument("--star", type=int, default=5)
    ap.add_argument("--window-days", type=int, default=WINDOW_DAYS)
    ap.add_argument("--lookback-days", type=int, default=LOOKBACK_DAYS,
                     help="trailing window for the local Poisson baseline (default 182 = ~26wk)")
    ap.add_argument("--p-cutoff", type=float, default=0.01)
    ap.add_argument("--seed", type=int, default=0, help="random seed for permutation tests (reproducibility)")
    args = ap.parse_args()
    random.seed(args.seed)

    files = args.files or sorted(DATA_DIR.glob("employer-*.json"))[: args.limit]
    any_bursts = False
    for f in files:
        try:
            name, results = analyze_company(f, star=args.star, window_days=args.window_days,
                                              p_cutoff=args.p_cutoff, lookback_days=args.lookback_days)
        except (json.JSONDecodeError, OSError) as e:
            print(f"  skip {f.name}: {e}", file=sys.stderr)
            continue
        if results:
            any_bursts = True
            print_report(name, results)
    if not any_bursts:
        print(f"no bursts found in {len(files)} companies at p<{args.p_cutoff} "
              f"(star={args.star}, window={args.window_days}d) — try a looser --p-cutoff")


if __name__ == "__main__":
    main()
