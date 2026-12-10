#!/usr/bin/env bash
# =============================================================================
# LearnGuard (OCI) - install and verify the daily monitoring timer ON the VM.
# Invoked by cd-oci-prod.yml through OCI Run Command (needs root, as install-monitoring-timer.sh does) after a successful deploy.
#
# Usage: verify-monitoring-timer.sh [--install] [--sha <git-sha40>]
#   --install  run scripts/oci/install-monitoring-timer.sh first (idempotent)
#   --sha      the release that was just deployed; refuse if /opt/learnguard/repo is not at it
#
# Checks (each failure prints "[monitoring] FAIL: <reason>" and exits 1):
#   - scripts/cd/monitoring-daily.sh and the two units are present in $LG_BASE
#   - the installed units in $LG_SYSTEMD_DIR are byte-identical to the deployed ones
#   - learnguard-monitoring.timer is enabled and active and has a next trigger time
# The last line is "[monitoring] OK next=<time>" on success. Output stays short because
# OCI Run Command keeps only the first ~1 KB of stdout. Nothing here touches the application.
#
# Environment (tests): LG_BASE, LG_SYSTEMD_DIR, SYSTEMCTL
# =============================================================================
set -euo pipefail

LG_BASE="${LG_BASE:-/opt/learnguard}"
LG_SYSTEMD_DIR="${LG_SYSTEMD_DIR:-/etc/systemd/system}"
SYSTEMCTL="${SYSTEMCTL:-systemctl}"
TIMER="learnguard-monitoring.timer"
SERVICE="learnguard-monitoring.service"
UNIT_SRC="${LG_BASE}/deploy/oci/systemd"

INSTALL=false
SHA=""

say() { printf '[monitoring] %s\n' "$*"; }
fail() { say "FAIL: $*"; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --install) INSTALL=true; shift ;;
    --sha) [[ $# -ge 2 ]] || fail "--sha requires a value"; SHA="$2"; shift 2 ;;
    -h|--help) sed -n '2,19p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) fail "unknown option: $1" ;;
  esac
done

if [[ -n "${SHA}" ]]; then
  [[ "${SHA}" =~ ^[0-9a-f]{40}$ ]] || fail "--sha must be a 40-char lowercase hex commit"
  head_sha="$(git -c safe.directory="${LG_BASE}/repo" -C "${LG_BASE}/repo" rev-parse HEAD 2>/dev/null || true)"
  [[ "${head_sha}" == "${SHA}" ]] || fail "VM checkout is ${head_sha:0:12}, expected ${SHA:0:12}; deploy did not finish"
fi

for file in \
  "${LG_BASE}/scripts/cd/monitoring-daily.sh" \
  "${LG_BASE}/scripts/oci/install-monitoring-timer.sh" \
  "${UNIT_SRC}/${SERVICE}" \
  "${UNIT_SRC}/${TIMER}"; do
  [[ -f "${file}" ]] || fail "missing on the VM: ${file#"${LG_BASE}"/}"
done

if [[ "${INSTALL}" == "true" ]]; then
  bash "${LG_BASE}/scripts/oci/install-monitoring-timer.sh" >&2 || fail "install-monitoring-timer.sh exited with $?"
fi

for unit in "${SERVICE}" "${TIMER}"; do
  [[ -f "${LG_SYSTEMD_DIR}/${unit}" ]] || fail "${unit} is not installed in ${LG_SYSTEMD_DIR}"
  cmp -s "${UNIT_SRC}/${unit}" "${LG_SYSTEMD_DIR}/${unit}" || fail "${unit} differs from the deployed copy"
done

enabled="$("${SYSTEMCTL}" is-enabled "${TIMER}" 2>&1 || true)"
[[ "${enabled}" == "enabled" ]] || fail "is-enabled ${TIMER} = ${enabled:-<empty>}"
active="$("${SYSTEMCTL}" is-active "${TIMER}" 2>&1 || true)"
[[ "${active}" == "active" ]] || fail "is-active ${TIMER} = ${active:-<empty>}"
next="$("${SYSTEMCTL}" show --property=NextElapseUSecRealtime --value "${TIMER}" 2>/dev/null || true)"
case "${next}" in ""|"n/a"|"0") fail "${TIMER} has no next trigger time" ;; esac

say "OK next=${next}"
