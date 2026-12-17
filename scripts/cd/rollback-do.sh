#!/usr/bin/env bash
# =============================================================================
# LearnGuard — Instant Application Rollback Script on DigitalOcean Droplet VM
#
# Restores the previous known-good container image digests from
# `/opt/learnguard/deploy/digitalocean/last_good_release.env`, restarts the
# `api` and `frontend` services, and verifies container healthchecks.
#
# Usage:
#   ./rollback-do.sh [--dry-run] [--compose-dir /opt/learnguard/deploy/digitalocean]
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLATFORM_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
COMPOSE_DIR="${LG_COMPOSE_DIR:-${PLATFORM_ROOT}/deploy/digitalocean}"
DRY_RUN=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=true
      shift
      ;;
    --compose-dir)
      COMPOSE_DIR="$2"
      shift 2
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

COMPOSE_FILE="${COMPOSE_DIR}/docker-compose.prod.yml"
ENV_FILE="${COMPOSE_DIR}/.env"
LAST_GOOD_FILE="${COMPOSE_DIR}/last_good_release.env"

log() {
  echo "[rollback-do] $(date -u +"%Y-%m-%dT%H:%M:%SZ") - $*"
}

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

if [[ "${DRY_RUN}" == "true" ]]; then
  log "[DRY-RUN] Would load previous digests from ${LAST_GOOD_FILE}, update ${ENV_FILE}, and run docker compose up -d --no-deps api frontend"
  exit 0
fi

if [[ ! -f "${LAST_GOOD_FILE}" ]]; then
  log "ERROR: Rollback state file not found at ${LAST_GOOD_FILE}. Cannot perform automatic rollback."
  exit 1
fi

if [[ ! -f "${ENV_FILE}" ]]; then
  log "ERROR: Production .env file not found at ${ENV_FILE}."
  exit 1
fi

# shellcheck disable=SC1090
source "${LAST_GOOD_FILE}"

if [[ -z "${LG_API_IMAGE:-}" || -z "${LG_FE_IMAGE:-}" ]]; then
  log "ERROR: ${LAST_GOOD_FILE} is missing LG_API_IMAGE or LG_FE_IMAGE."
  exit 1
fi

log "Rolling back to last known-good release:"
log "  API : ${LG_API_IMAGE}"
log "  FE  : ${LG_FE_IMAGE}"
log "  ML  : ${LG_ML_IMAGE:-unchanged}"

update_env_var "LG_API_IMAGE" "${LG_API_IMAGE}" "${ENV_FILE}"
update_env_var "LG_FE_IMAGE" "${LG_FE_IMAGE}" "${ENV_FILE}"
if [[ -n "${LG_ML_IMAGE:-}" ]]; then
  update_env_var "LG_ML_IMAGE" "${LG_ML_IMAGE}" "${ENV_FILE}"
fi

COMPOSE_CMD=(docker compose --env-file "${ENV_FILE}" -f "${COMPOSE_FILE}")
if grep -qx 'ENABLE_TLS=true' "${ENV_FILE}"; then
  COMPOSE_CMD+=(-f "${COMPOSE_DIR}/docker-compose.tls.yml")
fi
MLOPS_ON=false
DEMO_ON=false
if grep -qx 'ENABLE_DEMO=true' "${ENV_FILE}"; then
  DEMO_ON=true
  MLOPS_ON=true
elif grep -qx 'ENABLE_MLOPS=true' "${ENV_FILE}"; then
  MLOPS_ON=true
fi
if [[ "${MLOPS_ON}" == "true" ]]; then
  COMPOSE_CMD+=(-f "${COMPOSE_DIR}/docker-compose.mlops.yml" --profile mlops)
fi
if [[ "${DEMO_ON}" == "true" ]]; then
  COMPOSE_CMD+=(-f "${COMPOSE_DIR}/docker-compose.demo-stream.yml" -f "${COMPOSE_DIR}/docker-compose.demo-airflow.yml" --profile demo)
fi
# Never re-run db-migrate on rollback: the previous image does not know the revisions the newer
# release applied, so `alembic upgrade head` fails and the API would stay down. Migrations are not
# reverted; the previous API runs on the newer schema.
"${COMPOSE_CMD[@]}" up -d --no-recreate postgres
"${COMPOSE_CMD[@]}" up -d --no-deps api frontend

log "Waiting for rolled-back containers to report healthy..."
HEALTHY=false
for _ in $(seq 1 25); do
  API_HEALTH="$(docker inspect --format='{{if .State.Health}}{{.State.Health.Status}}{{else}}unknown{{end}}' lg-api 2>/dev/null || echo "unknown")"
  FE_HEALTH="$(docker inspect --format='{{if .State.Health}}{{.State.Health.Status}}{{else}}unknown{{end}}' lg-frontend 2>/dev/null || echo "unknown")"
  if [[ "${API_HEALTH}" == "healthy" && "${FE_HEALTH}" == "healthy" ]]; then
    HEALTHY=true
    break
  fi
  sleep 2
done

if [[ "${HEALTHY}" != "true" ]]; then
  log "ERROR: Rolled-back containers failed to reach healthy status!"
  exit 1
fi

# Best-effort: keep always-on MLOps/demo stacks running after a core rollback without failing rollback itself.
if [[ "${MLOPS_ON}" == "true" ]]; then
  MLOPS_SERVICES=(mlflow ml-exporter prometheus alertmanager grafana node-exporter cadvisor)
  # --no-deps below: name the observability helper services when the compose files declare them.
  DECLARED_SERVICES="$("${COMPOSE_CMD[@]}" config --services)" \
    || log "WARNING: Could not list compose services; alert helpers may stay down."
  for svc in db-stats alert-relay; do
    if grep -qx -- "${svc}" <<<"${DECLARED_SERVICES}"; then
      MLOPS_SERVICES+=("${svc}")
    fi
  done
  "${COMPOSE_CMD[@]}" up -d --no-recreate --no-deps "${MLOPS_SERVICES[@]}" \
    || log "WARNING: Best-effort MLOps restart after rollback had warnings."
fi
if [[ "${DEMO_ON}" == "true" && -x "${PLATFORM_ROOT}/scripts/oci/demo.sh" ]]; then
  "${PLATFORM_ROOT}/scripts/oci/demo.sh" up \
    || log "WARNING: Best-effort demo stack ensure-running after rollback had warnings."
fi

log "Rollback completed and verified healthy."
