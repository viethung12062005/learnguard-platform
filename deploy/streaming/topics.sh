#!/bin/sh
# Create the demo topics and apply their retention (also to topics that already exist).
#   DEMO_TOPIC_RETENTION_MS     event, registration and DLQ topics (default 7 days)
#   DEMO_PIPELINE_RETENTION_MS  pipeline status topic (default 7 days)
set -eu

kafka_bin="${KAFKA_BIN:-/opt/kafka/bin}"
data_ms="${DEMO_TOPIC_RETENTION_MS:-604800000}"
pipeline_ms="${DEMO_PIPELINE_RETENTION_MS:-604800000}"

for value in "$data_ms" "$pipeline_ms"; do
    case "$value" in
        ''|0*|*[!0-9]*) echo "Topic retention must be a positive number of milliseconds." >&2; exit 2 ;;
    esac
done

create_topic() {
    "$kafka_bin/kafka-topics.sh" --bootstrap-server kafka:9092 \
        --create --if-not-exists --replication-factor 1 \
        --topic "$1" --partitions "$2" --config "retention.ms=$3"
    "$kafka_bin/kafka-configs.sh" --bootstrap-server kafka:9092 \
        --alter --entity-type topics --entity-name "$1" --add-config "retention.ms=$3"
}

create_topic lg.vle.events 3 "$data_ms"
create_topic lg.registrations 1 "$data_ms"
create_topic lg.pipeline.events 1 "$pipeline_ms"
create_topic lg.vle.events.dlq 1 "$data_ms"
