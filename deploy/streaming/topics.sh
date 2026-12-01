#!/bin/sh
set -eu

create_topic() {
    /opt/kafka/bin/kafka-topics.sh --bootstrap-server kafka:9092 \
        --create --if-not-exists --replication-factor 1 \
        --topic "$1" --partitions "$2" --config "retention.ms=$3"
}

create_topic lg.vle.events 3 86400000
create_topic lg.registrations 1 86400000
create_topic lg.pipeline.events 1 604800000
create_topic lg.vle.events.dlq 1 86400000
