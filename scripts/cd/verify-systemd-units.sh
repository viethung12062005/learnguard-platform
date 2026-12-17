#!/usr/bin/env bash
# =============================================================================
# LearnGuard - static check of the monitoring systemd units (CI, no root, no systemd running).
#
# Usage: verify-systemd-units.sh [<unit-dir>]     default: deploy/oci/systemd
#
# 1. Static rules (always): service has [Unit]/[Service]/ExecStart with an absolute path under
#    /opt/learnguard that exists in the repo; timer has [Timer] with OnCalendar and [Install]
#    WantedBy=timers.target; the timer's Unit= (if set) names the service next to it.
# 2. systemd-analyze verify (when available) on a staged copy where /opt/learnguard points to the
#    checkout and User=/Group= are removed (the runner has no lgops account).
# Exit 1 on any finding.
# =============================================================================
set -euo pipefail

dir="${1:-deploy/oci/systemd}"
service="${dir}/learnguard-monitoring.service"
timer="${dir}/learnguard-monitoring.timer"
rc=0
bad() { printf 'verify-systemd-units: %s\n' "$*" >&2; rc=1; }

[[ -f "${service}" ]] || { bad "missing ${service}"; exit 1; }
[[ -f "${timer}" ]] || { bad "missing ${timer}"; exit 1; }

for section in '[Unit]' '[Service]'; do
  grep -qxF "${section}" "${service}" || bad "${service}: no ${section} section"
done
for section in '[Unit]' '[Timer]' '[Install]'; do
  grep -qxF "${section}" "${timer}" || bad "${timer}: no ${section} section"
done
grep -qE '^OnCalendar=.+' "${timer}" || bad "${timer}: no OnCalendar="
grep -qE '^WantedBy=timers\.target$' "${timer}" || bad "${timer}: no WantedBy=timers.target"
if grep -qE '^Unit=' "${timer}"; then
  grep -qxF 'Unit=learnguard-monitoring.service' "${timer}" || bad "${timer}: Unit= must be learnguard-monitoring.service"
fi

exec_lines="$(grep -E '^ExecStart=' "${service}" || true)"
[[ -n "${exec_lines}" ]] || bad "${service}: no ExecStart="
while IFS= read -r line; do
  [[ -n "${line}" ]] || continue
  cmd="${line#ExecStart=}"
  cmd="${cmd#[-@+!:]}"
  prog="${cmd%% *}"
  if [[ "${prog}" != /* ]]; then bad "${service}: ExecStart must be an absolute path (${prog})"; continue; fi
  if [[ "${prog}" == /opt/learnguard/* && ! -f "${prog/#\/opt\/learnguard/.}" ]]; then
    bad "${service}: ${prog} does not exist in the repo"
  fi
done <<<"${exec_lines}"

if command -v systemd-analyze >/dev/null 2>&1; then
  stage="$(mktemp -d)"
  trap 'rm -rf "${stage}"' EXIT
  root="$(pwd)"
  for unit in "${service}" "${timer}"; do
    sed -e "s#/opt/learnguard#${root}#g" -e '/^User=/d' -e '/^Group=/d' "${unit}" > "${stage}/${unit##*/}"
  done
  rc_an=0
  out="$(systemd-analyze verify --man=no "${stage}/learnguard-monitoring.service" "${stage}/learnguard-monitoring.timer" 2>&1)" || rc_an=$?
  # Units that exist only on the VM (docker.service, ...) are not a defect of our files.
  real="$(printf '%s\n' "${out}" | grep -vE 'Unit [A-Za-z0-9@._:-]+ not found' | grep -v '^$' || true)"
  if [[ -n "${real}" ]]; then
    if [[ "${rc_an}" -ne 0 ]]; then bad "systemd-analyze verify failed:"; fi
    printf '%s\n' "${real}" >&2
  fi
  [[ -z "${out}" ]] || echo "systemd-analyze note: $(printf '%s' "${out}" | head -n 1)"
else
  echo "systemd-analyze not available: static checks only"
fi

[[ "${rc}" -eq 0 ]] && echo "monitoring units OK"
exit "${rc}"
