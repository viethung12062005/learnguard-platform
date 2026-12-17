#!/usr/bin/env bash
# =============================================================================
# LearnGuard — Production Deployment Script on DigitalOcean Droplet VM
#
# Reference: ADR-0009 (CI/CD Pipeline with GHCR Immutable Digests & Auto-Rollback)
#
# Execution Flow:
#   1. Validates environment and target container image digests (`@sha256:...` or explicit tags)
#   2. Saves currently running non-placeholder image references to `last_good_release.env`
#   3. Executes pre-deployment PostgreSQL snapshot via `backup-db.sh`; a failed backup aborts the
#      deploy unless this is a first install (no known-good release and no rows in any table)
#   4. Pulls target images from GHCR (including `ml-worker` batch image)
#   5. Runs database migration (`db-migrate`: Alembic upgrade head) & idempotent role grants
#   6. Performs rolling update of `api` and `frontend` services
#   7. Waits for Docker container healthchecks (`healthy`)
#   8. Runs comprehensive post-deploy E2E verification (`smoke-test.sh`)
#   9. Automatically invokes `rollback-do.sh` if healthcheck or smoke test fails!
#
# Usage:
#   ./deploy-do.sh [--dry-run] [--skip-backup] [--tls] [--defer-last-good] [--api-image <img@sha256:...>] [--fe-image <img@sha256:...>] [--ml-image <img@sha256:...>]
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLATFORM_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
COMPOSE_DIR="${LG_COMPOSE_DIR:-${PLATFORM_ROOT}/deploy/digitalocean}"
COMPOSE_FILE="${COMPOSE_DIR}/docker-compose.prod.yml"
TLS_COMPOSE_FILE="${COMPOSE_DIR}/docker-compose.tls.yml"
ENV_FILE="${COMPOSE_DIR}/.env"
LAST_GOOD_FILE="${COMPOSE_DIR}/last_good_release.env"

DRY_RUN=false
SKIP_BACKUP=false
ENABLE_TLS_ARG=false
DEFER_LAST_GOOD=false
ARG_API_IMAGE=""
ARG_FE_IMAGE=""
ARG_ML_IMAGE=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=true
      shift
      ;;
    --skip-backup)
      SKIP_BACKUP=true
      shift
      ;;
    --tls)
      ENABLE_TLS_ARG=true
      shift
      ;;
    --defer-last-good)
      # The caller promotes ${LAST_GOOD_FILE}.pending after its own external check.
      DEFER_LAST_GOOD=true
      shift
      ;;
    --api-image)
      ARG_API_IMAGE="$2"
      shift 2
      ;;
    --fe-image)
      ARG_FE_IMAGE="$2"
      shift 2
      ;;
    --ml-image)
      ARG_ML_IMAGE="$2"
      shift 2
      ;;
    --compose-dir)
      COMPOSE_DIR="$2"
      COMPOSE_FILE="${COMPOSE_DIR}/docker-compose.prod.yml"
      TLS_COMPOSE_FILE="${COMPOSE_DIR}/docker-compose.tls.yml"
      ENV_FILE="${COMPOSE_DIR}/.env"
      LAST_GOOD_FILE="${COMPOSE_DIR}/last_good_release.env"
      shift 2
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

log() {
  echo "[deploy-do] $(date -u +"%Y-%m-%dT%H:%M:%SZ") - $*"
}

if [[ ! -f "${COMPOSE_FILE}" ]]; then
  log "ERROR: Docker Compose file not found at ${COMPOSE_FILE}"
  exit 1
fi

if [[ ! -f "${ENV_FILE}" ]]; then
  if [[ "${DRY_RUN}" == "true" && -f "${COMPOSE_DIR}/.env.prod.example" ]]; then
    log "[DRY-RUN] Using .env.prod.example because ${ENV_FILE} does not exist yet."
    ENV_FILE="${COMPOSE_DIR}/.env.prod.example"
  else
    log "ERROR: Production .env file not found at ${ENV_FILE}"
    exit 1
  fi
fi

# Load non-sensitive image variables from ENV_FILE safely
set -a
# shellcheck disable=SC1090
source "${ENV_FILE}"
set +a

PREV_API_IMAGE="${LG_API_IMAGE:-}"
PREV_FE_IMAGE="${LG_FE_IMAGE:-}"
PREV_ML_IMAGE="${LG_ML_IMAGE:-}"

TARGET_API_IMAGE="${ARG_API_IMAGE:-${LG_API_IMAGE:-}}"
TARGET_FE_IMAGE="${ARG_FE_IMAGE:-${LG_FE_IMAGE:-}}"
TARGET_ML_IMAGE="${ARG_ML_IMAGE:-${LG_ML_IMAGE:-}}"

if [[ -z "${TARGET_API_IMAGE}" || -z "${TARGET_FE_IMAGE}" || -z "${TARGET_ML_IMAGE}" ]]; then
  log "ERROR: LG_API_IMAGE, LG_FE_IMAGE, and LG_ML_IMAGE must all be specified."
  exit 1
fi

log "Target release images:"
log "  API : ${TARGET_API_IMAGE}"
log "  FE  : ${TARGET_FE_IMAGE}"
log "  ML  : ${TARGET_ML_IMAGE}"

is_placeholder_digest() {
  local img="$1"
  [[ "${img}" == *"1111111111111111"* || "${img}" == *"2222222222222222"* || "${img}" == *"3333333333333333"* || "${img}" == *"0000000000000000"* ]]
}

check_env_placeholders() {
  local file="$1"
  local line key val
  local bad_keys=()
  while IFS= read -r line || [[ -n "${line}" ]]; do
    [[ -z "${line}" || "${line}" =~ ^[[:space:]]*# ]] && continue
    if [[ "${line}" == *=* ]]; then
      key="${line%%=*}"
      val="${line#*=}"
      if [[ "${val}" == *REPLACE_WITH_* ]]; then
        bad_keys+=("${key}")
      fi
    fi
  done < "${file}"

  if [[ "${#bad_keys[@]}" -gt 0 ]]; then
    log "ERROR: ${file} still contains REPLACE_WITH_* placeholder(s) for key(s): ${bad_keys[*]}"
    log "ERROR: Run scripts/do/init-prod-secrets.sh and populate all required secrets before deploying."
    exit 1
  fi
}

# The API refuses to start on these (APP_ENV=production). Check the effective values, never print them.
check_backend_auth() {
  local secret="${JWT_SECRET:-}" auth="${AUTH_REQUIRED:-true}"
  secret="${secret#"${secret%%[![:space:]]*}"}"
  secret="${secret%"${secret##*[![:space:]]}"}"
  if (( ${#secret} < 32 )); then
    log "ERROR: JWT_SECRET is missing or shorter than 32 characters in ${ENV_FILE}."
    log "ERROR: Fix on the VM: openssl rand -hex 32 | ${PLATFORM_ROOT}/scripts/oci/set-secret.sh JWT_SECRET"
    exit 1
  fi
  auth="${auth//[[:space:]]/}"
  if [[ "${auth,,}" != "true" ]]; then
    log "ERROR: AUTH_REQUIRED must be true in production; remove the override from ${ENV_FILE}."
    exit 1
  fi
}

# Fail-fast guard before touching the running stack (skipped only in --dry-run)
if [[ "${DRY_RUN}" == "false" ]]; then
  if is_placeholder_digest "${TARGET_API_IMAGE}" || is_placeholder_digest "${TARGET_FE_IMAGE}" || is_placeholder_digest "${TARGET_ML_IMAGE}"; then
    log "ERROR: Placeholder container digest detected in TARGET_*_IMAGE. Provide real GHCR @sha256 digests before deploying."
    exit 1
  fi
  check_env_placeholders "${ENV_FILE}"
  check_backend_auth
else
  log "[DRY-RUN] Skipping fail-fast placeholder guard for target digests and ${ENV_FILE}."
fi

COMPOSE_CMD=(docker compose --env-file "${ENV_FILE}" -f "${COMPOSE_FILE}")
if [[ "${ENABLE_TLS_ARG}" == "true" || "${ENABLE_TLS:-false}" == "true" ]]; then
  if [[ -f "${TLS_COMPOSE_FILE}" ]]; then
    COMPOSE_CMD+=(-f "${TLS_COMPOSE_FILE}")
    log "TLS overlay enabled: ${TLS_COMPOSE_FILE}"
  else
    log "WARNING: TLS enabled (ENABLE_TLS=true or --tls) but ${TLS_COMPOSE_FILE} not found; proceeding without TLS overlay."
  fi
fi

env_flag_true() {
  local key="$1" file="$2"
  awk -v k="${key}" '
    index($0, k "=") == 1 {
      value = substr($0, length(k) + 2)
      sub(/[[:space:]]+$/, "", value)
      enabled = (value == "true" || value == "\"true\"" || value == "\047true\047")
      exit
    }
    END { exit !enabled }
  ' "${file}"
}

# The OCI wrapper applies HTTPS separately after the application's HTTP smoke test.
MLOPS_SERVICES=(mlflow ml-exporter prometheus alertmanager grafana node-exporter cadvisor)
MLOPS_ENABLED=false
DEMO_ENABLED=false
if env_flag_true ENABLE_DEMO "${ENV_FILE}"; then
  DEMO_ENABLED=true
  MLOPS_ENABLED=true
elif env_flag_true ENABLE_MLOPS "${ENV_FILE}"; then
  MLOPS_ENABLED=true
fi
if [[ "${MLOPS_ENABLED}" == "true" ]]; then
  COMPOSE_CMD+=(-f "${COMPOSE_DIR}/docker-compose.mlops.yml" --profile mlops)
fi
if [[ "${DEMO_ENABLED}" == "true" ]]; then
  COMPOSE_CMD+=(-f "${COMPOSE_DIR}/docker-compose.demo-stream.yml" -f "${COMPOSE_DIR}/docker-compose.demo-airflow.yml" --profile demo)
fi

# The observability overlay may declare helper services. Name them so they are pulled, started and
# health-gated rather than left to depends_on.
MLOPS_CONTAINERS=(lg-mlflow lg-ml-exporter lg-prometheus lg-alertmanager lg-grafana lg-node-exporter lg-cadvisor)
if [[ "${MLOPS_ENABLED}" == "true" && "${DRY_RUN}" == "false" ]]; then
  DECLARED_SERVICES="$("${COMPOSE_CMD[@]}" config --services)"
  for svc in db-stats alert-relay; do
    if grep -qx -- "${svc}" <<<"${DECLARED_SERVICES}"; then
      MLOPS_SERVICES+=("${svc}")
      MLOPS_CONTAINERS+=("lg-${svc}")
    fi
  done
fi

# -----------------------------------------------------------------------------
# 1. Record current release into last_good_release.env before modifying stack
# -----------------------------------------------------------------------------
log "1/7 Checking previous known-good release pointers in ${LAST_GOOD_FILE}..."
HAD_LAST_GOOD=false
[[ ! -s "${LAST_GOOD_FILE}" ]] || HAD_LAST_GOOD=true
[[ "${DRY_RUN}" == "true" ]] || rm -f "${LAST_GOOD_FILE}.pending"
# The pointer is promoted only after a deploy passes its smoke test (end of this script). It is
# seeded here only when it does not exist yet: .env is overwritten with the target images before
# they are pulled, so after a failed deploy it holds images that never ran and must not become
# the rollback target of the next attempt.
if [[ "${DRY_RUN}" == "false" && -s "${LAST_GOOD_FILE}" ]]; then
  log "Keeping the existing last_good_release.env (updated only after a successful deploy)."
elif [[ "${DRY_RUN}" == "false" ]]; then
  if [[ -n "${PREV_API_IMAGE}" && -n "${PREV_FE_IMAGE}" ]] \
     && ! is_placeholder_digest "${PREV_API_IMAGE}" \
     && ! is_placeholder_digest "${PREV_FE_IMAGE}"; then
    cat > "${LAST_GOOD_FILE}" <<EOF
# Saved automatically by deploy-do.sh at $(date -u +"%Y-%m-%dT%H:%M:%SZ")
LG_API_IMAGE=${PREV_API_IMAGE}
LG_FE_IMAGE=${PREV_FE_IMAGE}
LG_ML_IMAGE=${PREV_ML_IMAGE}
EOF
    chmod 0600 "${LAST_GOOD_FILE}"
  else
    log "Skipping last_good_release.env update because current .env contains empty or placeholder digests."
  fi
else
  log "[DRY-RUN] Would save LG_API_IMAGE, LG_FE_IMAGE, LG_ML_IMAGE to ${LAST_GOOD_FILE} (unless placeholder)"
fi

wait_postgres_healthy() { # up to 60s
  local status
  for _ in $(seq 1 30); do
    status="$(docker inspect --format='{{if .State.Health}}{{.State.Health.Status}}{{else}}starting{{end}}' lg-postgres 2>/dev/null || echo "starting")"
    [[ "${status}" != "healthy" ]] || return 0
    sleep "${LG_POLL_SECONDS:-2}"
  done
  return 1
}

# True only when every table outside the system schemas is empty (a failed query is not "empty").
database_is_empty() {
  local rows
  rows="$(docker exec lg-postgres psql -U "${POSTGRES_ADMIN_USER:-lgadmin}" -d "${POSTGRES_DB:-learnguard}" -tAc \
    "select coalesce(sum((xpath('/row/c/text()', query_to_xml(format('select count(*) as c from %I.%I', schemaname, tablename), false, true, '')))[1]::text::bigint), 0) from pg_tables where schemaname not in ('pg_catalog', 'information_schema')" 2>/dev/null)" || return 1
  [[ "${rows//[[:space:]]/}" == "0" ]]
}

# -----------------------------------------------------------------------------
# 2. Pre-deployment Database Backup (before .env or any container changes)
# -----------------------------------------------------------------------------
if [[ "${SKIP_BACKUP}" == "false" ]]; then
  log "2/7 Running pre-deployment PostgreSQL backup..."
  if [[ "${DRY_RUN}" == "true" ]]; then
    "${SCRIPT_DIR}/backup-db.sh" --dry-run --compose-dir "${COMPOSE_DIR}"
  else
    # On a first install or after a reboot postgres may not run yet; never recreate a running one here.
    if [[ "$(docker inspect --format='{{.State.Running}}' lg-postgres 2>/dev/null || echo false)" != "true" ]]; then
      "${COMPOSE_CMD[@]}" up -d --no-recreate postgres || log "ERROR: Could not start postgres for the backup."
      wait_postgres_healthy || log "ERROR: postgres did not become healthy for the backup."
    fi
    if ! "${SCRIPT_DIR}/backup-db.sh" --compose-dir "${COMPOSE_DIR}"; then
      if [[ "${HAD_LAST_GOOD}" == "false" ]] && database_is_empty; then
        log "WARNING: Backup failed on a first install with an empty database; continuing."
      else
        log "ERROR: Pre-deploy backup failed; aborting before any image or migration change."
        exit 1
      fi
    fi
  fi
else
  log "2/7 Skipping pre-deployment database backup (--skip-backup)."
fi

# Safely update key=value pairs without sed delimiter/backreference hazards
update_env_var() {
  local key="$1"
  local val="$2"
  local file="$3"
  local tmp_file
  tmp_file="$(mktemp)"
  awk -v k="${key}" -v v="${val}" '
    BEGIN { found = 0 }
    index($0, k "=") == 1 { print k "=" v; found = 1; next }
    { print }
    END { if (!found) print k "=" v }
  ' "${file}" > "${tmp_file}"
  chmod --reference="${file}" "${tmp_file}" 2>/dev/null || chmod 0600 "${tmp_file}"
  mv "${tmp_file}" "${file}"
}

if [[ "${DRY_RUN}" == "false" ]]; then
  update_env_var "LG_API_IMAGE" "${TARGET_API_IMAGE}" "${ENV_FILE}"
  update_env_var "LG_FE_IMAGE" "${TARGET_FE_IMAGE}" "${ENV_FILE}"
  update_env_var "LG_ML_IMAGE" "${TARGET_ML_IMAGE}" "${ENV_FILE}"
fi

export LG_API_IMAGE="${TARGET_API_IMAGE}"
export LG_FE_IMAGE="${TARGET_FE_IMAGE}"
export LG_ML_IMAGE="${TARGET_ML_IMAGE}"

# Helper function to trigger automatic rollback on failure
trigger_auto_rollback() {
  local reason="$1"
  log "CRITICAL: Deployment failed during '${reason}'. Triggering automatic rollback..."
  if [[ -x "${SCRIPT_DIR}/rollback-do.sh" ]]; then
    if [[ "${DRY_RUN}" == "true" ]]; then
      "${SCRIPT_DIR}/rollback-do.sh" --dry-run --compose-dir "${COMPOSE_DIR}" || true
    else
      "${SCRIPT_DIR}/rollback-do.sh" --compose-dir "${COMPOSE_DIR}" || true
    fi
  fi
  exit 1
}

# -----------------------------------------------------------------------------
# 3. Pull Immutable Container Images
# -----------------------------------------------------------------------------
log "3/7 Pulling container images from registry..."
if [[ "${DRY_RUN}" == "false" ]]; then
  "${COMPOSE_CMD[@]}" pull postgres api frontend
  "${COMPOSE_CMD[@]}" --profile batch pull ml-worker || true
  if [[ "${MLOPS_ENABLED}" == "true" ]]; then
    "${COMPOSE_CMD[@]}" pull "${MLOPS_SERVICES[@]}"
  fi
else
  log "[DRY-RUN] Would run: ${COMPOSE_CMD[*]} pull postgres api frontend (and --profile batch pull ml-worker)"
fi

# -----------------------------------------------------------------------------
# 4. Ensure PostgreSQL is Healthy & Run Database Migrations + Roles Init
# -----------------------------------------------------------------------------
log "4/7 Starting PostgreSQL and executing Alembic migrations + least-privilege role verification..."
if [[ "${DRY_RUN}" == "false" ]]; then
  "${COMPOSE_CMD[@]}" up -d postgres

  wait_postgres_healthy || trigger_auto_rollback "postgres_healthcheck_timeout"

  # Re-apply idempotent init-db.sh to guarantee ml_predictions & default privileges before Alembic.
  # Feed the synced host file over stdin: the postgres container mounts it as a single file, and rsync
  # replaces that file, so a container that is not recreated still sees the previous version.
  "${COMPOSE_CMD[@]}" exec -T postgres bash -s < "${COMPOSE_DIR}/init-db.sh" \
    || trigger_auto_rollback "init_db_roles_failure"

  # Run Alembic migrations
  "${COMPOSE_CMD[@]}" run --rm db-migrate \
    || trigger_auto_rollback "alembic_db_migration_failure"

  # Again after the migrations: some grants apply to tables that Alembic creates.
  "${COMPOSE_CMD[@]}" exec -T postgres bash -s < "${COMPOSE_DIR}/init-db.sh" \
    || trigger_auto_rollback "init_db_post_migration_grants_failure"

  # Publish the API's serving and monitoring paths for a champion that already exists. Without them
  # the API only reports rescore and monitoring as unavailable, so a failure does not stop the deploy.
  "${COMPOSE_CMD[@]}" --profile batch run --rm --no-deps -T --entrypoint python ml-worker \
    /opt/learnguard/deploy/ml/serving_links.py --artifacts-dir /mnt/data/artifacts \
    || log "WARNING: Serving paths were not published; rescore stays unavailable until the next ML run."
else
  log "[DRY-RUN] Would start postgres, run init-db.sh, db-migrate, init-db.sh again and publish serving paths"
fi

# -----------------------------------------------------------------------------
# 5. Rolling Update of API and Frontend Containers
# -----------------------------------------------------------------------------
log "5/7 Performing rolling update of api and frontend containers..."
if [[ "${DRY_RUN}" == "false" ]]; then
  # No --remove-orphans: it can delete demo containers that belong to overlays not loaded here.
  "${COMPOSE_CMD[@]}" up -d api frontend \
    || trigger_auto_rollback "compose_up_api_frontend"
else
  log "[DRY-RUN] Would run: ${COMPOSE_CMD[*]} up -d api frontend"
fi

# -----------------------------------------------------------------------------
# 6. Wait for Container Healthchecks
# -----------------------------------------------------------------------------
log "6/7 Waiting for api and frontend container healthchecks..."
if [[ "${DRY_RUN}" == "false" ]]; then
  SERVICES_HEALTHY=false
  for _ in $(seq 1 30); do
    API_HEALTH="$(docker inspect --format='{{if .State.Health}}{{.State.Health.Status}}{{else}}unknown{{end}}' lg-api 2>/dev/null || echo "unknown")"
    FE_HEALTH="$(docker inspect --format='{{if .State.Health}}{{.State.Health.Status}}{{else}}unknown{{end}}' lg-frontend 2>/dev/null || echo "unknown")"
    if [[ "${API_HEALTH}" == "healthy" && "${FE_HEALTH}" == "healthy" ]]; then
      SERVICES_HEALTHY=true
      break
    fi
    sleep 2
  done

  if [[ "${SERVICES_HEALTHY}" != "true" ]]; then
    log "ERROR: Container healthchecks did not converge (lg-api=${API_HEALTH:-unknown}, lg-frontend=${FE_HEALTH:-unknown})"
    trigger_auto_rollback "container_healthcheck_timeout"
  fi
else
  log "[DRY-RUN] Would poll docker inspect health status for lg-api and lg-frontend"
fi

# -----------------------------------------------------------------------------
# 6b. Seed application accounts (idempotent) BEFORE the smoke test, which logs in with them.
#     Skipped when the compose file has no seed-users job (e.g. older releases).
# -----------------------------------------------------------------------------
if [[ "${DRY_RUN}" == "false" ]]; then
  if "${COMPOSE_CMD[@]}" --profile ops config --services 2>/dev/null | grep -qx seed-users; then
    log "6b/7 Seeding application accounts (idempotent)..."
    SEED_RC=0
    SEED_OUT="$("${COMPOSE_CMD[@]}" --profile ops run --rm -T seed-users 2>&1)" || SEED_RC=$?
    # The seeder prints no secrets; keep only its status lines and errors, bounded.
    printf '%s\n' "${SEED_OUT}" | { grep -Ei '^(created|exists|updated|skipped)|error|could not|must' || true; } | head -n 20
    if [[ "${SEED_RC}" -ne 0 ]]; then
      log "ERROR: seed-users failed (exit ${SEED_RC})"
      trigger_auto_rollback "seed_users_failure"
    fi
  else
    log "6b/7 No seed-users job in the compose file; skipping account seeding."
  fi
else
  log "[DRY-RUN] Would seed application accounts with the seed-users job (if defined)"
fi

# -----------------------------------------------------------------------------
# 7. Run Post-Deploy E2E Smoke Tests
# -----------------------------------------------------------------------------
log "7/7 Executing post-deployment E2E smoke test suite..."
if [[ "${DRY_RUN}" == "true" ]]; then
  "${SCRIPT_DIR}/smoke-test.sh" --dry-run
else
  HTTP_CHECK_PORT="${HTTP_PORT:-80}"
  if ! "${SCRIPT_DIR}/smoke-test.sh" --base-url "http://127.0.0.1:${HTTP_CHECK_PORT}"; then
    trigger_auto_rollback "post_deploy_smoke_test_failure"
  fi
fi

# The smoke test passed: only now do these images become the rollback target (or, with
# --defer-last-good, a pending pointer that the caller promotes after the HTTPS check).
if [[ "${DRY_RUN}" == "false" ]]; then
  RECORD_FILE="${LAST_GOOD_FILE}"
  [[ "${DEFER_LAST_GOOD}" != "true" ]] || RECORD_FILE="${LAST_GOOD_FILE}.pending"
  cat > "${RECORD_FILE}" <<EOF
# Saved automatically by deploy-do.sh after a successful deploy at $(date -u +"%Y-%m-%dT%H:%M:%SZ")
LG_API_IMAGE=${TARGET_API_IMAGE}
LG_FE_IMAGE=${TARGET_FE_IMAGE}
LG_ML_IMAGE=${TARGET_ML_IMAGE}
EOF
  chmod 0600 "${RECORD_FILE}"
  log "Recorded the deployed images in ${RECORD_FILE##*/}."
fi

wait_containers_healthy() {
  local timeout_secs="$1"
  shift
  local containers=("$@")
  local deadline=$(( SECONDS + timeout_secs ))
  local c state all_ok
  while (( SECONDS <= deadline )); do
    all_ok=true
    for c in "${containers[@]}"; do
      state="$(docker inspect --format='{{.State.Status}}{{if .State.Health}}/{{.State.Health.Status}}{{end}}' "${c}" 2>/dev/null || echo "missing")"
      if [[ "${state}" != "running/healthy" && "${state}" != "running" ]]; then
        all_ok=false
        break
      fi
    done
    if [[ "${all_ok}" == "true" ]]; then
      return 0
    fi
    sleep 3
  done
  log "ERROR: Containers did not become healthy within ${timeout_secs}s:"
  for c in "${containers[@]}"; do
    state="$(docker inspect --format='{{.State.Status}}{{if .State.Health}}/{{.State.Health.Status}}{{end}}' "${c}" 2>/dev/null || echo "missing")"
    log "  ${c}: ${state}"
  done
  return 1
}

if [[ "${MLOPS_ENABLED}" == "true" ]]; then
  if [[ "${DRY_RUN}" == "true" ]]; then
    log "[DRY-RUN] Would start MLOps services: ${MLOPS_SERVICES[*]}"
  else
    log "Ensuring always-on MLOps services are running..."
    "${COMPOSE_CMD[@]}" up -d "${MLOPS_SERVICES[@]}"
    wait_containers_healthy 120 "${MLOPS_CONTAINERS[@]}" \
      || { log "ERROR: MLOps stack health gate failed (core production app remains live and healthy)."; exit 1; }
  fi
fi

if [[ "${DEMO_ENABLED}" == "true" ]]; then
  if [[ "${DRY_RUN}" == "true" ]]; then
    log "[DRY-RUN] Would ensure always-on demo profile (Kafka + Airflow) is running via scripts/oci/demo.sh up"
  else
    log "Ensuring always-on demo services (Kafka + Airflow) are running..."
    DEMO_SCRIPT="${PLATFORM_ROOT}/scripts/oci/demo.sh"
    if [[ ! -x "${DEMO_SCRIPT}" ]]; then
      log "ERROR: ENABLE_DEMO=true but ${DEMO_SCRIPT} is missing or not executable."
      exit 1
    fi
    "${DEMO_SCRIPT}" up \
      || { log "ERROR: Demo stack bring-up failed (core production app remains live and healthy)."; exit 1; }
    wait_containers_healthy 240 lg-kafka lg-kafka-ui lg-stream-producer lg-stream-consumer \
      lg-airflow-db lg-airflow-apiserver lg-airflow-scheduler lg-airflow-dag-processor lg-docker-socket-proxy \
      || { log "ERROR: Demo stack health gate failed (core production app remains live and healthy)."; exit 1; }
  fi
fi

log "SUCCESS: Production deployment verified and healthy."
