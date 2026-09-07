#!/usr/bin/env python3
"""Fire-and-forget runner for a batch launched from the dashboard.

`batch.py` is the pipeline; this is a thin wrapper that runs it detached and leaves a trail. It
exists so a browser-launched run has somewhere to record three things `batch.main()` has no place
for: the flags it was given, a FAILED marker when it raises, and the release of the shared batch
lock however it exits.

`scrape_batch.py` is the sibling for an explicit (eid, name) list from the MCP server. That one
walks a caller-supplied list with no hiring gate; this one hands argv to the normal pipeline, which
walks candidates.json behind the gate. They stay separate because merging them is two disjoint
loops behind a mode flag.

Launched detached by serve.py's POST /batch, never by hand:
    uv run python src/run_batch.py --spec var/state/dashboard_batch.json
"""
from __future__ import annotations

import argparse
import json
import traceback
from datetime import datetime, timezone
from pathlib import Path

import batch
import winnow

SPEC = Path("var") / "state" / "dashboard_batch.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run(spec_path: Path) -> int:
    spec = json.loads(spec_path.read_text())
    argv = list(spec.get("argv") or [])

    # Tag every phase this process triggers. "dashboard" is its own scope, not scrape_only —
    # that one means "no discover/hiring-check upstream", and this run does hiring-check.
    # progress.sh branches on scrape_only vs else, so this correctly reads as a pipeline run.
    winnow.set_run_scope("dashboard")
    # First status write, which is also what creates the run's ledger entry. Do it before
    # batch.main() so a run that dies during startup still leaves a row explaining what it was.
    winnow.report_status("launch", state="starting", new_run=True, argv=" ".join(argv))

    spec["state"] = "running"
    spec["started"] = _now()
    spec_path.write_text(json.dumps(spec, indent=2))

    rc = 0
    try:
        batch.main(argv)
        spec["state"] = "done"
    except SystemExit as e:                  # argparse rejected the argv, or batch called sys.exit
        rc = int(e.code or 0)
        spec["state"] = "done" if rc == 0 else "failed"
        spec["error"] = f"exit {rc}"
        if rc:
            winnow.report_status("launch", state="FAILED", error=f"exit {rc}")
    except Exception as e:
        rc = 1
        spec["state"] = "failed"
        spec["error"] = f"{type(e).__name__}: {str(e)[:200]}"
        spec["traceback"] = traceback.format_exc()[-2000:]
        winnow.report_status("launch", state="FAILED", error=spec["error"])
    finally:
        spec["finished"] = _now()
        try:
            spec_path.write_text(json.dumps(spec, indent=2))
        except OSError:
            pass
        # Always, however we got here — a lock held by a dead batch blocks every later launch
        # until it ages out.
        winnow.release_lock()
    return rc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Run batch.py detached, for a dashboard launch.")
    ap.add_argument("--spec", default=str(SPEC),
                    help="Path to the launch spec JSON (written by serve.py).")
    args = ap.parse_args(argv)
    return run(Path(args.spec))


if __name__ == "__main__":
    raise SystemExit(main())
