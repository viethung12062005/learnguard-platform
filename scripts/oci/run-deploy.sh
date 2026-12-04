#!/usr/bin/env bash
# =============================================================================
# LearnGuard (OCI) — deploy one release ON the VM (invoked via OCI Run Command as lgops)
#
# Usage:
#   run-deploy.sh --sha <git-sha40> --api-image I --fe-image I --ml-image I \
#                 [--host H] [--staging-cert] [--dry-run]
#
#   Images must be ghcr.io/<owner>/<name>@sha256:<64 hex> (immutable digests).
#   --host defaults to 161-118-219-146.sslip.io
#
# Steps: flock -> clone/fetch/checkout <sha> in $LG_BASE/repo -> rsync deploy/ + scripts/
#        into $LG_BASE (never .env, last_good_release.env, data/) -> install + verify the
#        detect-only ML timer service (previous unit restored if that fails) -> bootstrap-app.sh --phase env
#        -> deploy-do.sh (guard, backup, migrate, rolling update, smoke, auto-rollback)
#        -> bootstrap-app.sh --phase tls -> HTTPS check on https://<host>/healthz
#        -> only then promote last_good_release.env.pending to last_good_release.env.
#        If the tls phase or the HTTPS check fails, the previous release is restored with
#        rollback-do.sh; on a first install (no previous release) api and frontend are stopped.
# Logs:   /var/log/learnguard/deploy-<sha>.log     Status: /var/lib/learnguard/last-deploy.json
# Exit:   non-zero on any failure, also after a successful restore.
#
# NOTE: deploy-do.sh's smoke test calls plain http://127.0.0.1:80 and would see 301 redirects
# once TLS is on, so ENABLE_TLS is switched to false for the deploy step and the tls phase
# turns it back on (about 10 s of HTTPS interruption per release). A trap restores it on failure.
#
# Environment (tests): LG_BASE, LG_LOG_DIR, LG_STATE_DIR, LG_REPO_URL, LG_SYSTEMD_DIR
# =============================================================================
# SC2031: on_exit sources bootstrap-app.sh in a subshell only to borrow compose_tls (it keeps the
# MLOps overlay); the variables are intentionally not shared back.
# shellcheck disable=SC2031
set -euo pipefail

LG_BASE="${LG_BASE:-/opt/learnguard}"
LG_LOG_DIR="${LG_LOG_DIR:-/var/log/learnguard}"
LG_STATE_DIR="${LG_STATE_DIR:-/var/lib/learnguard}"
LG_REPO_URL="${LG_REPO_URL:-https://github.com/viethung12062005/learnguard-platform.git}"
LG_SYSTEMD_DIR="${LG_SYSTEMD_DIR:-/etc/systemd/system}"
ML_UNIT="learnguard-ml-batch.service"
ML_EXEC="/opt/learnguard/scripts/oci/run-ml.sh --mode detect-only --no-deps --wait-for-lock"
DEFAULT_HOST="161-118-219-146.sslip.io"
COMPOSE_DIR="${LG_BASE}/deploy/digitalocean"
ENV_FILE="${COMPOSE_DIR}/.env"

SHA=""; API_IMAGE=""; FE_IMAGE=""; ML_IMAGE=""; HOST="${DEFAULT_HOST}"; STAGING=false; DRY_RUN=false
STARTED=""; STATUS="running"; TLS_WAS_ON=false; TLS_FLIPPED=false
UNVERIFIED=false; PREV_IMAGES=(); CERT_BACKUP=""

log() { printf '[run-deploy] %s - %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { log "ERROR: $*" >&2; exit 1; }
usage() { sed -n '2,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

# --- pure helpers (unit-tested) ----------------------------------------------
valid_sha() { [[ "$1" =~ ^[0-9a-f]{40}$ ]]; }
valid_image() { [[ "$1" =~ ^ghcr\.io/[a-z0-9][a-z0-9._/-]*@sha256:[0-9a-f]{64}$ ]]; }
valid_host() { [[ "$1" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]]; }

get_kv() {
  awk -v k="$1" '
    /^[[:space:]]*#/ || /^[[:space:]]*$/ { next }
    index($0, k "=") == 1 { print substr($0, length(k) + 2); exit }
  ' "$2"
}
set_kv() {
  local key="$1" file="$3" tmp
  tmp="$(mktemp "${file}.XXXXXX")"
  LG_KV_VALUE="$2" awk -v k="${key}" '
    BEGIN { found = 0; val = ENVIRON["LG_KV_VALUE"] }
    index($0, k "=") == 1 { if (!found) print k "=" val; found = 1; next }
    { print }
    END { if (!found) print k "=" val }
  ' "${file}" > "${tmp}"
  chmod 0600 "${tmp}"
  mv "${tmp}" "${file}"
}
# status_json sha status started finished api fe ml host
status_json() {
  jq -n --arg sha "$1" --arg status "$2" --arg started "$3" --arg finished "$4" \
        --arg api "$5" --arg fe "$6" --arg ml "$7" --arg host "$8" \
    '{sha:$sha,status:$status,started:$started,finished:$finished,host:$host,images:{api:$api,fe:$fe,ml:$ml}}'
}

SUDO=()
if [[ "${EUID}" -ne 0 ]]; then SUDO=(sudo); fi
ensure_dir() {
  [[ -d "$1" && -w "$1" ]] && return 0
  mkdir -p "$1" 2>/dev/null && return 0
  "${SUDO[@]}" mkdir -p "$1" && "${SUDO[@]}" chown "$(id -u):$(id -g)" "$1"
}

write_status() { # $1 = status, $2 = finished (may be empty)
  local tmp="${LG_STATE_DIR}/.last-deploy.json.$$"
  status_json "${SHA}" "$1" "${STARTED}" "${2:-}" "${API_IMAGE}" "${FE_IMAGE}" "${ML_IMAGE}" "${HOST}" > "${tmp}"
  mv -f "${tmp}" "${LG_STATE_DIR}/last-deploy.json"
}

# The new images are running but were not verified: put the previous state back.
restore_previous() {
  local last_good="${COMPOSE_DIR}/last_good_release.env" pair
  if [[ -n "${CERT_BACKUP}" && -f "${CERT_BACKUP}/complete" ]]; then
    local cert
    for cert in fullchain.pem privkey.pem; do
      if [[ -e "${CERT_BACKUP}/${cert}" ]]; then
        cp -p "${CERT_BACKUP}/${cert}" "${LG_BASE}/certs/${cert}" || log "CRITICAL: could not restore ${cert}"
      else
        rm -f "${LG_BASE}/certs/${cert}" || log "CRITICAL: could not remove ${cert}"
      fi
    done
  fi
  set_kv ENABLE_TLS "${TLS_WAS_ON}" "${ENV_FILE}" || log "ERROR: could not restore ENABLE_TLS"
  rm -f "${last_good}.pending"
  if [[ -s "${last_good}" ]]; then
    log "TLS/HTTPS verification failed: starting rollback to the previous release."
    if "${LG_BASE}/scripts/cd/rollback-do.sh" --compose-dir "${COMPOSE_DIR}"; then
      log "rollback finished: previous release restored (database migrations are not reverted)."
    else
      log "CRITICAL: rollback failed; the unverified release may still be running. Restore by hand."
    fi
    return 0
  fi
  log "ERROR: first install, no previous release to restore: stopping api and frontend (rollback)."
  # Put the old .env image values back so a retry never records the unverified images as known good.
  for pair in "${PREV_IMAGES[@]}"; do
    set_kv "${pair%%=*}" "${pair#*=}" "${ENV_FILE}" || log "ERROR: could not restore ${pair%%=*}"
  done
  docker stop lg-frontend lg-api || log "CRITICAL: could not stop the unverified api/frontend containers."
}

on_exit() {
  local rc=$?
  trap - EXIT
  if [[ "${rc}" -ne 0 ]]; then STATUS="failed"; fi
  if [[ "${rc}" -ne 0 && "${UNVERIFIED}" == "true" ]]; then
    restore_previous
  elif [[ "${TLS_FLIPPED}" == "true" && "${TLS_WAS_ON}" == "true" ]]; then
    # deploy-do.sh ran with TLS off; bring HTTPS back on whatever happened (best effort).
    log "Restoring ENABLE_TLS=true and TLS overlay after deploy attempt."
    set_kv ENABLE_TLS true "${ENV_FILE}" || true
    if [[ -s "${LG_BASE}/certs/fullchain.pem" ]]; then
      # compose_tls keeps the MLOps overlay when ENABLE_MLOPS=true (bootstrap-app.sh is source-safe).
      ( source "${LG_BASE}/scripts/oci/bootstrap-app.sh"; compose_tls up -d --no-deps frontend ) >/dev/null 2>&1 || true
    fi
  fi
  if [[ -n "${STARTED}" && -d "${LG_STATE_DIR}" ]]; then
    write_status "${STATUS}" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" || true
  fi
  [[ -z "${CERT_BACKUP}" ]] || rm -rf "${CERT_BACKUP}"
  log "Finished with status=${STATUS} (exit ${rc})."
  summary "${rc}"
  exit "${rc}"
}

# OCI Run Command keeps only the first ~1 KB of stdout, so the full log goes to ${logfile}
# and this short summary (status plus the last errors) goes to the original stdout (fd 3).
summary() {
  [[ -n "${LOGFILE:-}" && -r "${LOGFILE}" ]] || return 0
  {
    printf '[run-deploy] status=%s exit=%s sha=%.12s\n' "${STATUS}" "$1" "${SHA}"
    grep -E 'ERROR|FAIL|CRITICAL|rollback' "${LOGFILE}" | tail -n 3 | cut -c1-130
    printf -- '-- log: %s\n' "${LOGFILE##*/}"
    tail -n 2 "${LOGFILE}" | cut -c1-130
  } >&3 2>/dev/null || true
}

# --- steps -------------------------------------------------------------------
sync_repo() {
  local repo="${LG_BASE}/repo"
  export GIT_TERMINAL_PROMPT=0
  if [[ ! -d "${repo}/.git" ]]; then
    log "Cloning ${LG_REPO_URL} into ${repo}"
    git clone --quiet "${LG_REPO_URL}" "${repo}"
  fi
  if ! git -C "${repo}" cat-file -e "${SHA}^{commit}" 2>/dev/null; then
    git -C "${repo}" fetch --quiet --prune --tags origin
  fi
  if ! git -C "${repo}" cat-file -e "${SHA}^{commit}" 2>/dev/null; then
    git -C "${repo}" fetch --quiet origin "${SHA}" || true
  fi
  git -C "${repo}" cat-file -e "${SHA}^{commit}" 2>/dev/null || die "Commit ${SHA} not found on origin"
  # Only commits reachable from origin/main may be deployed (blocks fork commits that share GitHub objects).
  git -C "${repo}" fetch --quiet origin main
  git -C "${repo}" merge-base --is-ancestor "${SHA}" origin/main || die "Commit ${SHA} is not on origin/main; refusing to deploy"
  git -C "${repo}" checkout --quiet --force --detach "${SHA}"
  log "Checked out $(git -C "${repo}" rev-parse --short HEAD)"

  log "Syncing deploy/, scripts/, and airflow/ into ${LG_BASE} (preserving .env, last_good_release.env, data/)"
  rsync -a --delete-after \
    --exclude '.env' --exclude 'last_good_release.env' --exclude 'last_good_release.env.pending' --exclude 'data/' --exclude '.htpasswd' \
    --exclude '.mlops-credentials' --exclude '.mlops-allowlist.conf' --exclude '.app-accounts' \
    --exclude 'docker-compose.demo-llm-fail.yml' \
    "${repo}/deploy/" "${LG_BASE}/deploy/"
  rsync -a --delete-after "${repo}/scripts/" "${LG_BASE}/scripts/"
  if [[ -d "${repo}/airflow" ]]; then
    rsync -a --delete-after "${repo}/airflow/" "${LG_BASE}/airflow/"
  fi
  find "${LG_BASE}/scripts" -type f -name '*.sh' -exec chmod 0755 {} +
}

# Terraform ignores cloud-init changes on an existing VM, so the deploy owns the weekly ML service.
# Keep this text equal to the unit in infra/oci/cloud-init.yaml.
ml_unit() {
  cat <<EOF
[Unit]
Description=LearnGuard Weekly Drift Detection
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
User=lgops
WorkingDirectory=/opt/learnguard/deploy/digitalocean
# run-ml.sh waits up to one hour for the shared /opt/learnguard/.ml.lock.
ExecStart=${ML_EXEC}
StandardOutput=journal
StandardError=journal
EOF
}

apply_ml_unit() { # $1 = new unit file
  local effective
  "${SUDO[@]}" install -m 0644 "$1" "${LG_SYSTEMD_DIR}/${ML_UNIT}" || return 1
  "${SUDO[@]}" systemctl daemon-reload || return 1
  effective="$(systemctl show --property=ExecStart --value "${ML_UNIT}")" || return 1
  # Exactly one command, and it is ours: a drop-in override must not slip through.
  [[ "${effective}" != *$'\n'* && "${effective}" == *"argv[]=${ML_EXEC} ;"* ]] && return 0
  log "ERROR: effective ExecStart of ${ML_UNIT}: ${effective:-<empty>}"
  return 1
}

# Idempotent. A later deploy failure keeps the detect-only unit: the old one could retrain unapproved.
install_ml_unit() {
  local dest="${LG_SYSTEMD_DIR}/${ML_UNIT}" new old had=false ok=true
  new="$(mktemp)"; old="$(mktemp)"
  ml_unit > "${new}"
  if [[ -e "${dest}" ]]; then cp "${dest}" "${old}"; had=true; fi
  apply_ml_unit "${new}" || ok=false
  if [[ "${ok}" == "false" ]]; then
    if [[ "${had}" == "true" ]]; then
      "${SUDO[@]}" install -m 0644 "${old}" "${dest}" || log "CRITICAL: could not restore ${ML_UNIT}"
    else
      "${SUDO[@]}" rm -f "${dest}" || log "CRITICAL: could not remove ${ML_UNIT}"
    fi
    "${SUDO[@]}" systemctl daemon-reload || log "CRITICAL: daemon-reload failed after restoring ${ML_UNIT}"
  fi
  rm -f "${new}" "${old}"
  [[ "${ok}" == "true" ]] || die "Could not install the detect-only ${ML_UNIT}; no containers were changed"
  log "Verified ${ML_UNIT}: ExecStart=${ML_EXEC}"
}

check_https() {
  local curl_args=(-fsS --max-time 10)
  [[ "${STAGING}" == "true" ]] && curl_args+=(-k)
  local i
  for i in $(seq 1 12); do
    if curl "${curl_args[@]}" "https://${HOST}/healthz" >/dev/null 2>&1; then
      log "External-style check OK: https://${HOST}/healthz"
      return 0
    fi
    log "https://${HOST}/healthz not ready (attempt ${i}/12)"
    sleep 5
  done
  return 1
}

promote_last_good() {
  local file="${COMPOSE_DIR}/last_good_release.env"
  [[ -s "${file}.pending" ]] || die "deploy-do.sh left no pending known-good release"
  mv -f "${file}.pending" "${file}"
  log "Recorded the deployed images as the last known-good release."
}

cleanup_old() {
  find "${LG_LOG_DIR}" -maxdepth 1 -type f -name 'deploy-*.log' -mtime +30 -delete 2>/dev/null || true
  docker image prune -af --filter 'until=720h' >/dev/null 2>&1 || true
}

main() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -h|--help) usage; exit 0 ;;
      --sha) [[ $# -ge 2 ]] || die "--sha requires a value"; SHA="$2"; shift 2 ;;
      --api-image) [[ $# -ge 2 ]] || die "--api-image requires a value"; API_IMAGE="$2"; shift 2 ;;
      --fe-image) [[ $# -ge 2 ]] || die "--fe-image requires a value"; FE_IMAGE="$2"; shift 2 ;;
      --ml-image) [[ $# -ge 2 ]] || die "--ml-image requires a value"; ML_IMAGE="$2"; shift 2 ;;
      --host) [[ $# -ge 2 ]] || die "--host requires a value"; HOST="$2"; shift 2 ;;
      --staging-cert) STAGING=true; shift ;;
      --dry-run) DRY_RUN=true; shift ;;
      *) usage >&2; die "Unknown option: $1" ;;
    esac
  done
  valid_sha "${SHA}" || die "--sha must be a 40-char lowercase hex commit"
  local img
  for img in "${API_IMAGE}" "${FE_IMAGE}" "${ML_IMAGE}"; do
    valid_image "${img}" || die "Image must be ghcr.io/<path>@sha256:<64 hex>: '${img}'"
  done
  valid_host "${HOST}" || die "Invalid --host: ${HOST}"

  if [[ "${DRY_RUN}" == "true" ]]; then
    log "[DRY-RUN] sha=${SHA} host=${HOST} staging=${STAGING}"
    log "[DRY-RUN] api=${API_IMAGE}"; log "[DRY-RUN] fe=${FE_IMAGE}"; log "[DRY-RUN] ml=${ML_IMAGE}"
    log "[DRY-RUN] steps: flock, git checkout, rsync, ml timer unit, bootstrap env, deploy-do.sh, bootstrap tls, https check"
    exit 0
  fi

  ensure_dir "${LG_LOG_DIR}"; ensure_dir "${LG_STATE_DIR}"; ensure_dir "${LG_BASE}"
  LOGFILE="${LG_LOG_DIR}/deploy-${SHA}.log"
  exec 3>&1
  exec >>"${LOGFILE}" 2>&1

  exec 9>"${LG_STATE_DIR}/deploy.lock"
  flock -w 120 9 || { echo "[run-deploy] Another deployment is running (lock held > 120s)" >&3; die "Another deployment is running (lock held > 120s)"; }

  STARTED="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  trap on_exit EXIT
  write_status running ""
  log "Deploying ${SHA} to ${HOST} (log: ${LOGFILE})"
  printf '[run-deploy] deploying %.12s\n' "${SHA}" >&3

  sync_repo
  install_ml_unit
  local bootstrap="${LG_BASE}/scripts/oci/bootstrap-app.sh"
  local bs_args=(--host "${HOST}"); [[ "${STAGING}" == "true" ]] && bs_args+=(--staging)

  "${bootstrap}" --phase env "${bs_args[@]}"

  if [[ "$(get_kv ENABLE_TLS "${ENV_FILE}")" == "true" ]]; then
    TLS_WAS_ON=true; TLS_FLIPPED=true
    set_kv ENABLE_TLS false "${ENV_FILE}"
    log "ENABLE_TLS temporarily false so deploy-do.sh smoke test can use http://127.0.0.1:80."
  fi

  local key
  for key in LG_API_IMAGE LG_FE_IMAGE LG_ML_IMAGE; do
    PREV_IMAGES+=("${key}=$(get_kv "${key}" "${ENV_FILE}")")
  done

  # deploy-do.sh rolls back its own failures; from its success until promotion, restoring is on us.
  "${LG_BASE}/scripts/cd/deploy-do.sh" --compose-dir "${COMPOSE_DIR}" --defer-last-good \
    --api-image "${API_IMAGE}" --fe-image "${FE_IMAGE}" --ml-image "${ML_IMAGE}"
  UNVERIFIED=true

  CERT_BACKUP="$(mktemp -d "${LG_BASE}/.cert-backup.XXXXXX")"
  chmod 0700 "${CERT_BACKUP}"
  for key in fullchain.pem privkey.pem; do
    if [[ -e "${LG_BASE}/certs/${key}" ]]; then
      cp -p "${LG_BASE}/certs/${key}" "${CERT_BACKUP}/${key}"
    fi
  done
  touch "${CERT_BACKUP}/complete"
  "${bootstrap}" --phase tls "${bs_args[@]}"
  TLS_FLIPPED=false   # the tls phase already set ENABLE_TLS=true and re-applied the overlay

  check_https || die "HTTPS check failed for https://${HOST}/healthz"
  promote_last_good
  UNVERIFIED=false
  STATUS="success"
  cleanup_old
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
