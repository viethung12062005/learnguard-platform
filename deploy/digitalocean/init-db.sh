#!/usr/bin/env bash
# =============================================================================
# LearnGuard — Idempotent PostgreSQL Initialization & Least-Privilege Roles
#
# Executed automatically by postgres:16-alpine inside `/docker-entrypoint-initdb.d/`
# on initial volume creation, OR invoked manually via `docker compose exec postgres`
# during deployments to guarantee ml_predictions schema and role permissions stay
# synchronized without colliding with `db-migrate` (`alembic upgrade head`).
#
# Ownership boundaries:
#   - `lg_ml_writer`: owns `public.ml_predictions` (CRUD). Column-level SELECT on llm_calls, briefs and
#                     decisions for the LLM scorecard; no other access to backend tables/sequences.
#   - `lg_api`      : SELECT on `public.ml_predictions` plus UPDATE of its scoring columns (rescore);
#                     SELECT only on `public.ml_risk_trajectory`; CRUD on backend tables & sequences
#                     (including future tables created by `alembic upgrade head` via DEFAULT PRIVILEGES).
# =============================================================================
set -euo pipefail

log() {
  echo "[init-db] $(date -u +"%Y-%m-%dT%H:%M:%SZ") - $*"
}

DB_USER="${POSTGRES_USER:-lgadmin}"
DB_NAME="${POSTGRES_DB:-learnguard}"
API_PW="${LG_API_PASSWORD:-}"
ML_PW="${LG_ML_WRITER_PASSWORD:-}"

if [[ -z "${API_PW}" || -z "${ML_PW}" ]]; then
  log "ERROR: LG_API_PASSWORD and LG_ML_WRITER_PASSWORD must be set in environment."
  exit 1
fi

PSQL=("psql" "-v" "ON_ERROR_STOP=1" "--username" "${DB_USER}" "--dbname" "${DB_NAME}")

log "1/3 Ensuring public.ml_predictions table and columns exist..."
"${PSQL[@]}" <<'EOSQL'
CREATE TABLE IF NOT EXISTS public.ml_predictions (
    student_key character(16) NOT NULL,
    code_module character varying NOT NULL,
    code_presentation character varying NOT NULL,
    split character varying NOT NULL,
    risk_score double precision,
    predicted_label smallint,
    threshold double precision,
    uncertainty double precision,
    status character varying NOT NULL,
    review_reason character varying,
    model_version character varying NOT NULL,
    snapshot_version character varying NOT NULL,
    cutoff_day integer NOT NULL,
    top_signals_json text,
    features_json text,
    run_id character varying NOT NULL,
    scored_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ml_predictions_pkey PRIMARY KEY (code_module, code_presentation, student_key)
);

ALTER TABLE public.ml_predictions
    ADD COLUMN IF NOT EXISTS features_json text;

CREATE INDEX IF NOT EXISTS ml_predictions_model_version_idx
    ON public.ml_predictions USING btree (model_version);
CREATE INDEX IF NOT EXISTS ml_predictions_status_idx
    ON public.ml_predictions USING btree (status);
EOSQL

log "2/3 Creating/updating least-privilege roles (lg_api, lg_ml_writer)..."
"${PSQL[@]}" \
  --set=api_pw="${API_PW}" \
  --set=ml_pw="${ML_PW}" <<'EOSQL'
DO $do$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'lg_api') THEN
    CREATE ROLE lg_api LOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'lg_ml_writer') THEN
    CREATE ROLE lg_ml_writer LOGIN;
  END IF;
END
$do$;

ALTER ROLE lg_api WITH LOGIN PASSWORD :'api_pw';
ALTER ROLE lg_ml_writer WITH LOGIN PASSWORD :'ml_pw';
EOSQL

log "3/3 Applying least-privilege grants and default privileges for Alembic migrations..."
"${PSQL[@]}" <<'EOSQL'
-- ML writer owns ml_predictions only
GRANT USAGE ON SCHEMA public TO lg_ml_writer;
GRANT CREATE ON SCHEMA public TO lg_ml_writer;
ALTER TABLE public.ml_predictions OWNER TO lg_ml_writer;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.ml_predictions TO lg_ml_writer;

-- API role reads ml_predictions and gets full CRUD on backend-owned tables
GRANT USAGE ON SCHEMA public TO lg_api;
GRANT SELECT ON public.ml_predictions TO lg_api;
-- A confirmed rescore updates the scoring columns of one row (never the key or split, no insert/delete).
GRANT UPDATE (risk_score, predicted_label, threshold, uncertainty, status, review_reason,
              model_version, snapshot_version, cutoff_day, top_signals_json, features_json,
              run_id, scored_at) ON public.ml_predictions TO lg_api;

-- Ensure future tables/sequences created by `db-migrate` (alembic upgrade head) grant CRUD to lg_api
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO lg_api;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO lg_api;

-- Grant CRUD to lg_api on any backend tables that already exist
DO $grants$
DECLARE
  tbl text;
  backend_tables text[] := ARRAY[
    'users',
    'audit_logs',
    'briefs',
    'decisions',
    'llm_calls',
    'chat_sessions',
    'chat_messages',
    'prediction_rescores',
    'support_cases',
    'support_entries',
    'advisor_assignments',
    'interventions',
    'prediction_assessments',
    'student_person',
    'assignment_settings',
    'work_item',
    'work_item_event',
    'work_board_state',
    'demo_clock',
    'alembic_version'
  ];
BEGIN
  FOREACH tbl IN ARRAY backend_tables LOOP
    IF to_regclass('public.' || tbl) IS NOT NULL THEN
      EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON public.%I TO lg_api', tbl);
    END IF;
  END LOOP;
END
$grants$;

GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO lg_api;

-- Advisor history (GAP-02) is never deleted, and assessments are append-only. Default privileges
-- already granted full CRUD when the migration created these tables, so take the extra rights back.
DO $history$
BEGIN
  IF to_regclass('public.interventions') IS NOT NULL THEN
    REVOKE DELETE ON public.interventions FROM lg_api;
  END IF;
  IF to_regclass('public.prediction_assessments') IS NOT NULL THEN
    REVOKE UPDATE, DELETE ON public.prediction_assessments FROM lg_api;
  END IF;
END
$history$;

-- Risk trajectory (F5): written by the ML job, only read by the API. The table comes from a backend
-- migration, so this applies on the run after `alembic upgrade head`.
DO $trajectory$
BEGIN
  IF to_regclass('public.ml_risk_trajectory') IS NOT NULL THEN
    ALTER TABLE public.ml_risk_trajectory OWNER TO lg_ml_writer;
    REVOKE ALL ON public.ml_risk_trajectory FROM lg_api;
    GRANT SELECT ON public.ml_risk_trajectory TO lg_api;
  END IF;
END
$trajectory$;

-- Feedback loop (GAP-02): deferrals and manual flags are append-only; outcomes are upserted, never
-- deleted. REVOKE first, because default privileges granted full CRUD. Sequences are covered above.
DO $feedback$
BEGIN
  IF to_regclass('public.student_deferrals') IS NOT NULL THEN
    REVOKE ALL ON public.student_deferrals FROM lg_api;
    GRANT SELECT, INSERT ON public.student_deferrals TO lg_api;
  END IF;
  IF to_regclass('public.manual_flags') IS NOT NULL THEN
    REVOKE ALL ON public.manual_flags FROM lg_api;
    GRANT SELECT, INSERT ON public.manual_flags TO lg_api;
  END IF;
  IF to_regclass('public.student_outcomes') IS NOT NULL THEN
    REVOKE ALL ON public.student_outcomes FROM lg_api;
    GRANT SELECT, INSERT, UPDATE ON public.student_outcomes TO lg_api;
  END IF;
END
$feedback$;

-- Capacity is read and upserted by the API; the user key is never changed.
DO $capacity$
BEGIN
  IF to_regclass('public.advisor_capacity') IS NOT NULL THEN
    REVOKE ALL ON public.advisor_capacity FROM lg_api;
    GRANT SELECT, INSERT ON public.advisor_capacity TO lg_api;
    GRANT UPDATE (capacity) ON public.advisor_capacity TO lg_api;
  END IF;
END
$capacity$;

-- Live data stream (BE 0a1b2c3d4e5f): the stream service publishes results and picks up commands.
DO $stream$
DECLARE
  tbl text;
BEGIN
  FOREACH tbl IN ARRAY ARRAY['stream_daily_stats', 'stream_weekly_runs', 'stream_status'] LOOP
    IF to_regclass('public.' || tbl) IS NOT NULL THEN
      EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON public.%I TO lg_ml_writer', tbl);
    END IF;
  END LOOP;
  IF to_regclass('public.stream_weekly_runs_id_seq') IS NOT NULL THEN
    GRANT USAGE, SELECT ON SEQUENCE public.stream_weekly_runs_id_seq TO lg_ml_writer;
  END IF;
  IF to_regclass('public.stream_commands') IS NOT NULL THEN
    GRANT SELECT, UPDATE ON public.stream_commands TO lg_ml_writer;
  END IF;
END
$stream$;

-- LLM scorecard (`learnguard evaluate release`): the ML worker READS exactly the columns its store
-- reader selects, nothing else. Advisor free text (decisions.feedback), user ids and token counts are
-- not granted. A table whose migration is not applied yet is skipped and granted on the next run.
DO $llm_read$
BEGIN
  IF to_regclass('public.llm_calls') IS NOT NULL THEN
    GRANT SELECT (call_id, brief_id, model, status, latency_ms, cost_usd) ON public.llm_calls TO lg_ml_writer;
  END IF;
  IF to_regclass('public.briefs') IS NOT NULL THEN
    GRANT SELECT (brief_id, code_module, code_presentation, student_key, version, content, citations,
                  created_at) ON public.briefs TO lg_ml_writer;
  END IF;
  IF to_regclass('public.decisions') IS NOT NULL THEN
    GRANT SELECT (decision_id, brief_id, action) ON public.decisions TO lg_ml_writer;
  END IF;
END
$llm_read$;
EOSQL

log "PostgreSQL initialization and least-privilege role setup completed successfully."
