#!/usr/bin/env bash
# =============================================================================
# LearnGuard (OCI) — application bootstrap on the VM (idempotent, runs as lgops)
#
# Usage:
#   bootstrap-app.sh --phase env|tls --host <sslip-host> [--staging] [--dry-run]
#
# Phases:
#   env  Create .env from the template ONLY if absent (secrets via init-prod-secrets.sh,
#        never rotated on an existing DB volume), generate a missing JWT_SECRET (fail if it is
#        under 32 characters), generate missing MLOps/demo secrets. Then enforce:
#          CORS_ORIGINS=https://<host>   SERVER_NAME=<host>
#          LLM_FALLBACK_MODEL=  LLM_FALLBACK_API_BASE=   (Ollama fallback disabled)
#          LLM_API_KEY: kept if already set; a REPLACE_WITH_* placeholder is blanked so the
#          fail-fast guard in deploy-do.sh does not block (LLM degrades to fallback_review).
#   tls  Install certbot if missing; obtain a Let's Encrypt cert once (HTTP-01) for <host>;
#        copy it to $LG_BASE/certs/{fullchain,privkey}.pem (644/600); install a renewal
#        timer + deploy-hook (copy + `docker exec lg-frontend nginx -s reload`); set
#        ENABLE_TLS=true and re-apply compose with the TLS overlay. Skipped if a valid cert exists.
#
# Options:
#   --staging   Use the Let's Encrypt STAGING CA (tests; browsers will not trust it)
#   --dry-run   Print what would be done, change nothing
#   -h, --help  Show this help
#
# Environment: LG_BASE (default /opt/learnguard), LETSENCRYPT_EMAIL (else registers without email)
#
# First issuance: port 80 is held by the plain-HTTP lg-frontend (its HTTP config has no
# ACME location), so the frontend is stopped for ~10-20 s and started again (trap-protected).
# Renewals use the webroot /var/www/certbot (served by the TLS nginx config) - no downtime.
# =============================================================================
set -euo pipefail

LG_BASE="${LG_BASE:-/opt/learnguard}"
COMPOSE_DIR="${LG_BASE}/deploy/digitalocean"
ENV_FILE="${COMPOSE_DIR}/.env"
TEMPLATE_FILE="${COMPOSE_DIR}/.env.prod.example"
CERT_DIR="${LG_BASE}/certs"
# Numeric GID of nginx in the frontend Alpine image.
NGINX_GID=101
WEBROOT="/var/www/certbot"
RENEW_BEFORE_SECS=1209600   # treat a cert as "valid" only if it lives > 14 more days

PHASE=""; HOST=""; STAGING=false; DRY_RUN=false

log() { printf '[bootstrap-app] %s - %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { log "ERROR: $*" >&2; exit 1; }
usage() { sed -n '2,30p'"${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

SUDO=()
if [[ "${EUID}" -ne 0 ]]; then SUDO=(sudo); fi
run() { if [[ "${DRY_RUN}" == "true" ]]; then log "[DRY-RUN] $*"; else "$@"; fi; }

# --- pure helpers (unit-tested) ----------------------------------------------

# get_kv KEY FILE -> value (raw), empty if absent
get_kv() {
  awk -v k="$1" '
    /^[[:space:]]*#/ || /^[[:space:]]*$/ { next }
    index($0, k "=") == 1 { print substr($0, length(k) + 2); exit }
  ' "$2"
}
# set_kv KEY VALUE FILE  (atomic, mode 600, value passed via ENVIRON not argv-regex)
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
# valid_host H : DNS-name-ish, no spaces/shell chars
valid_host() { [[ "$1" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]]; }
# cert_state FILE HOST STAGING(true|false) -> prints ok|missing|expired|wrong-host|staging-cert
cert_state() {
  local f="$1" host="$2" want_staging="$3"
  [[ -s "${f}" ]] || { echo missing; return; }
  openssl x509 -in "${f}" -noout -checkend "${RENEW_BEFORE_SECS}" >/dev/null 2>&1 || { echo expired; return; }
  openssl x509 -in "${f}" -noout -text 2>/dev/null | grep -qF "DNS:${host}" || { echo wrong-host; return; }
  if [[ "${want_staging}" != "true" ]] \
     && openssl x509 -in "${f}" -noout -issuer 2>/dev/null | grep -qi 'staging'; then
    echo staging-cert; return
  fi
  echo ok
}

# Generate or recover one secret into .mlops-credentials (0600) and .env. Never prints values.
ensure_secret() {
  local key="$1" kind="$2" credentials="$3" val
  val="$(get_kv "${key}" "${ENV_FILE}")"
  if [[ -n "${val}" ]]; then
    return 0
  fi
  touch "${credentials}"
  chmod 0600 "${credentials}"
  val="$(get_kv "${key}" "${credentials}")"
  if [[ -z "${val}" ]]; then
    case "${kind}" in
      fernet) val="$(openssl rand 32 | base64 | tr '+/' '-_' | tr -d '\n')" ;;
      hex32)  val="$(openssl rand -hex 32)" ;;
      hex24)  val="$(openssl rand -hex 24)" ;;
      *)      die "Unknown secret kind: ${kind}" ;;
    esac
    set_kv "${key}" "${val}" "${credentials}"
  fi
  set_kv "${key}" "${val}" "${ENV_FILE}"
}

# The backend refuses to start with a JWT_SECRET under 32 characters. Generate a missing one on the
# VM; never rotate or print an existing one.
ensure_jwt_secret() {
  local value
  value="$(get_kv JWT_SECRET "${ENV_FILE}")"
  value="${value#"${value%%[![:space:]]*}"}"
  value="${value%"${value##*[![:space:]]}"}"
  if [[ "${value}" == \"*\" || "${value}" == \'*\' ]]; then
    value="${value:1:${#value}-2}"
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
  fi
  if [[ -z "${value}" || "${value}" == *REPLACE_WITH_* ]]; then
    value="$(openssl rand -hex 32)"
    set_kv JWT_SECRET "${value}" "${ENV_FILE}"
    log "Generated JWT_SECRET (stored in .env, value redacted)."
  elif (( ${#value} < 32 )); then
    die "JWT_SECRET is shorter than 32 characters. Replace it on the VM: openssl rand -hex 32 | ${LG_BASE}/scripts/oci/set-secret.sh JWT_SECRET"
  fi
}

# --- phase: env --------------------------------------------------------------
# Write stdin to a file nginx (gid 101) can read. Goes through a regular temp file: installing
# straight from /dev/stdin over an existing file fails on some hosts.
install_nginx_file() (
  umask 077
  source_file="$(mktemp)"
  trap 'rm -f "${source_file}"' EXIT
  cat > "${source_file}"
  "${SUDO[@]}" install -T -m 0640 -o "$(id -u)" -g 101 "${source_file}" "$1"
)

phase_mlops_env() (
  umask 077
  local credentials="${COMPOSE_DIR}/.mlops-credentials"
  local htpasswd_file="${COMPOSE_DIR}/.htpasswd"
  local allowlist_file="${COMPOSE_DIR}/.mlops-allowlist.conf"
  local basic_auth basic_password password_hash allow_cidrs cidr
  local data_root

  ensure_secret GRAFANA_ADMIN_PASSWORD hex24 "${credentials}"

  basic_auth="$(get_kv MLOPS_BASIC_AUTH "${ENV_FILE}")"
  basic_auth="${basic_auth#\'}"
  basic_auth="${basic_auth%\'}"
  if [[ -z "${basic_auth}" ]]; then
    touch "${credentials}"
    chmod 0600 "${credentials}"
    basic_password="$(get_kv MLOPS_BASIC_AUTH_PASSWORD "${credentials}")"
    if [[ -z "${basic_password}" ]]; then
      basic_password="$(openssl rand -hex 24)"
      set_kv MLOPS_BASIC_AUTH_PASSWORD "${basic_password}" "${credentials}"
    fi
    password_hash="$(openssl passwd -6 -stdin <<< "${basic_password}")"
    basic_auth="mlops:${password_hash}"
    # Both Compose and Bash interpret single quotes literally, including the hash's dollar signs.
    set_kv MLOPS_BASIC_AUTH "'${basic_auth}'" "${ENV_FILE}"
  fi
  [[ "${basic_auth}" =~ ^[A-Za-z0-9_.-]+:[^[:space:]:]+$ ]] || die "MLOPS_BASIC_AUTH must contain a single htpasswd entry."
  if [[ ! -f "${htpasswd_file}" ]] || ! cmp -s "${htpasswd_file}" - <<< "${basic_auth}"; then
    install_nginx_file "${htpasswd_file}" <<< "${basic_auth}"
  fi

  allow_cidrs="$(get_kv MLOPS_ALLOW_CIDRS "${ENV_FILE}")"
  local rules=""
  if [[ -n "${allow_cidrs}" ]]; then
    local IFS=,
    for cidr in ${allow_cidrs}; do
      cidr="${cidr//[[:space:]]/}"
      [[ -z "${cidr}" ]] && continue
      [[ "${cidr}" =~ ^[0-9a-fA-F:.]+(/[0-9]{1,3})?$ ]] || die "Invalid CIDR in MLOPS_ALLOW_CIDRS: ${cidr}"
      rules+="allow ${cidr};"$'\n'
    done
    if [[ -n "${rules}" ]]; then
      rules+="deny all;"$'\n'
      install_nginx_file "${allowlist_file}" <<< "${rules}"
    fi
  fi
  # The compose bind mount needs the file even when the allow-list is off.
  if [[ -z "${rules:-}" ]]; then
    install_nginx_file "${allowlist_file}" <<< "# MLOPS_ALLOW_CIDRS is empty: no IP restriction."
  fi

  data_root="$(get_kv LG_DATA_ROOT "${ENV_FILE}")"
  data_root="${data_root:-/opt/learnguard/data}"
  "${SUDO[@]}" install -d -m 0750 -o 10001 -g 10001 "${data_root}/mlflow" "${data_root}/mlflow/artifacts"
  "${SUDO[@]}" install -d -m 0750 -o 472 -g 472 "${data_root}/grafana"
  "${SUDO[@]}" install -d -m 0750 -o 65534 -g 65534 "${data_root}/prometheus" "${data_root}/alertmanager"
  # db-stats writes, ml-exporter (same uid) reads.
  "${SUDO[@]}" install -d -m 0755 -o 10001 -g 10001 "${data_root}/mlops-dbstats"
  # Written on the VM by scripts/oci/ml-incident-vm.sh record; world-readable for ml-exporter.
  "${SUDO[@]}" install -d -m 0755 -o "$(id -u)" -g "$(id -g)" "${data_root}/incidents"
)

phase_demo_env() (
  umask 077
  local credentials="${COMPOSE_DIR}/.mlops-credentials"
  local data_root

  ensure_secret AIRFLOW_FERNET_KEY fernet "${credentials}"
  ensure_secret AIRFLOW_ADMIN_PASSWORD hex24 "${credentials}"
  ensure_secret AIRFLOW_SECRET_KEY hex32 "${credentials}"
  ensure_secret AIRFLOW_JWT_SECRET hex32 "${credentials}"
  ensure_secret AIRFLOW_DB_PASSWORD hex24 "${credentials}"
  ensure_secret LG_DEMO_ML_WRITER_PASSWORD hex24 "${credentials}"

  data_root="$(get_kv LG_DATA_ROOT "${ENV_FILE}")"
  data_root="${data_root:-/opt/learnguard/data}"
  "${SUDO[@]}" install -d -m 0755 -o 10001 -g 10001 \
    "${data_root}/artifacts-demo" "${data_root}/lake" "${data_root}/oulad_sim"
)
# Seed account credentials (advisor/admin). Never prints values, never overwrites existing ones.
# .app-accounts holds "email:password" lines (0600) so the operator can read them once over SSH.
phase_app_accounts() (
  umask 077
  local accounts="${COMPOSE_DIR}/.app-accounts"
  local role up email password saved
  for role in advisor admin; do
    up="$(tr '[:lower:]' '[:upper:]' <<< "${role}")"
    email="$(get_kv "SEED_${up}_EMAIL" "${ENV_FILE}")"
    [[ -n "${email}" ]] || email="${role}@learnguard.vn"
    password="$(get_kv "SEED_${up}_PASSWORD" "${ENV_FILE}")"
    if [[ -z "${password}" ]]; then
      # Recover from an interrupted run: reuse the password already saved for this email.
      saved=""
      [[ -f "${accounts}" ]] && saved="$(awk -F: -v e="${email}" '$1 == e { print substr($0, length(e) + 2); exit }' "${accounts}")"
      password="${saved:-$(openssl rand -hex 12)}"
      if [[ -z "${saved}" ]]; then
        touch "${accounts}"; chmod 0600 "${accounts}"
        printf '%s:%s\n' "${email}" "${password}" >> "${accounts}"
      fi
      set_kv "SEED_${up}_PASSWORD" "${password}" "${ENV_FILE}"
      log "Generated ${role} password (stored in .env and .app-accounts, value redacted)."
    fi
    set_kv "SEED_${up}_EMAIL" "${email}" "${ENV_FILE}"
  done
)

phase_env() {
  if [[ ! -f "${ENV_FILE}" ]]; then
    [[ -f "${TEMPLATE_FILE}" ]] || die "Template not found: ${TEMPLATE_FILE}"
    if docker volume inspect lg_pg_data >/dev/null 2>&1 || docker ps -a --format '{{.Names}}' | grep -qx lg-postgres; then
      die "Existing database detected but .env is missing; restore the original .env."
    fi
    log "Creating ${ENV_FILE} from template (first deploy)."
    run "${LG_BASE}/scripts/do/init-prod-secrets.sh" --env-file "${ENV_FILE}" --template "${TEMPLATE_FILE}"
  else
    log "Keeping existing ${ENV_FILE} (secrets are never rotated on an existing DB volume)."
  fi
  if [[ "${DRY_RUN}" == "true" ]]; then
    log "[DRY-RUN] Would set CORS_ORIGINS=https://${HOST} SERVER_NAME=${HOST}, blank LLM_FALLBACK_*, normalise LLM_API_KEY."
    return 0
  fi
  chmod 0600 "${ENV_FILE}"
  ensure_jwt_secret

  set_kv CORS_ORIGINS "https://${HOST}" "${ENV_FILE}"
  set_kv SERVER_NAME "${HOST}" "${ENV_FILE}"
  local model_type
  model_type="$(get_kv LG_MODEL_TYPE "${ENV_FILE}")"
  set_kv LG_MODEL_TYPE "${model_type:-logistic}" "${ENV_FILE}"
  # Advisor data exists for 2014B only; the backend default (2014J) would give every advisor 403.
  local term
  term="$(get_kv CURRENT_PRESENTATION "${ENV_FILE}")"
  set_kv CURRENT_PRESENTATION "${term:-2014B}" "${ENV_FILE}"
  set_kv LLM_FALLBACK_MODEL "" "${ENV_FILE}"
  set_kv LLM_FALLBACK_API_BASE "" "${ENV_FILE}"

  # Migrate a .env that still holds the retired OpenRouter primary to DeepSeek. The old key is
  # an OpenRouter key and is blanked so it is never sent to DeepSeek; the presenter sets the new
  # key with set-secret.sh. Values are not printed.
  if [[ "$(get_kv LLM_API_BASE "${ENV_FILE}")" == *openrouter.ai* ]]; then
    set_kv LLM_API_BASE "https://api.deepseek.com" "${ENV_FILE}"
    set_kv LLM_MODEL "deepseek/deepseek-flash" "${ENV_FILE}"
    set_kv LLM_API_KEY "" "${ENV_FILE}"
    log "Migrated LLM provider from OpenRouter to DeepSeek; the old LLM_API_KEY was cleared. Set the DeepSeek key with scripts/oci/set-secret.sh LLM_API_KEY (value redacted)."
  fi

  local llm
  llm="$(get_kv LLM_API_KEY "${ENV_FILE}")"
  if [[ -z "${llm}" || "${llm}" == *REPLACE_WITH_* ]]; then
    set_kv LLM_API_KEY "" "${ENV_FILE}"
    log "WARNING: LLM_API_KEY is empty -> LLM features degrade to the fallback_review state. Set it with scripts/oci/set-secret.sh LLM_API_KEY."
  else
    log "LLM_API_KEY already set (preserved, value redacted)."
  fi

  # Anything except the (already blanked) LLM key left as placeholder must stop the deploy here.
  local line key bad=()
  while IFS= read -r line || [[ -n "${line}" ]]; do
    [[ -z "${line}" || "${line}" =~ ^[[:space:]]*# ]] && continue
    key="${line%%=*}"
    [[ "${line#*=}" == *REPLACE_WITH_* ]] && bad+=("${key}")
  done < "${ENV_FILE}"
  [[ "${#bad[@]}" -eq 0 ]] || die "Unresolved placeholder(s) in .env: ${bad[*]}"
  phase_app_accounts
  # Always generate missing MLOps/Airflow/demo secrets and files: demo.sh up and a later
  # ENABLE_* switch need them. Existing values are never changed; nothing is started here.
  phase_mlops_env
  phase_demo_env
  log "env phase done."
}

# --- phase: tls --------------------------------------------------------------
compose_tls() {
  local compose=(docker compose --env-file "${ENV_FILE}" -f "${COMPOSE_DIR}/docker-compose.prod.yml"
    -f "${COMPOSE_DIR}/docker-compose.tls.yml")
  local mlops_on demo_on
  mlops_on="$(get_kv ENABLE_MLOPS "${ENV_FILE}")"
  demo_on="$(get_kv ENABLE_DEMO "${ENV_FILE}")"
  if [[ "${mlops_on}" == "true" || "${demo_on}" == "true" ]]; then
    compose+=(-f "${COMPOSE_DIR}/docker-compose.mlops.yml" --profile mlops)
  fi
  if [[ "${demo_on}" == "true" ]]; then
    compose+=(-f "${COMPOSE_DIR}/docker-compose.demo-stream.yml"
      -f "${COMPOSE_DIR}/docker-compose.demo-airflow.yml" --profile demo)
  fi
  "${compose[@]}" "$@"
}

install_hook_and_timer() {
  local hook=/etc/letsencrypt/renewal-hooks/deploy/learnguard-deploy.sh
  local staging_flag=""
  [[ "${STAGING}" == "true" ]] && staging_flag=" --staging"
  log "Installing renewal deploy-hook and systemd timer."
  if [[ "${DRY_RUN}" == "true" ]]; then log "[DRY-RUN] write ${hook} + learnguard-cert-renew.{service,timer}"; return 0; fi

  "${SUDO[@]}" mkdir -p "$(dirname "${hook}")"
  "${SUDO[@]}" tee "${hook}" >/dev/null <<EOF
#!/usr/bin/env bash
# Managed by LearnGuard bootstrap-app.sh - copies the renewed cert and reloads nginx.
set -euo pipefail
SRC="\${RENEWED_LINEAGE:-/etc/letsencrypt/live/${HOST}}"
install -d -m 0755 -o lgops -g lgops "${CERT_DIR}"
install -m 0644 -o lgops -g lgops "\${SRC}/fullchain.pem" "${CERT_DIR}/fullchain.pem"
install -m 0640 -o lgops -g "+${NGINX_GID}" "\${SRC}/privkey.pem" "${CERT_DIR}/privkey.pem"
docker exec lg-frontend nginx -s reload || echo "nginx reload skipped (lg-frontend not running)"
EOF
  "${SUDO[@]}" chmod 0755 "${hook}"

  # certbot's own timer would try a (now port-80-blocked) standalone renewal: replace it.
  "${SUDO[@]}" systemctl disable --now certbot.timer >/dev/null 2>&1 || true
  "${SUDO[@]}" tee /etc/systemd/system/learnguard-cert-renew.service >/dev/null <<EOF
[Unit]
Description=LearnGuard Let's Encrypt renewal for ${HOST} (webroot, no downtime)
After=docker.service network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/certbot certonly --webroot -w ${WEBROOT} -d ${HOST} --cert-name ${HOST} --non-interactive --keep-until-expiring --deploy-hook ${hook}${staging_flag}
EOF
  "${SUDO[@]}" tee /etc/systemd/system/learnguard-cert-renew.timer >/dev/null <<'EOF'
[Unit]
Description=Twice-daily LearnGuard certificate renewal check

[Timer]
OnCalendar=*-*-* 03,15:17:00
RandomizedDelaySec=1800
Persistent=true

[Install]
WantedBy=timers.target
EOF
  "${SUDO[@]}" systemctl daemon-reload
  "${SUDO[@]}" systemctl enable --now learnguard-cert-renew.timer >/dev/null
}

issue_cert() {
  command -v certbot >/dev/null 2>&1 || {
    log "Installing certbot (apt)."
    run "${SUDO[@]}" apt-get install -y -qq certbot
  }
  local args=(certonly --standalone --preferred-challenges http -d "${HOST}" --cert-name "${HOST}"
              --non-interactive --agree-tos)
  if [[ -n "${LETSENCRYPT_EMAIL:-}" ]]; then
    args+=(--email "${LETSENCRYPT_EMAIL}" --no-eff-email)
  else
    args+=(--register-unsafely-without-email)
  fi
  [[ "${STAGING}" == "true" ]] && args+=(--staging)

  local fe_was_running=false
  if docker ps --filter 'name=^lg-frontend$' --filter status=running -q 2>/dev/null | grep -q .; then
    fe_was_running=true
  fi
  if [[ "${DRY_RUN}" == "true" ]]; then
    log "[DRY-RUN] stop lg-frontend (if running) -> certbot ${args[*]} -> start lg-frontend"
    return 0
  fi
  restore_fe() { if [[ "${fe_was_running}" == "true" ]]; then docker start lg-frontend >/dev/null 2>&1 || true; fi; }
  trap restore_fe EXIT
  if [[ "${fe_was_running}" == "true" ]]; then
    log "Stopping lg-frontend briefly to free port 80 for the HTTP-01 challenge."
    docker stop lg-frontend >/dev/null
  fi
  if ! "${SUDO[@]}" certbot "${args[@]}"; then
    restore_fe; trap - EXIT
    die "certbot failed. Check: DNS ${HOST} -> this VM, tcp/80 open in the VCN security list, Let's Encrypt rate limits (5 duplicate certs/week; use --staging to test)."
  fi
  restore_fe; trap - EXIT
}

phase_tls() {
  local state
  state="$(cert_state "${CERT_DIR}/fullchain.pem" "${HOST}" "${STAGING}")"
  log "Certificate state for ${HOST}: ${state}"
  if [[ "${state}" != "ok" ]]; then
    local live="/etc/letsencrypt/live/${HOST}"
    # A valid cert may already exist in letsencrypt's store (e.g. VM rebuilt, certs/ dir empty).
    if [[ "$("${SUDO[@]}" test -s "${live}/fullchain.pem" && echo y || echo n)" == "y" ]] \
       && "${SUDO[@]}" openssl x509 -in "${live}/fullchain.pem" -noout -checkend "${RENEW_BEFORE_SECS}" >/dev/null 2>&1 \
       && [[ "${state}" == "missing" ]]; then
      log "Reusing existing certificate from ${live}."
    else
      issue_cert
    fi
    log "Copying certificate to ${CERT_DIR}."
    if [[ "${DRY_RUN}" != "true" ]]; then
      install -d -m 0755 "${CERT_DIR}"
      "${SUDO[@]}" install -m 0644 -o "$(id -u)" -g "$(id -g)" "/etc/letsencrypt/live/${HOST}/fullchain.pem" "${CERT_DIR}/fullchain.pem"
      "${SUDO[@]}" install -m 0640 -o "$(id -u)" -g "+${NGINX_GID}" "/etc/letsencrypt/live/${HOST}/privkey.pem" "${CERT_DIR}/privkey.pem"
    fi
  else
    log "Valid certificate present - skipping issuance."
    run "${SUDO[@]}" chgrp "+${NGINX_GID}" "${CERT_DIR}/privkey.pem"
    run "${SUDO[@]}" chmod 0640 "${CERT_DIR}/privkey.pem"
  fi

  install_hook_and_timer

  [[ -f "${COMPOSE_DIR}/docker-compose.tls.yml" ]] || die "Missing ${COMPOSE_DIR}/docker-compose.tls.yml"
  log "Enabling ENABLE_TLS=true and re-applying compose with the TLS overlay."
  if [[ "${DRY_RUN}" == "true" ]]; then log "[DRY-RUN] compose up -d --no-deps frontend"; return 0; fi
  set_kv ENABLE_TLS true "${ENV_FILE}"
  mkdir -p "${WEBROOT}" 2>/dev/null || "${SUDO[@]}" mkdir -p "${WEBROOT}"
  compose_tls up -d --no-deps frontend
  local i
  for ((i=0; i<30; i++)); do
    if curl -fsSk --max-time 5 --resolve "${HOST}:443:127.0.0.1" "https://${HOST}/healthz" >/dev/null 2>&1; then
      log "HTTPS is serving on this VM (${HOST}:443)."
      return 0
    fi
    sleep 2
  done
  die "HTTPS did not come up after enabling TLS (docker logs lg-frontend)."
}

main() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -h|--help) usage; exit 0 ;;
      --phase) [[ $# -ge 2 ]] || die "--phase requires env|tls"; PHASE="$2"; shift 2 ;;
      --host) [[ $# -ge 2 ]] || die "--host requires a value"; HOST="$2"; shift 2 ;;
      --staging) STAGING=true; shift ;;
      --dry-run) DRY_RUN=true; shift ;;
      *) usage >&2; die "Unknown option: $1" ;;
    esac
  done
  [[ "${PHASE}" == "env" || "${PHASE}" == "tls" ]] || { usage >&2; die "--phase must be env or tls"; }
  [[ -n "${HOST}" ]] || die "--host is required"
  valid_host "${HOST}" || die "Invalid --host: ${HOST}"
  case "${PHASE}" in
    env) phase_env ;;
    tls) phase_tls ;;
  esac
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
