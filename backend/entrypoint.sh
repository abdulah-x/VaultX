#!/bin/sh
# Container entrypoint for the API.
#
# Two jobs: bring the schema up to date, then start the server. Previously the
# image ran uvicorn directly and migrations were a manual step, so a deploy onto
# a fresh volume came up with no tables at all -- and because /health only ran
# SELECT 1, the container still reported healthy while every query failed.
set -e

cd /app

# Alembic's env.py resolves the app package relative to this path, the same way
# the API process does.
export PYTHONPATH="/app/app:${PYTHONPATH}"

# The image runs as an unprivileged user. A backup volume created by an older,
# root-running image is still owned by root, and the first backup would fail
# with a permission error long after startup. Say so now, with the fix.
backup_dir="${BACKUP_DIR:-/app/backups}"
if [ -d "$backup_dir" ] && [ ! -w "$backup_dir" ]; then
  echo "⚠ ${backup_dir} is not writable by uid $(id -u): database backups will fail." >&2
  echo "  Fix the ownership of the volume once, then restart:" >&2
  echo "    docker compose run --rm --no-deps --user root --entrypoint chown backend -R $(id -u):$(id -g) ${backup_dir}" >&2
fi

# Before anything else: not with published passwords on a public address.
python -m core.deployment

echo "→ Applying database migrations..."
# One retry loop rather than failing outright: compose already gates on
# postgres being healthy, but "accepting connections" and "ready for DDL" are
# not always the same instant, and a crash-looping container here is harder to
# diagnose than a few seconds of waiting.
attempts=0
until alembic upgrade head; do
  attempts=$((attempts + 1))
  if [ "$attempts" -ge 10 ]; then
    echo "✗ Migrations failed after ${attempts} attempts. Refusing to start." >&2
    exit 1
  fi
  echo "  migration attempt ${attempts} failed, retrying in 3s..."
  sleep 3
done
echo "✓ Migrations applied."

# RELOAD is opt-in and for local development only. uvicorn's reloader spawns a
# file watcher and restarts on any write under the working directory -- and
# compose bind-mounts ./backend to /app, so in production that means an
# unrelated file write drops in-flight requests.
if [ "${RELOAD:-false}" = "true" ]; then
  echo "→ Starting uvicorn with autoreload (development)."
  exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload --ws-max-size 65536
fi

# X-Forwarded-For is honoured only from the peers listed in FORWARDED_ALLOW_IPS.
# The API port is published directly, so trusting every peer ('*') would let any
# client pick the address its per-IP rate limits are counted against. Set it to
# the reverse proxy's address when there is one in front of the API.
#
# WEB_CONCURRENCY sets the number of worker processes (default 2). Before
# raising it: each worker has its own database pool, so the total has to stay
# under Postgres' max_connections (sizing rule in app/database/connection.py),
# and while Redis is down each worker counts rate limits by itself.
#
# uvicorn[standard] ships uvloop and httptools and picks both automatically
# (--loop auto / --http auto); no flag needed.
echo "→ Starting uvicorn with ${WEB_CONCURRENCY:-2} worker(s)."
exec uvicorn app.main:app \
  --host 0.0.0.0 \
  --port 8000 \
  --workers "${WEB_CONCURRENCY:-2}" \
  --ws-max-size 65536 \
  --proxy-headers \
  --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}"
