#!/usr/bin/env python3
"""
Generate the launchd plist for the daily tracker, with this machine's real paths filled in.

Resolves `uv` and the repo root at runtime (no hardcoded paths in the committed template), writes
launchd/com.winnow.track.plist (gitignored), and prints the two-line load command. Re-run after
moving the repo. Does NOT load the agent itself — it prints the command so you stay in control.

    uv run python install_schedule.py
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TEMPLATE = REPO / "launchd" / "com.winnow.track.plist.example"
OUT = REPO / "launchd" / "com.winnow.track.plist"


def resolve_uv() -> str:
    """uv on PATH, else the usual install locations. launchd doesn't inherit your shell PATH,
    so the plist needs uv's absolute path."""
    found = shutil.which("uv")
    if found:
        return found
    for cand in (Path.home() / ".local/bin/uv", Path("/opt/homebrew/bin/uv"), Path("/usr/local/bin/uv")):
        if cand.exists():
            return str(cand)
    print("uv not found. Install it (https://github.com/astral-sh/uv) or edit __UV_PATH__ "
          "in the generated plist by hand.", file=sys.stderr)
    sys.exit(1)


def main() -> int:
    if not TEMPLATE.exists():
        print(f"Missing template {TEMPLATE}", file=sys.stderr)
        return 1
    plist = (TEMPLATE.read_text()
             .replace("__UV_PATH__", resolve_uv())
             .replace("__WINNOW_REPO_PATH__", str(REPO)))
    OUT.write_text(plist)
    print(f"Wrote {OUT.name} (daily 09:00). Load it with:\n")
    print(f"    cp {OUT} ~/Library/LaunchAgents/")
    print(f"    launchctl load ~/Library/LaunchAgents/{OUT.name}\n")
    print(f"Disable later: launchctl unload ~/Library/LaunchAgents/{OUT.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
