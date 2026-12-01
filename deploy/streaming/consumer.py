"""Validate Kafka records, flush lake partitions, and publish an OULAD snapshot."""

import csv
import fcntl
import json
import os
import shutil
import tempfile
from collections import defaultdict
from pathlib import Path
from time import monotonic

from contract import (
    DEFAULT_MAX_INVALID_RATIO, DIMENSIONS, DLQ, EVENTS, PIPELINE, REGISTRATIONS,
    RUN_ID, SCHEMA_VERSION, STUDENT_REG, STUDENT_VLE, Catalog, KafkaPublisher,
    atomic_json, cohort, invalid_ratio, now,
)


class LakeRun:
    def __init__(self, request, raw, output, manifest, threshold):
        self.request = request
        self.raw = raw
        self.output = output
        self.manifest = manifest
        self.threshold = threshold
        self.catalog = Catalog(request)
        self.state = json.loads((request / "request.json").read_text(encoding="utf-8"))
        self.state.update({
            "counts": {"events": 0, "registrations": 0, "invalid": 0, "dlq": 0},
            "schema_version": SCHEMA_VERSION,
            "finished_at": None,
            "status": "running",
        })
        self.received = {"events": 0, "registrations": 0}
        self.expected = None
        self.buffer = defaultdict(list)
        self.buffered = 0
        self.last_week = None
        if raw.exists():
            shutil.rmtree(raw)
        if output.exists():
            shutil.rmtree(output)  # Only called for runs without a terminal manifest.
        atomic_json(manifest, self.state)

    def accept(self, topic, item):
        week = item["sim_week"] if topic == EVENTS else 1
        if self.last_week is not None and week != self.last_week:
            self.flush()
        name = "events" if topic == EVENTS else "registrations"
        self.buffer[(week, name)].append(item)
        self.buffered += 1
        self.last_week = week
        self.state["counts"][name] += 1
        if self.buffered >= 512:
            self.flush()

    def flush(self):
        if not self.buffer:
            return
        for (week, name), items in self.buffer.items():
            directory = self.raw / f"week={week:02}"
            directory.mkdir(parents=True, exist_ok=True)
            with (directory / f"{name}.jsonl").open("a", encoding="utf-8") as file:
                file.writelines(json.dumps(item, separators=(",", ":")) + "\n" for item in items)
        self.buffer.clear()
        self.buffered = 0
        atomic_json(self.manifest, self.state)

    def rebuild_dataset(self):
        def rebuild(name, columns, payloads):
            count = 0
            with (staging / f"{name}.csv").open("w", newline="", encoding="utf-8") as file:
                writer = csv.DictWriter(file, fieldnames=columns)
                writer.writeheader()
                for path in sorted(self.raw.glob(f"week=*/{payloads}.jsonl")):
                    with path.open(encoding="utf-8") as source:
                        for line in source:
                            item = json.loads(line)
                            if name == "studentVle" and item["sum_click"] == 0:
                                continue  # OULAD has no rows for zero clicks.
                            item["id_student"] = self.catalog.students[(cohort(item), item["student_key"])]
                            if name == "studentRegistration":
                                for field in ("date_registration", "date_unregistration"):
                                    if item[field] is not None:
                                        item[field] = float(item[field])
                            writer.writerow({column: item[column] for column in columns})
                            count += 1
            return count

        with tempfile.TemporaryDirectory(prefix=".build-", dir=self.output.parent) as temporary:
            staging = Path(temporary) / "oulad"
            staging.mkdir()
            for table in DIMENSIONS:
                shutil.copyfile(self.request / f"{table}.csv", staging / f"{table}.csv")
            vle_rows = rebuild("studentVle", STUDENT_VLE, "events")
            reg_rows = rebuild("studentRegistration", STUDENT_REG, "registrations")
            if not vle_rows or not reg_rows:
                return False
            # The manifest becomes complete only after all seven files are visible.
            staging.rename(self.output)
        return True

    def finish(self, failure=None):
        if failure is None and self.expected is None:
            return False
        if failure is None:
            if any(self.received[name] > expected for name, expected in self.expected.items()):
                failure = "received more Kafka records than the producer reported"
            elif self.received != self.expected:
                return False

        self.flush()
        ratio = invalid_ratio(self.state["counts"])
        if failure is None and (ratio is None or ratio > self.threshold):
            failure = f"invalid ratio {ratio} is undefined or exceeds DLQ_MAX_RATIO={self.threshold}"
        if failure is None and not self.rebuild_dataset():
            failure = "empty OULAD click or registration table"
        if failure is not None:
            self.state["reason"] = failure
        self.state["status"] = "quarantined" if failure else "complete"
        self.state["finished_at"] = now()
        atomic_json(self.manifest, self.state)
        print(f'{self.state["sim_run_id"]}: {self.state["status"]} {self.state["counts"]}', flush=True)
        return True


class LakeConsumer:
    def __init__(self, lake, output, dlq, threshold):
        if not 0 <= threshold <= 1:
            raise ValueError("DLQ_MAX_RATIO must be within [0, 1]")
        self.lake = lake
        self.output = output
        self.dlq = dlq
        self.threshold = threshold
        self.active = {}
        self.terminal = set()
        output.mkdir(parents=True, exist_ok=True)

    def run(self, run_id):
        if run_id in self.active:
            return self.active[run_id]
        if run_id in self.terminal:
            return None
        manifest = self.lake / "manifests" / f"{run_id}.json"
        if manifest.is_file() and json.loads(manifest.read_text())["status"] in {
            "complete", "quarantined",
        }:
            self.terminal.add(run_id)
            return None
        request = self.lake / "requests" / run_id
        if not (request / "request.json").is_file():
            return None
        run = LakeRun(request, self.lake / "raw" / run_id, self.output / run_id,
                      manifest, self.threshold)
        self.active[run_id] = run
        return run

    def flush(self):
        for run in self.active.values():
            run.flush()

    def reject(self, run_id, topic, reason, payload, key, offset):
        self.dlq.send(DLQ, offset or key or run_id, {
            "sim_run_id": run_id,
            "source_topic": topic,
            "source_offset": offset,
            "reason": reason,
            "payload": payload[:4096].decode(errors="replace"),
            "ts": now(),
        }, run_id or "")
        self.dlq.flush()

    def handle(self, topic, payload, run_header=None, key=None, offset=None):
        payload = payload or b""
        try:
            item = json.loads(payload)
        except (ValueError, UnicodeError):
            item = None
        identity = item.get("sim_run_id") if isinstance(item, dict) else None
        run_id = run_header or identity
        if topic == PIPELINE and (not isinstance(item, dict) or item.get("stage") != "ingest"):
            return
        valid_id = isinstance(run_id, str) and RUN_ID.fullmatch(run_id)
        run = self.run(run_id) if valid_id else None
        if run is None:
            if topic != PIPELINE and (not valid_id or run_id not in self.terminal):
                self.reject(run_id if valid_id else None, topic, "unknown simulation run",
                            payload, key, offset)
            return

        failure = None
        if topic == PIPELINE:
            if identity != run_id:
                return
            if item.get("status") == "finished":
                run.flush()
                detail = item.get("detail")
                if isinstance(detail, dict) and all(
                    type(detail.get(name)) is int and detail[name] >= 0 for name in run.received
                ):
                    run.expected = {name: detail[name] for name in run.received}
                else:
                    failure = "invalid producer completion counts"
            elif item.get("status") == "failed":
                failure = "producer reported an ingest failure"
        else:
            name = "events" if topic == EVENTS else "registrations"
            run.received[name] += 1
            reason = run.catalog.validate(topic, item, run.state["weeks"])
            if reason is None and identity != run_id:
                reason = "sim_run_id differs from Kafka header"
            if reason is None and key != item["student_key"]:
                reason = "student_key differs from Kafka partition key"
            if reason is None and topic == EVENTS and item["scenario"] != run.state["scenario"]:
                reason = "scenario differs from stream request"
            if reason:
                self.reject(run_id, topic, reason, payload, key, offset)
                run.state["counts"]["invalid"] += 1
                run.state["counts"]["dlq"] += 1
            else:
                run.accept(topic, item)

        if run.finish(failure):
            del self.active[run_id]
            self.terminal.add(run_id)


def decoded(value):
    return value.decode(errors="replace") if value else None


def commit_flushed(consumer, pipeline):
    pipeline.flush()
    # Incomplete snapshots are rebuilt by replay. Committing across any
    # active run would discard records needed to rebuild that run.
    if pipeline.active:
        return False
    for partition in consumer.commit(asynchronous=False) or ():
        if partition.error is not None:
            raise RuntimeError(f"Kafka offset commit failed: {partition.error}")
    return True


def main():
    from confluent_kafka import Consumer

    bootstrap = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")
    lake = Path("/mnt/data/lake")
    with (lake / ".consumer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pipeline = LakeConsumer(lake, Path("/mnt/data/oulad_sim"), KafkaPublisher(bootstrap),
                                float(os.getenv("DLQ_MAX_RATIO", DEFAULT_MAX_INVALID_RATIO)))
        consumer = Consumer({
            "bootstrap.servers": bootstrap,
            "group.id": "learnguard-demo-lake",
            "auto.offset.reset": "earliest",
            "enable.auto.commit": False,
            "enable.auto.offset.store": False,
            "allow.auto.create.topics": False,
            "queued.max.messages.kbytes": 16384,
        })
        consumer.subscribe([EVENTS, REGISTRATIONS, PIPELINE])
        pending = False
        next_flush = monotonic() + 1
        try:
            while True:
                was_active = bool(pipeline.active)
                record = consumer.poll(1)
                if record is not None:
                    if record.error():
                        raise RuntimeError(str(record.error()))
                    headers = dict(record.headers() or ())
                    offset = f"{record.topic()}:{record.partition()}:{record.offset()}"
                    pipeline.handle(record.topic(), record.value(), decoded(headers.get("sim_run_id")),
                                    decoded(record.key()), offset)
                    consumer.store_offsets(message=record)
                    pending = True
                if (was_active and not pipeline.active) or monotonic() >= next_flush:
                    if pending and commit_flushed(consumer, pipeline):
                        pending = False
                    next_flush = monotonic() + 1
        finally:
            consumer.close()


if __name__ == "__main__":
    main()
