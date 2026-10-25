#!/usr/bin/env bash
# Serve winnow.html over local HTTP and open it — the dashboard's review browser
# fetches data/reviews/*.json on demand, which browsers block over file://.
# Also answers /search for the reviews widget's search bar (src/serve.py, FTS5
# over var/reviews.db — run `uv run python src/index_reviews.py` to build it).
#
#   scripts/dashboard.sh             # start the server (if not already running) and open it
#   scripts/dashboard.sh stop        # kill the server

cd "$(dirname "$0")/.." || exit 1   # run from the repo root regardless of CWD

PORT=8765
PIDFILE=var/state/dashboard.pid
URL="http://localhost:$PORT/winnow.html"

mkdir -p var

if [ "$1" = "stop" ]; then
  if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    kill "$(cat "$PIDFILE")"
    rm -f "$PIDFILE"
    echo "stopped"
  else
    echo "not running"
  fi
  exit 0
fi

if [ ! -f winnow.html ]; then
  echo "winnow.html not found — run 'uv run python src/batch.py --rescore-only --html' first" >&2
  exit 1
fi

if curl -sf -o /dev/null "$URL" 2>/dev/null; then
  echo "server already running on :$PORT"
elif [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  echo "server already running on :$PORT"
else
  uv run python3 src/serve.py "$PORT" >/dev/null 2>&1 &
  echo $! > "$PIDFILE"
  sleep 0.3
  if ! kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    echo "couldn't start server on :$PORT — something else may already be using it." >&2
    echo "free the port, or edit PORT in dashboard.sh, then try again." >&2
    rm -f "$PIDFILE"
    exit 1
  fi
  echo "started server on :$PORT"
fi

if command -v open >/dev/null 2>&1; then
  open "$URL"
elif command -v xdg-open >/dev/null 2>&1; then
  xdg-open "$URL"
else
  echo "open this URL manually: $URL"
fi
