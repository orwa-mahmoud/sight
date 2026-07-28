#!/bin/sh
# Create the least-privilege runtime role on a fresh database.
#
# Postgres runs everything in /docker-entrypoint-initdb.d once, when the data
# directory is empty — before the app boots and before migrations run. Only the
# ROLE is created here; the migration that adds FORCE ROW LEVEL SECURITY grants
# it privileges, because the tables do not exist yet at this point.
#
# The role is NOSUPERUSER + NOBYPASSRLS and never owns a table, so the RLS
# policies actually apply to it — that is the whole point.
set -eu

APP_DB_ROLE="${APP_DB_ROLE:-sight_app}"

if [ -z "${APP_DB_PASSWORD:-}" ]; then
  echo "postgres-init: APP_DB_PASSWORD is unset — skipping creation of '${APP_DB_ROLE}'." >&2
  echo "postgres-init: the app would then connect as the superuser, and RLS enforces nothing." >&2
  exit 0
fi

psql() { command psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" "$@"; }

# Double any single quote so the literal is safe to embed. psql does NOT expand
# its own :variables inside dollar-quoted blocks, so no DO $$ ... $$ here.
escaped_password=$(printf '%s' "$APP_DB_PASSWORD" | sed "s/'/''/g")
attrs="LOGIN PASSWORD '${escaped_password}' NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"

if [ "$(psql -tAc "SELECT 1 FROM pg_roles WHERE rolname = '${APP_DB_ROLE}'")" = "1" ]; then
  psql -c "ALTER ROLE \"${APP_DB_ROLE}\" ${attrs}"
else
  psql -c "CREATE ROLE \"${APP_DB_ROLE}\" ${attrs}"
fi

psql -c "GRANT CONNECT ON DATABASE \"${POSTGRES_DB}\" TO \"${APP_DB_ROLE}\""

echo "postgres-init: role '${APP_DB_ROLE}' ready (NOSUPERUSER, NOBYPASSRLS, owns nothing)."
