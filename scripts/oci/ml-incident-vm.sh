#!/usr/bin/env bash
# =============================================================================
# LearnGuard (OCI) — ML incident control plane helper for .github/workflows/ml-incident.yml
#
# On the VM (as lgops, through OCI Run Command). stdout is ONE short JSON line (Run Command keeps ~1 KB):
#   firing
#   diagnose  <kind> <scope> [run_id]
#   remediate <kind> <scope> <run_id> [--approved]    (--approved is mandatory for a change on scope=prod)
#   verify    <kind> <scope> [run_id]
#   rollback  <kind> <scope> <run_id> [--approved]
#   record    <kind> <scope> <run_id> <github_run_id> <conclusion> <duration_s>
#
# On the GitHub runner (no VM access needed except `remote`):
#   triage                     validate the event (env PAYLOAD_*) and write allowlisted outputs
#   command <vm-action> ...    print the Run Command text for validated arguments
#   remote <out.json> <timeout> <vm-action> ...   run it with remote-run.sh and keep the JSON line
#   replay <scenario> <run_id>                    run `demo.sh scenario` on the VM
#   extract <remote-output>    print the last JSON line of a remote-run.sh transcript
#   dedup <firing.json> <runs.json>               firing alerts that have no recent/active run
#   summary <stage> <json>     Markdown table for $GITHUB_STEP_SUMMARY
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LG_BASE="${LG_BASE:-/opt/learnguard}"
LG_LOG_DIR="${LG_LOG_DIR:-/var/log/learnguard}"
LG_STATE_DIR="${LG_STATE_DIR:-/var/lib/learnguard}"
LG_DEMO_SH="${LG_DEMO_SH:-${SCRIPT_DIR}/demo.sh}"
LG_RUN_ML_SH="${LG_RUN_ML_SH:-${SCRIPT_DIR}/run-ml.sh}"
LG_REMOTE_RUN="${LG_REMOTE_RUN:-${SCRIPT_DIR}/remote-run.sh}"
COMPOSE_DIR="${LG_BASE}/deploy/digitalocean"
ENV_FILE="${COMPOSE_DIR}/.env"
LLM_OVERRIDE="${COMPOSE_DIR}/docker-compose.demo-llm-fail.yml"
VM_SCRIPT=/opt/learnguard/scripts/oci/ml-incident-vm.sh

die() { printf '[ml-incident] ERROR: %s\n' "$1" >&2; exit "${2:-2}"; }

# --- allowlists ---------------------------------------------------------------
valid_kind() { case "$1" in data_drift|data_quarantine|gate_rejected|llm_degraded|uncertainty_spike|service_down) ;; *) return 1 ;; esac; }
valid_scope() { case "$1" in prod|demo) ;; *) return 1 ;; esac; }
valid_severity() { case "$1" in critical|warning|info) ;; *) return 1 ;; esac; }
valid_status() { case "$1" in firing|resolved) ;; *) return 1 ;; esac; }
valid_run_id() { [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$ ]]; } # same set as alert-relay
valid_replay_id() { [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ && "$1" != all ]]; } # demo.sh rules
valid_fingerprint() { [[ "$1" =~ ^[A-Za-z0-9_-]{1,64}$ ]]; }
valid_scenario() { case "$1" in baseline_no_drift|gradual_covariate_drift|new_semester_cohort|corrupted_feed_quarantine|rejected_challenger_guard) ;; *) return 1 ;; esac; }
alert_for_kind() {
  case "$1" in
    data_drift) echo LearnGuardDataDrift ;;
    data_quarantine) echo LearnGuardDataQuarantine ;;
    gate_rejected) echo LearnGuardGateRejected ;;
    llm_degraded) echo LearnGuardLLMDegraded ;;
    uncertainty_spike) echo LearnGuardUncertaintySpike ;;
    service_down) echo LearnGuardServiceDown ;;
    *) return 1 ;;
  esac
}
require_target() { # kind scope
  valid_kind "$1" || die "kind is not allowlisted"
  valid_scope "$2" || die "scope is not allowlisted"
}

# --- runner side --------------------------------------------------------------
triage() {
  local kind="${PAYLOAD_KIND:-}" scope="${PAYLOAD_SCOPE:-}" severity="${PAYLOAD_SEVERITY:-warning}"
  local status="${PAYLOAD_STATUS:-firing}" run_id="${PAYLOAD_RUN_ID:-}" fingerprint="${PAYLOAD_FINGERPRINT:-manual}"
  local alertname="${PAYLOAD_ALERTNAME:-}"
  require_target "${kind}" "${scope}"
  valid_severity "${severity}" || die "severity is not allowlisted"
  valid_status "${status}" || die "status is not allowlisted"
  # Alerts without a pipeline run (llm_degraded, service_down) send "none": give each incident its own ID.
  [[ -n "${run_id}" && "${run_id}" != none ]] || run_id="gh-${GITHUB_RUN_ID:-0}"
  valid_run_id "${run_id}" || die "run_id has characters outside [A-Za-z0-9_.-] or is too long"
  valid_fingerprint "${fingerprint}" || die "fingerprint has characters outside [A-Za-z0-9_-]"
  [[ -n "${alertname}" ]] || alertname="$(alert_for_kind "${kind}")"
  [[ "${alertname}" == "$(alert_for_kind "${kind}")" ]] || die "alertname does not match kind"
  printf '%s\n' "kind=${kind}" "scope=${scope}" "severity=${severity}" "status=${status}" \
    "run_id=${run_id}" "fingerprint=${fingerprint}" "alertname=${alertname}" "started=$(date -u +%s)" \
    >> "${GITHUB_OUTPUT:-/dev/stdout}"
}

# validate_vm_args <vm-action> args...  (everything that ends up in Run Command text)
validate_vm_args() {
  local action="$1"
  shift
  case "${action}" in
    firing) [[ $# == 0 ]] || die "firing takes no arguments" ;;
    diagnose|verify)
      [[ $# == 2 || $# == 3 ]] || die "${action} <kind> <scope> [run_id]"
      require_target "$1" "$2"
      [[ $# == 2 ]] || valid_run_id "$3" || die "invalid run_id"
      ;;
    remediate|rollback)
      [[ $# == 3 || ( $# == 4 && "$4" == --approved ) ]] || die "${action} <kind> <scope> <run_id> [--approved]"
      require_target "$1" "$2"
      valid_run_id "$3" || die "invalid run_id"
      ;;
    record)
      [[ $# == 6 ]] || die "record <kind> <scope> <run_id> <github_run_id> <conclusion> <duration_s>"
      require_target "$1" "$2"
      valid_run_id "$3" || die "invalid run_id"
      [[ "$4" =~ ^[0-9]{1,20}$ ]] || die "invalid github_run_id"
      [[ "$5" =~ ^[a-z_]{1,32}$ ]] || die "invalid conclusion"
      [[ "$6" =~ ^[0-9]{1,7}$ ]] || die "invalid duration_s"
      ;;
    *) die "unknown VM action" ;;
  esac
}

command_text() {
  validate_vm_args "$@"
  printf 'set -euo pipefail\n'
  printf "sudo -n -u lgops -H bash -c 'exec bash %s %s'\n" "${VM_SCRIPT}" "$*"
}

extract() {
  local line found=""
  while IFS= read -r line || [[ -n "${line}" ]]; do
    [[ "${line}" == [\{\[]* ]] || continue
    if jq -e . >/dev/null 2>&1 <<<"${line}"; then found="${line}"; fi
  done < "$1"
  [[ -n "${found}" ]] || return 1
  printf '%s\n' "${found}"
}

run_remote() { # <command-file> <timeout> <transcript>
  bash "${LG_REMOTE_RUN}" --instance-id "${INSTANCE_ID:-auto}" --command-file "$1" --timeout "$2" --tail 0 | tee "$3"
}

remote() {
  local out="$1" timeout="$2" rc=0 cmd
  shift 2
  validate_vm_args "$@"
  cmd="$(mktemp)"
  command_text "$@" > "${cmd}"
  run_remote "${cmd}" "${timeout}" "${out}.log" >&2 || rc=$?
  rm -f "${cmd}"
  extract "${out}.log" > "${out}" || die "no JSON result from the VM (remote exit ${rc})" 1
  cat "${out}"
  return "${rc}"
}

replay() {
  valid_scenario "$1" || die "scenario is not allowlisted"
  valid_replay_id "$2" || die "invalid or reserved run_id"
  local cmd rc=0
  cmd="$(mktemp)"
  {
    printf 'set -euo pipefail\n'
    printf "sudo -n -u lgops -H bash -c 'exec 8>/var/lib/learnguard/deploy.lock; flock -w 120 8 || exit 75; "
    printf "exec bash /opt/learnguard/scripts/oci/demo.sh scenario %s --run-id %s'\n" "$1" "$2"
  } > "${cmd}"
  run_remote "${cmd}" 1800 "${LG_REPLAY_LOG:-/dev/null}" || rc=$?
  rm -f "${cmd}"
  return "${rc}"
}

dedup() {
  jq -c --slurpfile runs "$2" --argjson now "$(date -u +%s)" --argjson cooldown "${LG_INCIDENT_COOLDOWN:-21600}" '
    [ .[]
      | select(.kind | IN("data_drift","data_quarantine","gate_rejected","llm_degraded","uncertainty_spike","service_down"))
      | select(.scope | IN("prod","demo"))
      | . as $a
      | ("incident firing \($a.kind)/\($a.scope) ") as $prefix
      | select([ $runs[0][]
          | select((.displayTitle + " ") | startswith($prefix))
          | select(.status != "completed" or ($now - (.createdAt | fromdateiso8601)) < $cooldown)
        ] | length == 0)
    ] | unique_by([.kind, .scope])' "$1"
}

summary() {
  local stage="$1" file="$2"
  printf '### %s\n\n' "${stage}"
  if [[ ! -s "${file}" ]]; then
    printf 'No result was returned from the VM.\n'
    return 0
  fi
  jq -r '
    def cell: if type == "object" or type == "array" then tojson else tostring end | gsub("[|\r\n`<>]"; " ");
    "| Field | Value |", "| --- | --- |",
    (to_entries[] | select(.key | IN("psi","gates","checks") | not) | "| \(.key) | \(.value | cell) |"),
    (if (.psi // {}) != {} then "", "| Feature | PSI |", "| --- | --- |",
      (.psi | to_entries[] | "| \(.key | cell) | \(.value | cell) |") else empty end),
    (if (.gates // {}) != {} then "", "| Gate | Result |", "| --- | --- |",
      (.gates | to_entries[] | "| \(.key | cell) | \(.value | cell) |") else empty end),
    (if (.checks // []) != [] then "", "| Check | Passed | Detail |", "| --- | --- | --- |",
      (.checks[] | "| \(.name | cell) | \(.ok | cell) | \(.detail | cell) |") else empty end)
  ' "${file}"
}

# --- VM side ------------------------------------------------------------------
get_env() {
  [[ -r "${ENV_FILE}" ]] || return 0
  awk -v key="$1" 'index($0, key "=") == 1 { print substr($0, length(key) + 2); exit }' "${ENV_FILE}"
}

init_data_root() {
  local root="${LG_DATA_ROOT:-$(get_env LG_DATA_ROOT)}"
  DATA_ROOT="${root:-${LG_BASE}/data}"
  [[ "${DATA_ROOT}" == /* && "${DATA_ROOT}" != / ]] || die "LG_DATA_ROOT must be an absolute data directory"
  export LG_DATA_ROOT="${DATA_ROOT}"
}

artifacts_dir() { if [[ "$1" == demo ]]; then echo "${DATA_ROOT}/artifacts-demo"; else echo "${DATA_ROOT}/artifacts"; fi; }

json_or_empty() { jq -c . "$1" 2>/dev/null || echo '{}'; }

champion() { jq -r '.current_release.release_id // ""' "$(artifacts_dir "$1")/model-releases/active_release.json" 2>/dev/null || true; }

newest() { # newest file matching the glob arguments, or nothing
  local f best=""
  for f in "$@"; do
    [[ -f "${f}" ]] || continue
    [[ -z "${best}" || "${f}" -nt "${best}" ]] && best="${f}"
  done
  printf '%s' "${best}"
}

last_run() { json_or_empty "$(artifacts_dir "$1")/pipeline-runs/last_run.json"; }

drift_report() { # scope run_id
  local root file id
  root="$(artifacts_dir "$1")"
  for id in "$2" "$(jq -r '.run_id // ""' <<<"$(last_run "$1")")"; do
    if valid_run_id "${id}" && [[ -f "${root}/drift-reports/${id}/drift_report.json" ]]; then
      json_or_empty "${root}/drift-reports/${id}/drift_report.json"
      return 0
    fi
  done
  file="$(newest "${root}"/drift-reports/*/drift_report.json)"
  if [[ -n "${file}" ]]; then json_or_empty "${file}"; else echo '{}'; fi
}

# The history record of exactly this pipeline run; last_run.json may already belong to a later one.
pipeline_record() { # scope run_id
  local file
  file="$(artifacts_dir "$1")/pipeline-runs/history.jsonl"
  if [[ -n "$2" && -f "${file}" ]]; then
    jq -Rnc --arg id "$2" '[inputs | fromjson? | select(.run_id? == $id)] | last // {}' "${file}"
  else echo '{}'; fi
}

run_gates() { # scope run_id
  local root id="$2" gate status out='{}'
  root="$(artifacts_dir "$1")"
  if valid_run_id "${id}"; then
    for gate in data ml behavioral; do
      status="$(jq -r '.status // empty' "${root}/evaluations/${id}/eval_${gate}.json" 2>/dev/null || true)"
      [[ -z "${status}" ]] || out="$(jq -c --arg k "${gate}" --arg v "${status:0:16}" '. + {($k): $v}' <<<"${out}")"
    done
  fi
  printf '%s' "${out}"
}

gates() { run_gates "$1" "$(jq -r '.run_id // ""' <<<"$(last_run "$1")")"; } # scope: of the latest run

# plan_for kind scope labels_available drift_decision llm_override
plan_for() {
  case "$1" in
    data_drift)
      if [[ "$2" != prod ]]; then echo hold
      elif [[ "$3" == true && "$4" == DRIFT_RETRAIN_RECOMMENDED ]]; then echo retrain
      else echo monitor; fi ;;
    data_quarantine|gate_rejected) echo hold ;;
    llm_degraded) if [[ "$5" == true ]]; then echo restore_llm; else echo hold; fi ;;
    uncertainty_spike) if [[ "$2" == prod ]]; then echo monitor; else echo hold; fi ;;
    service_down) if [[ "$2" == prod ]]; then echo recover; else echo demo_up; fi ;;
  esac
}
is_mutating() { case "$1" in retrain|restore_llm|recover|demo_up) return 0 ;; *) return 1 ;; esac; }
# needs_approval plan scope. restore_llm recreates the only API container, which is production.
needs_approval() { [[ "$1" == restore_llm ]] || { [[ "$2" == prod ]] && is_mutating "$1"; }; }

plan_reason() { # plan labels_available
  case "$1" in
    retrain) echo "labels available and retraining recommended: run the gated champion/challenger pipeline" ;;
    monitor) if [[ "$2" == true ]]; then echo "keep champion; refresh drift detection only"
             else echo "labels not available: keep champion and monitor (detect-only)"; fi ;;
    hold) echo "no automated change: keep champion and current services, record evidence" ;;
    restore_llm) echo "LLM fault override present: restore configured LLM settings" ;;
    recover) echo "start stopped core containers" ;;
    demo_up) echo "ensure the demo stack is running" ;;
  esac
}

current_plan() { # kind scope run_id -> sets DRIFT LABELS DECISION OVERRIDE PLAN
  DRIFT="$(drift_report "$2" "$3")"
  LABELS="$(jq -r '.ground_truth_available == true' <<<"${DRIFT}")"
  DECISION="$(jq -r '.decision // ""' <<<"${DRIFT}")"
  OVERRIDE=false
  [[ ! -f "${LLM_OVERRIDE}" ]] || OVERRIDE=true
  PLAN="$(plan_for "$1" "$2" "${LABELS}" "${DECISION}" "${OVERRIDE}")"
}

firing() {
  local raw
  raw="$(docker exec lg-alertmanager wget -q -O - \
    'http://127.0.0.1:9093/api/v2/alerts?active=true&silenced=false&inhibited=false')" ||
    die "cannot query Alertmanager" 1
  # At most 6 entries so the line survives the Run Command output limit.
  jq -ce '
    [ .[]
      | select((.labels.incident_kind // "") | IN("data_drift","data_quarantine","gate_rejected","llm_degraded","uncertainty_spike","service_down"))
      | select((.labels.scope // "") | IN("prod","demo"))
      | { kind: .labels.incident_kind, scope: .labels.scope,
          alertname: ((.labels.alertname // "") | gsub("[^A-Za-z0-9_]"; "") | .[0:32]),
          severity: (if .labels.severity == "critical" or .labels.severity == "info" then .labels.severity else "warning" end),
          fingerprint: ((.fingerprint // "unknown") | gsub("[^A-Za-z0-9_-]"; "") | .[0:32]) }
    ] | unique_by([.kind, .scope]) | sort_by([.scope != "prod", .severity != "critical"]) | .[0:6]' <<<"${raw}"
}

diagnose() { # kind scope [run_id]
  local kind="$1" scope="$2" run_id="${3:-none}" mutating=false gated=false note="" file
  current_plan "${kind}" "${scope}" "${run_id}"
  ! is_mutating "${PLAN}" || mutating=true
  ! needs_approval "${PLAN}" "${scope}" || gated=true
  if [[ "${kind}" == data_quarantine ]]; then
    file="$(artifacts_dir "${scope}")/data-quality/${run_id}.json"
    [[ -f "${file}" ]] || file="$(newest "$(artifacts_dir "${scope}")"/data-quality/*.json)"
    [[ -z "${file}" ]] || note="$(jq -r '"quality=\(.status) \(.errors[0] // "")" | .[0:120]' "${file}" 2>/dev/null || true)"
  fi
  jq -cn --arg kind "${kind}" --arg scope "${scope}" --arg plan "${PLAN}" \
    --arg reason "$(plan_reason "${PLAN}" "${LABELS}")" --argjson mutating "${mutating}" --argjson gated "${gated}" \
    --argjson labels "${LABELS}" --argjson override "${OVERRIDE}" --argjson drift "${DRIFT}" \
    --argjson run "$(last_run "${scope}")" --argjson gates "$(gates "${scope}")" \
    --arg champion "$(champion "${scope}")" --arg note "${note}" '
    { kind: $kind, scope: $scope, plan: $plan, reason: $reason, mutating: $mutating, gated: $gated,
      labels_available: $labels, drift: ($drift.decision // "none"), max_psi: ($drift.max_psi // null),
      psi: (($drift.psi_by_feature // {}) | to_entries | sort_by(-.value) | .[0:4]
            | map({key: (.key | .[0:32]), value: .value}) | from_entries),
      champion: ($champion | .[0:64]), last_run: (($run.run_id // "none") | .[0:64]),
      outcome: ($run.outcome // "none"), gates: $gates, llm_override: $override }
    + (if $note == "" then {} else {note: $note} end)'
}

state_file() { echo "${DATA_ROOT}/incidents/state/$1-$2-$3.json"; }

ensure_incident_dir() {
  local dir="${DATA_ROOT}/incidents"
  if ! mkdir -p "${dir}/state" 2>/dev/null; then
    sudo -n install -d -m 0755 -o "$(id -u)" -g "$(id -g)" "${dir}" "${dir}/state"
  fi
  # bootstrap-app.sh may own the parent already; the mode only has to stay world-readable.
  chmod 0755 "${dir}" "${dir}/state" 2>/dev/null || true
}

take_deploy_lock() {
  exec 8>>"${LG_STATE_DIR}/deploy.lock"
  flock -w "${LG_LOCK_WAIT:-120}" 8 || die "a deployment holds the deploy lock" 75
}

open_log() { # name -> LOG
  mkdir -p "${LG_LOG_DIR}"
  LOG="${LG_LOG_DIR}/incident-$1-$(date -u +%Y%m%dT%H%M%SZ)-$$.log"
}

write_state() { # file json
  local tmp
  tmp="$(mktemp "$1.tmp.XXXXXX")"
  if ! printf '%s\n' "$2" > "${tmp}" || ! mv -f "${tmp}" "$1"; then
    rm -f "${tmp}"
    die "cannot write incident checkpoint" 1
  fi
}

# The incident checkpoint, merged with the champion report of an attempt that has not been settled into it
# (interrupted, or still unreported). Pure: remediate persists the result, verify and rollback only read it.
# The report counts only for the pending run, so merging it twice changes nothing. Without a final "after",
# the promotion is proven only while the champion is the release named after that run.
settled_checkpoint() { # state_file scope
  local checkpoint report=null
  checkpoint="$(jq -ce 'select((.action | type) == "string" and (.champion_before | type) == "string")' "$1")" ||
    die "invalid incident checkpoint" 1
  [[ ! -s "$1.champion" ]] || report="$(jq -c . "$1.champion" 2>/dev/null)" || report=null
  jq -c --argjson r "${report}" --arg now "$(champion "$2")" '
    (.pending_run // "") as $id
    | if $id == "" or $r == null or $r.run != $id then .
      else ($r.after // (if $now == "release-\($id)" then $now else null end)) as $after
        | if $after == null then .
          elif $after == "?" then .pending_run = "" | .unattributed = true
          elif $after == $r.before then .pending_run = ""
          elif ($after | IN("", "n/a")) then .pending_run = "" | .unattributed = true
          # A promotion on top of someone else champion moves champion_before to that champion.
          else (if (.champion_produced // "") == "" then .champion_before else .champion_produced end) as $mine
            | (if $r.before == $mine then . else .champion_before = $r.before end)
            | .champion_produced = $after | .produced_run = $id | .unattributed = false | .pending_run = ""
          end
      end' <<<"${checkpoint}"
}

remediate() { # kind scope run_id [--approved]
  local kind="$1" scope="$2" run_id="$3" approved="${4:-}" before attempt_before after pipeline="" run run_gate result=ok rc=0 state checkpoint idle report
  current_plan "${kind}" "${scope}" "${run_id}"
  if [[ "${approved}" != --approved ]] && needs_approval "${PLAN}" "${scope}"; then
    die "plan '${PLAN}' changes production and needs the approved job" 3
  fi
  take_deploy_lock
  ensure_incident_dir
  open_log remediate
  state="$(state_file "${kind}" "${scope}" "${run_id}")"
  attempt_before="$(champion "${scope}")"
  # The deployment lock serializes checkpoint creation and retries. A retry keeps the first
  # champion_before and records its own action; "retrained" stays set once any attempt retrained.
  # champion_produced is the last champion this incident promoted (by run produced_run); only that one
  # may be rolled back. pipeline_run is the latest retrain run of this incident, the one verify judges.
  # pending_run is set until that run reports what it promoted; "unattributed" stays true if a later
  # attempt starts without that answer.
  # Publish complete JSON before remediation starts so interruption cannot lose any of it.
  checkpoint="$(jq -cn --arg before "${attempt_before}" '{action: "none", champion_before: $before, unattributed: false}')"
  # A leftover report is merged into the checkpoint before anything removes it.
  [[ ! -e "${state}" ]] || checkpoint="$(settled_checkpoint "${state}" "${scope}")"
  idle="$(jq -c --arg action "${PLAN}" '
    { action: $action, champion_before, champion_produced: (.champion_produced // ""),
      retrained: (.retrained == true or .action == "retrain" or $action == "retrain"),
      unattributed: ((if has("unattributed") then .unattributed else .action == "retrain" end)
        or (.pending_run // "") != ""),
      pipeline_run: (.pipeline_run // ""), produced_run: (.produced_run // ""), pending_run: "" }' <<<"${checkpoint}")"
  checkpoint="${idle}"
  # The run ID is chosen here and saved first, so an interrupted attempt can still be traced to its run.
  if [[ "${PLAN}" == retrain ]]; then
    pipeline="incident-$(date -u +%Y%m%dT%H%M%SZ)-$$"
    checkpoint="$(jq -c --arg id "${pipeline}" '.pipeline_run = $id | .pending_run = $id' <<<"${idle}")"
  fi
  write_state "${state}" "${checkpoint}"
  report="${state}.champion"
  rm -f "${report}"
  case "${PLAN}" in
    retrain) bash "${LG_RUN_ML_SH}" --mode auto --run-id "${pipeline}" --champion-report "${report}" >>"${LOG}" 2>&1 || rc=$? ;;
    # Unattended on prod: --no-deps so diagnosis never starts or recreates a service.
    monitor) bash "${LG_RUN_ML_SH}" --mode detect-only --no-deps >>"${LOG}" 2>&1 || rc=$? ;;
    restore_llm) bash "${LG_DEMO_SH}" llm-fail off >>"${LOG}" 2>&1 || rc=$? ;;
    recover) bash "${LG_DEMO_SH}" recover >>"${LOG}" 2>&1 || rc=$? ;;
    demo_up) bash "${LG_DEMO_SH}" up >>"${LOG}" 2>&1 || rc=$? ;;
    hold) result=noop ;;
  esac
  if [[ "${PLAN}" == retrain ]]; then
    # run-ml.sh publishes the report before it starts the worker: no report means no pipeline run.
    if [[ -e "${report}" ]]; then checkpoint="$(settled_checkpoint "${state}" "${scope}")"
    else checkpoint="${idle}"; fi
    write_state "${state}" "${checkpoint}"
    # An unsettled report stays for verify, rollback and the next attempt.
    [[ "$(jq -r '.pending_run' <<<"${checkpoint}")" != "" ]] || rm -f "${report}"
  fi
  before="$(jq -r '.champion_before' <<<"${checkpoint}")"
  after="$(champion "${scope}")"
  if [[ "${PLAN}" == retrain ]]; then
    run="$(pipeline_record "${scope}" "${pipeline}")"
    run_gate="$(run_gates "${scope}" "${pipeline}")"
  else
    run="$(last_run "${scope}")"
    run_gate="$(gates "${scope}")"
  fi
  if (( rc != 0 )); then
    result=failed
    # A rejected challenger exits 1 by design: its run was recorded and the champion is untouched.
    if [[ "${PLAN}" == retrain && "${attempt_before}" == "${after}" ]] &&
      jq -e '.outcome == "rejected"' >/dev/null <<<"${run}"; then
      result=rejected
    fi
  fi
  local error=""
  [[ "${result}" != failed ]] || error="$(sed -n 's/^.*FAILED[ :]*//p' "${LOG}" | tail -n 1)"
  jq -cn --arg action "${PLAN}" --arg result "${result}" --argjson rc "${rc}" --arg before "${before}" \
    --arg after "${after}" --argjson run "${run}" --argjson gates "${run_gate}" --arg log "${LOG##*/}" \
    --arg error "${error:0:160}" '
    { action: $action, result: $result, exit_code: $rc, champion_before: $before, champion_after: $after,
      last_run: (($run.run_id // "none") | .[0:64]), outcome: ($run.outcome // "none"), gates: $gates, log: $log }
    + (if $error == "" then {} else {error: $error} end)'
  [[ "${result}" != failed ]] || return 1
}

read_checkpoint() { # json -> sets ACTION RETRAINED BEFORE PRODUCED UNATTRIBUTED
  ACTION="$(jq -r '.action // "none"' <<<"$1")"
  RETRAINED="$(jq -r '.retrained == true or .action == "retrain"' <<<"$1")"
  BEFORE="$(jq -r '.champion_before // ""' <<<"$1")"
  PRODUCED="$(jq -r '.champion_produced // ""' <<<"$1")"
  UNATTRIBUTED="$(jq -r '.unattributed != false or (.pending_run // "") != ""' <<<"$1")"
}

CHECKS='[]'
VERIFY_OK=true
add_check() { # name ok detail
  CHECKS="$(jq -c --arg n "$1" --argjson ok "$2" --arg d "${3:0:80}" '. + [{name: $n, ok: $ok, detail: $d}]' <<<"${CHECKS}")"
  [[ "$2" == true ]] || VERIFY_OK=false
}

verify() { # kind scope [run_id]
  local kind="$1" scope="$2" state checkpoint action="none" retrained=false before="" produced="" unattributed=false
  local pipeline="" produced_run="" gate_run="" now out outcome changed=false rollback=false
  open_log verify
  if [[ -n "${3:-}" ]]; then state="$(state_file "${kind}" "${scope}" "$3")"
  else state="$(newest "${DATA_ROOT}/incidents/state/${kind}-${scope}-"*.json)"; fi
  if [[ -r "${state}" ]]; then
    checkpoint="$(settled_checkpoint "${state}" "${scope}")"
    read_checkpoint "${checkpoint}"
    action="${ACTION}" retrained="${RETRAINED}" before="${BEFORE}" produced="${PRODUCED}"
    unattributed="${UNATTRIBUTED}"
    pipeline="$(jq -r '.pipeline_run // ""' <<<"${checkpoint}")"
    produced_run="$(jq -r '.produced_run // ""' <<<"${checkpoint}")"
  fi
  add_check remediation_recorded "$([[ "${action}" != none ]] && echo true || echo false)" "action=${action}"
  now="$(champion "${scope}")"
  add_check champion_readable "$([[ -n "${now}" ]] && echo true || echo false)" "${now:-missing}"
  out="$(bash "${LG_DEMO_SH}" health 2>>"${LOG}")" || true
  printf '%s\n' "${out}" >>"${LOG}"
  if [[ "${out}" == *"Overall: HEALTHY"* ]]; then add_check core_health true HEALTHY
  else add_check core_health false "demo.sh health is not HEALTHY"; fi
  if [[ "${kind}" == service_down && "${scope}" == demo ]]; then
    if bash "${LG_DEMO_SH}" doctor >>"${LOG}" 2>&1; then add_check demo_doctor true PASS
    else add_check demo_doctor false FAIL; fi
  fi
  if [[ "${kind}" == llm_degraded ]]; then
    if [[ -f "${LLM_OVERRIDE}" ]]; then add_check llm_override_absent false "override still present"
    else add_check llm_override_absent true removed; fi
  fi
  # A newer champion from elsewhere is not this incident's change. An unknown author is left to rollback, which fails.
  if [[ "${retrained}" == true && "${now}" != "${before}" ]] &&
    [[ "${now}" == "${produced}" || "${unattributed}" == true ]]; then changed=true; fi
  if [[ "${action}" == retrain ]]; then
    outcome="$(jq -r '.outcome // "none"' <<<"$(pipeline_record "${scope}" "${pipeline}")")"
    case "${outcome}" in
      retrained|rejected|skipped) add_check pipeline_outcome true "${outcome}" ;;
      *) add_check pipeline_outcome false "${outcome}" ;;
    esac
    if [[ "${changed}" == true ]]; then
      # The gates that count are those of the run that promoted the active champion, even after a retry.
      [[ "${now}" != "${produced}" ]] || gate_run="${produced_run}"
      if jq -e 'length == 3 and all(.[]; . != "fail")' >/dev/null <<<"$(run_gates "${scope}" "${gate_run}")"; then
        add_check promotion_gates true "3 gates without fail"
      else
        add_check promotion_gates false "missing or failed gate for promoted champion"
      fi
    fi
  elif [[ "${kind}" == data_quarantine || "${kind}" == gate_rejected ]] && [[ -n "${before}" ]]; then
    add_check champion_unchanged "$([[ "${now}" == "${before}" ]] && echo true || echo false)" "${now}"
  fi
  [[ "${VERIFY_OK}" == true || "${changed}" != true ]] || rollback=true
  jq -cn --argjson ok "${VERIFY_OK}" --argjson rollback "${rollback}" --arg champion "${now}" --argjson checks "${CHECKS}" \
    '{ok: $ok, rollback_needed: $rollback, champion: $champion, checks: $checks}'
  [[ "${VERIFY_OK}" == true ]]
}

ml_rollback() { # target_release_id expected_champion
  bash "${LG_RUN_ML_SH}" --mode rollback --approved --target-release-id "$1" --expected-champion "$2"
}

rollback() { # kind scope run_id [--approved]
  local kind="$1" scope="$2" run_id="$3" approved="${4:-}" state checkpoint now result=noop rc=0
  state="$(state_file "${kind}" "${scope}" "${run_id}")"
  [[ -r "${state}" ]] || die "no remediation state for this incident; nothing is rolled back" 1
  checkpoint="$(settled_checkpoint "${state}" "${scope}")"
  read_checkpoint "${checkpoint}"
  now="$(champion "${scope}")"
  open_log rollback
  if [[ "${RETRAINED}" == true && "${now}" != "${BEFORE}" ]]; then
    [[ "${scope}" == prod ]] || die "model rollback is only defined for scope=prod" 1
    [[ "${approved}" == --approved ]] || die "model rollback changes production and needs the approved job" 3
    take_deploy_lock
    checkpoint="$(settled_checkpoint "${state}" "${scope}")"
    read_checkpoint "${checkpoint}"
    now="$(champion "${scope}")"
    if [[ "${now}" != "${BEFORE}" && -n "${PRODUCED}" && "${now}" == "${PRODUCED}" ]]; then
      [[ "${BEFORE}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || die "invalid previous release id" 1
      # run-ml.sh re-checks the expected champion under the ML lock, which every promotion holds.
      (ml_rollback "${BEFORE}" "${PRODUCED}") >>"${LOG}" 2>&1 || rc=$?
      now="$(champion "${scope}")"
      if (( rc == 0 )) && [[ "${now}" == "${BEFORE}" ]]; then result=rolled_back
      elif [[ "${now}" != "${PRODUCED}" && "${now}" != "${BEFORE}" ]]; then result=superseded
      else result=failed; fi
    elif [[ "${now}" != "${BEFORE}" ]]; then
      if [[ "${UNATTRIBUTED}" == true ]]; then result=unattributed
      elif [[ -n "${PRODUCED}" ]]; then result=superseded; fi
    fi
  fi
  jq -cn --arg result "${result}" --arg action "${ACTION}" --arg target "${BEFORE}" --arg champion "${now}" \
    --arg log "${LOG##*/}" '{result: $result, action: $action, target: $target, champion: $champion, log: $log}'
  [[ "${result}" == rolled_back || "${result}" == noop ]]
}

record() { # kind scope run_id github_run_id conclusion duration_s
  local file line
  ensure_incident_dir
  file="${DATA_ROOT}/incidents/incidents.jsonl"
  line="$(jq -cn --arg ts "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --arg kind "$1" --arg scope "$2" --arg run_id "$3" \
    --arg gh "$4" --arg conclusion "$5" --argjson duration "$((10#$6))" \
    '{ts: $ts, kind: $kind, scope: $scope, run_id: $run_id, github_run_id: $gh, conclusion: $conclusion, duration_s: $duration}')"
  exec 6>>"${file}"
  flock -w 30 6 || die "cannot lock the incident log" 75
  printf '%s\n' "${line}" >&6
  chmod 0644 "${file}"
  printf '%s\n' "${line}"
}

main() {
  local action="${1:-}"
  [[ -n "${action}" ]] || die "an action is required"
  shift
  case "${action}" in
    triage) triage ;;
    command) command_text "$@" ;;
    remote) [[ $# -ge 3 ]] || die "remote <out.json> <timeout> <vm-action> ..."; remote "$@" ;;
    replay) [[ $# == 2 ]] || die "replay <scenario> <run_id>"; replay "$@" ;;
    extract) extract "$1" ;;
    dedup) dedup "$1" "$2" ;;
    summary) summary "$1" "$2" ;;
    firing|diagnose|remediate|verify|rollback|record)
      validate_vm_args "${action}" "$@"
      # World-readable: the metrics exporter reads the incident log.
      umask 022
      init_data_root
      "${action}" "$@"
      ;;
    *) die "unknown action" ;;
  esac
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
