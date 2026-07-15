#!/usr/bin/env python3
"""Prototype: how short are this company's 5★ reviews next to its own 1-2★ floor?

Targets the padding tell: a genuine rave still takes some words; a coached or
fabricated 5★ is often a one-liner ("Great place to work!") because there's
nothing concrete to say. Comparing 5★ length to the CORPUS-WIDE average is the
wrong baseline — most reviews everywhere skew positive, so the average is mostly
5★ reviews comparing against themselves and the gap gets diluted. Anchoring to
THIS company's own 1-2★ floor sidesteps that: angry/disappointed reviewers
reliably write more (they have specifics to list), so the floor is a stable,
company-local reference point regardless of how positive the company's overall
mix is.

Checked against the real corpus: the high/floor ratio distribution across 162
companies is smooth and unimodal (median 0.567, no natural break between
"normal" and "suspicious"). A fixed ratio cutoff manufactures false confidence
a single-axis number doesn't support — there's no elbow to anchor a flag/abstain
call on. So this prints each company's ratio, its permutation p-value, AND
where that ratio falls in the corpus's own distribution (percentile + band),
and stops there. The percentile is the signal; turning it into a yes/no is
left to a human or a later composite score with corroborating axes.

This is NOT a fake-review detector. It only ever reports or abstains on ONE
shape: 5★ word count vs this SAME company's own 1-2★ word count. A clean run
means "this detector found nothing to report" — never "this company is fine."
Wires into nothing; prints only.

    uv run python src/probe_length_by_star.py --limit 15
    uv run python src/probe_length_by_star.py data/reviews/employer-32744.json
    uv run python src/probe_length_by_star.py --rebuild-corpus   # refresh the percentile reference
"""

import argparse
import json
import random
import sys
from pathlib import Path
from statistics import mean, median

sys.path.insert(0, str(Path(__file__).resolve().parent))
from analyze import _review_text  # noqa: E402

DATA_DIR = Path("data") / "reviews"
CORPUS_CACHE = Path("var") / "caches" / "length_ratio_corpus.json"
MIN_PER_GROUP = 8            # below this, a group's median is too noisy to trust
N_PERMUTATIONS = 500
SIG_P = 0.05                 # permutation-test significance threshold for the p-value display


# --------------------------------------------------------------------------- #
# Step 1: word counts per star, floor = 1-2★ pooled
# --------------------------------------------------------------------------- #

def _word_counts(reviews, stars):
    return [n for r in reviews if r.get("ratingOverall") in stars
            and (n := len(_review_text(r).split())) > 0]


def length_gap(reviews, high_star=5, floor_stars=(1, 2), min_per_group=MIN_PER_GROUP):
    """Median word count at high_star vs the pooled floor_stars median. None if
    either group is too small to trust (min_per_group). Ratio is high/floor —
    low ratio is the suspicious direction (short raves, wordy complaints)."""
    high = _word_counts(reviews, {high_star})
    floor = _word_counts(reviews, set(floor_stars))
    if len(high) < min_per_group or len(floor) < min_per_group:
        return None

    med_high = median(high)
    med_floor = median(floor)
    ratio = (med_high / med_floor) if med_floor else None
    return {
        "n_high": len(high),
        "n_floor": len(floor),
        "median_high": med_high,
        "median_floor": med_floor,
        "mean_high": mean(high),
        "mean_floor": mean(floor),
        "ratio": ratio,
    }


# --------------------------------------------------------------------------- #
# Step 2: permutation significance against the company's own noise
# --------------------------------------------------------------------------- #

def _permutation_p(high, floor, observed_ratio, n=N_PERMUTATIONS):
    """Pool this company's own high+floor word counts, repeatedly re-split into
    random groups of the same sizes, and see how often a re-split produces a
    ratio at least as extreme (low) as the real one. Answers "is this gap
    surprising relative to this company's OWN length variability," not some
    external standard — same idiom as probe_burst_uniformity's permutation test."""
    if observed_ratio is None:
        return None
    pool = list(high) + list(floor)
    n_high = len(high)
    hits = 0
    valid = 0
    for _ in range(n):
        random.shuffle(pool)
        sample_high = pool[:n_high]
        sample_floor = pool[n_high:]
        med_floor = median(sample_floor)
        if not med_floor:
            continue
        ratio = median(sample_high) / med_floor
        valid += 1
        if ratio <= observed_ratio:
            hits += 1
    if valid < n // 4:
        return None
    return hits / valid


# --------------------------------------------------------------------------- #
# Step 3: corpus-relative percentile — where does this ratio sit among peers?
# --------------------------------------------------------------------------- #

def build_corpus_ratios(data_dir: Path = DATA_DIR, high_star=5, floor_stars=(1, 2),
                         min_per_group=MIN_PER_GROUP) -> dict:
    """Every scraped company's ratio, for percentile lookup. Same caching idiom
    as analyze.build_idf(): scan once, cache to var/, rebuild on demand."""
    ratios = []
    for f in sorted(data_dir.glob("employer-*.json")):
        try:
            doc = json.loads(f.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        reviews = doc.get("reviews") or []
        if not reviews:
            continue
        gap = length_gap(reviews, high_star=high_star, floor_stars=floor_stars,
                          min_per_group=min_per_group)
        if gap and gap["ratio"] is not None:
            ratios.append(gap["ratio"])
    ratios.sort()
    payload = {"high_star": high_star, "floor_stars": list(floor_stars), "ratios": ratios}
    CORPUS_CACHE.parent.mkdir(exist_ok=True)
    CORPUS_CACHE.write_text(json.dumps(payload, separators=(",", ":")))
    return payload


def _load_corpus_ratios(high_star=5, floor_stars=(1, 2)) -> "list[float] | None":
    if not CORPUS_CACHE.exists():
        return None
    try:
        payload = json.loads(CORPUS_CACHE.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    if payload.get("high_star") != high_star or payload.get("floor_stars") != list(floor_stars):
        return None  # cache built for different stars — stale, caller should rebuild
    return payload.get("ratios")


def percentile_rank(ratios: "list[float]", value: float) -> float:
    """Share of the corpus at or below `value`, as a percentile in [0, 100]."""
    if not ratios:
        return None
    below = sum(1 for r in ratios if r <= value)
    return 100 * below / len(ratios)


def band_for_percentile(pct):
    """Labels only — no flag/abstain verdict. A low percentile means this
    company's 5★ reviews are shorter relative to its own floor than most
    peers', nothing more."""
    if pct is None:
        return "no corpus reference"
    if pct <= 10:
        return "far below typical (bottom 10%)"
    if pct <= 25:
        return "below typical (bottom quartile)"
    if pct >= 90:
        return "far above typical (top 10%)"
    return "typical range"


# --------------------------------------------------------------------------- #
# driver
# --------------------------------------------------------------------------- #

def analyze_reviews(reviews, high_star=5, floor_stars=(1, 2), corpus_ratios=None,
                     min_per_group=MIN_PER_GROUP):
    """Same pipeline as analyze_company, but takes reviews already in memory —
    for callers (analyze.py) that have already loaded and capped the review set."""
    gap = length_gap(reviews, high_star=high_star, floor_stars=floor_stars,
                      min_per_group=min_per_group)
    if gap is None:
        return None

    high = _word_counts(reviews, {high_star})
    floor = _word_counts(reviews, set(floor_stars))
    perm_p = _permutation_p(high, floor, gap["ratio"])
    pct = percentile_rank(corpus_ratios, gap["ratio"]) if corpus_ratios else None

    return {"gap": gap, "perm_p": perm_p, "percentile": pct, "band": band_for_percentile(pct)}


def analyze_company(path: Path, high_star=5, floor_stars=(1, 2), corpus_ratios=None,
                     min_per_group=MIN_PER_GROUP):
    doc = json.loads(path.read_text())
    reviews = doc.get("reviews") or []
    name = doc.get("employer", {}).get("name") or path.stem
    result = analyze_reviews(reviews, high_star=high_star, floor_stars=floor_stars,
                              corpus_ratios=corpus_ratios, min_per_group=min_per_group)
    return name, result


def _fmt(x, nd=3):
    return "—" if x is None else f"{x:.{nd}f}"


def _ordinal(n: int) -> str:
    if 11 <= n % 100 <= 13:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def print_report(name, result):
    g, p, pct = result["gap"], result["perm_p"], result["percentile"]
    print(f"\n{name}")
    print("=" * len(name))
    print(f"  median words  high★={_fmt(g['median_high'], 1)} (n={g['n_high']})   "
          f"floor★={_fmt(g['median_floor'], 1)} (n={g['n_floor']})")
    print(f"  mean words    high★={_fmt(g['mean_high'], 1)}              "
          f"floor★={_fmt(g['mean_floor'], 1)}")
    print(f"  ratio (high/floor): {_fmt(g['ratio'])}   perm p={_fmt(p, 3)}"
          f"  (p<{SIG_P} means this gap is unlikely from this company's own noise alone)")
    pct_str = _ordinal(round(pct)) + " percentile" if pct is not None else "—"
    print(f"  corpus position: {pct_str} — {result['band']}")


def main():
    ap = argparse.ArgumentParser(description="Prototype: 5★-vs-1-2★-floor word-count axis. Prints only.")
    ap.add_argument("files", nargs="*", type=Path, help="specific review JSON files; default: scan data/reviews/")
    ap.add_argument("--limit", type=int, default=15, help="max companies to scan when no files given")
    ap.add_argument("--high-star", type=int, default=5)
    ap.add_argument("--floor-stars", type=int, nargs="+", default=[1, 2])
    ap.add_argument("--rebuild-corpus", action="store_true",
                     help="rescan data/reviews/ to refresh the percentile reference cache")
    ap.add_argument("--seed", type=int, default=0, help="random seed for permutation tests (reproducibility)")
    args = ap.parse_args()
    random.seed(args.seed)
    floor_stars = tuple(args.floor_stars)

    corpus = _load_corpus_ratios(high_star=args.high_star, floor_stars=floor_stars)
    if args.rebuild_corpus or corpus is None:
        print("building corpus percentile reference...", file=sys.stderr)
        corpus = build_corpus_ratios(high_star=args.high_star, floor_stars=floor_stars)["ratios"]

    files = args.files or sorted(DATA_DIR.glob("employer-*.json"))[: args.limit]
    any_results = False
    for f in files:
        try:
            name, result = analyze_company(f, high_star=args.high_star, floor_stars=floor_stars,
                                             corpus_ratios=corpus)
        except (json.JSONDecodeError, OSError) as e:
            print(f"  skip {f.name}: {e}", file=sys.stderr)
            continue
        if result is None:
            continue
        any_results = True
        print_report(name, result)
    if not any_results:
        print(f"no company had >= {MIN_PER_GROUP} reviews in both star={args.high_star} "
              f"and floor={args.floor_stars} groups across {len(files)} companies scanned")


if __name__ == "__main__":
    main()
