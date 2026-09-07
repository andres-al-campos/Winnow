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
import subprocess
import sys
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

import winnow  # noqa: E402  (path set above)

DB_PATH = Path("var") / "caches" / "reviews.db"
TRIAGE_DB_PATH = Path("var") / "caches" / "triage.db"
TRIAGE_FIELDS = {"liked", "disliked", "visited_site", "visited_detail"}

ROOT = Path(__file__).resolve().parent.parent   # for the detached launch; don't inherit CWD
DASH_SPEC = Path("var") / "state" / "dashboard_batch.json"

# The batch.py flags the dashboard may set. A whitelist because these values become an argv:
# iterating it (rather than the request body) means an unknown key is dropped, not passed through.
# --coverage is excluded (a report that would hold the launch lock to print text) and --sort too
# (a free-form string where a whitelist buys nothing). --html is always appended.
BATCH_FLAGS = {
    "rescore_only":   {"flag": "--rescore-only",   "kind": "flag"},
    "limit":          {"flag": "--limit",          "kind": "int", "lo": 1,  "hi": 2000},
    "retry":          {"flag": "--retry",          "kind": "int", "lo": 0,  "hi": 10},
    "thin_floor":     {"flag": "--thin-floor",     "kind": "int", "lo": 20, "hi": 1000},
    "no_enrich":      {"flag": "--no-enrich",      "kind": "flag"},
    "no_hiring":      {"flag": "--no-hiring",      "kind": "flag"},
    "no_hiring_gate": {"flag": "--no-hiring-gate", "kind": "flag"},
    "profile":        {"flag": "--profile",        "kind": "flag"},
    "profile_top":    {"flag": "--profile-top",    "kind": "flag"},
}

# Under --rescore-only, batch.main returns before the scrape path reads any of these, so a value
# set here would silently do nothing. The UI greys them out; the server drops them, so the argv
# recorded in the run ledger says what actually ran.
RESCORE_IGNORES = ("limit", "retry", "thin_floor", "no_hiring_gate", "no_hiring")


def build_batch_argv(opts: dict) -> list[str]:
    """Turn the panel's form values into a batch.py argv. Raises ValueError on a bad value."""
    rescore = bool(opts.get("rescore_only"))
    argv = []
    for key, spec in BATCH_FLAGS.items():
        if rescore and key in RESCORE_IGNORES:
            continue
        v = opts.get(key)
        if spec["kind"] == "flag":
            if v:
                argv.append(spec["flag"])
            continue
        if v in (None, "", False):
            continue
        n = int(v)                              # ValueError -> 400
        if not (spec["lo"] <= n <= spec["hi"]):
            raise ValueError(f"{key} must be between {spec['lo']} and {spec['hi']}")
        argv += [spec["flag"], str(n)]
    if "--html" not in argv:
        argv.append("--html")                   # a run that doesn't refresh the dashboard is a trap
    return argv


def launch_batch(opts: dict) -> dict:
    """Claim the lock and start a detached batch. Returns a dict; 'error' means it didn't start."""
    argv = build_batch_argv(opts)               # before the lock, so a bad request doesn't hold it

    held = winnow.lock_holder()
    if held:
        return {"error": "A batch is already running.", "holder": held, "status": 409}
    # The MCP server's scrape manifest is a second, older launcher that predates the lock.
    try:
        man = json.loads((Path("var") / "state" / "scrape_batch.json").read_text())
        if man.get("state") == "running" and winnow.pid_alive(man.get("pid")):
            return {"error": "An MCP scrape batch is already running.",
                    "holder": {"source": "mcp",
                               "started": man.get("started") or man.get("created")},
                    "status": 409}
    except (json.JSONDecodeError, OSError):
        pass

    if not winnow.acquire_lock({"state": "starting", "source": "dashboard",
                                "created": time.strftime("%Y-%m-%d %H:%M:%S")}):
        return {"error": "A batch is already running.", "status": 409}

    try:
        DASH_SPEC.parent.mkdir(parents=True, exist_ok=True)
        DASH_SPEC.write_text(json.dumps(
            {"state": "starting", "argv": argv,
             "created": time.strftime("%Y-%m-%d %H:%M:%S")}, indent=2))
        logf = open(ROOT / "var" / "logs" / "dashboard_batch.out", "a")
        proc = subprocess.Popen(
            ["uv", "run", "python", str(ROOT / "src" / "run_batch.py"),
             "--spec", str(DASH_SPEC)],
            cwd=str(ROOT), stdout=logf, stderr=logf,
            start_new_session=True,             # outlive this request
        )
    except OSError as e:
        winnow.release_lock()                   # nothing started; don't leave the lock held
        return {"error": f"Couldn't start the batch: {e}", "status": 500}

    winnow.update_lock(pid=proc.pid)            # closes the pid-less window in lock_holder()
    return {"ok": True, "pid": proc.pid, "argv": argv,
            "cmd": "batch.py " + " ".join(argv)}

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

    def _same_origin(self) -> bool:
        """Reject cross-site POSTs.

        The server binds loopback with no auth, which was fine while the only write flipped a
        triage boolean. /batch spends the Glassdoor rate limit and OpenRouter credits, so any page
        the user happens to visit must not be able to start one. Requests with neither header
        (curl, scripts) pass — keeping the endpoints scriptable; browsers always send Sec-Fetch-Site.
        """
        origin = self.headers.get("Origin")
        if origin is not None:
            host = self.headers.get("Host") or ""
            return origin in (f"http://{host}", f"https://{host}")
        return self.headers.get("Sec-Fetch-Site") in (None, "same-origin")

    def _json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > 64_000:                      # a form payload; nothing legitimate is larger
            raise ValueError("request body too large")
        return json.loads(self.rfile.read(length) or b"{}")

    def do_POST(self):
        parsed = urlparse(self.path)
        if not self._same_origin():
            self._send_json({"error": "cross-origin POST refused"}, status=403)
            return
        if parsed.path == "/batch":
            try:
                opts = self._json_body()
                res = launch_batch(opts if isinstance(opts, dict) else {})
            except (ValueError, json.JSONDecodeError) as e:
                self._send_json({"error": str(e)}, status=400)
                return
            self._send_json(res, status=res.pop("status", 200) if "error" in res else 200)
            return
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
