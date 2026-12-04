#!/usr/bin/env bash
set -euo pipefail
umask 077

usage() {
  cat <<'EOF'
Usage: demo.sh <command> [args]
  init-db      Initialize the demo database (production approval required)
  up           Idempotent ensure-running for the always-on MLOps + demo stack
  down         Stop demo stack (maintenance only; ENABLE_DEMO=true restarts it on deploy)
  status       Show container states and last demo ML run
  doctor       Read-only go/no-go check (exits non-zero if any required check fails)
  reset [all|RUN_ID]
  scenario <name> [--week N] [--magnitude X] [--run-id ID]
  run <case> [--run-id ID] [--yes]
        one self-checking demo case: prints expected vs observed, exits non-zero on mismatch.
        baseline | drift-no-labels | late-labels | bad-feed | gate-rejection | promotion | rollback
        | service-recovery (stops the API container for a moment, so it needs --yes)
  journey-prep
  llm-fail on|off
  fault api|db|frontend [--crash] --yes
        (default: docker stop, needs 'recover'; --crash: kill the main process, the container restarts by itself)
  recover
  health
  prepare       One button: init-db, up, doctor, journey-prep, all model cases, PASS/FAIL report
  llm-window <1-10 minutes>   llm-fail on for a bounded window, then always off
  api-outage --yes            guarded API outage with health before/during/after; always recovers
  restore       llm-fail off, recover, health, doctor (safe; unlike 'reset' it deletes nothing)
  summary <file>              (runner side) render a report of the four commands above as Markdown
EOF
}

fail() { printf '[demo] %s\n' "$*" >&2; exit 1; }

# Runner side: no VM files are needed to render a remote report.
render_summary() { # remote-run transcript
  local file="$1" base="" line kind a b path
  base="$(sed -n 's/^B \(https\{0,1\}:\/\/[A-Za-z0-9.:-]*\)\/\{0,1\}$/\1/p' "$file" | head -n 1)"
  if ! grep -qE '^[RVH] ' "$file"; then
    printf 'No report came back from the VM. Check that the release with this action is deployed, then read the job log.\n'
    return 0
  fi
  sed -n 's/^V \(.*\)$/**\1**/p' "$file" | tr -d '<>`'
  if grep -q '^R ' "$file"; then
    printf '\n| Step | Result |\n| --- | --- |\n'
    sed -n 's/^R \([a-z-]*\) \(PASS\|FAIL\|SKIP\)$/| \1 | \2 |/p' "$file"
  fi
  if grep -q '^H ' "$file"; then
    printf '\n| Phase | Health |\n| --- | --- |\n'
    sed -n 's/^H \([a-z-]*\) \(.*\)$/| \1 | \2 |/p' "$file" | tr -d '<>`'
  fi
  if [[ -n "$base" ]]; then
    printf '\n### Screens\n\n'
    for path in / /overview /grafana/ /mlflow/ /airflow/ /kafka/; do printf -- '- %s%s\n' "$base" "$path"; done
    while read -r kind a b; do
      [[ "$kind" == S && "$a" =~ ^[a-z_]+$ && "$b" =~ ^/predictions/[A-Za-z0-9_/-]+$ ]] || continue
      printf -- '- %s: %s%s\n' "$a" "$base" "$b"
    done < "$file"
  fi
  if grep -q '^D ' "$file"; then
    printf '\n### Details\n\n```\n'
    sed -n 's/^D //p' "$file" | tr -d '`'
    printf '```\n'
  fi
}
if [[ "${1:-}" == summary ]]; then
  [[ $# == 2 && -r "$2" ]] || fail "summary requires a readable file."
  render_summary "$2"
  exit 0
fi

action="${1:-}"
scenario=""
week=""
magnitude=""
run_id=""
llm_fail_mode=""
fault_target=""
fault_yes=false
fault_crash=false
demo_case=""
window_minutes=""

case "$action" in
  -h|--help) usage; exit 0 ;;
  up|init-db|down|status|doctor|journey-prep|recover|health|prepare|restore) [[ $# == 1 ]] || fail "$(usage)" ;;
  llm-window)
    window_minutes="${2:-}"
    [[ $# == 2 && "$window_minutes" =~ ^([1-9]|10)$ ]] || fail "llm-window requires whole minutes from 1 to 10."
    ;;
  api-outage)
    [[ $# == 2 && "$2" == --yes ]] || fail "REFUSED: api-outage stops the API container; run: api-outage --yes"
    ;;
  reset)
    [[ $# -le 2 ]] || fail "$(usage)"
    run_id="${2-all}"
    [[ "$run_id" =~ ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$ ]] || fail "Invalid run ID."
    ;;
  scenario)
    scenario="${2:-}"
    case "$scenario" in
      baseline_no_drift|gradual_covariate_drift|new_semester_cohort|corrupted_feed_quarantine|rejected_challenger_guard) ;;
      *) fail "Unknown scenario. $(usage)" ;;
    esac
    shift 2
    while (( $# )); do
      [[ $# -ge 2 && -n "$2" ]] || fail "$(usage)"
      case "$1" in
        --week) week="$2" ;;
        --magnitude) magnitude="$2" ;;
        --run-id) run_id="$2" ;;
        *) fail "$(usage)" ;;
      esac
      shift 2
    done
    [[ -z "$week" || "$week" =~ ^[1-4]$ ]] || fail "Drift week must be 1–4."
    if [[ -n "$magnitude" ]]; then
      [[ "$magnitude" =~ ^([0-9](\.[0-9]{1,6})?|10(\.0{1,6})?)$ && ! "$magnitude" =~ ^0(\.0+)?$ ]] ||
        fail "Drift magnitude must be greater than 0 and at most 10."
    fi
    if [[ -z "$run_id" ]]; then
      run_id="demo-$(date -u +%Y%m%dT%H%M%S)-${BASHPID}"
    fi
    [[ "$run_id" != all && "$run_id" =~ ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$ ]] || fail "Invalid or reserved run ID."
    ;;
  run)
    demo_case="${2:-}"
    case "$demo_case" in
      baseline|drift-no-labels|late-labels|bad-feed|gate-rejection|promotion|rollback|service-recovery) ;;
      *) fail "Unknown demo case. $(usage)" ;;
    esac
    shift 2
    while (( $# )); do
      case "$1" in
        --run-id) [[ -n "${2:-}" ]] || fail "$(usage)"; run_id="$2"; shift 2 ;;
        --yes) fault_yes=true; shift ;;
        *) fail "$(usage)" ;;
      esac
    done
    [[ -n "$run_id" ]] || run_id="case-${demo_case}-$(date -u +%m%dT%H%M%S)-${BASHPID}"
    # Room is left for the "labels-" prefix of a label-triggered run.
    [[ "$run_id" != all && "$run_id" =~ ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,55}$ ]] || fail "Invalid or reserved run ID."
    if [[ "$demo_case" == service-recovery && "$fault_yes" != true ]]; then
      fail "REFUSED: service-recovery stops the API container; re-run with --yes."
    fi
    ;;
  llm-fail)
    [[ $# == 2 ]] || fail "$(usage)"
    llm_fail_mode="$2"
    case "$llm_fail_mode" in
      on|off) ;;
      *) fail "llm-fail requires 'on' or 'off'. $(usage)" ;;
    esac
    ;;
  fault)
    [[ $# -ge 2 && $# -le 4 ]] || fail "$(usage)"
    fault_target="$2"
    case "$fault_target" in
      api|db|frontend) ;;
      *) fail "Unknown fault target '${fault_target}'. Use api, db, or frontend." ;;
    esac
    shift 2
    while (( $# )); do
      case "$1" in
        --yes) fault_yes=true ;;
        --crash) fault_crash=true ;;
        *) fail "Unknown option '$1'. $(usage)" ;;
      esac
      shift
    done
    ;;
  *) fail "$(usage)" ;;
esac

base="${LG_BASE:-/opt/learnguard}"
repo="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
if [[ "$repo" == "$base" ]]; then
  repo="$base/repo"
fi
[[ -r "$repo/airflow/config/init.sh" ]] || fail "Deploy the repo checkout before starting the demo."
compose_dir="$repo/deploy/digitalocean"
live_dir="$base/deploy/digitalocean"
env_file="$live_dir/.env"
accounts_file="${LG_APP_ACCOUNTS:-$live_dir/.app-accounts}"
llm_fail_override="$live_dir/docker-compose.demo-llm-fail.yml"
log_dir="${LG_LOG_DIR:-/var/log/learnguard}"
dag_id=learnguard_drift_retrain
SUDO=()
if [[ "$EUID" -ne 0 ]]; then SUDO=(sudo -n); fi

[[ -r "$env_file" ]] || fail "Production .env is missing. Deploy the app first."
mkdir -p "$log_dir"
log="$(mktemp "$log_dir/demo-$action-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX.log")"
cleanup_files=()
exec 3>&1
exec >>"$log" 2>&1
schedule_before=""
stopped_container=""
llm_window_open=false
outage_open=false
sleeper=""
on_exit() {
  local rc=$?
  # A second signal must not cut a revert short.
  trap '' HUP INT TERM
  [[ -z "$sleeper" ]] || kill "$sleeper" 2>/dev/null || true
  if [[ "$llm_window_open" == true ]]; then
    if child llm-fail off; then
      printf 'V LLM fault reverted after an error or interruption\n' >&3
    else
      printf 'V LLM fault REVERT FAILED: run the reset action\n' >&3
    fi
  fi
  if [[ "$outage_open" == true ]]; then
    if child recover; then
      printf 'V API recovered after an error or interruption\n' >&3
    else
      printf 'V API RECOVERY FAILED: run the reset action\n' >&3
    fi
  fi
  # Undo what an interrupted demo case changed.
  [[ -z "$stopped_container" ]] || docker start "$stopped_container" || true
  [[ -z "$schedule_before" ]] ||
    docker exec lg-airflow-scheduler airflow variables set demo_schedule_enabled "$schedule_before" || true
  if (( ${#cleanup_files[@]} > 0 )); then
    rm -f -- "${cleanup_files[@]}"
  fi
  if (( rc != 0 )); then
    printf '[demo] FAILED %s log=%s\n' "$action" "$log" >&3
  fi
}
trap on_exit EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# Steps of a one-button command run under the lock their parent already holds.
if [[ "$action" != doctor && "${LG_DEMO_LOCKED:-}" != 1 ]]; then
  exec 9>"$base/.demo.lock"
  if ! flock -n 9; then
    echo "[demo] Another demo command is in progress." >&3
    exit 1
  fi
fi

get_env() {
  awk -v key="$1" 'index($0, key "=") == 1 { print substr($0, length(key) + 2); exit }' "$env_file"
}

data_root="${LG_DATA_ROOT:-$(get_env LG_DATA_ROOT)}"
export LG_DATA_ROOT="${data_root:-$base/data}"
[[ "$LG_DATA_ROOT" == /* && "$LG_DATA_ROOT" != / ]] || fail "LG_DATA_ROOT must be an absolute data directory."
export LG_DEMO_REPO="$repo" LG_DEMO_BASE="$base"

if [[ "$action" == up ]]; then
  free -h | tee /dev/fd/3
  kafka_running="$(docker inspect --format '{{.State.Running}}' lg-kafka 2>/dev/null || echo false)"
  sched_running="$(docker inspect --format '{{.State.Running}}' lg-airflow-scheduler 2>/dev/null || echo false)"
  if [[ "$kafka_running" != true || "$sched_running" != true ]]; then
    if ! awk '/^MemAvailable:/ {ok = ($2 >= 15 * 1024 * 1024)} END {exit !ok}' "${LG_MEMINFO_FILE:-/proc/meminfo}"; then
      echo "[demo] Need at least 15 GiB of available RAM for a cold start." >&3
      exit 1
    fi
  fi
  AIRFLOW_FORWARDED_ALLOW_IPS="$(docker network inspect lg_frontend_net |
    jq -er '[.[0].IPAM.Config[].Subnet | select(type == "string" and length > 0)] | select(length > 0) | join(",")')"
  export AIRFLOW_FORWARDED_ALLOW_IPS
fi

lock_ml() {
  exec {ml_lock_fd}>>"$base/.ml.lock"
  chmod a+r "$base/.ml.lock"
  if ! flock -n "$ml_lock_fd"; then
    echo "[demo] Another ML run holds $base/.ml.lock." >&3
    exit 75
  fi
}

base_compose=(docker compose --project-name learnguard-prod --project-directory "$compose_dir"
  --env-file "$env_file" -f "$compose_dir/docker-compose.prod.yml")
if [[ "$(get_env ENABLE_TLS)" == true ]]; then
  base_compose+=(-f "$compose_dir/docker-compose.tls.yml")
fi
compose=(
  "${base_compose[@]}"
  -f "$compose_dir/docker-compose.mlops.yml"
  -f "$compose_dir/docker-compose.demo-stream.yml"
  -f "$compose_dir/docker-compose.demo-airflow.yml"
  --profile mlops --profile demo
)
export COMPOSE_IGNORE_ORPHANS=true

# Work from the current checked-out overlays while retaining the live project's name and .env.
# Select the opt-in services by profile so init service names stay owned by their overlays.
demo_services=()
load_demo_services() {
  local demo_names
  demo_names="$("${compose[@]}" config --format json | jq -re '
    [.services | to_entries[] | select((.value.profiles // []) | index("demo")) | .key]
    | select(length > 0) | .[]
  ')"
  mapfile -t demo_services <<< "$demo_names"
}
mlops_services=(mlflow prometheus alertmanager grafana ml-exporter node-exporter cadvisor)
core_containers=(lg-postgres lg-api lg-frontend)

api_base=""
ui_base=""
resolve_urls() {
  local host http_port
  host="$(get_env SERVER_NAME)"
  host="${host:-${LG_DEMO_HOST:-}}"
  http_port="$(get_env HTTP_PORT)"
  http_port="${http_port:-80}"
  if [[ -n "${LG_DEMO_BASE_URL:-}" ]]; then
    api_base="${LG_DEMO_BASE_URL%/}"
  elif [[ "$(get_env ENABLE_TLS)" == true && "$host" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]]; then
    api_base="https://${host}"
  else
    api_base="http://127.0.0.1:${http_port}"
  fi
  if [[ "$host" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]]; then
    ui_base="https://${host}"
  else
    ui_base="$api_base"
  fi
}

advisor_email=""
advisor_pw=""
read_advisor_credentials() {
  [[ -r "$accounts_file" ]] || return 1
  local want_email line_email line_pw
  want_email="$(get_env SEED_ADVISOR_EMAIL)"
  want_email="${want_email:-advisor@learnguard.vn}"
  advisor_email=""
  advisor_pw=""
  while IFS=: read -r line_email line_pw || [[ -n "$line_email" ]]; do
    [[ -z "$line_email" || "$line_email" == \#* ]] && continue
    if [[ "$line_email" == "$want_email" && -n "$line_pw" ]]; then
      advisor_email="$line_email"
      advisor_pw="$line_pw"
      return 0
    fi
    if [[ -z "$advisor_email" && -n "$line_pw" ]]; then
      advisor_email="$line_email"
      advisor_pw="$line_pw"
    fi
  done < "$accounts_file"
  [[ -n "$advisor_email" && -n "$advisor_pw" ]]
}

# login_advisor HDR_FILE -> echoes HTTP status; writes Bearer header to HDR_FILE (0600).
# Credentials travel via stdin (-K -), never argv, stdout, or log files.
login_advisor() {
  local hdr_file="$1" tmp_login code bearer
  tmp_login="$(mktemp)"
  cleanup_files+=("$tmp_login")
  code="$(jq -nr --arg e "$advisor_email" --arg p "$advisor_pw" \
      '"data = " + ({email:$e,password:$p} | tojson | tojson)' |
    curl -sS -K - -o "$tmp_login" -w '%{http_code}' --max-time 15 \
      -H 'Content-Type: application/json' "${api_base}/api/auth/login" || echo "000")"
  if [[ "$code" == "200" ]]; then
    bearer="$(jq -r '.access_token // .token // empty' "$tmp_login" 2>/dev/null || true)"
    if [[ -n "$bearer" ]]; then
      printf 'Authorization: Bearer %s\n' "$bearer" > "$hdr_file"
    else
      code="200-no-token"
    fi
  fi
  : > "$tmp_login"
  echo "$code"
}

print_urls() {
  local host
  host="$(get_env SERVER_NAME)"
  host="${host:-${LG_DEMO_HOST:-}}"
  if [[ "$host" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]]; then
    printf 'App https://%s/ | Grafana https://%s/grafana/ | MLflow https://%s/mlflow/\n' "$host" "$host" "$host" >&3
    printf 'Airflow https://%s/airflow/ | Kafka https://%s/kafka/\n' "$host" "$host" >&3
  else
    echo "UI paths: /grafana/ /mlflow/ /airflow/ /kafka/ (use the production HTTPS hostname)" >&3
  fi
}

require_producer() {
  if ! docker exec lg-stream-producer test -f /tmp/lg-stream-venv/ready; then
    echo "[demo] Stream producer is not ready. Check demo status and the producer logs." >&3
    exit 1
  fi
}

# run_state <dag_run_id> -> state of that retraining DAG run, or "absent".
run_state() {
  docker exec lg-airflow-scheduler airflow dags list-runs "$dag_id" --output json |
    jq -er --arg id "$1" '[.[] | select(.run_id == $id) | .state][0] // "absent"'
}

# start_replay <scenario> <run_id> <conf_json>: trigger the DAG, then replay its cohort.
start_replay() {
  docker exec lg-airflow-scheduler airflow dags trigger "$dag_id" --run-id "$2" --conf "$3"
  printf '[demo] Scheduled %s id=%s log=%s\n' "$1" "$2" "$log" >&3
  # The sensor expects an immutable manifest for this ID. Replay simulated OULAD
  # only after the scheduler accepts the corresponding run.
  docker exec lg-stream-producer /tmp/lg-stream-venv/bin/python /opt/learnguard/streaming/producer.py \
    --source simulator --scenario "$1" --run-id "$2" --weeks 4 \
    --drift-week "${week:-3}" --drift-magnitude "${magnitude:-1.0}"
  printf '[demo] Stream replay sent for id=%s\n' "$2" >&3
}

recover_core() {
  health_timeout="${LG_HEALTH_TIMEOUT:-60}"
  for container in "${core_containers[@]}"; do
    running="$(docker inspect --format '{{.State.Running}}' "$container" 2>/dev/null || echo missing)"
    if [[ "$running" == "missing" ]]; then
      printf '[demo] WARNING: container %s not found; skipping.\n' "$container" >&3
      continue
    fi
    if [[ "$running" != "true" ]]; then
      printf '[demo] Starting stopped container %s...\n' "$container" >&3
      docker start "$container"
    else
      printf '[demo] Container %s is already running.\n' "$container" >&3
    fi
    waited=0
    while true; do
      state="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$container" 2>/dev/null || echo unknown)"
      if [[ "$state" == "healthy" || "$state" == "running" ]]; then
        printf '[demo] Container %s is %s.\n' "$container" "$state" >&3
        break
      fi
      if (( waited >= health_timeout )); then
        printf '[demo] Timed out waiting for %s to become healthy (last state: %s).\n' "$container" "$state" >&3
        exit 1
      fi
      sleep 1
      waited=$((waited + 1))
    done
  done
  echo "[demo] Recovery complete: core containers are healthy." >&3
}

# --- self-checking demo cases ------------------------------------------------
mismatches=0
expect() { # name expected observed
  local verdict=OK
  if [[ "$2" != "$3" ]]; then verdict=MISMATCH; mismatches=$((mismatches + 1)); fi
  printf '  %-34s expected=%-28s observed=%-28s %s\n' "$1" "$2" "$3" "$verdict" >&3
}

demo_artifacts() { printf '%s/artifacts-demo' "$LG_DATA_ROOT"; }
champion_id() { jq -r '.current_release.release_id // "none"' "$(demo_artifacts)/model-releases/active_release.json" 2>/dev/null || echo none; }
manifest_field() { jq -r "$2" "$LG_DATA_ROOT/lake/manifests/$1.json" 2>/dev/null || echo missing; }
# Airflow derives ML run ids and the notification receipt from this token (airflow/dags/lg_dag.py).
run_token() { printf '%s' "$dag_id:$1" | sha256sum | cut -c1-20; }
outcome_of() { jq -r '.event.status // "missing"' "$(demo_artifacts)/demo-notifications/$(run_token "$1").json" 2>/dev/null || echo missing; }
ml_field() { # dag_run_id task field
  jq -rs --arg prefix "af-$(run_token "$1")-$2-" --arg field "$3" \
    '[.[] | select(.run_id | startswith($prefix))] | last | .[$field] // "missing"' \
    "$(demo_artifacts)/pipeline-runs/history.jsonl" 2>/dev/null || echo missing
}

wait_run() { # dag_run_id -> final state, or the last seen state after the timeout
  local state=absent deadline=$((SECONDS + ${LG_SCENARIO_TIMEOUT:-900}))
  while true; do
    state="$(run_state "$1" || echo unknown)"
    [[ "$state" != success && "$state" != failed ]] || break
    (( SECONDS < deadline )) || break
    sleep "${LG_POLL_SECONDS:-10}"
  done
  printf '%s' "$state"
}

seed_tool() { # action args... (seed_demo.sh under the ML lock)
  local cutoff_day
  cutoff_day="$(get_env LEARNGUARD_CUTOFF_DAY)"
  lock_ml
  "${SUDO[@]}" env "LEARNGUARD_CUTOFF_DAY=${cutoff_day:-27}" bash "$repo/airflow/config/seed_demo.sh" "$@"
  exec {ml_lock_fd}>&-
}

# Every model case starts from the seed champion, with no other demo run in flight.
prepare_case() {
  require_producer
  schedule_before="$(docker exec lg-airflow-scheduler airflow variables get demo_schedule_enabled | tr -d '[:space:]')"
  docker exec lg-airflow-scheduler airflow variables set demo_schedule_enabled false
  active="$(docker exec lg-airflow-scheduler airflow dags list-runs "$dag_id" --output json |
    jq -er '[.[] | select(.state == "running" or .state == "queued")] | length')"
  [[ "$active" == 0 ]] || { echo "[demo] $active demo run(s) still active; retry when they finish." >&3; exit 75; }
  [[ "$(run_state "$run_id")" == absent ]] || { echo "[demo] Run ID $run_id was already used." >&3; exit 1; }
  seed_tool restore "$LG_DATA_ROOT"
  champion_start="$(champion_id)"
}

replay_case() { # scenario labels
  local conf
  conf="$(jq -nc --arg scenario "$1" --arg id "$run_id" --arg labels "$2" \
    '{scenario:$scenario, sim_run_id:$id, labels:$labels, force_retrain:($scenario == "rejected_challenger_guard")}')"
  start_replay "$1" "$run_id" "$conf"
  state="$(wait_run "$run_id")"
  printf '[demo] Expected vs observed for run %s\n' "$run_id" >&3
  expect dag_run success "$state"
}

check_champion_kept() {
  expect champion "$champion_start" "$(champion_id)"
}

check_promotion() { # dag_run_id
  local now
  now="$(champion_id)"
  expect drift_decision DRIFT_RETRAIN_RECOMMENDED "$(ml_field "$1" drift_check drift_status)"
  expect outcome promoted "$(outcome_of "$1")"
  expect champion "release-af-$(run_token "$1")-retrain-1" "$now"
  expect lineage_replay_id "$run_id" "$(ml_field "$1" retrain replay_run_id)"
}

check_drift_without_labels() {
  expect cohort complete "$(manifest_field "$run_id" .status)"
  expect drift_decision WARN_MONITOR "$(ml_field "$run_id" drift_check drift_status)"
  expect outcome no_action "$(outcome_of "$run_id")"
  check_champion_kept
}

run_demo_case() {
  local labelled promoted image
  case "$demo_case" in
    baseline)
      prepare_case
      replay_case baseline_no_drift available
      expect cohort complete "$(manifest_field "$run_id" .status)"
      expect drift_decision NO_DRIFT "$(ml_field "$run_id" drift_check drift_status)"
      expect outcome no_action "$(outcome_of "$run_id")"
      check_champion_kept
      ;;
    drift-no-labels)
      prepare_case
      replay_case gradual_covariate_drift pending
      check_drift_without_labels
      ;;
    late-labels)
      prepare_case
      replay_case gradual_covariate_drift pending
      check_drift_without_labels
      (( mismatches == 0 )) || return 0
      labelled="labels-$run_id"
      docker exec lg-airflow-scheduler python /opt/airflow/dags/lg_labels.py "$run_id"
      printf '[demo] Labels arrived for %s; waiting for run %s\n' "$run_id" "$labelled" >&3
      expect label_triggered_run success "$(wait_run "$labelled")"
      check_promotion "$labelled"
      ;;
    bad-feed)
      prepare_case
      replay_case corrupted_feed_quarantine available
      expect cohort quarantined "$(manifest_field "$run_id" .status)"
      expect dead_letters_recorded true "$(manifest_field "$run_id" '.counts.dlq > 0')"
      expect outcome quarantined "$(outcome_of "$run_id")"
      check_champion_kept
      ;;
    gate-rejection)
      prepare_case
      replay_case rejected_challenger_guard available
      expect ml_outcome rejected "$(ml_field "$run_id" retrain outcome)"
      expect outcome rejected "$(outcome_of "$run_id")"
      check_champion_kept
      ;;
    promotion)
      prepare_case
      replay_case gradual_covariate_drift available
      check_promotion "$run_id"
      ;;
    rollback)
      image="$(get_env LG_ML_IMAGE)"
      [[ -n "$image" ]] || fail "LG_ML_IMAGE is not set in the production .env."
      prepare_case
      replay_case gradual_covariate_drift available
      check_promotion "$run_id"
      (( mismatches == 0 )) || return 0
      promoted="$(champion_id)"
      seed_tool rollback "$LG_DATA_ROOT" "$image" "$repo"
      expect champion_after_rollback "$champion_start" "$(champion_id)"
      expect lineage_rolled_back_from "$promoted" \
        "$(jq -r '.current_release.rolled_back_from // "missing"' "$(demo_artifacts)/model-releases/active_release.json")"
      seed_tool rollback "$LG_DATA_ROOT" "$image" "$repo"
      expect champion_after_repeat "$champion_start" "$(champion_id)"
      ;;
    service-recovery)
      resolve_urls
      printf '[demo] Expected vs observed for the API outage drill\n' >&3
      expect api_before 200 "$(api_health_code)"
      expect_state() { docker inspect --format '{{.State.Status}}' lg-api 2>/dev/null || echo missing; }
      stopped_container=lg-api
      docker stop lg-api
      expect api_container_after_fault exited "$(expect_state)"
      expect api_reachable_after_fault false "$([[ "$(api_health_code)" == 200 ]] && echo true || echo false)"
      recover_core
      stopped_container=""
      expect api_container_after_recovery running "$(expect_state)"
      expect api_after_recovery 200 "$(wait_api)"
      ;;
  esac
}

api_health_code() {
  curl -sS -o /dev/null -w '%{http_code}' --max-time 5 "${api_base}/api/health" 2>/dev/null || true
}
wait_api() { # the proxy can lag the container healthcheck
  local code deadline=$((SECONDS + ${LG_HEALTH_TIMEOUT:-60}))
  while true; do
    code="$(api_health_code)"
    if [[ "$code" == 200 ]] || (( SECONDS >= deadline )); then break; fi
    sleep 2
  done
  printf '%s' "$code"
}

# --- one-button commands -----------------------------------------------------
# Run Command keeps about 1 KB of output, so these print only short tagged lines
# (V verdict, B base URL, R result, S sample path, H health, D detail); see render_summary.
self="${LG_DEMO_SELF:-${BASH_SOURCE[0]}}" # LG_DEMO_SELF: test hook
child_out=""
child() { # command args...: run it as its own process; output goes to the log and child_out
  local rc=0 limit=()
  [[ -z "${child_limit:-}" ]] || limit=(timeout -k 60 "$child_limit")
  child_out="$(LG_DEMO_LOCKED=1 "${limit[@]}" bash "$self" "$@" 2>&1)" || rc=$?
  printf '%s\n' "--- $* (rc=$rc)" "$child_out"
  return "$rc"
}

nap() { # seconds; interruptible, so the revert in on_exit starts at once
  sleep "$1" &
  sleeper=$!
  wait "$sleeper"
  sleeper=""
}

results=()
details=()
samples=()
failed_steps=0
record() { # step PASS|FAIL|SKIP [detail]
  results+=("R $1 $2")
  [[ "$2" == PASS ]] || failed_steps=$((failed_steps + 1))
  [[ -z "${3:-}" ]] || details+=("D $1: ${3:0:90}")
}
why_failed() { # the most telling line of the last step
  local line
  line="$(grep -E 'MISMATCH|\[FAIL\]|REFUSED|ERROR|Timed out' <<<"$child_out" | head -n 1 || true)"
  [[ -n "$line" ]] || line="$(grep -v '^\[demo\] FAILED' <<<"$child_out" | tail -n 1 || true)"
  tr -s ' ' <<<"$line"
}

# step <name> <command...>: bounded by what is left of the prepare budget; retries while busy (exit 75).
step() {
  local name="$1" rc left busy=0
  shift
  while true; do
    left=$((prepare_deadline - SECONDS))
    if (( left < 30 )); then record "$name" SKIP "time budget used up"; return 1; fi
    rc=0
    child_limit="$left" child "$@" || rc=$?
    (( rc == 75 && ++busy <= 20 && prepare_deadline - SECONDS > 90 )) || break
    nap "${LG_BUSY_WAIT:-30}"
  done
  if (( rc == 0 )); then record "$name" PASS; return 0; fi
  record "$name" FAIL "rc=$rc $(why_failed)"
  return 1
}

wait_ready() { # containers need a few minutes after 'up'
  local until=$((SECONDS + ${LG_READY_TIMEOUT:-600})) left rc
  while true; do
    rc=0
    child doctor || rc=$?
    if (( rc == 0 )) && docker exec lg-stream-producer test -f /tmp/lg-stream-venv/ready; then
      record doctor PASS
      return 0
    fi
    left=$((until - SECONDS))
    (( left > 0 && SECONDS < prepare_deadline )) || break
    nap "${LG_READY_POLL:-20}"
  done
  record doctor FAIL "$(why_failed)"
  return 1
}

run_prepare() {
  local case_name ready=true line label=""
  # Stays below the 7200 s Run Command timeout, so the report is always printed.
  prepare_deadline=$((SECONDS + ${LG_PREPARE_BUDGET:-6600}))
  resolve_urls
  step init-db init-db || true
  step up up || true
  wait_ready || true
  if step journey journey-prep; then
    while IFS= read -r line; do
      if [[ "$line" =~ ^\ \ ([a-z_]+)\ .*\ \|\  ]]; then
        label="${BASH_REMATCH[1]}"
      elif [[ -n "$label" && "$line" =~ URL:\ .*(/predictions/[A-Za-z0-9_/-]+) ]]; then
        samples+=("S $label ${BASH_REMATCH[1]}")
        label=""
      fi
    done <<<"$child_out"
  fi
  # Keep scheduled runs out of the way between cases; on_exit restores the switch.
  schedule_before="$(docker exec lg-airflow-scheduler airflow variables get demo_schedule_enabled 2>/dev/null | tr -d '[:space:]')" ||
    schedule_before=""
  [[ -z "$schedule_before" ]] ||
    docker exec lg-airflow-scheduler airflow variables set demo_schedule_enabled false || ready=false
  for case_name in baseline late-labels bad-feed gate-rejection rollback; do
    if [[ "$ready" == true ]]; then
      step "$case_name" run "$case_name" || true
    else
      record "$case_name" SKIP "scheduler unavailable"
    fi
  done
  {
    if (( failed_steps == 0 )); then echo "V PREPARE PASS"; else echo "V PREPARE FAIL ($failed_steps step(s))"; fi
    echo "B $ui_base"
    printf '%s\n' "${results[@]}" "${samples[@]}" "${details[@]}" | sed '/^$/d'
  } | head -c 880 >&3 || true
  (( failed_steps == 0 ))
}

health_line() { # phase -> H line; sets health_overall
  local api
  child health || true
  health_overall="$(sed -n 's/^Overall: //p' <<<"$child_out")"
  api="$(awk '$1 == "/api/health" {print $3; exit}' <<<"$child_out")"
  printf 'H %s %s api=%s\n' "$1" "${health_overall:-UNKNOWN}" "${api:-?}" >&3
}

run_llm_window() {
  resolve_urls
  echo "B $ui_base" >&3
  # Marked open before 'on': a half-applied fault is reverted too.
  llm_window_open=true
  if ! child llm-fail on; then
    printf 'V LLM fault could not be enabled\nD %.200s\n' "$(why_failed)" >&3
    return 1
  fi
  printf 'H fault-on %s for %s min\n' "$(date -u +%H:%M:%SZ)" "$window_minutes" >&3
  nap $((window_minutes * ${LG_MINUTE_SECONDS:-60}))
  llm_window_open=false
  if ! child llm-fail off; then
    printf 'V LLM fault REVERT FAILED: run the reset action\nD %.200s\n' "$(why_failed)" >&3
    return 1
  fi
  printf 'H fault-off %s\n' "$(date -u +%H:%M:%SZ)" >&3
  health_line after
  if [[ "$health_overall" != HEALTHY ]]; then
    echo "V LLM fault reverted, but health is not HEALTHY" >&3
    return 1
  fi
  echo "V LLM FAULT WINDOW PASS (reverted)" >&3
}

run_api_outage() {
  local rc=0 code
  resolve_urls
  echo "B $ui_base" >&3
  health_line before
  if [[ "$health_overall" != HEALTHY ]]; then
    echo "V REFUSED: not healthy before the drill; nothing was stopped" >&3
    return 1
  fi
  outage_open=true
  if child fault api --yes; then
    health_line during
    if [[ "$health_overall" != DEGRADED ]]; then rc=1; fi
    nap "${LG_OUTAGE_HOLD:-90}"
  else
    rc=1
  fi
  if child recover || child recover; then
    outage_open=false
    code="$(wait_api)"
    [[ "$code" == 200 ]] || rc=1
  else
    rc=1
  fi
  health_line after
  [[ "$health_overall" == HEALTHY ]] || rc=1
  if (( rc == 0 )); then echo "V API OUTAGE DRILL PASS (recovered)" >&3
  else echo "V API OUTAGE DRILL FAIL: check the table, then run the reset action" >&3; fi
  return "$rc"
}

run_restore() {
  local name
  resolve_urls
  for name in llm-fail-off recover health doctor; do
    case "$name" in
      llm-fail-off) if child llm-fail off; then record "$name" PASS; else record "$name" FAIL "$(why_failed)"; fi ;;
      recover) if child recover; then record "$name" PASS; wait_api >/dev/null; else record "$name" FAIL "$(why_failed)"; fi ;;
      health)
        if child health && grep -q '^Overall: HEALTHY' <<<"$child_out"; then record "$name" PASS
        else record "$name" FAIL "$(grep -E 'HTTP|exited|missing' <<<"$child_out" | grep -v 'HTTP 200' | head -n 1 || true)"; fi ;;
      doctor) if child doctor; then record "$name" PASS; else record "$name" FAIL "$(why_failed)"; fi ;;
    esac
  done
  {
    if (( failed_steps == 0 )); then echo "V RESET PASS"; else echo "V RESET FAIL ($failed_steps step(s))"; fi
    echo "B $ui_base"
    printf '%s\n' "${results[@]}" "${details[@]}" | sed '/^$/d'
  } | head -c 880 >&3 || true
  (( failed_steps == 0 ))
}

case "$action" in
  prepare) run_prepare || exit 1 ;;
  llm-window) run_llm_window || exit 1 ;;
  api-outage) run_api_outage || exit 1 ;;
  restore) run_restore || exit 1 ;;
  init-db)
    LG_DEMO_ML_WRITER_PASSWORD="$(get_env LG_DEMO_ML_WRITER_PASSWORD)"
    [[ -n "$LG_DEMO_ML_WRITER_PASSWORD" ]] || fail "Demo writer password is missing."
    export LG_DEMO_ML_WRITER_PASSWORD
    docker exec -i -e LG_DEMO_ML_WRITER_PASSWORD lg-postgres bash -s -- init < "$repo/airflow/config/demo_db.sh"
    unset LG_DEMO_ML_WRITER_PASSWORD
    echo "[demo] Demo database initialized." >&3
    ;;
  up)
    load_demo_services
    for key in AIRFLOW_ADMIN_PASSWORD AIRFLOW_FERNET_KEY AIRFLOW_SECRET_KEY AIRFLOW_JWT_SECRET AIRFLOW_DB_PASSWORD LG_DEMO_ML_WRITER_PASSWORD; do
      if [[ -z "$(get_env "$key")" ]]; then
        printf '[demo] Set %s in the production .env before starting Airflow.\n' "$key" >&3
        exit 1
      fi
    done
    ml_image="$(get_env LG_ML_IMAGE)"
    if [[ ! "$ml_image" =~ @sha256:[0-9a-f]{64}$ ]]; then
      echo "[demo] Deploy the app with a digest-pinned LG_ML_IMAGE first." >&3
      exit 1
    fi
    "${compose[@]}" build airflow-scheduler
    # Root runs the seed container below; fetch the image with this user's registry login.
    docker image inspect "$ml_image" >/dev/null 2>&1 || docker pull "$ml_image"
    lock_ml
    "${SUDO[@]}" bash "$repo/airflow/config/seed_demo.sh" dirs "$LG_DATA_ROOT"
    LG_DEMO_ML_WRITER_PASSWORD="$("${compose[@]}" config --format json |
      jq -er '.services["airflow-scheduler"].environment.LG_DEMO_ML_WRITER_PASSWORD | select(length > 0)')"
    export LG_DEMO_ML_WRITER_PASSWORD
    if ! docker exec -e LG_DEMO_ML_WRITER_PASSWORD lg-postgres sh -c \
      'export PGPASSWORD="$LG_DEMO_ML_WRITER_PASSWORD"; psql -X -w -h 127.0.0.1 -U lg_demo_ml_writer -d learnguard_demo -Atqc "SELECT 1"' >/dev/null 2>&1; then
      echo "[demo] Demo database is not initialized or its credentials are invalid; run the approved init-db workflow." >&3
      exit 1
    fi
    unset LG_DEMO_ML_WRITER_PASSWORD
    # The Postgres image only uses POSTGRES_PASSWORD to initialize empty volumes.
    # Update the metadata role explicitly for upgrades from the old password fallback.
    "${compose[@]}" up -d --wait --no-deps airflow-db
    docker exec -i lg-airflow-db psql -X -v ON_ERROR_STOP=1 -U airflow -d airflow <<'SQL'
\getenv metadata_pw POSTGRES_PASSWORD
ALTER ROLE airflow PASSWORD :'metadata_pw';
SQL
    "${compose[@]}" up -d --no-recreate --no-deps "${mlops_services[@]}"
    # Both trackers must answer before the seed run logs its champion.
    "${compose[@]}" up -d --no-recreate --no-deps --wait mlflow mlflow-demo-registry
    cutoff_day="$(get_env LEARNGUARD_CUTOFF_DAY)"
    "${SUDO[@]}" env "LEARNGUARD_CUTOFF_DAY=${cutoff_day:-27}" \
      bash "$repo/airflow/config/seed_demo.sh" ensure "$LG_DATA_ROOT" "$ml_image" "$repo"
    "${compose[@]}" up -d "${demo_services[@]}"
    exec {ml_lock_fd}>&-
    printf '[demo] Up requested log=%s\n' "$log" >&3
    print_urls
    ;;
  down)
    load_demo_services
    "${compose[@]}" stop "${demo_services[@]}"
    if [[ "$(get_env ENABLE_MLOPS)" != true ]]; then
      "${compose[@]}" stop "${mlops_services[@]}"
    fi
    printf '[demo] Demo stopped (maintenance only; ENABLE_DEMO=true restarts it on deploy) log=%s\n' "$log" >&3
    ;;
  status)
    states="$("${compose[@]}" ps --all --format json | jq -sr '
      flatten | map(.Service + "=" + (.State // "?") +
        (if (.Health // "") == "" then "" else "/" + .Health end)) | join(" ")
    ')"
    last_run="$LG_DATA_ROOT/artifacts-demo/pipeline-runs/last_run.json"
    summary="$(jq -r '[.run_id,.status,.outcome,.drift_status,.max_psi,.champion_version]
      | map(if . == null then "-" else tostring end) | @tsv' "$last_run" 2>/dev/null || echo unavailable)"
    printf '[demo] %s\n' "${states:-no containers}" >&3
    printf 'Last demo ML run (id/status/outcome/drift/max_psi/champion) %.230s\nLog %s\n' "$summary" "$log" >&3
    ;;
  doctor)
    resolve_urls
    doctor_failed=0
    doc_pass() { printf '[PASS] %s\n' "$*" >&3; }
    doc_fail() { printf '[FAIL] %s\n' "$*" >&3; doctor_failed=$((doctor_failed + 1)); }
    doc_warn() { printf '[WARN] %s\n' "$*" >&3; }
    doc_info() { printf '[INFO] %s\n' "$*" >&3; }

    printf '[demo] Doctor go/no-go check (read-only, %s)\n' "$api_base" >&3

    # 1. Persistent always-on flags
    flag_mlops="$(get_env ENABLE_MLOPS)"
    flag_demo="$(get_env ENABLE_DEMO)"
    if [[ "$flag_mlops" == true && "$flag_demo" == true ]]; then
      doc_pass "Flags: ENABLE_MLOPS=true ENABLE_DEMO=true"
    else
      doc_fail "Flags: ENABLE_MLOPS=${flag_mlops:-unset} ENABLE_DEMO=${flag_demo:-unset} (both must be true)"
    fi

    # 2. Required .env key names present (never print values)
    missing_keys=()
    for req_key in \
      POSTGRES_ADMIN_PASSWORD LG_API_PASSWORD LG_ML_WRITER_PASSWORD JWT_SECRET SERVER_NAME \
      GRAFANA_ADMIN_PASSWORD MLOPS_BASIC_AUTH \
      AIRFLOW_ADMIN_PASSWORD AIRFLOW_FERNET_KEY AIRFLOW_SECRET_KEY AIRFLOW_JWT_SECRET \
      AIRFLOW_DB_PASSWORD LG_DEMO_ML_WRITER_PASSWORD; do
      req_val="$(get_env "$req_key")"
      if [[ -z "$req_val" || "$req_val" == *REPLACE_WITH_* ]]; then
        missing_keys+=("$req_key")
      fi
    done
    if (( ${#missing_keys[@]} == 0 )); then
      doc_pass "Env keys: all 13 required keys present (values redacted)"
    else
      doc_fail "Env keys missing or placeholder: ${missing_keys[*]}"
    fi

    # 3. Free RAM & Free Disk
    mem_kib="$(awk '/^MemAvailable:/ {print $2; exit}' "${LG_MEMINFO_FILE:-/proc/meminfo}" 2>/dev/null || echo 0)"
    mem_gib=$(( mem_kib / 1024 / 1024 ))
    min_ram_gib="${LG_DOCTOR_MIN_RAM_GIB:-2}"
    if (( mem_gib >= min_ram_gib )); then
      doc_pass "Free RAM: ${mem_gib} GiB available (min ${min_ram_gib} GiB)"
    else
      doc_fail "Free RAM: ${mem_gib} GiB available (below min ${min_ram_gib} GiB)"
    fi

    disk_target="$LG_DATA_ROOT"
    [[ -d "$disk_target" ]] || disk_target="$(dirname "$disk_target")"
    disk_kib="$(df -Pk "$disk_target" 2>/dev/null | awk 'NR==2 {print $4}')"
    disk_kib="${disk_kib:-0}"
    disk_gib=$(( disk_kib / 1024 / 1024 ))
    min_disk_gib="${LG_DOCTOR_MIN_DISK_GIB:-10}"
    if (( disk_gib >= min_disk_gib )); then
      doc_pass "Free disk (${disk_target}): ${disk_gib} GiB available (min ${min_disk_gib} GiB)"
    else
      doc_fail "Free disk (${disk_target}): ${disk_gib} GiB available (below min ${min_disk_gib} GiB)"
    fi

    # 4. All core + MLOps + demo containers healthy/running
    bad_containers=()
    all_containers=(
      lg-postgres lg-api lg-frontend
      lg-mlflow lg-ml-exporter lg-prometheus lg-alertmanager lg-grafana lg-node-exporter lg-cadvisor
      lg-kafka lg-kafka-ui lg-stream-producer lg-stream-consumer
      lg-airflow-db lg-airflow-apiserver lg-airflow-scheduler lg-airflow-dag-processor lg-docker-socket-proxy
    )
    for c in "${all_containers[@]}"; do
      c_state="$(docker inspect --format '{{.State.Status}}{{if .State.Health}}/{{.State.Health.Status}}{{end}}' "$c" 2>/dev/null || echo missing)"
      if [[ "$c_state" != "running/healthy" && "$c_state" != "running" ]]; then
        bad_containers+=("${c}=${c_state}")
      fi
    done
    if (( ${#bad_containers[@]} == 0 )); then
      doc_pass "Containers: all ${#all_containers[@]} core+MLOps+demo containers healthy/running"
    else
      doc_fail "Containers unhealthy/missing: ${bad_containers[*]}"
    fi

    # 5. Four UI routes return HTTP 401 without credentials
    bad_routes=()
    for route in /grafana/ /mlflow/ /airflow/ /kafka/; do
      r_code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 8 "${api_base}${route}" || echo "000")"
      if [[ "$r_code" != "401" ]]; then
        bad_routes+=("${route}=${r_code}")
      fi
    done
    if (( ${#bad_routes[@]} == 0 )); then
      doc_pass "UI Basic Auth: /grafana/ /mlflow/ /airflow/ /kafka/ all return HTTP 401 without credentials"
    else
      doc_fail "UI Basic Auth expected 401, got: ${bad_routes[*]}"
    fi

    # 6. Prometheus rule groups loaded & Alertmanager reachable
    prom_rules_json="$(docker exec lg-prometheus wget -q -O - http://127.0.0.1:9090/api/v1/rules 2>/dev/null || true)"
    prom_groups="$(printf '%s' "$prom_rules_json" | jq -r 'if .status == "success" then (.data.groups | length) else -1 end' 2>/dev/null || echo -1)"
    if [[ "$prom_groups" =~ ^[0-9]+$ ]] && (( prom_groups > 0 )); then
      doc_pass "Prometheus: ${prom_groups} rule group(s) loaded"
    else
      doc_fail "Prometheus: failed to query /api/v1/rules or 0 rule groups loaded"
    fi

    if docker exec lg-alertmanager wget -q -O /dev/null http://127.0.0.1:9093/-/ready 2>/dev/null; then
      doc_pass "Alertmanager: /-/ready OK"
    else
      doc_fail "Alertmanager: /-/ready unreachable"
    fi

    # 7. Schedule switch state and last scheduled demo run time
    sched_var="$(docker exec lg-airflow-scheduler airflow variables get demo_schedule_enabled 2>/dev/null | tr -d '[:space:]' || true)"
    sched_state="${sched_var:-true (default)}"
    sched_file="$LG_DATA_ROOT/artifacts-demo/demo-schedule/state.json"
    if [[ -r "$sched_file" ]]; then
      sched_last="$(jq -r '"\(.last_run_at // "unknown") scenario=\(.last_scenario // "?") id=\(.last_run_id // "?") total=\(.total_runs // 0)"' "$sched_file" 2>/dev/null || echo "unparseable")"
      doc_info "Demo schedule: enabled=${sched_state} | last_run=${sched_last}"
    else
      doc_info "Demo schedule: enabled=${sched_state} | last_run=never (awaiting first scheduled tick)"
    fi

    # 8. Active champion file readable
    prod_champ="$LG_DATA_ROOT/artifacts/model-releases/active_release.json"
    if [[ -r "$prod_champ" ]] && prod_rel="$(jq -er '.current_release.release_id // .release_id // .model_version // "present"' "$prod_champ" 2>/dev/null)"; then
      doc_pass "Production champion: readable (${prod_rel})"
    else
      doc_fail "Production champion: missing or unreadable (${prod_champ})"
    fi
    demo_champ="$LG_DATA_ROOT/artifacts-demo/model-releases/active_release.json"
    if [[ -r "$demo_champ" ]] && demo_rel="$(jq -er '.current_release.release_id // .release_id // .model_version // "present"' "$demo_champ" 2>/dev/null)"; then
      doc_info "Demo champion: readable (${demo_rel})"
    else
      doc_warn "Demo champion: not yet seeded (${demo_champ})"
    fi

    # 9. LLM key set yes/no (never print value)
    llm_val="$(get_env LLM_API_KEY)"
    if [[ -n "$llm_val" && "$llm_val" != *REPLACE_WITH_* ]]; then
      doc_info "LLM_API_KEY: set=yes"
    else
      doc_warn "LLM_API_KEY: set=no (briefs degrade to unavailable/fallback_review)"
    fi

    if (( doctor_failed == 0 )); then
      printf '[demo] Doctor result: PASS\n' >&3
    else
      printf '[demo] Doctor result: FAIL (%d required check(s) failed)\n' "$doctor_failed" >&3
      exit 1
    fi
    ;;
  reset)
    load_demo_services
    lock_ml
    "${compose[@]}" stop "${demo_services[@]}"
    docker exec -i lg-postgres bash -s -- reset < "$repo/airflow/config/demo_db.sh"
    "${SUDO[@]}" rm -rf -- "$LG_DATA_ROOT/artifacts-demo"
    if [[ "$run_id" == all ]]; then
      "${SUDO[@]}" rm -rf -- "$LG_DATA_ROOT/lake" "$LG_DATA_ROOT/oulad_sim"
    else
      "${SUDO[@]}" rm -rf -- "$LG_DATA_ROOT/lake/requests/$run_id" "$LG_DATA_ROOT/lake/raw/$run_id" \
        "$LG_DATA_ROOT/lake/manifests/$run_id.json" "$LG_DATA_ROOT/oulad_sim/$run_id"
    fi
    printf '[demo] Reset scope=%s log=%s\n' "$run_id" "$log" >&3
    ;;
  scenario)
    require_producer
    ran="$(run_state "$run_id")"
    if [[ "$ran" != absent ]]; then
      printf '[demo] DAG run already exists id=%s log=%s\n' "$run_id" "$log" >&3
      print_urls
      exit 0
    fi

    conf="$(jq -nc --arg scenario "$scenario" --arg id "$run_id" --arg week "$week" --arg magnitude "$magnitude" '
      {scenario:$scenario, sim_run_id:$id, force_retrain:($scenario == "rejected_challenger_guard")}
      + (if $week == "" then {} else {drift_week:($week | tonumber)} end)
      + (if $magnitude == "" then {} else {drift_magnitude:($magnitude | tonumber)} end)
    ')"
    start_replay "$scenario" "$run_id" "$conf"
    print_urls
    echo "Follow the run ID in Airflow Graph, then check Kafka pipeline events and Grafana/MLflow." >&3
    ;;
  run)
    run_demo_case
    if (( mismatches > 0 )); then
      printf '[demo] CASE %s: FAIL (%d mismatch(es)) log=%s\n' "$demo_case" "$mismatches" "$log" >&3
      exit 1
    fi
    printf '[demo] CASE %s: PASS log=%s\n' "$demo_case" "$log" >&3
    ;;
  journey-prep)
    resolve_urls
    if ! read_advisor_credentials; then
      echo "[demo] Cannot read advisor credentials from $accounts_file." >&3
      exit 1
    fi
    hdr_file="$(mktemp)"
    body_file="$(mktemp)"
    cleanup_files+=("$hdr_file" "$body_file")
    login_code="$(login_advisor "$hdr_file")"
    if [[ "$login_code" != "200" ]]; then
      printf '[demo] Advisor login failed at %s/api/auth/login (HTTP %s).\n' "$api_base" "$login_code" >&3
      exit 1
    fi
    printf '[demo] Journey sample students (authenticated as %s; credentials redacted)\n' "$advisor_email" >&3
    printf 'Queue: %s/ | Overview: %s/overview\n' "$ui_base" "$ui_base" >&3
    sample_specs=(
      "high_risk_scored|status=scored&order_by=risk_score&limit=1"
      "manual_review|status=manual_review&order_by=uncertainty&limit=1"
      "insufficient_data|status=insufficient_data&order_by=risk_score&limit=1"
    )
    for spec in "${sample_specs[@]}"; do
      IFS='|' read -r label query <<< "$spec"
      http_code="$(curl -sS -o "$body_file" -w '%{http_code}' --max-time 15 \
        -H "@${hdr_file}" "${api_base}/api/predictions?${query}" || echo "000")"
      if [[ "$http_code" != "200" ]]; then
        printf '  %-18s ERROR (HTTP %s)\n' "$label" "$http_code" >&3
        exit 1
      fi
      line="$(jq -r --arg ui "$ui_base" '
        if (.items | length) == 0 then
          "none"
        else
          .items[0] |
          "\(.code_module)/\(.code_presentation)/\(.student_key)\tstatus=\(.status) risk=\(.risk_score // "-") unc=\(.uncertainty // "-") reason=\(.review_reason // "-")\t\($ui)/predictions/\(.code_module)/\(.code_presentation)/\(.student_key)"
        end
      ' "$body_file")"
      if [[ "$line" == "none" ]]; then
        printf '  %-18s (no matching predictions found)\n' "$label" >&3
      else
        IFS=$'\t' read -r key meta url <<< "$line"
        printf '  %-18s %s | %s\n    URL: %s\n' "$label" "$key" "$meta" "$url" >&3
      fi
    done
    ;;
  llm-fail)
    if [[ "$llm_fail_mode" == "on" ]]; then
      if [[ -f "$llm_fail_override" ]]; then
        printf '[demo] llm-fail is already on (override present: %s); no changes.\n' "$llm_fail_override" >&3
        exit 0
      fi
      cat > "$llm_fail_override" <<'YAML'
# Temporary demo override created by scripts/oci/demo.sh llm-fail on.
# Remove via: scripts/oci/demo.sh llm-fail off
services:
  api:
    environment:
      LLM_API_KEY: "demo-llm-fail-unreachable"
      LLM_API_BASE: "http://127.0.0.1:9"
      LLM_FALLBACK_MODEL: ""
      LLM_FALLBACK_API_BASE: ""
      LLM_TIMEOUT_SECONDS: "3"
      LLM_MAX_RETRIES: "0"
YAML
      "${base_compose[@]}" -f "$llm_fail_override" up -d --no-deps --force-recreate --wait api
      printf '[demo] llm-fail ENABLED: wrote %s and recreated api only (LLM_API_BASE=http://127.0.0.1:9, timeout=3s, retries=0).\n' "$llm_fail_override" >&3
      echo "[demo] Expected API result: POST /api/briefs/generate -> HTTP 200 with status=fallback_review (limitations: llm_error)." >&3
      echo "[demo] Restore with: scripts/oci/demo.sh llm-fail off" >&3
    else
      if [[ ! -f "$llm_fail_override" ]]; then
        echo "[demo] llm-fail is already off; no changes." >&3
        exit 0
      fi
      # The override is the recovery state: remove it only once the API runs healthy without the fault.
      "${base_compose[@]}" up -d --no-deps --force-recreate --wait api
      api_state="$(docker inspect --format '{{.State.Status}}{{if .State.Health}}/{{.State.Health.Status}}{{end}}' lg-api)" ||
        fail "Cannot inspect lg-api; the llm-fail override is kept. Re-run: demo.sh llm-fail off"
      [[ "$api_state" == running/healthy ]] ||
        fail "lg-api is $api_state; the llm-fail override is kept. Re-run: demo.sh llm-fail off"
      fault_env="$(docker inspect --format '{{range .Config.Env}}{{if eq . "LLM_API_KEY=demo-llm-fail-unreachable"}}present{{end}}{{end}}' lg-api)" ||
        fail "Cannot inspect lg-api; the llm-fail override is kept. Re-run: demo.sh llm-fail off"
      [[ -z "$fault_env" ]] ||
        fail "lg-api still has the fault settings; the llm-fail override is kept. Re-run: demo.sh llm-fail off"
      rm -f -- "$llm_fail_override"
      printf '[demo] llm-fail DISABLED: removed %s and recreated api with original .env settings.\n' "$llm_fail_override" >&3
    fi
    ;;
  fault)
    case "$fault_target" in
      api) container="lg-api" ;;
      db) container="lg-postgres" ;;
      frontend) container="lg-frontend" ;;
    esac
    if [[ "$fault_yes" != true ]]; then
      printf '[demo] REFUSED: fault %s requires --yes.\n' "$fault_target" >&3
      if [[ "$fault_crash" == true ]]; then
        printf '[demo] Would kill the main process of %s (a crash: restart: unless-stopped restarts it by itself; data and volumes are NOT removed).\n' "$container" >&3
        printf '[demo] Re-run with: scripts/oci/demo.sh fault %s --crash --yes\n' "$fault_target" >&3
      else
        printf '[demo] Would run: docker stop %s (data and volumes are NOT removed).\n' "$container" >&3
        echo "[demo] Note: docker stop disables restart: unless-stopped until you run 'scripts/oci/demo.sh recover'." >&3
        printf '[demo] Re-run with: scripts/oci/demo.sh fault %s --yes\n' "$fault_target" >&3
      fi
      exit 1
    fi
    if [[ "$fault_crash" == true ]]; then
      printf '[demo] Injecting a crash: killing %s (volumes/data preserved)...\n' "$container" >&3
      running="$(docker inspect --format '{{.State.Running}}' "$container")" || fail "Cannot inspect $container."
      [[ "$running" == true ]] || fail "$container is not running."
      pid="$(docker inspect --format '{{.State.Pid}}' "$container")" || fail "Cannot inspect PID for $container."
      [[ "$pid" =~ ^[0-9]+$ ]] || fail "Invalid PID for $container."
      while [[ "$pid" == 0* && ${#pid} -gt 1 ]]; do pid="${pid#0}"; done
      if [[ ${#pid} -gt 7 ]] || (( pid <= 1 )); then
        fail "Invalid PID for $container."
      fi
      "${SUDO[@]}" kill -9 "$pid"
      printf '[demo] Killed %s. Docker should restart it by itself (restart: unless-stopped); watch with: scripts/oci/demo.sh health\n' "$container" >&3
    else
      printf '[demo] Injecting controlled fault: stopping %s (volumes/data preserved)...\n' "$container" >&3
      docker stop "$container"
      printf '[demo] Stopped %s. Inspect impact with: scripts/oci/demo.sh health\n' "$container" >&3
      echo "[demo] Note: restart: unless-stopped will NOT auto-restart a stopped container; restore with: scripts/oci/demo.sh recover" >&3
    fi
    ;;
  recover)
    recover_core
    ;;
  health)
    resolve_urls
    overall="HEALTHY"
    printf '[demo] Health check (%s)\n' "$api_base" >&3
    echo "Containers:" >&3
    for container in "${core_containers[@]}"; do
      state="$(docker inspect --format '{{.State.Status}}{{if .State.Health}}/{{.State.Health.Status}}{{end}}' "$container" 2>/dev/null || echo missing)"
      printf '  %-14s %s\n' "$container" "$state" >&3
      if [[ "$state" != "running/healthy" && "$state" != "running" ]]; then
        overall="DEGRADED"
      fi
    done

    tmp_body="$(mktemp)"
    cleanup_files+=("$tmp_body")
    echo "HTTP checks:" >&3

    hz_code="$(curl -sS -o "$tmp_body" -w '%{http_code}' --max-time 5 "${api_base}/healthz" || echo "000")"
    printf '  %-24s HTTP %s\n' "/healthz" "$hz_code" >&3
    [[ "$hz_code" == "200" ]] || overall="DEGRADED"

    api_code="$(curl -sS -o "$tmp_body" -w '%{http_code}' --max-time 5 "${api_base}/api/health" || echo "000")"
    if [[ "$api_code" == "200" ]]; then
      api_detail="$(jq -r '"db=" + (.dependencies.database // "?") + " llm=" + (.dependencies.llm // "?")' "$tmp_body" 2>/dev/null || echo "unparseable")"
      printf '  %-24s HTTP %s (%s)\n' "/api/health" "$api_code" "$api_detail" >&3
    else
      printf '  %-24s HTTP %s\n' "/api/health" "$api_code" >&3
      overall="DEGRADED"
    fi

    if read_advisor_credentials; then
      hdr_file="$(mktemp)"
      cleanup_files+=("$hdr_file")
      login_code="$(login_advisor "$hdr_file")"
      if [[ "$login_code" == "200" ]]; then
        pred_code="$(curl -sS -o "$tmp_body" -w '%{http_code}' --max-time 10 \
          -H "@${hdr_file}" "${api_base}/api/predictions?limit=1" || echo "000")"
        if [[ "$pred_code" == "200" ]]; then
          pred_total="$(jq -r '.total // "?"' "$tmp_body" 2>/dev/null || echo "?")"
          printf '  %-24s HTTP %s (total=%s)\n' "/api/predictions" "$pred_code" "$pred_total" >&3
        else
          printf '  %-24s HTTP %s\n' "/api/predictions" "$pred_code" >&3
          overall="DEGRADED"
        fi
      else
        printf '  %-24s LOGIN_FAILED (HTTP %s)\n' "/api/predictions" "$login_code" >&3
        overall="DEGRADED"
      fi
    else
      printf '  %-24s SKIP (accounts file not readable)\n' "/api/predictions" >&3
    fi

    if [[ -f "$llm_fail_override" ]]; then
      printf 'LLM fault override: ACTIVE (%s)\n' "$llm_fail_override" >&3
    fi
    printf 'Overall: %s\n' "$overall" >&3
    ;;
esac
