#!/bin/sh
# Collect aggregate, identifier-free counts from PostgreSQL for ml-exporter.
# Every session is read-only. Output: $LG_DB_STATS_DIR/{prod,demo}.json (db-stats.v1).
# Tables: ml_predictions (deploy/digitalocean/init-db.sh); briefs and llm_calls
# (BE-MLOPS Alembic revision 1de0e14023d0). A brief has no source column: the source is
# derived from briefs.content->>'generation_status'.
set -eu
umask 022

out="${LG_DB_STATS_DIR:-/stats}"
interval="${LG_DB_STATS_INTERVAL:-30}"
window="${LG_DB_STATS_WINDOW:-600}"
export PGHOST="${PGHOST:-postgres}" PGCONNECT_TIMEOUT=5
export PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=5000"

predictions_fields="
  'schema', 'db-stats.v1',
  'collected_at', floor(extract(epoch FROM now())),
  'predictions', COALESCE((SELECT json_object_agg(status, n) FROM
      (SELECT status, count(*) AS n FROM public.ml_predictions GROUP BY status) s), '{}'),
  'review_reasons', COALESCE((SELECT json_object_agg(review_reason, n) FROM
      (SELECT review_reason, count(*) AS n FROM public.ml_predictions
       WHERE review_reason IS NOT NULL GROUP BY review_reason) r), '{}'),
  'run_id', (SELECT run_id FROM public.ml_predictions ORDER BY scored_at DESC LIMIT 1)"

brief_counts() {
  printf "COALESCE((SELECT json_object_agg(source, n) FROM (SELECT CASE content->>'generation_status'
    WHEN 'generated' THEN 'llm' WHEN 'fallback_review' THEN 'fallback_review'
    WHEN 'unavailable' THEN 'unavailable' ELSE 'other' END AS source, count(*) AS n
    FROM public.briefs %s GROUP BY 1) b), '{}')" "$1"
}

recent="> now() - interval '1 second' * ${window}"
prod_sql="SELECT json_build_object(${predictions_fields},
  'briefs', $(brief_counts ''),
  'briefs_recent', $(brief_counts "WHERE created_at ${recent}"),
  'llm_calls_recent', COALESCE((SELECT json_object_agg(status, n) FROM
      (SELECT status, count(*) AS n FROM public.llm_calls
       WHERE called_at ${recent} GROUP BY status) c), '{}'))"
demo_sql="SELECT json_build_object(${predictions_fields})"

# collect SCOPE DATABASE USER PASSWORD SQL
collect() {
  tmp="${out}/.$1.tmp"
  if [ -n "$4" ] && PGPASSWORD="$4" psql -X -q -A -t -v ON_ERROR_STOP=1 \
      -d "$2" -U "$3" -c "$5" > "${tmp}" 2>/dev/null; then
    mv -f "${tmp}" "${out}/$1.json"
  else
    # Keep the previous file: ml-exporter ignores it once it is stale.
    rm -f "${tmp}"
    echo "db-stats: scope=$1 collection failed" >&2
  fi
}

case "${window}${interval}" in *[!0-9]*) echo "db-stats: window and interval must be integers" >&2; exit 1 ;; esac

while :; do
  collect prod "${POSTGRES_DB:-learnguard}" lg_api "${LG_API_PASSWORD:-}" "${prod_sql}"
  collect demo learnguard_demo lg_demo_ml_writer "${LG_DEMO_ML_WRITER_PASSWORD:-}" "${demo_sql}"
  [ "${LG_DB_STATS_ONCE:-}" != true ] || exit 0
  sleep "${interval}"
done
