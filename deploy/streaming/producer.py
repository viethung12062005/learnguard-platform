"""Replay four OULAD weeks by default, preserving Kafka partition affinity."""

import argparse
import csv
import json
import math
import os
import sys
import shutil
import tempfile
import time
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path

from contract import (
    COHORT, DIMENSIONS, EVENTS, MAX_WEEKS, PIPELINE, REGISTRATIONS, RUN_ID,
    SCENARIOS, KafkaPublisher, atomic_json, now, rows, student_key,
)


def generate_source(root, scenario):
    from data_simulator import SCENARIOS as SIMULATOR_SCENARIOS, generate_oulad_dataset

    if SCENARIOS != SIMULATOR_SCENARIOS:
        raise RuntimeError("streaming scenario contract differs from the batch simulator")
    shifted = root / "scenario"
    result = generate_oulad_dataset(shifted, scenario)
    if scenario == "baseline_no_drift":
        return shifted, None
    baseline = root / "baseline"
    generate_oulad_dataset(baseline, students_per_presentation=result.split_counts["holdout"])
    return shifted, baseline


def identity(row):
    return (*[row[field] for field in COHORT], row["id_student"], row["id_site"], row["date"])


def registration_payload(row, run_id):
    return {
        "sim_run_id": run_id,
        **{field: row[field] for field in COHORT},
        "student_key": student_key(row["id_student"]),
        "date_registration": float(row["date_registration"]) if row["date_registration"] else None,
        "date_unregistration": (
            float(row["date_unregistration"]) if row["date_unregistration"] else None
        ),
    }


def spool_events(source, work, weeks, scenario, drift_week, magnitude, baseline):
    reference = (
        {identity(row): int(row["sum_click"]) for row in rows(baseline, "studentVle")}
        if baseline else {}
    )
    paths = [work / f"week-{week:02}.jsonl" for week in range(1, weeks + 1)]
    corrupt_candidate = 0
    hash_cache = {}
    with ExitStack() as stack:
        files = [stack.enter_context(path.open("w", encoding="utf-8")) for path in paths]
        with (source / "studentVle.csv").open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                day = int(row["date"])
                if not 0 <= day < weeks * 7:
                    continue
                week = day // 7 + 1
                click = int(row["sum_click"])
                if baseline:
                    original = reference.get(identity(row), click)
                    click = round(original + (click - original) * magnitude) if week >= drift_week else original
                    click = max(0, min(6977, click))
                elif scenario == "gradual_covariate_drift" and week >= drift_week:
                    click = max(0, min(6977, round(click * (1 + magnitude))))
                if scenario == "corrupted_feed_quarantine" and week >= drift_week:
                    if corrupt_candidate % 4 == 0:
                        click = -max(1, click)
                    corrupt_candidate += 1
                sid = row["id_student"]
                if sid not in hash_cache:
                    hash_cache[sid] = student_key(sid)
                item = {
                    **{field: row[field] for field in COHORT},
                    "student_key": hash_cache[sid],
                    "id_site": int(row["id_site"]),
                    "date": day,
                    "sum_click": click,
                }
                files[week - 1].write(json.dumps(item, separators=(",", ":")) + "\n")
    return paths


def publish_run(broker, source, lake, run_id, scenario, weeks, drift_week, magnitude, seconds,
                *, baseline=None, sleep=time.sleep):
    if not RUN_ID.fullmatch(run_id) or scenario not in SCENARIOS:
        raise ValueError("invalid sim_run_id or scenario")
    if not 1 <= drift_week <= weeks <= MAX_WEEKS or not math.isfinite(magnitude) or not 0 <= magnitude <= 10:
        raise ValueError("require 1 <= drift-week <= weeks <= 38 and magnitude in [0, 10]")
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("week-seconds must be finite and non-negative")

    request = lake / "requests" / run_id
    request.mkdir(parents=True)  # Run IDs are immutable, including after interruption.
    started = datetime.now(timezone.utc)
    metadata = {
        "sim_run_id": run_id,
        "scenario": scenario,
        "weeks": weeks,
        "started_at": started.isoformat(timespec="milliseconds"),
    }
    counts = {"events": 0, "registrations": 0}

    def marker(status, detail):
        broker.send(PIPELINE, run_id, {
            "sim_run_id": run_id, "stage": "ingest", "status": status, "detail": detail, "ts": now(),
        }, run_id)
        broker.flush()

    for table in DIMENSIONS:
        shutil.copyfile(source / f"{table}.csv", request / f"{table}.csv")
    atomic_json(request / "request.json", metadata)
    marker("started", {"scenario": scenario, "weeks": weeks})
    try:
        with tempfile.TemporaryDirectory(prefix="lg-vle-") as temporary:
            paths = spool_events(source, Path(temporary), weeks, scenario, drift_week, magnitude, baseline)
            for row in rows(source, "studentRegistration"):
                item = registration_payload(row, run_id)
                broker.send(REGISTRATIONS, item["student_key"], item, run_id)
                counts["registrations"] += 1
            broker.flush()

            for week, path in enumerate(paths, start=1):
                with path.open(encoding="utf-8") as payloads:
                    for line in payloads:
                        item = json.loads(line)
                        item.update({
                            "sim_run_id": run_id,
                            "scenario": scenario,
                            "sim_week": week,
                            "event_ts": (started + timedelta(days=item["date"])).isoformat(
                                timespec="milliseconds"
                            ),
                        })
                        broker.send(EVENTS, item["student_key"], item, run_id)
                        counts["events"] += 1
                broker.flush()
                if seconds:
                    sleep(seconds)
    except Exception:
        try:
            marker("failed", {"reason": "stream producer stopped before completion"})
        except RuntimeError as error:
            print(f"Unable to publish ingest failure: {error}", file=sys.stderr, flush=True)
        raise
    marker("finished", counts)
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=SCENARIOS, default=SCENARIOS[0])
    parser.add_argument("--run-id", "--sim-run-id", required=True)
    parser.add_argument("--weeks", type=int, default=4)
    parser.add_argument("--drift-week", "--week", type=int, default=3)
    parser.add_argument("--drift-magnitude", "--magnitude", type=float, default=1.0)
    parser.add_argument("--week-seconds", type=float, default=float(os.getenv("DEMO_WEEK_SECONDS", "5")))
    parser.add_argument("--fast", action="store_true")
    parser.add_argument("--source", choices=("simulator", "oulad"),
                        default=os.getenv("DEMO_STREAM_SOURCE", "simulator"))
    parser.add_argument("--oulad-dir", type=Path, default=Path("/mnt/data/oulad"))
    args = parser.parse_args()
    if args.source == "oulad" and args.scenario in {"new_semester_cohort", "rejected_challenger_guard"}:
        parser.error("this scenario requires --source simulator")
    with tempfile.TemporaryDirectory(prefix="lg-oulad-") as temporary:
        source, baseline = (args.oulad_dir, None)
        if args.source == "simulator":
            source, baseline = generate_source(Path(temporary), args.scenario)
        broker = KafkaPublisher(os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092"))
        counts = publish_run(broker, source, Path("/mnt/data/lake"), args.run_id, args.scenario,
                             args.weeks, args.drift_week, args.drift_magnitude,
                             0 if args.fast else args.week_seconds, baseline=baseline)
        print(json.dumps({"sim_run_id": args.run_id, "counts": counts}), flush=True)


if __name__ == "__main__":
    main()
