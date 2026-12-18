"""Replay the recorded OULAD 2014B clicks day by day through Kafka.

Long-running and idle until `deploy/ml/live_trajectory.py` asks for a range of days.
Each day is produced, consumed back and landed in the exchange directory.
"""

import argparse
import csv
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

from contract import RUN_ID, STUDENT_VLE, KafkaPublisher, now, rows, student_key

# Separate from lg.vle.events so the demo lake consumer never sees these records.
TOPIC = "lg.live.vle.events"
PRESENTATION = "2014B"
FIRST_DAY, LAST_DAY = 28, 55


def log(message):
    print(f"[stream] {datetime.now(UTC):%H:%M:%S}Z {message}", flush=True)


def spool_days(source, work, first_day, last_day):
    """Split the recorded clicks of the replayed presentation into one file per day."""
    work.mkdir(parents=True, exist_ok=True)
    handles = {
        day: (work / f"day-{day}.jsonl").open("w", encoding="utf-8")
        for day in range(first_day, last_day + 1)
    }
    try:
        for row in rows(source, "studentVle"):
            if row["code_presentation"] != PRESENTATION:
                continue
            handle = handles.get(int(row["date"]))
            if handle is None:
                continue
            event = {
                "code_module": row["code_module"],
                "code_presentation": PRESENTATION,
                "student_key": student_key(row["id_student"]),
                "id_site": int(row["id_site"]),
                "date": int(row["date"]),
                "sum_click": int(row["sum_click"]),
            }
            handle.write(json.dumps(event, separators=(",", ":")) + "\n")
    finally:
        for handle in handles.values():
            handle.close()


def student_ids(source):
    return {
        (row["code_module"], student_key(row["id_student"])): int(row["id_student"])
        for row in rows(source, "studentRegistration")
        if row["code_presentation"] == PRESENTATION
    }


def publish_day(broker, path, day, run_id):
    count = 0
    with path.open(encoding="utf-8") as source:
        for line in source:
            event = {**json.loads(line), "sim_run_id": run_id, "event_ts": now()}
            broker.send(TOPIC, event["student_key"], event, run_id)
            count += 1
    broker.send(TOPIC, run_id, {"sim_run_id": run_id, "day_end": day, "count": count}, run_id)
    broker.flush()
    return count


def consume_day(consumer, day, run_id, ids, timeout=120):
    items = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        message = consumer.poll(1.0)
        if message is None:
            continue
        if message.error():
            raise RuntimeError(str(message.error()))
        item = json.loads(message.value())
        if item.get("sim_run_id") != run_id:
            continue
        if "day_end" in item:
            if item["day_end"] != day or item["count"] != len(items):
                raise RuntimeError(f"day {day}: consumed {len(items)} of {item['count']} events")
            return items
        if item["date"] != day:
            raise RuntimeError(f"day {day}: received an event of day {item['date']}")
        item["id_student"] = ids[(item["code_module"], item["student_key"])]
        items.append(item)
    raise TimeoutError(f"day {day}: no end-of-day marker after {timeout}s")


def land(exchange, day, items):
    pending = exchange / f"day-{day}.tmp"
    with pending.open("w", newline="", encoding="utf-8") as target:
        writer = csv.DictWriter(target, fieldnames=STUDENT_VLE, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(items)
    os.replace(pending, exchange / f"day-{day}.csv")


def replay(broker, consumer, request, work, ids):
    """Stream the requested days and land one CSV per day for the scorer."""
    target = request["dir"]
    for day in range(request["first_day"], request["last_day"] + 1):
        if (target / "abort").exists():
            raise RuntimeError("replay aborted by the scorer")
        started = time.monotonic()
        produced = publish_day(broker, work / f"day-{day}.jsonl", day, request["run_id"])
        items = consume_day(consumer, day, request["run_id"], ids)
        land(target, day, items)
        students = len({(item["code_module"], item["id_student"]) for item in items})
        log(f"day {day} (week {day // 7 + 1}): produced {produced} -> consumed {len(items)} "
            f"events, {students} students, {sum(item['sum_click'] for item in items)} clicks")
        time.sleep(max(0.0, request["seconds_per_day"] - (time.monotonic() - started)))


def next_request(exchange, seen):
    """The scorer asks for days by creating `<exchange>/<run_id>/request.json`."""
    for path in sorted(exchange.glob("*/request.json")):
        run_id = path.parent.name
        if run_id in seen or (path.parent / "abort").exists():
            continue
        request = json.loads(path.read_text(encoding="utf-8"))
        first, last = int(request["first_day"]), int(request["last_day"])
        if not RUN_ID.fullmatch(run_id) or not FIRST_DAY <= first <= last <= LAST_DAY:
            raise ValueError(f"invalid replay request {run_id}")
        return {"run_id": run_id, "dir": path.parent, "first_day": first, "last_day": last,
                "seconds_per_day": float(request["seconds_per_day"])}
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--exchange", type=Path, default=Path("/mnt/data/live"))
    parser.add_argument("--oulad-dir", type=Path, default=Path("/mnt/data/oulad"))
    args = parser.parse_args()

    from confluent_kafka import Consumer, TopicPartition

    work = Path("/tmp/lg-live")
    log(f"reading recorded {PRESENTATION} clicks for days {FIRST_DAY}..{LAST_DAY}")
    spool_days(args.oulad_dir, work, FIRST_DAY, LAST_DAY)
    ids = student_ids(args.oulad_dir)
    bootstrap = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")
    consumer = Consumer({
        "bootstrap.servers": bootstrap,
        "group.id": "learnguard-live",
        "enable.auto.commit": False,
    })
    broker = KafkaPublisher(bootstrap)
    seen = set()
    log("ready: waiting for replay requests")
    while True:
        request = next_request(args.exchange, seen)
        if request is None:
            time.sleep(1.0)
            continue
        seen.add(request["run_id"])
        try:
            _, high = consumer.get_watermark_offsets(TopicPartition(TOPIC, 0), timeout=30)
            consumer.assign([TopicPartition(TOPIC, 0, high)])
            replay(broker, consumer, request, work, ids)
        except Exception as exc:  # noqa: BLE001 - report and keep serving
            log(f"replay {request['run_id']} failed: {exc}")
            if request["dir"].exists():
                (request["dir"] / "error").write_text(str(exc), encoding="utf-8")


if __name__ == "__main__":
    main()
