#!/usr/bin/env bash
# Run the backend test suite in a one-off container, against its own database.
#
#   bash backend/run_tests.sh                    # the default (fast) suite
#   bash backend/run_tests.sh -m slow            # only the slow tests
#   bash backend/run_tests.sh -m "slow or not slow"
#   bash backend/run_tests.sh tests/test_auth.py -k refresh -x
#
# Everything after the script name is passed to pytest.
#
# Needs the compose stack's Postgres and Redis to be up (`docker compose up -d
# postgres redis`). Nothing else is touched:
#
#   * a database named vaultx_test is created on that Postgres server for the
#     run and dropped afterwards (the migration tests create and drop a few
#     more, named vaultx_test_scratch_*, and the backup tests
#     vaultx_test_restored_* / vaultx_test_before_restore_*);
#   * Redis DB 15 is used and flushed, never DB 0;
#   * the container is started with --no-deps, so compose does not recreate or
#     restart any service, and is removed when the run ends.
#
# Override the names with VAULTX_TEST_DB / VAULTX_TEST_REDIS_DB if they clash.
# Two runs at the same time each need their own database, Redis DB and
# container name:
#
#   VAULTX_TEST_DB=vaultx_test_b VAULTX_TEST_REDIS_DB=14 \
#     VAULTX_TEST_CONTAINER=vaultx-tests-b bash backend/run_tests.sh
set -euo pipefail

TEST_DB="${VAULTX_TEST_DB:-vaultx_test}"
TEST_REDIS_DB="${VAULTX_TEST_REDIS_DB:-15}"
CONTAINER="${VAULTX_TEST_CONTAINER:-vaultx-tests-run}"

case "$CONTAINER" in
  vaultx-tests-*) ;;
  *) echo "VAULTX_TEST_CONTAINER must start with 'vaultx-tests-' (got '$CONTAINER')" >&2; exit 2 ;;
esac
case "$CONTAINER" in
  *[!a-z0-9-]*) echo "VAULTX_TEST_CONTAINER may only contain a-z, 0-9 and -" >&2; exit 2 ;;
esac

case "$TEST_DB" in
  *test*) ;;
  *) echo "VAULTX_TEST_DB must contain 'test' (got '$TEST_DB')" >&2; exit 2 ;;
esac
case "$TEST_DB" in
  *[!a-z0-9_]*) echo "VAULTX_TEST_DB may only contain a-z, 0-9 and _" >&2; exit 2 ;;
esac
case "$TEST_REDIS_DB" in
  ''|*[!0-9]*|0) echo "VAULTX_TEST_REDIS_DB must be a Redis DB index other than 0" >&2; exit 2 ;;
esac

# ── Host side: start the container and run this same script inside it ───────
if [ "${1:-}" != "--in-container" ]; then
  cd "$(dirname "$0")/.."
  if docker ps -a --format '{{.Names}}' | grep -qx "$CONTAINER"; then
    echo "A container named $CONTAINER already exists (another test run?)." >&2
    echo "If it is a leftover: docker rm -f $CONTAINER" >&2
    exit 2
  fi
  # Git Bash would otherwise rewrite the Linux paths below into Windows ones.
  export MSYS_NO_PATHCONV=1
  exec docker compose run --rm --no-deps -T --name "$CONTAINER" \
    -e PYTHONDONTWRITEBYTECODE=1 \
    -e VAULTX_TEST_DB="$TEST_DB" -e VAULTX_TEST_REDIS_DB="$TEST_REDIS_DB" \
    --entrypoint bash backend /app/run_tests.sh --in-container "$@"
fi
shift

# ── Container side ──────────────────────────────────────────────────────────
cd /app
: "${DATABASE_URL:?DATABASE_URL is not set in the container}"
: "${REDIS_URL:?REDIS_URL is not set in the container}"

# Same server and credentials as the application, different database / DB index.
SERVER_URL="${DATABASE_URL%/*}"
ADMIN_URL="$SERVER_URL/postgres"
if [ "${DATABASE_URL##*/}" = "$TEST_DB" ]; then
  echo "The test database must not be the application's own ($TEST_DB)" >&2
  exit 2
fi
export TEST_DATABASE_URL="$SERVER_URL/$TEST_DB"
export TEST_REDIS_URL="${REDIS_URL%/*}/$TEST_REDIS_DB"
# From here on nothing in this container can see the application's own URLs.
export DATABASE_URL="$TEST_DATABASE_URL"
export REDIS_URL="$TEST_REDIS_URL"

# The image may or may not carry the test tools (requirements-dev.txt).
if ! python -c "import pytest, httpx" >/dev/null 2>&1; then
  echo "→ Installing test requirements..."
  pip install --quiet --disable-pip-version-check --root-user-action=ignore -r requirements-dev.txt
fi

psql_admin() { psql "$ADMIN_URL" -v ON_ERROR_STOP=1 -qAt "$@"; }

drop_test_databases() {
  local name
  for name in $(psql_admin -c "SELECT datname FROM pg_database WHERE datname = '$TEST_DB' OR datname LIKE '${TEST_DB}\\_scratch\\_%' OR datname LIKE '${TEST_DB}\\_restored\\_%' OR datname LIKE '${TEST_DB}\\_before\\_restore\\_%'"); do
    psql_admin -c "DROP DATABASE IF EXISTS \"$name\" WITH (FORCE)"
  done
}

cleanup() {
  status=$?
  trap - EXIT
  drop_test_databases || echo "warning: could not drop the test database(s)" >&2
  python - <<'PY' || echo "warning: could not flush the test Redis DB" >&2
import os, redis
client = redis.from_url(os.environ["TEST_REDIS_URL"], socket_timeout=5)
assert client.connection_pool.connection_kwargs.get("db") != 0
client.flushdb()
PY
  exit "$status"
}
trap cleanup EXIT

drop_test_databases
psql_admin -c "CREATE DATABASE \"$TEST_DB\""

python -m pytest "$@"
