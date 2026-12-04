#!/bin/sh
# How the service starts in production (Dockerfile CMD, `make run-prod`).
#
#   1. database migrations (Alembic), so a new version never runs on an old schema;
#   2. ONE uvicorn process. One, on purpose: the scheduled jobs (SCHEDULER_ENABLED=true) and the
#      login rate limiter live inside the process. Do not add --workers and do not scale the
#      service to more than one instance (render.yaml: numInstances 1). If a second process is
#      started by mistake, it will not start a second scheduler (app/core/scheduler.py holds a lock).
#   3. --proxy-headers: behind the host's proxy the client address and https come from
#      X-Forwarded-*; without it every visitor shares one rate limit and the consent log holds the
#      proxy's address. FORWARDED_ALLOW_IPS defaults to "*" because on Render the container is
#      reachable only through Render's proxy; on any other host set it to the proxy's address.
set -eu
cd "$(dirname "$0")/.."
PY="${PYTHON:-python}"
[ -x .venv/bin/python ] && PY=.venv/bin/python

"$PY" -m alembic upgrade head
exec "$PY" -m uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --workers 1 \
    --proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-*}" --no-server-header
