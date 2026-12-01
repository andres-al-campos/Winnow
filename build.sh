#!/usr/bin/env bash
# build.sh - Run the Winnow dashboard, or check the code.
#
#   ./build.sh                 Serve winnow.html on localhost:8765 and open it
#   ./build.sh stop            Stop the dashboard server
#   ./build.sh check           Run the tests (scoring core, no network)
#   ./build.sh check --drives  The same: Winnow has no drives yet
#
# The dashboard goes through src/serve.py rather than file:// because its review browser
# fetches data/reviews/*.json on demand, which browsers block over file://. serve.py also
# answers /search for the reviews search bar (FTS5 over var/reviews.db, built by
# `uv run python src/index_reviews.py`).

cd "$(dirname "$0")" || exit 1
# The pre-commit hook stamps the docs a commit changes (dev/hooks/stamp-docs.mjs).
git config core.hooksPath dev/hooks 2>/dev/null

PORT=8765
PIDFILE=var/state/dashboard.pid
URL="http://localhost:$PORT/winnow.html"

# The pidfile outlives a reboot, and macOS reuses pids, so only trust it while that pid is serve.py.
server_running() {
  [ -f "$PIDFILE" ] && ps -p "$(cat "$PIDFILE")" -o command= 2>/dev/null | grep -q 'src/serve.py'
}

case "${1:-}" in
  "") ;;
  stop)
    if server_running; then
      kill "$(cat "$PIDFILE")"
      rm -f "$PIDFILE"
      echo "stopped"
    else
      echo "not running"
    fi
    exit 0
    ;;
  check)
    case "${2:-}" in
      ""|--drives) ;;
      *) echo "error: check takes only --drives. Use ./build.sh check, or ./build.sh check --drives."; exit 1 ;;
    esac
    if uv run pytest -q; then
      echo "✅ All checks pass."
      exit 0
    fi
    echo "❌ A test failed. pytest's output above names it and the assertion that broke."
    exit 1
    ;;
  *)
    echo "error: unknown command \"$1\". Use ./build.sh, ./build.sh stop, or ./build.sh check."
    exit 1
    ;;
esac

mkdir -p var/state

if [ ! -f winnow.html ]; then
  echo "winnow.html not found. Build it from the scraped reviews with:" >&2
  echo "  uv run python src/batch.py --rescore-only --html" >&2
  echo "then run ./build.sh again." >&2
  exit 1
fi

if curl -sf -o /dev/null "$URL" 2>/dev/null; then
  echo "server already running on :$PORT"
elif server_running; then
  echo "server already running on :$PORT"
else
  uv run python3 src/serve.py "$PORT" >/dev/null 2>&1 &
  echo $! > "$PIDFILE"
  sleep 0.3
  if ! kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    echo "couldn't start the server on :$PORT, so something else is probably using the port." >&2
    echo "Free it (lsof -i :$PORT shows what holds it), or change PORT in build.sh, then run ./build.sh again." >&2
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
  echo "open this URL: $URL"
fi
