#!/usr/bin/env bash
# =============================================================================
# LearnGuard (OCI) — run a shell script on the VM through the OCI Run Command
# (Oracle Cloud Agent "Compute Instance Run Command"). No SSH, port 22 stays closed.
#
# Usage:
#   remote-run.sh --instance-id <OCID> --command-file <file> \
#                 [--timeout 1800] [--tail 80] [--compartment-id <OCID>] [--display-name N]
#
#   --instance-id      Target instance OCID (required)
#   --command-file     Local file with the shell text to run on the VM (required).
#                      Must be < 3072 bytes and must NOT contain secrets (OCI stores it).
#   --timeout          Agent execution timeout in seconds, 1..7200 (default 1800).
#                      The timer starts when the agent starts the command.
#   --tail             Print only the last N lines of the output (default 80, 0 = all)
#   --compartment-id   Compartment of the instance. Default: $OCI_COMPARTMENT_ID, else looked
#                      up from the instance, else $OCI_CLI_TENANCY (root compartment).
#   --display-name     Command display name (default: learnguard-deploy-<UTC timestamp>)
#   -h, --help         Show this help
#
# Auth (environment only; values are never printed):
#   OCI_CLI_USER  OCI_CLI_FINGERPRINT  OCI_CLI_KEY_CONTENT  OCI_CLI_TENANCY  OCI_CLI_REGION
# Test hooks: OCI_BIN (default "oci"), RR_POLL_MIN / RR_POLL_MAX (seconds), RR_DELIVERY_WAIT.
#
# Exit codes: 0 SUCCEEDED | 1 command FAILED/TIMED_OUT/CANCELED or error | 2 usage
# =============================================================================
set -euo pipefail

OCI_BIN="${OCI_BIN:-oci}"
export SUPPRESS_LABEL_WARNING=True
export OCI_CLI_SUPPRESS_FILE_PERMISSIONS_WARNING=True
MAX_CMD_BYTES=3072

log() { printf '[remote-run] %s - %s\n' "$(date -u +%H:%M:%S)" "$*" >&2; }
die() { log "ERROR: $*"; exit "${2:-1}"; }
usage() { sed -n '2,25p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

# --- pure helpers (unit-tested) ----------------------------------------------

# lifecycle_state <json>  -> ACCEPTED|IN_PROGRESS|SUCCEEDED|FAILED|TIMED_OUT|CANCELED|""
lifecycle_state() {
  jq -r '(.data["lifecycle-state"] // .data.lifecycleState // "") | ascii_upcase' <<<"$1" 2>/dev/null || true
}
# exec_exit_code <json> -> integer or ""
exec_exit_code() {
  jq -r '(.data.content["exit-code"] // .data.content.exitCode // "") | tostring' <<<"$1" 2>/dev/null || true
}
# exec_message <json> -> agent message (often the failure reason)
exec_message() {
  jq -r '(.data.content.message // "")' <<<"$1" 2>/dev/null || true
}
# exec_text <json> -> command stdout/stderr text
exec_text() {
  jq -r '(.data.content.text // "")' <<<"$1" 2>/dev/null || true
}
# is_terminal <STATE>
is_terminal() {
  case "$1" in SUCCEEDED|FAILED|TIMED_OUT|CANCELED) return 0 ;; *) return 1 ;; esac
}
# created_command_id <json> -> OCID of the created command
created_command_id() {
  jq -r '.data.id // ""' <<<"$1" 2>/dev/null || true
}
# print_output <text> <tail-lines>  (caps at 20000 chars)
print_output() {
  local text="$1" tail_n="$2"
  if [[ "${tail_n}" -gt 0 ]]; then
    text="$(printf '%s\n' "${text}" | tail -n "${tail_n}")"
  fi
  printf '%s\n' "${text}" | head -c 20000
}
# build_content_file <command-file> <out-json>
build_content_file() {
  jq -n --rawfile t "$1" \
    '{source:{sourceType:"TEXT",text:$t},output:{outputType:"TEXT"}}' > "$2"
}

# --- main --------------------------------------------------------------------
main() {
  local instance_id="" command_file="" timeout=1800 tail_n=80 compartment_id="${OCI_COMPARTMENT_ID:-}"
  local display_name
  display_name="learnguard-deploy-$(date -u +%Y%m%dT%H%M%SZ)"

  while [[ $# -gt 0 ]]; do
    case "$1" in
      -h|--help) usage; exit 0 ;;
      --instance-id) [[ $# -ge 2 ]] || die "--instance-id requires a value" 2; instance_id="$2"; shift 2 ;;
      --command-file) [[ $# -ge 2 ]] || die "--command-file requires a value" 2; command_file="$2"; shift 2 ;;
      --timeout) [[ $# -ge 2 ]] || die "--timeout requires a value" 2; timeout="$2"; shift 2 ;;
      --tail) [[ $# -ge 2 ]] || die "--tail requires a value" 2; tail_n="$2"; shift 2 ;;
      --compartment-id) [[ $# -ge 2 ]] || die "--compartment-id requires a value" 2; compartment_id="$2"; shift 2 ;;
      --display-name) [[ $# -ge 2 ]] || die "--display-name requires a value" 2; display_name="$2"; shift 2 ;;
      *) usage >&2; die "Unknown option: $1" 2 ;;
    esac
  done

  # `auto` (default for CD) finds the running VM by display name, so pause -> resume (new OCID) needs no manual step.
  [[ -n "${instance_id}" ]] || instance_id="auto"
  if [[ "${instance_id}" == "auto" ]]; then
    command -v "${OCI_BIN}" >/dev/null 2>&1 || die "OCI CLI '${OCI_BIN}' not found"
    local inst_name="${OCI_INSTANCE_NAME:-learnguard-prod-vm}" lookup_comp="${compartment_id:-${OCI_CLI_TENANCY:-}}"
    [[ -n "${lookup_comp}" ]] || die "OCI_CLI_TENANCY is not set" 2
    instance_id="$("${OCI_BIN}" compute instance list --compartment-id "${lookup_comp}" --display-name "${inst_name}" \
      --lifecycle-state RUNNING --query 'data[0].id' --raw-output 2>/dev/null || true)"
    [[ "${instance_id}" == ocid1.instance.* ]] || die "No RUNNING instance named '${inst_name}' found (is the VM paused? run the infra workflow: resume)"
    log "Resolved instance '${inst_name}' -> ${instance_id##*.}"
  fi
  [[ "${instance_id}" == ocid1.instance.* ]] || die "--instance-id must be an instance OCID or 'auto'" 2
  [[ -f "${command_file}" ]] || die "--command-file not found: ${command_file}" 2
  [[ "${timeout}" =~ ^[0-9]+$ && "${timeout}" -ge 1 && "${timeout}" -le 7200 ]] || die "--timeout must be 1..7200" 2
  [[ "${tail_n}" =~ ^[0-9]+$ ]] || die "--tail must be a non-negative integer" 2
  local size
  size="$(wc -c < "${command_file}")"
  [[ "${size}" -gt 0 && "${size}" -lt "${MAX_CMD_BYTES}" ]] || die "command file must be 1..$((MAX_CMD_BYTES - 1)) bytes (got ${size})" 2
  local v
  for v in OCI_CLI_USER OCI_CLI_FINGERPRINT OCI_CLI_KEY_CONTENT OCI_CLI_TENANCY OCI_CLI_REGION; do
    [[ -n "${!v:-}" ]] || die "Environment variable ${v} is not set" 2
  done
  command -v jq >/dev/null 2>&1 || die "jq is required"
  command -v "${OCI_BIN}" >/dev/null 2>&1 || die "OCI CLI '${OCI_BIN}' not found"

  # Deliberately NOT `local`: the EXIT trap fires after main() returns, when a local ${tmp}
  # is out of scope and `set -u` aborts with "tmp: unbound variable" (exit 1 after success).
  tmp="$(mktemp -d)"
  trap 'rm -rf "${tmp}"' EXIT

  # Resolve the compartment of the instance (the command must live there).
  if [[ -z "${compartment_id}" ]]; then
    if out="$("${OCI_BIN}" compute instance get --instance-id "${instance_id}" 2>/dev/null)"; then
      compartment_id="$(jq -r '.data["compartment-id"] // .data.compartmentId // ""' <<<"${out}")"
    fi
    [[ -n "${compartment_id}" ]] || { compartment_id="${OCI_CLI_TENANCY}"; log "Using tenancy root as compartment."; }
  fi

  build_content_file "${command_file}" "${tmp}/content.json"
  printf '{"instanceId":"%s"}' "${instance_id}" > "${tmp}/target.json"

  log "Creating Run Command (timeout=${timeout}s, ${size} bytes) on ${instance_id##*.}..."
  local create_json cmd_id
  create_json="$("${OCI_BIN}" instance-agent command create \
      --compartment-id "${compartment_id}" \
      --timeout-in-seconds "${timeout}" \
      --target "file://${tmp}/target.json" \
      --content "file://${tmp}/content.json" \
      --display-name "${display_name}")" || die "oci instance-agent command create failed"
  cmd_id="$(created_command_id "${create_json}")"
  [[ "${cmd_id}" == ocid1.instanceagentcommand.* ]] || die "Could not read command id from create response"
  log "Command created: ${cmd_id}"

  # --- poll with backoff -----------------------------------------------------
  local poll_min="${RR_POLL_MIN:-3}" poll_max="${RR_POLL_MAX:-15}" delivery_wait="${RR_DELIVERY_WAIT:-600}"  # the agent polls every ~3-4 min; 300 s gave false "not picked up" errors
  local interval="${poll_min}" start now elapsed=0 last_ok started_running=false
  local state="" exec_json="" last_state=""
  start="$(date +%s)"; last_ok="${start}"
  local deadline=$(( start + timeout + delivery_wait ))

  while :; do
    now="$(date +%s)"; elapsed=$(( now - start ))
    if exec_json="$("${OCI_BIN}" instance-agent command-execution get \
          --command-id "${cmd_id}" --instance-id "${instance_id}" 2>"${tmp}/get.err")"; then
      last_ok="${now}"
      state="$(lifecycle_state "${exec_json}")"
      [[ "${state}" == "IN_PROGRESS" ]] && started_running=true
      if [[ "${state}" != "${last_state}" ]]; then
        log "state=${state:-unknown} (+${elapsed}s)"
        last_state="${state}"
      fi
      if is_terminal "${state}"; then break; fi
    else
      # The execution record can be missing for a few seconds after create.
      if (( now - last_ok > 180 )); then
        log "$(head -c 300 "${tmp}/get.err" | tr '\n' ' ')"
        die "Could not read execution status for 180s"
      fi
    fi
    if [[ "${started_running}" == "false" && "${elapsed}" -gt "${delivery_wait}" ]]; then
      die "Command was not picked up by Oracle Cloud Agent within ${delivery_wait}s (is the Run Command plugin RUNNING?). It may still run."
    fi
    if (( now > deadline )); then
      die "Gave up waiting after $(( now - start ))s. The command may still run."
    fi
    sleep "${interval}"
    interval=$(( interval * 2 )); [[ "${interval}" -le "${poll_max}" ]] || interval="${poll_max}"
  done

  local code msg
  code="$(exec_exit_code "${exec_json}")"
  msg="$(exec_message "${exec_json}")"
  printf '%s\n' "----- remote output (last ${tail_n} lines; exit-code=${code:-n/a}) -----"
  print_output "$(exec_text "${exec_json}")" "${tail_n}"
  printf '%s\n' "----- end of remote output -----"
  [[ -z "${msg}" ]] || log "agent message: $(printf '%s' "${msg}" | head -c 300)"

  if [[ "${state}" == "SUCCEEDED" ]]; then
    if [[ -n "${code}" && "${code}" != "0" ]]; then
      die "State is SUCCEEDED but the remote exit code is ${code}"
    fi
    log "SUCCEEDED in $(( $(date +%s) - start ))s"
    return 0
  fi
  die "Remote command ended with ${state}"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
