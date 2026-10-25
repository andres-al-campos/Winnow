#!/usr/bin/env python3
"""Fire-and-forget scraper for an explicit (eid, name) list.

`batch.py` scrapes the DISCOVERED pool (candidates.json) behind a hiring gate. This runner
scrapes exactly the companies handed to it — the list an MCP driver asked for by name — with
no gate and no candidate-pool dependency, then rescores the whole corpus once at the end.

It is meant to be launched DETACHED (start_new_session) and outlive the process that spawned
it, so an agent can kick off a large scrape and walk away. Progress lands in three places the
rest of the pipeline already understands:

  var/state/scrape_batch.json   — this batch's manifest + per-company outcome (the thing to read)
  var/state/batch_status.json   — the live phase status scripts/progress.sh renders (scope="scrape_only")
  var/logs/batch_progress.log   — winnow's shared heartbeat (tail -f to watch)

Every company writes to data/reviews/ the moment it completes, so a crash, ban, or kill loses
only the company in flight — re-running the same list resumes for free (scrape_one skips files
already on disk).

Usage (normally invoked by mcp_server.start_scrape, not by hand):
    uv run python src/scrape_batch.py --manifest var/state/scrape_batch.json
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import batch
import winnow

STATE = Path("var") / "state" / "scrape_batch.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write(manifest: Path, data: dict) -> None:
    data["updated"] = _now()
    manifest.write_text(json.dumps(data, indent=2))
    _mirror_companies(data)


def _mirror_companies(data: dict) -> None:
    """Copy this batch's per-company outcomes into its run ledger entry.

    The manifest holds exactly one batch and is overwritten by the next start_scrape, so the
    record of WHICH companies a run touched (and whether each scraped, came back too_thin, or
    failed) dies with it. The ledger keeps it per-run, which is the per-company log the dashboard
    Runs tab reads.
    """
    try:
        live = json.loads(winnow.STATUS_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return
    run_id = live.get("run_started")
    if not run_id:
        return
    path = winnow.RUNS_DIR / (run_id.replace(":", "").replace(" ", "-").replace("-", "") + ".json")
    if not path.exists():
        return
    try:
        run = json.loads(path.read_text())
        run["companies"] = data.get("companies", [])
        run["unresolved"] = data.get("unresolved", [])
        run["skipped_already_scraped"] = data.get("skipped_already_scraped", [])
        for k in ("pid", "started", "finished", "rescored", "rescore_error", "login_required"):
            if k in data:
                run[k] = data[k]
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(run, indent=2))
        tmp.replace(path)
    except (json.JSONDecodeError, OSError):
        pass


def run(manifest: Path) -> None:
    data = json.loads(manifest.read_text())
    companies = data["companies"]           # [{"name","eid","status"}]
    # Tag EVERY phase this process triggers — the scrape loop below, plus the hiring-check,
    # enrich and rescore inside the final batch.main(--rescore-only). Without it those
    # downstream phases write an untagged status and progress.sh reads a background batch as
    # a foreground pipeline run (stale discover/hiring-check ticks, wrong "scraped this run").
    winnow.set_run_scope("scrape_only")
    s = winnow.new_session()
    consec_403 = 0

    data["state"] = "running"
    data["started"] = _now()
    _write(manifest, data)

    # Mirror progress into batch_status.json (the file progress.sh watches), so `scripts/progress.sh
    # watch` renders a background MCP scrape exactly like a foreground batch.py run. batch.status
    # writes the "scraping" phase; winnow.collect fills page/collected/expected under it per page.
    # scope="scrape_only" tells progress.sh this batch has no discover/hiring-check upstream, so it
    # shows those two lines as n/a instead of ticks left over from a prior foreground run.
    total = len(companies)
    todo = [c for c in companies if c["status"] in ("pending", "network_error")]
    batch.status(state="starting", scope="scrape_only", new_run=True,
                 total=total, done=total - len(todo), scraped_this_run=0)
    scraped_this_run = 0

    for idx, c in enumerate(companies, 1):
        if c["status"] not in ("pending", "network_error"):
            continue                        # already done/thin on a prior run — skip, resume-safe
        eid, name = c["eid"], c["name"]
        batch.status(state="scraping", scope="scrape_only", company=name, i=idx, total=total,
                     scraped_this_run=scraped_this_run)
        try:
            if batch.find_scraped(eid) is not None:
                c["status"] = "scraped"
                consec_403 = 0
            else:
                batch.scrape_one(s, eid, name, retry=3)
                c["status"] = "scraped" if batch.find_scraped(eid) is not None else "failed"
                if c["status"] == "scraped":
                    scraped_this_run += 1
                consec_403 = 0
        except batch.SkippedThin as e:
            c["status"] = "too_thin"
            c["reviews"] = getattr(e, "count", None)
            consec_403 = 0
        except PermissionError:             # 403 that survived a re-bootstrap
            c["status"] = "blocked"
            consec_403 += 1
            if consec_403 >= 3:
                # IP-level block. Stop rather than harden a ban; the untouched companies
                # stay "pending" so a later re-run picks them up.
                data["state"] = "blocked_stopped"
                _write(manifest, data)
                batch.status(state="STOPPED_RATE_LIMIT", scope="scrape_only", total=total,
                             scraped_this_run=scraped_this_run)
                break
        except winnow.RateLimited:
            c["status"] = "blocked"
            data["state"] = "rate_limited_stopped"
            _write(manifest, data)
            batch.status(state="STOPPED_RATE_LIMIT", scope="scrape_only", total=total,
                         scraped_this_run=scraped_this_run)
            break
        except winnow.LoginRequired as e:   # auth wall — fatal, not retryable; must precede the broad catch
            c["status"] = "login_required"
            c["error"] = str(e)
            data["state"] = "login_required_stopped"
            data["login_required"] = ("Glassdoor now requires an Indeed/Glassdoor login to read "
                                      "reviews — the anonymous scrape path is closed. Retrying "
                                      "won't help; the scraper needs an authenticated session or "
                                      "a new endpoint.")
            _write(manifest, data)
            batch.status(state="STOPPED_LOGIN_REQUIRED", scope="scrape_only", total=total,
                         scraped_this_run=scraped_this_run)
            break
        except Exception as e:              # network drop, decode error — retryable, tag it as such
            c["status"] = "network_error"
            c["error"] = f"{type(e).__name__}: {str(e)[:120]}"
        _write(manifest, data)
        time.sleep(1)                       # winnow already paces per page; this is just a courtesy gap
    else:
        data["state"] = "done"
        batch.status(state="done", scope="scrape_only", total=total,
                     scraped_this_run=scraped_this_run)

    # Rescore the whole corpus so the freshly scraped companies get comparable, corpus-relative
    # scores. Runs even after a mid-batch break — whatever reached disk gets scored.
    try:
        batch.main(["--rescore-only", "--html", "--profile"])   # profile freshly-scraped cos (fails soft w/o key)
        data["rescored"] = True
    except Exception as e:
        data["rescored"] = False
        data["rescore_error"] = f"{type(e).__name__}: {str(e)[:120]}"
    if data.get("state") == "running":
        data["state"] = "done"
    data["finished"] = _now()
    _write(manifest, data)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Scrape an explicit (eid,name) list, then rescore.")
    ap.add_argument("--manifest", default=str(STATE),
                    help="Path to the batch manifest JSON (written by start_scrape).")
    args = ap.parse_args(argv)
    run(Path(args.manifest))


if __name__ == "__main__":
    main()
