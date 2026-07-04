#!/usr/bin/env python3
"""Static file server for winnow.html, plus a /search endpoint over var/reviews.db.

Drop-in replacement for `python3 -m http.server` — serves the repo root exactly
the same way, but adds GET /search?eid=<employer_id>&q=<query> for the reviews
widget's search bar (real FTS5 matching, not a JS substring check).

Usage:
    uv run python src/serve.py [port]
"""

import json
import sqlite3
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

DB_PATH = Path("var") / "reviews.db"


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


class Handler(SimpleHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/search":
            qs = parse_qs(parsed.query)
            eid = (qs.get("eid") or [""])[0]
            q = (qs.get("q") or [""])[0]
            ids = search(eid, q)
            body = json.dumps({"reviewIds": ids}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def log_message(self, fmt, *args):
        pass  # dashboard.sh backgrounds this process; keep stdout quiet


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    ThreadingHTTPServer(("localhost", port), Handler).serve_forever()
