#!/usr/bin/env bash
# Start a throwaway PostgreSQL 17 in Docker for local development and tests.
#
#   scripts/dev_db.sh            start it (idempotent) and print the URLs to export
#   scripts/dev_db.sh stop       stop and remove it (the data goes with it)
#
# The app has no default database, so run this (or point AUTOSYS_DB_URL at your
# own PostgreSQL) before the CLI, the scheduler or the tests.
set -euo pipefail

NAME="${AUTOSYS_DEV_DB_NAME:-autosys-dev-pg}"
PORT="${AUTOSYS_DEV_DB_PORT:-55432}"
PASSWORD="${AUTOSYS_DEV_DB_PASSWORD:-autosys}"

if [ "${1:-}" = "stop" ]; then
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  echo "stopped $NAME"
  exit 0
fi

if ! docker ps --format '{{.Names}}' | grep -qx "$NAME"; then
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  docker run -d --name "$NAME" \
    -e POSTGRES_USER=autosys -e POSTGRES_PASSWORD="$PASSWORD" -e POSTGRES_DB=autosys \
    -p "127.0.0.1:${PORT}:5432" postgres:17 >/dev/null
fi

printf 'waiting for PostgreSQL'
for _ in $(seq 1 40); do
  if docker exec "$NAME" pg_isready -U autosys >/dev/null 2>&1; then
    echo " - ready"
    echo
    echo "export AUTOSYS_DB_URL=postgresql://autosys:${PASSWORD}@localhost:${PORT}/autosys"
    echo "export AUTOSYS_TEST_PG_URL=postgresql://autosys:${PASSWORD}@localhost:${PORT}/postgres"
    exit 0
  fi
  printf '.'
  sleep 1
done
echo
echo "PostgreSQL did not become ready" >&2
exit 1
