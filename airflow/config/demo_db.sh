#!/usr/bin/env bash
# Executed inside the running production PostgreSQL container as its local admin.
set -euo pipefail

: "${POSTGRES_USER:?missing PostgreSQL admin role}"
: "${POSTGRES_DB:?missing production database name}"
[[ "$POSTGRES_DB" != learnguard_demo ]] || { echo "learnguard_demo is reserved for the demo." >&2; exit 1; }
psql_cmd=(psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER")
owner="$("${psql_cmd[@]}" -d postgres -Atc \
  "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = 'learnguard_demo'")"
if [[ -n "$owner" && "$owner" != lg_demo_ml_writer ]]; then
  echo "Unexpected owner for learnguard_demo. Refusing to modify it." >&2
  exit 1
fi

case "${1:-}" in
  init)
    : "${LG_DEMO_ML_WRITER_PASSWORD:?missing demo writer password}"
    "${psql_cmd[@]}" -d postgres <<'SQL'
\getenv demo_pw LG_DEMO_ML_WRITER_PASSWORD
SELECT 'CREATE ROLE lg_demo_ml_writer'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'lg_demo_ml_writer') \gexec
ALTER ROLE lg_demo_ml_writer LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'demo_pw';
SELECT 'CREATE DATABASE learnguard_demo OWNER lg_demo_ml_writer'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'learnguard_demo') \gexec
REVOKE ALL ON DATABASE learnguard_demo FROM PUBLIC;
SQL
    # The database owner has USAGE and CREATE on PostgreSQL 16's public schema
    # via pg_database_owner. PredictionStore creates its own table and indexes.
    ;;
  reset)
    "${psql_cmd[@]}" -d postgres -c 'DROP DATABASE IF EXISTS learnguard_demo'
    ;;
  *) exit 2 ;;
esac
