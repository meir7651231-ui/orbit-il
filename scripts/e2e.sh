#!/bin/sh
# End-to-end journeys in a real browser, on a fresh demo database with mock providers.
#   sh scripts/e2e.sh [output-dir]        (needs the project venv and Node with Playwright)
# Each screen size gets its own database, because the journeys change it.
set -e
cd "$(dirname "$0")/.."
OUT="${1:-var/screenshots/e2e}"
PORT="${E2E_PORT:-8011}"
PY=.venv/bin/python
status=0
for size in desktop phone; do
  T="$(mktemp -d)"
  export PROVIDER_MODE=mock DATABASE_URL="sqlite:///$T/app.db" VAR_DIR="$T" FILES_DIR="$T/files"
  export AUTH_RATE_LIMIT_MAX=100000 AUTH_CODES_PER_PHONE_PER_HOUR=100000
  $PY -m alembic upgrade head >/dev/null 2>&1
  $PY scripts/seed_demo.py >/dev/null
  $PY scripts/seed_dashboard_demo.py >/dev/null
  $PY -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" >"$T/server.log" 2>&1 &
  server=$!
  for _ in 1 2 3 4 5 6 7 8 9 10; do curl -s -o /dev/null "http://127.0.0.1:$PORT/health" && break; sleep 1; done
  NODE_PATH="${NODE_PATH:-$(npm root -g)}" node scripts/e2e_journeys.cjs "http://127.0.0.1:$PORT" "$T/outbox.jsonl" "$OUT" "$size" || status=1
  kill "$server" 2>/dev/null || true
  wait "$server" 2>/dev/null || true
  if grep -q "Traceback" "$T/server.log"; then echo "SERVER ERRORS ($size):"; grep -A3 "Traceback" "$T/server.log" | head -40; status=1; fi
  rm -rf "$T"
done
exit $status
