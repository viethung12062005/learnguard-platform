#!/usr/bin/env bash
# Run the ML pipeline (drift -> retrain -> score -> evaluate) ON the VM as lgops, invoked through OCI Run Command.
#   run-ml.sh --mode auto|detect-only|force-retrain|rollback [--no-deps] [--wait-for-lock] [--champion-report FILE]
#     [--run-id ID]   (not rollback)   [--target-release-id ID] [--expected-champion ID]   (both rollback only)
#   --expected-champion: refuse the rollback unless ID is still the champion, checked under the ML lock.
#   --run-id: pipeline run ID for the ml-worker; a promoted release is named release-<ID>.
#   --model-type logistic|xgboost: model new challengers are trained with. Default: LG_MODEL_TYPE in .env, else logistic.
#   --approved-by WHO --approval-id ID: production approval, needed to promote XGBoost (not rollback; both or none).
#   --champion-report: write the champion before the pipeline run starts, then before and after it, both read under
#     the ML lock. No file means the worker was never started.
#   --no-deps: never start or recreate services; fail unless postgres is already running and healthy.
#   --wait-for-lock: wait up to one hour for the shared ML lock (default: fail immediately).
# Everything verbose goes to /var/log/learnguard/ml-<mode>-<ts>.log; stdout stays SHORT (Run Command truncates
# output at ~1 KB, keeping the head), so we print only a final one-line summary.
set -euo pipefail

MODE="auto"
NO_DEPS=false
LOCK_FLAGS=(-n)
APPROVED=false
LG_BASE="${LG_BASE:-/opt/learnguard}"
COMPOSE_DIR="${LG_BASE}/deploy/digitalocean"
LOG_DIR="${LG_LOG_DIR:-/var/log/learnguard}"
TARGET_RELEASE=""
EXPECTED_CHAMPION=""
CHAMPION_REPORT=""
RUN_ID=""
MODEL_TYPE=""
APPROVED_BY=""
APPROVAL_ID=""
DATA_DIR="${LG_BASE}/data"
OULAD_FILES=(assessments.csv courses.csv studentAssessment.csv studentInfo.csv studentRegistration.csv studentVle.csv vle.csv)

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode) MODE="$2"; shift 2 ;;
    --no-deps) NO_DEPS=true; shift ;;
    --wait-for-lock) LOCK_FLAGS=(-w 3600); shift ;;
    --approved) APPROVED=true; shift ;;
    --target-release-id) TARGET_RELEASE="$2"; shift 2 ;;
    --expected-champion) EXPECTED_CHAMPION="$2"; shift 2 ;;
    --champion-report) CHAMPION_REPORT="$2"; shift 2 ;;
    --run-id) RUN_ID="$2"; shift 2 ;;
    --model-type) MODEL_TYPE="$2"; shift 2 ;;
    --approved-by) APPROVED_BY="$2"; shift 2 ;;
    --approval-id) APPROVAL_ID="$2"; shift 2 ;;
    -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done
case "${MODE}" in auto|detect-only|force-retrain|rollback) ;; *) echo "invalid --mode: ${MODE}" >&2; exit 2 ;; esac
if [[ "${MODE}" == rollback && "${APPROVED}" != true ]]; then
  echo "rollback requires --approved" >&2; exit 2
fi
if [[ -n "${TARGET_RELEASE}" ]] && ! [[ "${MODE}" == rollback && "${TARGET_RELEASE}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]]; then
  echo "invalid --target-release-id (rollback mode only)" >&2; exit 2
fi
if [[ -n "${EXPECTED_CHAMPION}" ]] && ! [[ "${MODE}" == rollback && "${EXPECTED_CHAMPION}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]]; then
  echo "invalid --expected-champion (rollback mode only)" >&2; exit 2
fi
if [[ -n "${RUN_ID}" ]] && ! [[ "${MODE}" != rollback && "${RUN_ID}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]]; then
  echo "invalid --run-id (not for rollback mode)" >&2; exit 2
fi
if [[ -n "${MODEL_TYPE}" ]] && ! [[ "${MODEL_TYPE}" =~ ^(logistic|xgboost)$ ]]; then
  echo "invalid --model-type" >&2; exit 2
fi
if [[ -n "${APPROVED_BY}${APPROVAL_ID}" ]] && ! [[ "${MODE}" != rollback &&
  "${APPROVED_BY}" =~ ^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$ && "${APPROVAL_ID}" =~ ^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$ ]]; then
  echo "invalid --approved-by/--approval-id (both or none, not for rollback mode)" >&2; exit 2
fi

mkdir -p "${LOG_DIR}"
TS="$(date -u +%Y%m%dT%H%M%SZ)"
LOG="${LOG_DIR}/ml-${MODE}-${TS}.log"
exec 9>"${LG_BASE}/.ml.lock"
flock "${LOCK_FLAGS[@]}" -E 75 9 || { echo "[run-ml] another ML run is in progress"; exit 75; }

log() { printf '[run-ml] %s - %s\n' "$(date -u +%H:%M:%SZ)" "$*" | tee -a "${LOG}" >&2; }
fail() { log "FAILED: $*"; echo "[run-ml] FAILED mode=${MODE}: $* (log: ${LOG})"; exit 1; }

[[ "${MODE}" != rollback ]] || OULAD_FILES=() # restoring a champion needs no dataset
for f in "${OULAD_FILES[@]}"; do
  [[ -s "${DATA_DIR}/oulad/${f}" ]] || fail "missing dataset file ${DATA_DIR}/oulad/${f} (run scripts/oci/upload-oulad.sh first)"
done
[[ -f "${COMPOSE_DIR}/.env" ]] || fail ".env missing: deploy the app first"

# Runs exactly what the last deploy synced (compose, deploy/ml scripts) so the code matches the pinned image digests.
cd "${COMPOSE_DIR}"
COMPOSE=(docker compose --env-file .env -f docker-compose.prod.yml)
if awk -v k=ENABLE_MLOPS '
  index($0, k "=") == 1 {
    value = substr($0, length(k) + 2)
    sub(/[[:space:]]+$/, "", value)
    enabled = (value == "true" || value == "\"true\"" || value == "\047true\047")
    exit
  }
  END { exit !enabled }
' .env; then
  COMPOSE+=(-f docker-compose.mlops.yml --profile mlops)
fi
RUN_FLAGS=(--rm)
if [[ "${NO_DEPS}" == "true" ]]; then
  PG_STATE="$(docker inspect --format '{{.State.Status}}/{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' lg-postgres 2>/dev/null || echo missing)"
  [[ "${PG_STATE}" == running/healthy ]] || fail "dependency postgres is ${PG_STATE}, not running/healthy; nothing was started"
  RUN_FLAGS+=(--no-deps)
  log "starting ml-worker mode=${MODE} without dependencies (log: ${LOG})"
else
  log "starting postgres dependency + ml-worker mode=${MODE} (log: ${LOG})"
  "${COMPOSE[@]}" up -d postgres >>"${LOG}" 2>&1
fi

champion() {
  local root="${LG_DATA_ROOT:-$(awk 'index($0, "LG_DATA_ROOT=") == 1 { print substr($0, 14); exit }' .env)}"
  python3 -c 'import sys,json;print((json.load(sys.stdin).get("current_release") or {}).get("release_id") or "?")' \
    < "${root:-${DATA_DIR}}/artifacts/model-releases/active_release.json" 2>/dev/null || echo "n/a"
}

# --- rollback: previous (or named) champion; lineage in pipeline-runs; safe to repeat ---
if [[ "${MODE}" == rollback ]]; then
  BEFORE="$(champion)"
  [[ -z "${EXPECTED_CHAMPION}" || "${BEFORE}" == "${EXPECTED_CHAMPION}" ]] ||
    fail "champion is ${BEFORE}, expected ${EXPECTED_CHAMPION}; nothing was rolled back"
  ROLLBACK=(--mode rollback)
  [[ -z "${TARGET_RELEASE}" ]] || ROLLBACK+=(--target-release-id "${TARGET_RELEASE}")
  log "rolling back from champion=${BEFORE} target=${TARGET_RELEASE:-previous} (log: ${LOG})"
  RC=0
  "${COMPOSE[@]}" --profile batch run "${RUN_FLAGS[@]}" ml-worker "${ROLLBACK[@]}" >>"${LOG}" 2>&1 || RC=$?
  [[ "${RC}" -eq 0 ]] || { tail -n 15 "${LOG}" >&2; fail "ml-worker exit code ${RC}"; }
  echo "[run-ml] OK mode=rollback champion_before=${BEFORE} champion_after=$(champion) log=${LOG}"
  exit 0
fi
champion_report() { # [champion_after]; atomic, so a reader never sees half a report
  local tmp fields="\"before\":\"${BEFORE}\""
  [[ -n "${CHAMPION_REPORT}" ]] || return 0
  [[ -z "${RUN_ID}" ]] || fields="\"run\":\"${RUN_ID}\",${fields}"
  [[ $# == 0 ]] || fields+=",\"after\":\"$1\""
  tmp="$(mktemp "${CHAMPION_REPORT}.tmp.XXXXXX")"
  printf '{%s}\n' "${fields}" > "${tmp}"
  mv -f "${tmp}" "${CHAMPION_REPORT}"
}
WORKER=(--mode "${MODE}")
[[ -z "${RUN_ID}" ]] || WORKER+=(--run-id "${RUN_ID}")
if [[ "${MODE}" == detect-only ]]; then
  MODEL_TYPE="" # nothing is trained
elif [[ -z "${MODEL_TYPE}" ]]; then
  MODEL_TYPE="$(awk 'index($0, "LG_MODEL_TYPE=") == 1 { value = substr($0, 15); gsub(/[[:space:]"\047]/, "", value); print value; exit }' .env)"
  MODEL_TYPE="${MODEL_TYPE:-logistic}"
fi
[[ "${MODE}" == detect-only || "${MODEL_TYPE}" =~ ^(logistic|xgboost)$ ]] || fail "invalid LG_MODEL_TYPE in .env"
[[ -z "${MODEL_TYPE}" ]] || RUN_FLAGS+=(-e "LG_MODEL_TYPE=${MODEL_TYPE}")
[[ -z "${APPROVED_BY}" ]] || RUN_FLAGS+=(-e "LG_PROMOTION_APPROVED_BY=${APPROVED_BY}" -e "LG_PROMOTION_APPROVAL_ID=${APPROVAL_ID}")
START="$(date +%s)"
BEFORE="$(champion)"
champion_report
set +e
"${COMPOSE[@]}" --profile batch run "${RUN_FLAGS[@]}" ml-worker "${WORKER[@]}" >>"${LOG}" 2>&1
RC=$?
set -e
ELAPSED=$(( $(date +%s) - START ))
champion_report "$(champion)"
[[ "${RC}" -eq 0 ]] || { tail -n 15 "${LOG}" >&2; fail "ml-worker exit code ${RC} after ${ELAPSED}s"; }

PRED="$(docker exec lg-postgres sh -c 'psql -U "${POSTGRES_USER:-lgadmin}" -d "${POSTGRES_DB:-learnguard}" -tAc "select count(*) from ml_predictions"' 2>/dev/null | tr -d '[:space:]' || true)"
REL="$(python3 -c 'import sys,json;d=json.load(sys.stdin);print(d.get("release_id") or d.get("model_version") or "?")' < "${DATA_DIR}/artifacts/model-releases/active_release.json" 2>/dev/null || echo "n/a")"
echo "[run-ml] OK mode=${MODE} elapsed=${ELAPSED}s predictions=${PRED:-n/a} active_release=${REL} log=${LOG}"
