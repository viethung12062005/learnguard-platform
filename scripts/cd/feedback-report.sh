#!/usr/bin/env bash
# =============================================================================
# LearnGuard — offline feedback report, run by hand on the application VM.
#
# Reads GET /feedback/ml-export as an admin (inside lg-api), runs the ML report in a one-off
# ml-worker container and replaces MONITORING_FEEDBACK_REPORT atomically. The export holds
# pseudonymous student rows: it is piped, and only ever written inside the removed container.
# No scheduler and no new service.
#
# Usage: feedback-report.sh
#   Credentials: FEEDBACK_ADMIN_EMAIL / FEEDBACK_ADMIN_PASSWORD, else SEED_ADMIN_* from .env.
#   LG_COMPOSE_DIR overrides the directory of docker-compose.prod.yml and .env.
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_DIR="${LG_COMPOSE_DIR:-${SCRIPT_DIR}/../../deploy/digitalocean}"
ENV_FILE="${COMPOSE_DIR}/.env"

[[ $# -eq 0 ]] || { echo "Usage: $0" >&2; exit 2; }
[[ -f "${ENV_FILE}" ]] || { echo "ERROR: ${ENV_FILE} not found" >&2; exit 1; }

# Read single values without sourcing the file, so no other secret enters this environment.
get_env() {
  awk -v k="$1" 'index($0, k "=") == 1 { v = substr($0, length(k) + 2) }
    END { gsub(/^["\047]|["\047]$/, "", v); print v }' "${ENV_FILE}"
}

FEEDBACK_ADMIN_EMAIL="${FEEDBACK_ADMIN_EMAIL:-$(get_env SEED_ADMIN_EMAIL)}"
FEEDBACK_ADMIN_EMAIL="${FEEDBACK_ADMIN_EMAIL:-admin@learnguard.vn}"
FEEDBACK_ADMIN_PASSWORD="${FEEDBACK_ADMIN_PASSWORD:-$(get_env SEED_ADMIN_PASSWORD)}"
if [[ -z "${FEEDBACK_ADMIN_PASSWORD}" ]]; then
  echo "ERROR: set FEEDBACK_ADMIN_PASSWORD or SEED_ADMIN_PASSWORD in ${ENV_FILE}" >&2
  exit 1
fi
export FEEDBACK_ADMIN_EMAIL FEEDBACK_ADMIN_PASSWORD
REPORT="$(get_env MONITORING_FEEDBACK_REPORT)"
REPORT="${REPORT:-/mnt/data/artifacts/monitoring/feedback_report.json}"

fetch_export() {
  docker exec -i -e FEEDBACK_ADMIN_EMAIL -e FEEDBACK_ADMIN_PASSWORD lg-api python - <<'PY'
import json
import os
import sys
import urllib.request

base = "http://127.0.0.1:8000"
body = json.dumps({"email": os.environ["FEEDBACK_ADMIN_EMAIL"],
                   "password": os.environ["FEEDBACK_ADMIN_PASSWORD"]}).encode()
login = urllib.request.Request(f"{base}/auth/login", body, {"Content-Type": "application/json"})
token = json.load(urllib.request.urlopen(login, timeout=30))["access_token"]
export = urllib.request.Request(f"{base}/feedback/ml-export", headers={"Authorization": f"Bearer {token}"})
sys.stdout.buffer.write(urllib.request.urlopen(export, timeout=120).read())
PY
}

# Runs in the ml-worker container; $1 is the report path. A failed step leaves the old report.
# shellcheck disable=SC2016
BUILD='set -eu
umask 022
work=$(mktemp -d)
cat >"$work/export.json"
python -m learnguard.evaluation.feedback_report --input "$work/export.json" --output "$work/report.json"
mkdir -p "$(dirname "$1")"
cp "$work/report.json" "$1.staging"
mv "$1.staging" "$1"
rm -rf "$work"'

fetch_export |
  docker compose --project-name learnguard-prod --project-directory "${COMPOSE_DIR}" \
    --env-file "${ENV_FILE}" -f "${COMPOSE_DIR}/docker-compose.prod.yml" \
    --profile batch run --rm --no-deps -T --entrypoint sh ml-worker -c "${BUILD}" sh "${REPORT}"

echo "Feedback report written to ${REPORT} (inside the artifacts mount)."
