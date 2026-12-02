#!/usr/bin/env bash
set -euo pipefail
umask 077

usage() {
  echo "Usage: demo.sh up|down|status|reset [all|RUN_ID]|scenario <name> [--week N] [--magnitude X] [--run-id ID]"
}

fail() { printf '[demo] %s\n' "$*" >&2; exit 1; }

action="${1:-}"
scenario=""
week=""
magnitude=""
run_id=""
case "$action" in
  -h|--help) usage; exit 0 ;;
  up|down|status) [[ $# == 1 ]] || fail "$(usage)" ;;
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
log_dir="${LG_LOG_DIR:-/var/log/learnguard}"
dag_id=learnguard_drift_retrain
SUDO=()
if [[ "$EUID" -ne 0 ]]; then SUDO=(sudo -n); fi

[[ -r "$env_file" ]] || fail "Production .env is missing. Deploy the app first."
mkdir -p "$log_dir"
log="$(mktemp "$log_dir/demo-$action-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX.log")"
exec 3>&1
exec >>"$log" 2>&1
trap 'rc=$?; if (( rc != 0 )); then printf "[demo] FAILED %s log=%s\n" "$action" "$log" >&3; fi' EXIT

exec 9>"$base/.demo.lock"
if ! flock -n 9; then
  echo "[demo] Another demo command is in progress." >&3
  exit 1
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
  if ! awk '/^MemAvailable:/ {ok = ($2 >= 15 * 1024 * 1024)} END {exit !ok}' /proc/meminfo; then
    echo "[demo] Need at least 15 GiB of available RAM." >&3
    exit 1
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

compose=(docker compose --project-name learnguard-prod --project-directory "$compose_dir"
  --env-file "$env_file" -f "$compose_dir/docker-compose.prod.yml")
if [[ "$(get_env ENABLE_TLS)" == true ]]; then
  compose+=(-f "$compose_dir/docker-compose.tls.yml")
fi
compose+=(
  -f "$compose_dir/docker-compose.mlops.yml"
  -f "$compose_dir/docker-compose.demo-stream.yml"
  -f "$compose_dir/docker-compose.demo-airflow.yml"
  --profile mlops --profile demo
)
export COMPOSE_IGNORE_ORPHANS=true

# Work from the current checked-out overlays while retaining the live project's name and .env.
# Select the opt-in services by profile so init service names stay owned by their overlays.
demo_names="$("${compose[@]}" config --format json | jq -re '
  [.services | to_entries[] | select((.value.profiles // []) | index("demo")) | .key]
  | select(length > 0) | .[]
')"
mapfile -t demo_services <<< "$demo_names"
mlops_services=(mlflow prometheus alertmanager grafana ml-exporter node-exporter cadvisor)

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

case "$action" in
  up)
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
    lock_ml
    "${SUDO[@]}" bash "$repo/airflow/config/seed_demo.sh" "$LG_DATA_ROOT"
    LG_DEMO_ML_WRITER_PASSWORD="$("${compose[@]}" config --format json |
      jq -er '.services["airflow-scheduler"].environment.LG_DEMO_ML_WRITER_PASSWORD | select(length > 0)')"
    export LG_DEMO_ML_WRITER_PASSWORD
    docker exec -i -e LG_DEMO_ML_WRITER_PASSWORD lg-postgres bash -s -- init < "$repo/airflow/config/demo_db.sh"
    unset LG_DEMO_ML_WRITER_PASSWORD
    # The Postgres image only uses POSTGRES_PASSWORD to initialize empty volumes.
    # Update the metadata role explicitly for upgrades from the old password fallback.
    "${compose[@]}" up -d --wait --no-deps airflow-db
    docker exec -i lg-airflow-db psql -X -v ON_ERROR_STOP=1 -U airflow -d airflow <<'SQL'
\getenv metadata_pw POSTGRES_PASSWORD
ALTER ROLE airflow PASSWORD :'metadata_pw';
SQL
    "${compose[@]}" up -d --no-recreate --no-deps "${mlops_services[@]}"
    "${compose[@]}" up -d "${demo_services[@]}"
    exec {ml_lock_fd}>&-
    printf '[demo] Up requested log=%s\n' "$log" >&3
    print_urls
    ;;
  down)
    "${compose[@]}" stop "${demo_services[@]}"
    if [[ "$(get_env ENABLE_MLOPS)" != true ]]; then
      "${compose[@]}" stop "${mlops_services[@]}"
    fi
    printf '[demo] Demo stopped log=%s\n' "$log" >&3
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
  reset)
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
    if ! docker exec lg-stream-producer test -f /tmp/lg-stream-venv/ready; then
      echo "[demo] Stream producer is not ready. Check demo status and the producer logs." >&3
      exit 1
    fi
    ran="$(docker exec lg-airflow-scheduler airflow dags list-runs "$dag_id" --output json |
      jq -er --arg id "$run_id" 'any(.[]; .run_id == $id) | tostring')"
    if [[ "$ran" == true ]]; then
      printf '[demo] DAG run already exists id=%s log=%s\n' "$run_id" "$log" >&3
      print_urls
      exit 0
    fi

    conf="$(jq -nc --arg scenario "$scenario" --arg id "$run_id" --arg week "$week" --arg magnitude "$magnitude" '
      {scenario:$scenario, sim_run_id:$id, force_retrain:($scenario == "rejected_challenger_guard")}
      + (if $week == "" then {} else {drift_week:($week | tonumber)} end)
      + (if $magnitude == "" then {} else {drift_magnitude:($magnitude | tonumber)} end)
    ')"
    docker exec lg-airflow-scheduler airflow dags trigger "$dag_id" --run-id "$run_id" --conf "$conf"

    printf '[demo] Scheduled %s id=%s log=%s\n' "$scenario" "$run_id" "$log" >&3
    # The sensor expects an immutable manifest for this ID. Replay simulated OULAD
    # only after the scheduler accepts the corresponding run.
    docker exec lg-stream-producer /tmp/lg-stream-venv/bin/python /opt/learnguard/streaming/producer.py \
      --source simulator --scenario "$scenario" --run-id "$run_id" --weeks 4 \
      --drift-week "${week:-3}" --drift-magnitude "${magnitude:-1.0}"
    printf '[demo] Stream replay sent for id=%s\n' "$run_id" >&3
    print_urls
    echo "Follow the run ID in Airflow Graph, then check Kafka pipeline events and Grafana/MLflow." >&3
    ;;
esac
