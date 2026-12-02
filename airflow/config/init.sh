#!/usr/bin/env bash
set -euo pipefail

: "${AIRFLOW_ADMIN_PASSWORD:?set AIRFLOW_ADMIN_PASSWORD in the demo env file}"
: "${AIRFLOW__CORE__FERNET_KEY:?set AIRFLOW_FERNET_KEY in the demo env file}"
: "${LG_AIRFLOW_DB_PASSWORD:?set AIRFLOW_DB_PASSWORD in the demo env file}"
: "${AIRFLOW__API__SECRET_KEY:?set AIRFLOW_SECRET_KEY in the demo env file}"
: "${AIRFLOW__API_AUTH__JWT_SECRET:?set AIRFLOW_JWT_SECRET in the demo env file}"
if [[ "$AIRFLOW__API_AUTH__JWT_SECRET" == "$AIRFLOW__API__SECRET_KEY" ||
      "$LG_AIRFLOW_DB_PASSWORD" == "$AIRFLOW_ADMIN_PASSWORD" ]]; then
  echo "Use distinct Airflow API and JWT secrets and distinct UI and database passwords." >&2
  exit 1
fi
if [[ -z "${LG_ML_IMAGE:-}" || "${LG_ML_IMAGE##*/}" != *:* || "$LG_ML_IMAGE" == *:latest ]]; then
  echo "Set LG_ML_IMAGE to a versioned tag or digest before starting the demo." >&2
  exit 1
fi
airflow db migrate

# is_paused_upon_creation applies only to new DAGs. Pause previously deployed
# copies before starting the scheduler on an existing metadata database.
python - <<'PY'
from airflow.models.dag import DagModel
from airflow.utils.session import create_session

with create_session() as session:
    dag = session.get(DagModel, "learnguard_weekly_batch")
    if dag is not None:
        dag.is_paused = True
PY

if ! airflow users list --output json | python -c '
import json, sys
sys.exit(0 if any(user["username"] == "admin" for user in json.load(sys.stdin)) else 1)
'; then
  airflow users create --username admin --firstname LearnGuard --lastname Demo \
    --email admin@example.invalid --role Admin --password "$AIRFLOW_ADMIN_PASSWORD"
fi

airflow pools set lg_ml_worker 1 "One ML worker at a time across the LearnGuard DAGs"
if ! airflow variables get demo_schedule_enabled >/dev/null 2>&1; then
  airflow variables set demo_schedule_enabled true
fi
