#!/usr/bin/env bash
# =============================================================================
# LearnGuard - daily production monitoring, run on the OCI VM by the systemd timer
# learnguard-monitoring.timer (or by hand as lgops).
#
# Steps, in order. A step whose prerequisite is absent is SKIPPED with a log line (not a failure):
#   1. scorecards  behavioral scorecard of the champion -> EVALUATIONS_DIR/<run-id>/ and
#                  MONITORING_BEHAVIORAL_REPORT.
#      release-cards  `learnguard evaluate release` -> data, ML and LLM scorecards of the active
#                  release in EVALUATIONS_DIR/<run-id>-release/. Needs an ML image that has the
#                  subcommand. LLM card: needs the read-only column grants init-db.sh applies.
#   2. drift       retrain_pipeline.py --mode detect-only (drift against the active release; it
#                  publishes MONITORING_DRIFT_REPORT atomically). Needs new OULAD data.
#   3. feedback    scripts/cd/feedback-report.sh -> MONITORING_FEEDBACK_REPORT.
#   4. model-card  deploy/ml/serving_links.py: refreshes MONITORING_EVALUATION_REPORT (model card)
#                  and the serving links of MONITORING_ACTIVE_RELEASE.
#
# Safety: flock (runs never overlap, exit 75 when busy), the shared ML lock /opt/learnguard/.ml.lock
# for the ml-worker steps, every file is written to a staging name and moved into place inside the
# ml-worker container (the artifacts are owned by uid 10001), so a failed step keeps the old files.
# One failing step does not stop the next; the exit code is 1 when any step failed.
#
# Usage: monitoring-daily.sh [--dry-run]
#   --dry-run  print the plan and the resolved paths, change nothing.
# Env: LG_BASE (/opt/learnguard), LG_COMPOSE_DIR, LG_DATA_ROOT, LG_MON_LOG_DIR, LG_LOG_DIR.
# Values are read from .env by key (never sourced), so no secret enters this environment.
# =============================================================================
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LG_BASE="${LG_BASE:-/opt/learnguard}"
COMPOSE_DIR="${LG_COMPOSE_DIR:-${LG_BASE}/deploy/digitalocean}"
ENV_FILE="${COMPOSE_DIR}/.env"
FEEDBACK_SCRIPT="${LG_MON_FEEDBACK_SCRIPT:-${SCRIPT_DIR}/feedback-report.sh}"
DRY_RUN=false
case "${1:-}" in
  "") ;;
  --dry-run) DRY_RUN=true ;;
  -h|--help) sed -n '2,27p' "$0"; exit 0 ;;
  *) echo "Usage: $0 [--dry-run]" >&2; exit 2 ;;
esac

get_env() {
  [[ -f "${ENV_FILE}" ]] || return 0
  awk -v k="$1" 'index($0, k "=") == 1 { v = substr($0, length(k) + 2) }
    END { gsub(/^["\047]|["\047]$/, "", v); print v }' "${ENV_FILE}"
}

DATA_ROOT="${LG_DATA_ROOT:-$(get_env LG_DATA_ROOT)}"
DATA_ROOT="${DATA_ROOT:-${LG_BASE}/data}"
# Container paths (what the backend and the ml-worker see). The compose defaults come from
# deploy/digitalocean/docker-compose.prod.yml; .env may override them.
C_ART="${LG_MON_C_ART:-/mnt/data/artifacts}"   # the overrides exist for the tests only
C_DATA="${LG_MON_C_DATA:-/mnt/data/oulad}"
env_or() { local v; v="$(get_env "$1")"; printf '%s' "${v:-$2}"; }
# shellcheck disable=SC2034 # the MON_* names are read through indirect expansion
MON_ACTIVE_RELEASE="$(env_or MONITORING_ACTIVE_RELEASE "${C_ART}/model-releases/active_release.json")"
# shellcheck disable=SC2034
MON_EVALUATION_REPORT="$(env_or MONITORING_EVALUATION_REPORT "${C_ART}/monitoring/evaluation_report.json")"
# shellcheck disable=SC2034
MON_DRIFT_REPORT="$(env_or MONITORING_DRIFT_REPORT "${C_ART}/monitoring/drift_report.json")"
# shellcheck disable=SC2034
MON_BEHAVIORAL_REPORT="$(env_or MONITORING_BEHAVIORAL_REPORT "${C_ART}/monitoring/eval_behavioral.json")"
# shellcheck disable=SC2034
MON_FEEDBACK_REPORT="$(env_or MONITORING_FEEDBACK_REPORT "${C_ART}/monitoring/feedback_report.json")"
EVALUATIONS_C="${C_ART}/evaluations" # EVALUATIONS_DIR of lg-api, fixed in the compose file
to_host() { printf '%s' "${1/#${C_ART}/${DATA_ROOT}/artifacts}"; }

TS="$(date -u +%Y%m%dT%H%M%SZ)"
RUN_ID="monitoring-${TS}"

# --- log directory: the artifacts monitoring/logs (made writable for lgops by the installer),
#     else /var/log/learnguard, else stderr only ---
LOG_DIR=""
for candidate in "${LG_MON_LOG_DIR:-${DATA_ROOT}/artifacts/monitoring/logs}" "${LG_LOG_DIR:-/var/log/learnguard}"; do
  if [[ "${DRY_RUN}" == false ]] && mkdir -p "${candidate}" 2>/dev/null && [[ -w "${candidate}" ]]; then
    LOG_DIR="${candidate}"; break
  fi
done
LOG="${LOG_DIR:+${LOG_DIR}/monitoring-${TS}.log}"
log() {
  local line; line="$(printf '[monitoring] %s %s' "$(date -u +%H:%M:%SZ)" "$*")"
  if [[ -n "${LOG}" ]]; then printf '%s\n' "${line}" | tee -a "${LOG}" >&2; else printf '%s\n' "${line}" >&2; fi
}

PLAN=(scorecards release-cards drift feedback model-card)
if [[ "${DRY_RUN}" == true ]]; then
  log "dry-run: no lock, no container, no file is touched"
  log "env file: ${ENV_FILE}; data root: ${DATA_ROOT}; run id: ${RUN_ID}"
  log "steps: ${PLAN[*]}"
  for name in MON_ACTIVE_RELEASE MON_EVALUATION_REPORT MON_DRIFT_REPORT MON_BEHAVIORAL_REPORT MON_FEEDBACK_REPORT; do
    log "MONITORING_${name#MON_}=${!name} (host: $(to_host "${!name}"))"
  done
  log "EVALUATIONS_DIR=${EVALUATIONS_C} (host: $(to_host "${EVALUATIONS_C}"))"
  log "logs: ${LG_MON_LOG_DIR:-${DATA_ROOT}/artifacts/monitoring/logs}"
  exit 0
fi

# --- locks: this run never overlaps itself; the ML lock is shared with run-ml.sh ---
exec 9>"${LG_MON_LOCK:-${LG_BASE}/.monitoring.lock}"
if ! flock -n 9; then
  log "another monitoring run is in progress; exiting without doing anything"
  exit 75
fi
if [[ -n "${LOG_DIR}" ]]; then # keep the 30 newest logs
  # shellcheck disable=SC2012
  { ls -1t "${LOG_DIR}"/monitoring-*.log 2>/dev/null || true; } | tail -n +31 | while read -r old; do rm -f -- "${old}"; done
fi

[[ -f "${ENV_FILE}" ]] || { log "FAILED: ${ENV_FILE} not found (deploy the app first)"; exit 1; }
command -v docker >/dev/null 2>&1 || { log "FAILED: docker not found"; exit 1; }

COMPOSE=(docker compose --project-name learnguard-prod --project-directory "${COMPOSE_DIR}"
  --env-file "${ENV_FILE}" -f "${COMPOSE_DIR}/docker-compose.prod.yml")

# In-container body. $1 step, $2 artifacts dir, $3 run id, $4 OULAD dir, $5 ML code dir.
# Exit 10 = skipped (the reason is on stdout). Everything is staged, then moved into place.
# shellcheck disable=SC2016
WORKER_BODY='set -eu
umask 022
step=$1; ART=$2; RUN=$3; DATA=$4; ML=$5
MON=$ART/monitoring
mkdir -p "$MON/.state"
skip() { echo "SKIP: $*"; exit 10; }
publish() { cp "$1" "$2.staging.$$" && mv -f "$2.staging.$$" "$2"; }
fingerprint() { stat -Lc "%n:%Y:%s" "$@" | cksum | cut -d" " -f1; }
POINTER=$ART/model-releases/active_release.json
case "$step" in
scorecards)
  for p in serving/model serving/preprocessing serving/training/snapshot.parquet; do
    [ -e "$ART/$p" ] || skip "no champion artifacts yet ($p missing)"
  done
  key="$(fingerprint "$ART/serving/training/snapshot.parquet" "$POINTER")"
  if [ -f "$MON/.state/scorecards.key" ] && [ "$(cat "$MON/.state/scorecards.key")" = "$key" ]; then
    skip "no new scoring data or release since the last scorecard"
  fi
  stage=$MON/.staging-$RUN
  trap "rm -rf \"$stage\"" EXIT
  mkdir -p "$stage" "$ART/evaluations"
  rc=0
  python "$ML/behavioral_gate.py" --model-dir "$ART/serving/model" \
    --preprocessing-dir "$ART/serving/preprocessing" \
    --snapshot "$ART/serving/training/snapshot.parquet" \
    --artifacts-dir "$stage" --run-id "$RUN" >"$stage/gate.out" 2>&1 || rc=$?
  tail -n 5 "$stage/gate.out"
  [ -f "$stage/evaluations/$RUN/eval_behavioral.json" ] || { echo "behavioral gate produced no scorecard (exit $rc)"; exit 1; }
  [ "$rc" -eq 0 ] || echo "WARN: behavioral scorecard has failing checks (published, exit $rc)"
  mv "$stage/evaluations/$RUN" "$ART/evaluations/$RUN"
  publish "$ART/evaluations/$RUN/eval_behavioral.json" "$MON/eval_behavioral.json"
  printf "%s\n" "$key" >"$MON/.state/scorecards.key.new" && mv -f "$MON/.state/scorecards.key.new" "$MON/.state/scorecards.key"
  echo "scorecard published: evaluations/$RUN"
  ;;
release-cards)
  python -m learnguard.cli --help >/dev/null || { echo "the learnguard CLI does not start"; exit 1; }
  python -m learnguard.cli evaluate release --help >/dev/null 2>&1 ||
    skip "this ML image has no \"learnguard evaluate release\" (bump the ML pin)"
  # The LLM card reads backend tables. Without SELECT on them it would fail every day, so only that
  # card is skipped (PostgreSQL hides tables a role has no privilege on, so they look missing).
  # Any other store error, such as an unreachable server, is left to the command, which reports it.
  rc=0
  python -c "
import os, sys
from learnguard.evaluation.llm_gate import LlmStoreReader, resolve_pg_dsn
dsn = resolve_pg_dsn(None)
if dsn:
    try:
        with LlmStoreReader(dsn) as store:
            store.fetch(1)
    except Exception as exc:
        text = str(exc.__cause__ or exc).lower()
        sys.exit(3 if \"tables_missing\" in text or \"permission denied\" in text else 0)
" >/dev/null 2>&1 || rc=$?
  if [ "$rc" -eq 3 ]; then
    echo "SKIP llm card: the ml-worker database role cannot read llm_calls, briefs, decisions (the init-db.sh read grant is not applied, or the tables are not migrated; see runbooks/deploy-oci.md)"
    unset LEARNGUARD_PG_DSN
  fi
  out=$MON/.state/release-cards.out
  rc=0
  python -m learnguard.cli evaluate release --artifacts-dir "$ART" \
    --evaluations-dir "$ART/evaluations" --run-id "$RUN-release" >"$out" 2>&1 || rc=$?
  sed "s#postgres[a-z+0-9]*://[^ ]*#[dsn redacted]#g" "$out"
  nothing=false
  grep -q "^evaluation_run_dir: none" "$out" && nothing=true
  rm -f "$out"
  case "$rc" in
    0) [ "$nothing" = false ] || skip "no scorecard has its inputs yet" ;;
    1) echo "partial: at least one card could not be computed (see ERROR lines)"; exit 1 ;;
    *) echo "learnguard evaluate release failed (exit $rc)"; exit "$rc" ;;
  esac
  ;;
drift)
  [ -f "$POINTER" ] || skip "no active release yet (active_release.json missing)"
  files=""
  for f in assessments courses studentAssessment studentInfo studentRegistration studentVle vle; do
    [ -s "$DATA/$f.csv" ] || skip "OULAD file $f.csv missing in $DATA"
    files="$files $DATA/$f.csv"
  done
  # shellcheck disable=SC2086
  key="$(fingerprint $files "$POINTER")"
  if [ -f "$MON/.state/drift.key" ] && [ "$(cat "$MON/.state/drift.key")" = "$key" ]; then
    skip "no new OULAD data or release since the last drift run"
  fi
  : >"$MON/.state/drift.marker"
  python "$ML/retrain_pipeline.py" --mode detect-only --run-id "$RUN" || exit $?
  if [ "$MON/drift_report.json" -nt "$MON/.state/drift.marker" ]; then
    echo "drift report refreshed"
  else
    echo "WARN: the pipeline finished but published no drift report (no baseline snapshot?)"
  fi
  printf "%s\n" "$key" >"$MON/.state/drift.key.new" && mv -f "$MON/.state/drift.key.new" "$MON/.state/drift.key"
  ;;
model-card)
  [ -f "$POINTER" ] || skip "no active release yet (active_release.json missing)"
  python "$ML/serving_links.py" --artifacts-dir "$ART"
  echo "model card and serving links refreshed"
  ;;
*) echo "unknown step $step"; exit 2 ;;
esac'

run_worker() { # step
  "${COMPOSE[@]}" --profile batch run --rm --no-deps -T --entrypoint sh ml-worker \
    -c "${WORKER_BODY}" sh "$1" "${C_ART}" "${RUN_ID}" "${C_DATA}" /opt/learnguard/deploy/ml
}

FAILED=()
SKIPPED=()
OKAY=()

# step <name> <function...>; the function returns 0 ok, 10 skipped, anything else failed.
# Its output (SKIP and WARN lines included) goes to the log and the console.
step() {
  local name="$1" rc=0 out
  log "step ${name}: start"
  out="$("${@:2}" 2>&1)" || rc=$?
  [[ -z "${out}" ]] || { printf '%s\n' "${out}" | sed 's/^/[worker] /' | tee -a "${LOG:-/dev/null}" >&2; }
  case "${rc}" in
    0) log "step ${name}: ok"; OKAY+=("${name}") ;;
    10) log "step ${name}: skipped"; SKIPPED+=("${name}") ;;
    *) log "step ${name}: FAILED (exit ${rc}); previous files are kept"; FAILED+=("${name}") ;;
  esac
}

ml_step() { run_worker "$1"; }

# The ml-worker steps wait for nothing: a weekly or manual ML run holds the lock, so we skip.
exec 8>"${LG_ML_LOCK:-${LG_BASE}/.ml.lock}"
ML_FREE=true
flock -n 8 || ML_FREE=false

if [[ "${ML_FREE}" == true ]]; then
  step scorecards ml_step scorecards
  step release-cards ml_step release-cards
  step drift ml_step drift
else
  log "step scorecards: skipped (an ML run holds ${LG_BASE}/.ml.lock)"; SKIPPED+=(scorecards)
  log "step release-cards: skipped (an ML run holds ${LG_BASE}/.ml.lock)"; SKIPPED+=(release-cards)
  log "step drift: skipped (an ML run holds ${LG_BASE}/.ml.lock)"; SKIPPED+=(drift)
fi

feedback_step() {
  local state
  state="$(docker inspect --format '{{.State.Status}}' lg-api 2>/dev/null || echo missing)"
  if [[ "${state}" != running ]]; then echo "SKIP: lg-api is ${state}, the feedback export needs it"; return 10; fi
  if [[ -z "${FEEDBACK_ADMIN_PASSWORD:-$(get_env SEED_ADMIN_PASSWORD)}" ]]; then
    echo "SKIP: no FEEDBACK_ADMIN_PASSWORD or SEED_ADMIN_PASSWORD in ${ENV_FILE}"; return 10
  fi
  LG_COMPOSE_DIR="${COMPOSE_DIR}" "${FEEDBACK_SCRIPT}"
}
step feedback feedback_step

if [[ "${ML_FREE}" == true ]]; then
  step model-card ml_step model-card
else
  log "step model-card: skipped (an ML run holds ${LG_BASE}/.ml.lock)"; SKIPPED+=(model-card)
fi

# --- what the backend will read, with its age ---
for name in MON_ACTIVE_RELEASE MON_EVALUATION_REPORT MON_DRIFT_REPORT MON_BEHAVIORAL_REPORT MON_FEEDBACK_REPORT; do
  path="$(to_host "${!name}")"
  if [[ -f "${path}" ]]; then
    log "${name#MON_}: ${path} updated $(date -u -r "${path}" +%Y-%m-%dT%H:%M:%SZ)"
  else
    log "${name#MON_}: ${path} absent (the API reports it as not available)"
  fi
done

log "summary: ok=[${OKAY[*]:-}] skipped=[${SKIPPED[*]:-}] failed=[${FAILED[*]:-}]"
[[ ${#FAILED[@]} -eq 0 ]] || exit 1
