#!/usr/bin/env python3
"""
Winnow differ — hiring-velocity analysis (layer 2 of 3).

Reads the interval store (postings/<id>.json + runs.json) written by track.py and DERIVES every
metric — nothing is read from stored stats, because the store holds only facts (which posting was
open, when). Answers, per company: is hiring ramping up, ghost-churning, or really churning?

Three scopes, same metrics each:
  - per-normalized : each Glassdoor job category (the heart — where are changes coming from?)
  - company-wide   : summed over all categories (is the whole company growing?)
  - compatible     : filtered to an allowlist of normalized titles (wired but inert until you
                     build compatible.json from real data)

Metrics, reconstructed over the actual run dates (gaps in the run-log are respected):
  - count(day)  = postings whose [openedOn, endedOn] covers that day
  - avgAge(day) = mean(day − openedOn) over those postings
  - opened/closed between consecutive run dates
  - 7-day moving average of count and avgAge

    uv run python diff.py                       # all companies, per-normalized + company-wide
    uv run python diff.py --employer-id 100561  # one company
    uv run python diff.py --json                # dashboard-ready structured output (layer 3)
    uv run python diff.py --compatible compatible.json   # add the compatible scope

GHOST-CHURN: a normalized bucket with FLAT count but avgAge resetting downward = postings being
reposted (closed+reopened) without real growth. We flag it; we can't auto-resolve it (no per-req
seat count exists anywhere — confirmed against LinkedIn's schema, see docs/development.md). Rising count = real
ramp; falling count = real fills.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

INTERVAL_DIR = Path("data") / "postings"
MA_WINDOW = 7        # days; the moving-average window over the run-date series


# --------------------------------------------------------------------------- #
# load
# --------------------------------------------------------------------------- #

def load_stores(interval_dir: Path) -> list[dict]:
    """Every per-company interval file (skips runs.json)."""
    out = []
    for f in sorted(interval_dir.glob("*.json")):
        if f.name == "runs.json":
            continue
        d = json.loads(f.read_text())
        if "buckets" in d and "employerId" in d:
            out.append(d)
    return out


def load_run_dates(interval_dir: Path) -> list[str]:
    """Good-run dates, ascending — the x-axis every series is sampled on."""
    p = interval_dir / "runs.json"
    if not p.exists():
        return []
    return sorted(r["date"] for r in json.loads(p.read_text()) if r.get("ok"))


# --------------------------------------------------------------------------- #
# derivation — all metrics computed from facts, never stored
# --------------------------------------------------------------------------- #

def _open_on(posting: dict, day: str) -> bool:
    """Was this posting open on `day`? openedOn ≤ day < endedOn. endedOn is the run where the
    posting was first confirmed ABSENT, so it's exclusive — on endedOn the posting is already gone.
    This keeps a same-day close+repost reading as flat (the honest ghost-churn signal) rather than
    a transient +1. endedOn null = still open."""
    if posting["openedOn"] > day:
        return False
    return posting["endedOn"] is None or day < posting["endedOn"]


def _age_on(posting: dict, day: str) -> int:
    return (date.fromisoformat(day) - date.fromisoformat(posting["openedOn"])).days


def series_for(postings: list[dict], run_dates: list[str]) -> dict:
    """count + avgAge on each run date, plus opened/closed between consecutive run dates, plus
    the 7-day MA of count and avgAge. Pure function of the postings + the run-date x-axis."""
    counts, avg_ages = [], []
    for day in run_dates:
        live = [p for p in postings if _open_on(p, day)]
        counts.append(len(live))
        avg_ages.append(round(sum(_age_on(p, day) for p in live) / len(live), 1) if live else None)

    opened, closed = [None], [None]   # first run has no prior to diff against
    for i in range(1, len(run_dates)):
        prev, cur = run_dates[i - 1], run_dates[i]
        opened.append(sum(1 for p in postings if p["openedOn"] > prev and p["openedOn"] <= cur))
        closed.append(sum(1 for p in postings
                          if p["endedOn"] is not None and prev < p["endedOn"] <= cur))

    return {
        "dates": run_dates,
        "counts": counts,
        "avgAges": avg_ages,
        "opened": opened,
        "closed": closed,
        "countMA": _moving_avg(run_dates, counts),
        "avgAgeMA": _moving_avg(run_dates, avg_ages),
    }


def _moving_avg(dates: list[str], values: list) -> list:
    """MA over a trailing MA_WINDOW-day window on the actual run dates. Window is by CALENDAR days
    (so a gap in runs widens nothing artificially — only runs that fall inside the window count).
    None values (no postings that day) are skipped in the mean."""
    out = []
    for i, day in enumerate(dates):
        lo = (date.fromisoformat(day).toordinal()) - (MA_WINDOW - 1)
        window = [values[j] for j in range(i + 1)
                  if date.fromisoformat(dates[j]).toordinal() >= lo and values[j] is not None]
        out.append(round(sum(window) / len(window), 1) if window else None)
    return out


def _all_postings(store: dict) -> list[dict]:
    return [p for b in store["buckets"].values() for p in b["postings"]]


def analyze(store: dict, run_dates: list[str], compatible: set[str] | None) -> dict:
    """Full structured analysis for one company: company-wide + per-normalized (+ compatible)."""
    result = {
        "employerId": store["employerId"],
        "name": store.get("name"),
        "companyWide": series_for(_all_postings(store), run_dates),
        "perNormalized": {norm: series_for(b["postings"], run_dates)
                          for norm, b in store["buckets"].items()},
    }
    if compatible is not None:
        compat_postings = [p for norm, b in store["buckets"].items()
                           if norm in compatible for p in b["postings"]]
        result["compatible"] = series_for(compat_postings, run_dates)
        # relevant/total: of everything they have open now, how much is FOR ME? A high ratio means
        # this company hires my kind of role often; a low one means I caught a rare opening.
        total_now = result["companyWide"]["counts"][-1] if result["companyWide"]["counts"] else 0
        rel_now = result["compatible"]["counts"][-1] if result["compatible"]["counts"] else 0
        result["relevantNow"] = rel_now
        result["totalNow"] = total_now
        result["relevantRatio"] = round(rel_now / total_now, 2) if total_now else None
    return result


# --------------------------------------------------------------------------- #
# verdict + tables
# --------------------------------------------------------------------------- #

def verdict(series: dict) -> str:
    """One-line read of the latest movement. Distinguishes ramp / fill / ghost-churn / flat."""
    counts, ages = series["counts"], series["avgAges"]
    if len(counts) < 2:
        return "first run — no trend yet"
    c_now, c_prev = counts[-1], counts[-2]
    opened, closed = series["opened"][-1] or 0, series["closed"][-1] or 0
    a_now, a_prev = ages[-1], ages[-2]

    if c_now > c_prev:
        return f"RAMPING UP (+{c_now - c_prev} open, +{opened} posted)"
    if c_now < c_prev:
        return f"FILLING/SHRINKING (−{c_prev - c_now} open, {closed} closed)"
    # flat count
    if opened and closed and a_now is not None and a_prev is not None and a_now < a_prev:
        return (f"⚠ POSSIBLE GHOST-CHURN (flat at {c_now}, but +{opened}/−{closed} and avg age "
                f"{a_prev}→{a_now}d — reposting, not growth)")
    return f"FLAT ({c_now} open)"


def print_company(a: dict, show_normalized: bool) -> None:
    cw = a["companyWide"]
    print(f"\n{a['name']}  (E{a['employerId']})")
    print(f"  company-wide: {verdict(cw)}")
    _print_series_row(cw)
    if "compatible" in a:
        ratio = a.get("relevantRatio")
        ratio_str = (f"  ·  {a['relevantNow']}/{a['totalNow']} open are mine"
                     f"{f' ({ratio:.0%})' if ratio is not None else ''}")
        print(f"  my roles:     {verdict(a['compatible'])}{ratio_str}")
        _print_series_row(a["compatible"])
    if show_normalized:
        # busiest categories first (by latest open count)
        ranked = sorted(a["perNormalized"].items(), key=lambda kv: kv[1]["counts"][-1] if kv[1]["counts"] else 0,
                        reverse=True)
        for norm, s in ranked:
            if not s["counts"] or s["counts"][-1] == 0:
                continue
            print(f"    · {norm}: {verdict(s)}")


def _print_series_row(s: dict) -> None:
    """Compact timeline: each run date with open count (and MA once it diverges)."""
    if not s["dates"]:
        return
    cells = []
    for i, day in enumerate(s["dates"]):
        ma = s["countMA"][i]
        cnt = s["counts"][i]
        cells.append(f"{day[5:]}:{cnt}" + (f"(ma{ma})" if ma is not None and ma != cnt else ""))
    print(f"    open over time: {'  '.join(cells)}")


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

def main() -> int:
    ap = argparse.ArgumentParser(description="Derive hiring velocity from the interval store.")
    ap.add_argument("--interval-dir", type=Path, default=INTERVAL_DIR)
    ap.add_argument("--employer-id", type=int, action="append", dest="employer_ids",
                    help="Limit to this employerId (repeatable)")
    ap.add_argument("--compatible", type=Path, default=None,
                    help="JSON list of normalized titles for the 'compatible' scope. Default: the "
                         "core+adjacent role tiers from ref/filter.json (the same titles the batch "
                         "hiring gate uses). --all-roles disables the filter (track everything).")
    ap.add_argument("--all-roles", action="store_true",
                    help="Don't filter the watchlist to my roles — report every posting category")
    ap.add_argument("--no-normalized", action="store_true",
                    help="Hide the per-category breakdown (company-wide only)")
    ap.add_argument("--json", action="store_true",
                    help="Emit structured analysis as JSON (dashboard-ready) instead of tables")
    args = ap.parse_args()

    stores = load_stores(args.interval_dir)
    run_dates = load_run_dates(args.interval_dir)
    if not stores:
        print(f"No interval data in {args.interval_dir}/. Run track.py first.", file=sys.stderr)
        return 1

    # 'compatible' = the roles I'd actually take. Default to the core+adjacent tiers from
    # ref/filter.json (same source as the batch hiring gate), so the watchlist tracks MY roles over
    # time, not every posting. An explicit --compatible file overrides; --all-roles turns it off.
    compatible = None
    if args.all_roles:
        compatible = None
    elif args.compatible and args.compatible.exists():
        compatible = set(json.loads(args.compatible.read_text()))
    else:
        import hiring
        compatible = set(hiring.ROLES["core"]) | set(hiring.ROLES["adjacent"])

    if args.employer_ids:
        stores = [s for s in stores if s["employerId"] in set(args.employer_ids)]

    analyses = [analyze(s, run_dates, compatible) for s in stores]

    if args.json:
        print(json.dumps({"runDates": run_dates, "companies": analyses}, indent=2, ensure_ascii=False))
        return 0

    if len(run_dates) < 2:
        print(f"Only {len(run_dates)} run(s) logged. Velocity needs ≥2 runs on different days to "
              f"show a trend — current run shows a single-point snapshot.\n")
    for a in analyses:
        print_company(a, show_normalized=not args.no_normalized)
    return 0


if __name__ == "__main__":
    sys.exit(main())
