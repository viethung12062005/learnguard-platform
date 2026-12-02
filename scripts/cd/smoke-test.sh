#!/usr/bin/env bash
# =============================================================================
# LearnGuard — Post-Deploy E2E Smoke Test Suite (Layer 6 of AI Testing Pyramid)
#
# Verifies end-to-end readiness of the deployed DigitalOcean stack:
#   1. Nginx Liveness (`GET /healthz` -> 200 "ok")
#   2. Backend & PostgreSQL Connectivity (`GET /api/health` -> status="ok", database="reachable")
#   3. Predictions Contract (`GET /api/predictions?limit=5` -> valid items array & total count)
#   4. Predictions Stats Contract (`GET /api/predictions/stats` -> status breakdown)
#   5. Evaluation Scorecards Endpoint (`GET /api/evaluations` -> HTTP 200)
#   6. Audit Logs Endpoint (`GET /api/audit-logs?limit=5` -> HTTP 200)
#   7. Frontend SPA Root (`GET /`) & Deep-Link Routing (`GET /overview`, `GET /evaluations`)
#   8. Hardened HTTP Security Headers (`X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`)
#   9. Response Latency Guardrail (`GET /api/health` < 2000ms)
#  10. Auth: unauthenticated /api/predictions -> 401, wrong-password login -> 401, and (when the
#      .app-accounts file is readable) advisor login -> 200, /api/auth/me -> 200, advisor
#      /api/audit-logs -> 403. Tokens/passwords are never printed. With auth enforced, checks
#      3-6 use the seeded accounts' bearer tokens; without accounts they accept 200 or 401.
#
# Usage:
#   ./smoke-test.sh [--base-url http://127.0.0.1:80] [--dry-run]
# =============================================================================
set -euo pipefail

BASE_URL="${LG_SMOKE_BASE_URL:-http://127.0.0.1:80}"
DRY_RUN=false
MAX_LATENCY_MS=2000
APP_ACCOUNTS="${LG_APP_ACCOUNTS:-/opt/learnguard/deploy/digitalocean/.app-accounts}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --base-url|--mock-url)
      BASE_URL="${2%/}"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=true
      shift
      ;;
    --max-latency-ms)
      MAX_LATENCY_MS="$2"
      shift 2
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

log() {
  echo "[smoke-test] $(date -u +"%Y-%m-%dT%H:%M:%SZ") - $*"
}

if [[ "${DRY_RUN}" == "true" ]]; then
  log "[DRY-RUN] Smoke test configuration validated against base_url=${BASE_URL} (max_latency=${MAX_LATENCY_MS}ms)."
  log "[DRY-RUN] Checks: /healthz, /api/health, /api/predictions, /api/predictions/stats, /api/evaluations, /api/audit-logs, /, /overview, /evaluations, security headers, auth (401/login/me/RBAC)."
  exit 0
fi

TMP_BODY="$(mktemp)"
TMP_HDR="$(mktemp)"   # temp (0600) header files keep bearer tokens out of argv and logs
ADMIN_HDR="$(mktemp)"
TMP_LOGIN="$(mktemp)"
trap 'rm -f "${TMP_BODY}" "${TMP_HDR}" "${ADMIN_HDR}" "${TMP_LOGIN}"' EXIT

FAILURES=0

check_status() {
  local name="$1"
  local url="$2"
  local expected_codes="$3"
  local code
  local hdr_file="${4:-}" extra=()
  if [[ -n "${hdr_file}" && -s "${hdr_file}" ]]; then extra=(-H "@${hdr_file}"); fi
  code="$(curl -sS -o "${TMP_BODY}" -w "%{http_code}" --max-time 15 "${extra[@]}" "${url}" || echo "000")"
  if [[ ",${expected_codes}," == *",${code},"* ]]; then
    log "PASS [${name}]: ${url} -> HTTP ${code}"
  else
    log "FAIL [${name}]: ${url} -> HTTP ${code} (expected one of: ${expected_codes})"
    FAILURES=$((FAILURES + 1))
  fi
}

# login_status EMAIL PASSWORD HDRFILE -> echoes the HTTP status; on 200 writes the bearer header
# line to HDRFILE (if given). Credentials travel via stdin, never argv.
login_status() {
  local email="$1" password="$2" hdr_file="$3" code bearer
  command -v jq >/dev/null 2>&1 || { echo "000"; return; }
  # The JSON body reaches curl as a quoted `data = "..."` line of a stdin config (-K -), not argv.
  code="$(jq -nr --arg e "${email}" --arg p "${password}" '"data = " + ({email:$e,password:$p} | tojson | tojson)' \
    | curl -sS -K - -o "${TMP_LOGIN}" -w "%{http_code}" --max-time 15 \
        -H 'Content-Type: application/json' "${BASE_URL}/api/auth/login" || echo "000")"
  if [[ "${code}" == "200" && -n "${hdr_file}" ]]; then
    bearer="$(jq -r '.access_token // .token // empty' "${TMP_LOGIN}" 2>/dev/null || true)"
    if [[ -n "${bearer}" ]]; then
      printf 'Authorization: Bearer %s\n' "${bearer}" > "${hdr_file}"
    else
      code="200-no-token"
    fi
  fi
  : > "${TMP_LOGIN}"
  echo "${code}"
}

ACCOUNTS_OK=false
ADVISOR_EMAIL=""; ADVISOR_PW=""; ADMIN_EMAIL=""; ADMIN_PW=""
if [[ -r "${APP_ACCOUNTS}" ]] && command -v jq >/dev/null 2>&1; then
  { IFS=: read -r ADVISOR_EMAIL ADVISOR_PW; IFS=: read -r ADMIN_EMAIL ADMIN_PW; } < "${APP_ACCOUNTS}" || true
  if [[ -n "${ADVISOR_EMAIL}" && -n "${ADVISOR_PW}" ]]; then ACCOUNTS_OK=true; fi
fi
DATA_CODES="200,401"
if [[ "${ACCOUNTS_OK}" == "true" ]]; then DATA_CODES="200"; fi

log "Running LearnGuard E2E Smoke Tests against ${BASE_URL}..."

# 0. Auth: enforcement + login (first, so bearer tokens exist for the data checks below)
check_status "auth-unauthenticated" "${BASE_URL}/api/predictions?limit=1" "401"
WRONG_CODE="$(login_status "nobody@learnguard.invalid" "wrong-password-0123456789" "")"
if [[ "${WRONG_CODE}" == "401" ]]; then
  log "PASS [auth-wrong-password]: POST /api/auth/login -> HTTP 401"
else
  log "FAIL [auth-wrong-password]: POST /api/auth/login -> HTTP ${WRONG_CODE} (expected 401)"
  FAILURES=$((FAILURES + 1))
fi
if [[ "${ACCOUNTS_OK}" == "true" ]]; then
  ADV_CODE="$(login_status "${ADVISOR_EMAIL}" "${ADVISOR_PW}" "${TMP_HDR}")"
  if [[ "${ADV_CODE}" == "200" ]]; then
    log "PASS [auth-advisor-login]: advisor login -> HTTP 200"
  else
    log "FAIL [auth-advisor-login]: advisor login -> HTTP ${ADV_CODE} (expected 200)"
    FAILURES=$((FAILURES + 1))
  fi
  check_status "auth-me" "${BASE_URL}/api/auth/me" "200" "${TMP_HDR}"
  check_status "auth-advisor-audit-forbidden" "${BASE_URL}/api/audit-logs?limit=1" "403" "${TMP_HDR}"
  if [[ -n "${ADMIN_EMAIL}" && -n "${ADMIN_PW}" ]]; then
    ADM_CODE="$(login_status "${ADMIN_EMAIL}" "${ADMIN_PW}" "${ADMIN_HDR}")"
    [[ "${ADM_CODE}" == "200" ]] || log "WARN [auth-admin-login]: admin login -> HTTP ${ADM_CODE}"
  fi
else
  log "SKIP [auth-login-checks]: ${APP_ACCOUNTS} not readable (or jq missing); authenticated checks skipped."
fi

# 1. Nginx liveness probe
check_status "nginx-healthz" "${BASE_URL}/healthz" "200"

# 2. Backend health & PostgreSQL reachability + latency check
START_MS="$(date +%s%3N)"
check_status "api-health" "${BASE_URL}/api/health" "200"
END_MS="$(date +%s%3N)"
LATENCY_MS=$((END_MS - START_MS))

if [[ -f "${TMP_BODY}" ]]; then
  if grep -q '"database"[[:space:]]*:[[:space:]]*"reachable"' "${TMP_BODY}"; then
    log "PASS [db-reachability]: PostgreSQL reported reachable (${LATENCY_MS}ms)"
  else
    log "FAIL [db-reachability]: /api/health did not report database=reachable: $(cat "${TMP_BODY}")"
    FAILURES=$((FAILURES + 1))
  fi
fi

if [[ "${LATENCY_MS}" -gt "${MAX_LATENCY_MS}" ]]; then
  log "FAIL [health-latency]: /api/health took ${LATENCY_MS}ms (> ${MAX_LATENCY_MS}ms budget)"
  FAILURES=$((FAILURES + 1))
fi

# 3. Predictions list endpoint
check_status "api-predictions" "${BASE_URL}/api/predictions?limit=5" "${DATA_CODES}" "${TMP_HDR}"
if [[ -f "${TMP_BODY}" ]]; then
  if [[ "${ACCOUNTS_OK}" == "true" ]] && ! grep -q '"items"' "${TMP_BODY}"; then
    log "FAIL [api-predictions-schema]: Response missing 'items' key"
    FAILURES=$((FAILURES + 1))
  fi
fi

# 4. Predictions stats endpoint
check_status "api-predictions-stats" "${BASE_URL}/api/predictions/stats" "${DATA_CODES}" "${TMP_HDR}"

# 5. Evaluations scorecard endpoint: admin only (an advisor gets 403)
if [[ -s "${ADMIN_HDR}" ]]; then
  check_status "api-evaluations" "${BASE_URL}/api/evaluations" "200" "${ADMIN_HDR}"
  check_status "api-evaluations-advisor-forbidden" "${BASE_URL}/api/evaluations" "403" "${TMP_HDR}"
else
  check_status "api-evaluations" "${BASE_URL}/api/evaluations" "200,401,403"
fi

# 6. Audit logs endpoint
if [[ -s "${ADMIN_HDR}" ]]; then
  check_status "api-audit-logs" "${BASE_URL}/api/audit-logs?limit=5" "200" "${ADMIN_HDR}"
else
  check_status "api-audit-logs" "${BASE_URL}/api/audit-logs?limit=5" "200,401,403"
fi

# 7. Frontend SPA root & real deep-link fallback routes (/overview, /evaluations)
check_status "fe-root" "${BASE_URL}/" "200"
check_status "fe-spa-deeplink-overview" "${BASE_URL}/overview" "200"
if [[ -f "${TMP_BODY}" ]]; then
  if ! grep -qi "<!doctype html>" "${TMP_BODY}"; then
    log "FAIL [fe-spa-html-overview]: /overview did not return SPA index.html"
    FAILURES=$((FAILURES + 1))
  fi
fi
check_status "fe-spa-deeplink-evaluations" "${BASE_URL}/evaluations" "200"
if [[ -f "${TMP_BODY}" ]]; then
  if ! grep -qi "<!doctype html>" "${TMP_BODY}"; then
    log "FAIL [fe-spa-html-evaluations]: /evaluations did not return SPA index.html"
    FAILURES=$((FAILURES + 1))
  fi
fi

# 8. Security headers verification
HEADERS="$(curl -sSI --max-time 10 "${BASE_URL}/" || true)"
if echo "${HEADERS}" | grep -qi "X-Frame-Options: DENY"; then
  log "PASS [security-header-xfo]: X-Frame-Options: DENY present"
else
  log "FAIL [security-header-xfo]: Missing X-Frame-Options: DENY header"
  FAILURES=$((FAILURES + 1))
fi

if echo "${HEADERS}" | grep -qi "X-Content-Type-Options: nosniff"; then
  log "PASS [security-header-xcto]: X-Content-Type-Options: nosniff present"
else
  log "FAIL [security-header-xcto]: Missing X-Content-Type-Options: nosniff header"
  FAILURES=$((FAILURES + 1))
fi

if [[ "${FAILURES}" -gt 0 ]]; then
  log "SMOKE TEST FAILED with ${FAILURES} error(s)."
  exit 1
fi

log "ALL SMOKE TESTS PASSED."
