#!/usr/bin/env python3
"""Static file server for winnow.html, plus /search and /triage endpoints.

Drop-in replacement for `python3 -m http.server` — serves the repo root exactly
the same way, but adds:
  GET  /search?eid=<employer_id>&q=<query>   FTS5 review search (var/reviews.db)
  GET  /triage                               full {eid: {liked, disliked,
                                               visited_site, visited_detail}} map
                                               (var/triage.db)
  POST /triage  {eid, field, value}          upsert one triage field

Usage:
    uv run python src/serve.py [port]
"""

import json
import sqlite3
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

DB_PATH = Path("var") / "caches" / "reviews.db"
TRIAGE_DB_PATH = Path("var") / "caches" / "triage.db"
TRIAGE_FIELDS = {"liked", "disliked", "visited_site", "visited_detail"}

TRIAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS triage (
  employer_id     TEXT PRIMARY KEY,
  liked           INTEGER NOT NULL DEFAULT 0,
  disliked        INTEGER NOT NULL DEFAULT 0,
  visited_site    INTEGER NOT NULL DEFAULT 0,
  visited_detail  INTEGER NOT NULL DEFAULT 0
);
"""


def _ensure_schema(con: sqlite3.Connection) -> None:
    con.executescript(TRIAGE_SCHEMA)
    # CREATE TABLE IF NOT EXISTS is a no-op against a pre-existing table from an older
    # schema version — patch in columns added/renamed since so old DBs keep working.
    cols = {row[1] for row in con.execute("PRAGMA table_info(triage)")}
    if "starred" in cols and "liked" not in cols:
        con.execute("ALTER TABLE triage RENAME COLUMN starred TO liked")
        cols.discard("starred")
        cols.add("liked")
    if "disliked" not in cols:
        con.execute("ALTER TABLE triage ADD COLUMN disliked INTEGER NOT NULL DEFAULT 0")


def triage_all() -> dict:
    """Full triage map for every company that has any non-default field set."""
    TRIAGE_DB_PATH.parent.mkdir(exist_ok=True)
    con = sqlite3.connect(TRIAGE_DB_PATH)
    try:
        _ensure_schema(con)
        cur = con.execute("SELECT employer_id, liked, disliked, visited_site, visited_detail FROM triage")
        return {
            eid: {"liked": bool(li), "disliked": bool(d), "visited_site": bool(vs), "visited_detail": bool(vd)}
            for eid, li, d, vs, vd in cur.fetchall()
        }
    finally:
        con.close()


def triage_set(employer_id: str, field: str, value: bool) -> None:
    if field not in TRIAGE_FIELDS:
        raise ValueError(f"unknown triage field: {field}")
    TRIAGE_DB_PATH.parent.mkdir(exist_ok=True)
    con = sqlite3.connect(TRIAGE_DB_PATH)
    try:
        _ensure_schema(con)
        con.execute(
            f"INSERT INTO triage (employer_id, {field}) VALUES (?, ?) "
            f"ON CONFLICT(employer_id) DO UPDATE SET {field}=excluded.{field}",
            (employer_id, int(bool(value))),
        )
        con.commit()
    finally:
        con.close()


def search(employer_id: str, query: str) -> list[str]:
    """Return matching review_ids for one company's FTS query, or [] if the
    index is missing/query is empty — callers fall back to no-op filtering."""
    if not query.strip() or not DB_PATH.exists():
        return []
    con = sqlite3.connect(DB_PATH)
    try:
        # FTS5 default column-query syntax already ANDs whitespace-separated terms.
        cur = con.execute(
            "SELECT r.review_id FROM reviews_fts f JOIN reviews r ON r.rowid = f.rowid "
            "WHERE r.employer_id = ? AND reviews_fts MATCH ?",
            (employer_id, query),
        )
        return [row[0] for row in cur.fetchall()]
    except sqlite3.OperationalError:
        return []  # malformed FTS query syntax (e.g. a bare quote) — no matches, not a crash
    finally:
        con.close()


def temporal_data(employer_id: str) -> dict | None:
    """Load temporal analysis data from the score cache on demand.
    Returns None if cache missing or temporal data not present."""
    import json
    from pathlib import Path
    cache_path = Path("var") / "caches" / "score_cache.json"
    if not cache_path.exists():
        return None
    try:
        with open(cache_path) as f:
            cache = json.load(f)
        entry = cache.get(str(employer_id))
        if not entry or not entry.get("analysis"):
            return None
        analysis = entry["analysis"]
        return analysis.get("temporal")
    except Exception:
        return None



def load_runs(limit: int = 50) -> list:
    """The run ledger, newest first — what the dashboard's Runs tab renders.

    One file per run under var/state/runs/. A run in flight is being written while this reads it;
    the writer swaps it in atomically, so a torn read isn't possible, but a file can vanish
    between listing and opening — skip those rather than 500 on a live batch.
    """
    d = Path("var") / "state" / "runs"
    if not d.is_dir():
        return []
    out = []
    for f in sorted(d.glob("*.json"), reverse=True)[:limit]:
        try:
            out.append(json.loads(f.read_text()))
        except (json.JSONDecodeError, OSError):
            continue
    return out

class Handler(SimpleHTTPRequestHandler):
    def _send_json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            # Root is the dashboard, not the repo directory listing SimpleHTTPRequestHandler
            # would otherwise render (repo root has winnow.html, not index.html).
            self.send_response(302)
            self.send_header("Location", "/winnow.html")
            self.end_headers()
            return
        if parsed.path == "/search":
            qs = parse_qs(parsed.query)
            eid = (qs.get("eid") or [""])[0]
            q = (qs.get("q") or [""])[0]
            self._send_json({"reviewIds": search(eid, q)})
            return
        if parsed.path == "/triage":
            self._send_json(triage_all())
            return
        if parsed.path == "/runs.json":
            self._send_json(load_runs())
            return
        if parsed.path == "/temporal":
            qs = parse_qs(parsed.query)
            eid = (qs.get("eid") or [""])[0]
            data = temporal_data(eid)
            if data is None:
                self._send_json({"error": "not found"}, status=404)
            else:
                self._send_json(data)
            return
        super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/triage":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                data = json.loads(self.rfile.read(length) or b"{}")
                triage_set(str(data["eid"]), data["field"], data["value"])
            except (ValueError, KeyError, json.JSONDecodeError) as e:
                self._send_json({"error": str(e)}, status=400)
                return
            self._send_json({"ok": True})
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, fmt, *args):
        pass  # dashboard.sh backgrounds this process; keep stdout quiet


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    ThreadingHTTPServer(("localhost", port), Handler).serve_forever()
