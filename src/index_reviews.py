#!/usr/bin/env python3
"""Builds var/reviews.db — a full-text search index over data/reviews/*.json.

Derived index, not source of truth: data/reviews/*.json stays authoritative,
this rebuilds from scratch every run (238 files, seconds of work) so there's
no incremental-invalidation logic to get wrong. Same trust model as
analyze.py's keyword_idf.json cache — disposable, gitignored, rebuild on demand.

Usage:
    uv run python src/index_reviews.py
"""

import json
import sqlite3
from pathlib import Path

DATA_DIR = Path("data") / "reviews"
DB_PATH = Path("var") / "caches" / "reviews.db"

SCHEMA = """
CREATE TABLE reviews (
  review_id     TEXT PRIMARY KEY,
  employer_id   TEXT NOT NULL,
  date          TEXT,
  rating        INTEGER,
  is_current    INTEGER,
  job_title     TEXT,
  summary       TEXT,
  pros          TEXT,
  cons          TEXT,
  advice        TEXT
);
CREATE INDEX idx_reviews_employer ON reviews(employer_id);

CREATE VIRTUAL TABLE reviews_fts USING fts5(
  summary, pros, cons, advice,
  content='reviews', content_rowid='rowid'
);
"""


def build(db_path: Path = DB_PATH) -> int:
    db_path.parent.mkdir(exist_ok=True)
    db_path.unlink(missing_ok=True)  # full rebuild every run
    con = sqlite3.connect(db_path)
    con.executescript(SCHEMA)

    n = 0
    for f in sorted(DATA_DIR.glob("employer-*.json")):
        doc = json.loads(f.read_text())
        employer_id = str((doc.get("company") or {}).get("employerId") or "")
        if not employer_id:
            continue
        for r in doc.get("reviews", []):
            rid = r.get("reviewId")
            if not rid:
                continue
            con.execute(
                "INSERT OR REPLACE INTO reviews "
                "(review_id, employer_id, date, rating, is_current, job_title, "
                " summary, pros, cons, advice) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    str(rid), employer_id, r.get("date"), r.get("ratingOverall"),
                    1 if r.get("isCurrentJob") else 0, r.get("jobTitle"),
                    r.get("summary"), r.get("pros"), r.get("cons"), r.get("advice"),
                ),
            )
            n += 1
    con.execute(
        "INSERT INTO reviews_fts(rowid, summary, pros, cons, advice) "
        "SELECT rowid, summary, pros, cons, advice FROM reviews"
    )
    con.commit()
    con.close()
    return n


if __name__ == "__main__":
    count = build()
    print(f"→ {DB_PATH} ({count} reviews indexed)")
