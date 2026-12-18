-- =====================================================================
-- LearnGuard — least-privilege DB roles
--
-- Hai vùng sở hữu (xem db_schema_seed.sql header):
--   - ml-data   : ml_predictions  (M5 upsert; the backend may UPDATE scoring columns on rescore),
--                 ml_risk_trajectory (backend SELECT only)
--   - backend   : users, audit_logs, briefs, decisions, llm_calls,
--                 chat_sessions, chat_messages
--
-- Roles:
--   - lg_ml_writer : pipeline M5 ghi (upsert) ml_predictions; trên bảng backend chỉ SELECT một số cột
--                    của llm_calls, briefs, decisions (scorecard LLM).
--   - lg_api       : backend API — CRUD các bảng backend + SELECT ml_predictions (+ rescore UPDATE).
--
-- Nạp từ phía có quyền admin sau khi đã chạy `alembic upgrade head`:
--   psql -U lgadmin -d learnguard -f roles.sql
--   (thay <PASSWORD> bằng giá trị thật; mật khẩu KHÔNG commit)
-- =====================================================================

-- Roles không phải superuser, không tạo DB/role.
CREATE ROLE lg_ml_writer WITH LOGIN PASSWORD '<PASSWORD_ML_WRITER>';
CREATE ROLE lg_api       WITH LOGIN PASSWORD '<PASSWORD_API>';

-- ---------------------------------------------------------------------
-- lg_ml_writer — chỉ sở hữu miền ml_predictions
-- ---------------------------------------------------------------------
GRANT USAGE ON SCHEMA public TO lg_ml_writer;
-- cần CREATE để predictions_store.ensure_schema() chạy CREATE TABLE IF NOT EXISTS
-- (PostgreSQL kiểm tra quyền schema TRƯỚC khi thấy bảng đã tồn tại).
GRANT CREATE ON SCHEMA public TO lg_ml_writer;
-- CREATE INDEX IF NOT EXISTS yêu cầu quyền OWNER bảng → chuyển sở hữu miền ml-data.
ALTER TABLE public.ml_predictions OWNER TO lg_ml_writer;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.ml_predictions TO lg_ml_writer;

-- ---------------------------------------------------------------------
-- lg_api — backend: CRUD các bảng backend + SELECT ml_predictions
-- ---------------------------------------------------------------------
GRANT USAGE ON SCHEMA public TO lg_api;

GRANT SELECT, INSERT, UPDATE, DELETE ON public.users         TO lg_api;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.audit_logs    TO lg_api;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.briefs        TO lg_api;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.decisions     TO lg_api;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.llm_calls     TO lg_api;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.chat_sessions TO lg_api;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.chat_messages TO lg_api;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.alembic_version TO lg_api; -- alembic upgrade

-- The backend reads predictions; it never inserts or deletes them.
GRANT SELECT ON public.ml_predictions TO lg_api;
-- A confirmed rescore updates the scoring columns of one row (never the key or split, no insert/delete).
GRANT UPDATE (risk_score, predicted_label, threshold, uncertainty, status, review_reason,
              model_version, snapshot_version, cutoff_day, top_signals_json, features_json,
              run_id, scored_at) ON public.ml_predictions TO lg_api;

-- Tables of later backend migrations; skipped while a migration is not applied.
DO $gap$
DECLARE
  tbl text;
BEGIN
  FOREACH tbl IN ARRAY ARRAY['prediction_rescores', 'support_cases', 'support_entries',
                             'advisor_assignments', 'interventions', 'prediction_assessments',
                             'student_person', 'assignment_settings',
                             'work_item', 'work_item_event', 'work_board_state', 'demo_clock'] LOOP
    IF to_regclass('public.' || tbl) IS NOT NULL THEN
      EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON public.%I TO lg_api', tbl);
    END IF;
  END LOOP;
END
$gap$;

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

-- sequence cho các bảng backend (users/audit_logs/briefs/decisions/llm_calls/chat_*).
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO lg_api;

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

-- Mặc định cho bảng tạo mới trong tương lai (Alembic migration).
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO lg_api;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO lg_api;
