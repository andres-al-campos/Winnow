#!/usr/bin/env python3
"""Winnow's batch runner — sift the whole pile.

Takes the candidate pool (candidates.json from discover.py), scrapes every company's
complete reviews and scores them, then emits ONE comparable table — all companies
through the Winnow lens, so the outliers fall out. This is the scale at which the
signals stop describing and start ranking.

Designed to run long and unattended:
  - rides Glassdoor's edge rate limit via winnow.collect(retry=...), so a 429 pauses
    the batch instead of killing it,
  - resumable: skips any company whose data/<id>.json already exists (and, with
    --skip-scored, whose analysis is already on disk), so a crash/throttle loses nothing,
  - a polite randomized gap between companies to spread the request load.

Usage:
    uv run python batch.py                      # scrape+score the whole pool, write batch.csv
    uv run python batch.py --limit 100          # first 100 only
    uv run python batch.py --rescore-only        # skip scraping; just (re)build the table from data/
    uv run python batch.py --sort trajectory     # order the table by a column
"""

import argparse
import csv
import json
import random
import sys
import time
from pathlib import Path

import winnow
import analyze

CANDIDATES = Path("candidates.json")
DATA_DIR = Path("data")
OUT_CSV = Path("batch.csv")

# Polite gap between companies (seconds). Below the per-page pace; the point is to not
# hammer back-to-back. The rate-limit backoff (winnow --retry) handles the hard wall.
GAP_MIN, GAP_MAX = 4.0, 9.0


def load_candidates():
    if not CANDIDATES.exists():
        sys.exit(f"No {CANDIDATES} — run discover.py first to build the pool.")
    return json.loads(CANDIDATES.read_text())


def scraped_path(employer_id: int) -> Path:
    return DATA_DIR / f"employer-{employer_id}.json"


def scrape_one(s, employer_id: int, name: str, retry: int) -> Path | None:
    """Scrape one company to data/employer-<id>.json (reusing winnow's pieces).
    Returns the path on a complete scrape, None on failure (logged, not raised —
    one bad company shouldn't sink the batch)."""
    out = scraped_path(employer_id)
    if out.exists():
        return out
    try:
        dpid = winnow.resolve_dynamic_profile_id(s, employer_id, name)
        result = winnow.collect(s, employer_id, dpid, retry=retry, verbose=False)
    except winnow.RateLimited:
        raise   # let the caller decide; retries are exhausted inside collect
    except Exception as e:
        print(f"    ✗ scrape failed: {type(e).__name__}: {str(e)[:120]}")
        return None
    if not result["collection"]["complete"]:
        print(f"    ✗ incomplete: {result['collection']['completenessNote']}")
        return None
    doc = winnow.build_document(f"employer-{employer_id}", employer_id, dpid, result)
    DATA_DIR.mkdir(exist_ok=True)
    out.write_text(json.dumps(doc, indent=2, ensure_ascii=False))
    return out


def _name_map():
    """employerId -> display name, from the candidate pool (scrapes save placeholder names)."""
    if not CANDIDATES.exists():
        return {}
    return {str(e["employerId"]): e.get("name") for e in json.loads(CANDIDATES.read_text())
            if e.get("name")}


def score_one(path: Path, names: dict | None = None) -> dict | None:
    """Run the analysis engine; flatten the bits the batch table needs."""
    try:
        a = analyze.analyze(json.loads(path.read_text()))
    except analyze.NotComplete:
        return None
    n, c, k = a["naturalness"], a["coherence"], a["keywords"]
    lg, tj = a["leaverGap"], a["trajectory"]
    co = a.get("company")
    eid = path.stem.replace("employer-", "")
    nm = (names or {}).get(eid) or (co.get("name") if isinstance(co, dict) else co) or path.stem
    return {
        "name": nm,
        "reviews": a["reviewCount"],
        "avg": a["averageRating"],
        "recommend": c.get("recommendPositive"),
        "spread": c.get("spread"),
        "keywords_green": k.get("green"),
        "leaver_avg": lg.get("exAvg"),
        "current_avg": lg.get("currentAvg"),
        "leaver_gap": lg.get("gap"),
        "trajectory": tj.get("trend"),
        "jaggedness": n.get("jaggedness"),
    }


# Sort keys: which direction is "better" (for the default ranking). Higher-is-better
# columns sort descending; the gap/trajectory are nuanced so we sort by their raw value.
_NUMERIC = ("avg", "recommend", "keywords_green", "leaver_avg", "leaver_gap",
            "trajectory", "spread", "reviews")


def write_table(rows, sort_key, out=OUT_CSV):
    rows = [r for r in rows if r]
    if sort_key in _NUMERIC:
        rows.sort(key=lambda r: (r.get(sort_key) is None, -(r.get(sort_key) or 0)))
    cols = ["name", "reviews", "avg", "recommend", "spread", "keywords_green",
            "leaver_avg", "current_avg", "leaver_gap", "trajectory", "jaggedness"]
    with out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c) for c in cols})
    return rows, cols


def print_table(rows, cols):
    """Compact aligned console view of the batch."""
    def cell(r, c):
        v = r.get(c)
        if v is None:
            return "—"
        if c in ("recommend", "spread"):
            return f"{v:.0%}"
        if c == "keywords_green":
            return f"{v}/10"
        if c == "trajectory":
            return f"{v:+.2f}"
        return f"{v}"
    widths = {c: max(len(c), max((len(cell(r, c)) for r in rows), default=0)) for c in cols}
    line = "  ".join(f"{c:>{widths[c]}}" for c in cols)
    print(line)
    print("-" * len(line))
    for r in rows:
        print("  ".join(f"{cell(r, c):>{widths[c]}}" for c in cols))


def main():
    ap = argparse.ArgumentParser(description="Scrape + score the candidate pool into one table.")
    ap.add_argument("--limit", type=int, help="Only the first N candidates")
    ap.add_argument("--retry", type=int, default=3, metavar="N",
                    help="Edge-rate-limit retries per company (default 3; passed to winnow.collect)")
    ap.add_argument("--rescore-only", action="store_true",
                    help="Skip scraping; (re)build the table from whatever's in data/")
    ap.add_argument("--sort", default="avg", help="Column to rank by (default avg)")
    args = ap.parse_args()

    if args.rescore_only:
        paths = sorted(DATA_DIR.glob("employer-*.json"))
        print(f"re-scoring {len(paths)} scraped companies in data/ …")
        names=_name_map(); rows = [score_one(p, names) for p in paths]
        rows, cols = write_table(rows, args.sort)
        print_table(rows, cols)
        print(f"\n→ {OUT_CSV} ({len(rows)} companies)")
        return 0

    cands = load_candidates()
    if args.limit:
        cands = cands[:args.limit]
    s = winnow.new_session()
    print(f"batch: {len(cands)} candidates | retry={args.retry} | gap {GAP_MIN}-{GAP_MAX}s\n")

    rows = []
    for i, e in enumerate(cands, 1):
        eid = e["employerId"]
        name = e.get("name") or f"employer-{eid}"
        existed = scraped_path(eid).exists()
        print(f"[{i}/{len(cands)}] {name} (E{eid}){'  · cached' if existed else ''}")
        try:
            path = scrape_one(s, eid, name, args.retry)
        except winnow.RateLimited:
            print("    ✗ rate limit survived all retries — stopping; rerun to resume "
                  "(already-scraped companies are skipped).")
            break
        if path:
            row = score_one(path, _name_map())
            if row:
                rows.append(row)
                print(f"    ✓ ★{row['avg']} | rec {row['recommend']} | "
                      f"leaver-gap {row['leaver_gap']} | traj {row['trajectory']}")
        if not existed and i < len(cands):
            time.sleep(random.uniform(GAP_MIN, GAP_MAX))

    # Always (re)build the full table from everything on disk, not just this run's rows,
    # so a resumed/partial batch still emits the complete picture.
    _nm=_name_map()
    all_rows = [score_one(p, _nm) for p in sorted(DATA_DIR.glob("employer-*.json"))]
    all_rows, cols = write_table(all_rows, args.sort)
    print()
    print_table(all_rows, cols)
    print(f"\n→ {OUT_CSV} ({len(all_rows)} companies)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
