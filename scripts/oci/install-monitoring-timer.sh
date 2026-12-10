#!/usr/bin/env bash
# Install and enable the daily monitoring timer ON the VM. A human runs this once, as root:
#   sudo /opt/learnguard/scripts/oci/install-monitoring-timer.sh [--dry-run]
#   sudo /opt/learnguard/scripts/oci/install-monitoring-timer.sh --uninstall   (disable and remove)
# Idempotent: units are copied only when they differ, enable --now is harmless when already enabled.
# --dry-run prints every action and changes nothing. Nothing here touches a running deploy.
set -euo pipefail

LG_BASE="${LG_BASE:-/opt/learnguard}"
SRC="${LG_BASE}/deploy/oci/systemd"
UNIT_DIR="${LG_UNIT_DIR:-/etc/systemd/system}"
RUN_USER="${LG_MON_USER:-lgops}"
LOG_DIR="${LG_DATA_ROOT:-${LG_BASE}/data}/artifacts/monitoring/logs"
DRY_RUN=false
UNINSTALL=false
for arg in "$@"; do
  case "${arg}" in
    --dry-run) DRY_RUN=true ;;
    --uninstall) UNINSTALL=true ;;
    -h|--help) sed -n '2,6p' "$0"; exit 0 ;;
    *) echo "Usage: $0 [--dry-run] [--uninstall]" >&2; exit 2 ;;
  esac
done

act() { # print the action; run it unless --dry-run
  if [[ "${DRY_RUN}" == true ]]; then printf '[dry-run] %s\n' "$*"; else printf '+ %s\n' "$*"; "$@"; fi
}

if [[ "${DRY_RUN}" == false && "${EUID}" -ne 0 ]]; then
  echo "ERROR: run as root (sudo), or use --dry-run" >&2; exit 1
fi

if [[ "${UNINSTALL}" == true ]]; then
  act systemctl disable --now learnguard-monitoring.timer || true
  act rm -f "${UNIT_DIR}/learnguard-monitoring.service" "${UNIT_DIR}/learnguard-monitoring.timer"
  act systemctl daemon-reload
  echo "Removed. Logs and monitoring files are kept."
  exit 0
fi

for unit in learnguard-monitoring.service learnguard-monitoring.timer; do
  if [[ ! -f "${SRC}/${unit}" ]]; then
    echo "$([[ "${DRY_RUN}" == true ]] && echo WARNING || echo ERROR): ${SRC}/${unit} not found (deploy first)" >&2
    [[ "${DRY_RUN}" == true ]] || exit 1
  fi
done
if [[ ! -x "${LG_BASE}/scripts/cd/monitoring-daily.sh" ]]; then
  echo "$([[ "${DRY_RUN}" == true ]] && echo WARNING || echo ERROR): ${LG_BASE}/scripts/cd/monitoring-daily.sh missing or not executable" >&2
  [[ "${DRY_RUN}" == true ]] || exit 1
fi
if [[ "${DRY_RUN}" == false ]]; then
  id "${RUN_USER}" >/dev/null 2>&1 || { echo "ERROR: user ${RUN_USER} does not exist" >&2; exit 1; }
fi

# The artifacts are owned by uid 10001 (the ml-worker); lgops needs only its own log directory.
act install -d -o "${RUN_USER}" -g "${RUN_USER}" -m 0755 "${LOG_DIR}"
changed=false
for unit in learnguard-monitoring.service learnguard-monitoring.timer; do
  if [[ -f "${UNIT_DIR}/${unit}" ]] && cmp -s "${SRC}/${unit}" "${UNIT_DIR}/${unit}"; then
    echo "unchanged: ${UNIT_DIR}/${unit}"
  else
    act install -m 0644 "${SRC}/${unit}" "${UNIT_DIR}/${unit}"; changed=true
  fi
done
if [[ "${changed}" == true ]]; then act systemctl daemon-reload; fi
act systemctl enable --now learnguard-monitoring.timer
echo "Done. Check: systemctl list-timers learnguard-monitoring.timer"
