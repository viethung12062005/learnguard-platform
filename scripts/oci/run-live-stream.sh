#!/usr/bin/env bash
# Start, stop or restore the live data stream on the VM. Run as the deploy user.
set -euo pipefail

action=""
seconds_per_day=5
while [[ $# -gt 0 ]]; do
  case "$1" in
    --action) action="${2:-}"; shift 2 ;;
    --seconds-per-day) seconds_per_day="${2:-}"; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 64 ;;
  esac
done
[[ "${action}" =~ ^(start|stop|restore)$ ]] || { echo "--action must be start, stop or restore" >&2; exit 64; }
[[ "${seconds_per_day}" =~ ^[0-9]{1,2}$ ]] || { echo "--seconds-per-day must be 0..99" >&2; exit 64; }

fail() { echo "[live] ERROR: $*" >&2; exit 1; }

LG_BASE="${LG_BASE:-/opt/learnguard}"
cd "${LG_BASE}/deploy/digitalocean"
export LG_DATA_ROOT="${LG_DATA_ROOT:-${LG_BASE}/data}"
export LG_ML_LOCK="${LG_BASE}/.ml.lock"
export LIVE_SECONDS_PER_DAY="${seconds_per_day}"
export COMPOSE_IGNORE_ORPHANS=true
compose=(docker compose --env-file .env -f docker-compose.prod.yml
  -f docker-compose.demo-stream.yml -f docker-compose.live-stream.yml --profile demo --profile live)
kafka_marker="${LG_BASE}/.live-stream-started-kafka"

running() { [[ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null || true)" == "true" ]]; }
sql() {
  # shellcheck disable=SC2016  # expanded inside the container
  docker exec lg-postgres sh -c 'exec psql -X -tA -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"' sh "$1"
}

running lg-postgres || fail "lg-postgres is not running"

if [[ "${action}" == "stop" ]]; then
  "${compose[@]}" stop live-replay live-scorer >&2
  if [[ -e "${kafka_marker}" ]]; then
    "${compose[@]}" stop kafka >&2
    rm -f "${kafka_marker}"
  fi
  echo "[live] OK stopped"
  exit 0
fi

touch "${LG_ML_LOCK}"
chmod 0644 "${LG_ML_LOCK}" 2>/dev/null || true # the scorer (uid 10001) locks it
if [[ "${action}" == "restore" ]]; then
  "${compose[@]}" run --rm --no-deps -T live-scorer --restore </dev/null >&2 \
    || fail "restore failed (was the stream ever started?)"
  echo "[live] OK restored to week 4"
  exit 0
fi

for name in studentVle studentInfo studentRegistration; do
  [[ -r "${LG_DATA_ROOT}/oulad/${name}.csv" ]] || fail "missing ${name}.csv"
done
[[ "$(sql "SELECT to_regclass('public.stream_commands') IS NOT NULL")" == "t" ]] \
  || fail "table stream_commands is missing: deploy the backend migration first"
"${compose[@]}" run --rm --no-deps -T --entrypoint python live-scorer \
  -c 'import learnguard.ml.trajectory' </dev/null >&2 \
  || fail "the ML image has no learnguard.ml.trajectory: bump the ml pin and deploy first"

available_kb="$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)"
(( available_kb >= 4718592 )) || fail "less than 4.5 GiB of memory available for scoring"

if ! running lg-kafka; then
  touch "${kafka_marker}"
  "${compose[@]}" up -d --wait kafka >&2
fi
docker exec -e KAFKA_HEAP_OPTS=-Xmx128m lg-kafka /opt/kafka/bin/kafka-topics.sh \
  --bootstrap-server localhost:9092 --create --if-not-exists --replication-factor 1 \
  --partitions 1 --topic lg.live.vle.events --config retention.ms=86400000 >&2

"${compose[@]}" up -d --no-deps live-init >&2
"${compose[@]}" up -d --force-recreate live-replay live-scorer >&2
for _ in $(seq 1 36); do
  fresh="$(sql "SELECT heartbeat_at > now() - interval '15 seconds' FROM stream_status WHERE id = 1")"
  if [[ "${fresh}" == "t" ]]; then
    echo "[live] OK started (${seconds_per_day}s per day); use the admin stream page"
    exit 0
  fi
  sleep 5
done
"${compose[@]}" logs --tail 20 live-scorer >&2
fail "no heartbeat from the stream service after 180s"
