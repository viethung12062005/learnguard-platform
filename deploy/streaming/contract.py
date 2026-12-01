"""Kafka contracts and OULAD reference data for the demo."""

import csv
import hashlib
import json
import os
import re
from datetime import datetime, timezone

EVENTS = "lg.vle.events"
REGISTRATIONS = "lg.registrations"
PIPELINE = "lg.pipeline.events"
DLQ = "lg.vle.events.dlq"
SCHEMA_VERSION = 1
SCENARIOS = (
    "baseline_no_drift",
    "gradual_covariate_drift",
    "new_semester_cohort",
    "corrupted_feed_quarantine",
    "rejected_challenger_guard",
)
DIMENSIONS = ("courses", "vle", "assessments", "studentInfo", "studentAssessment")
COHORT = ("code_module", "code_presentation")
MODULES = ("AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG")
PRESENTATIONS = ("2013B", "2013J", "2014B", "2014J")
STUDENT_VLE = (*COHORT, "id_student", "id_site", "date", "sum_click")
STUDENT_REG = (*COHORT, "id_student", "date_registration", "date_unregistration")
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
STUDENT_KEY = re.compile(r"[a-f0-9]{16}")
MAX_WEEKS = 38
DEFAULT_MAX_INVALID_RATIO = 0.02


def invalid_ratio(counts):
    invalid = max(counts["invalid"], counts["dlq"])
    total = counts["events"] + counts["registrations"] + invalid
    return invalid / total if total else None


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def student_key(student_id):
    return hashlib.blake2b(str(int(student_id)).encode(), digest_size=8).hexdigest()


def rows(directory, table):
    with (directory / f"{table}.csv").open(newline="", encoding="utf-8-sig") as source:
        yield from csv.DictReader(source)


def atomic_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(pending, path)


def cohort(item):
    return tuple(item[field] for field in COHORT)


def aware_timestamp(value):
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except (TypeError, ValueError):
        return False


def nullable_date(value, low, high):
    return value is None or type(value) in (int, float) and low <= value <= high


class Catalog:
    def __init__(self, source):
        self.cohorts = {
            cohort(row): int(row["module_presentation_length"]) for row in rows(source, "courses")
        }
        self.sites = {(cohort(row), int(row["id_site"])) for row in rows(source, "vle")}
        self.students = {}
        for row in rows(source, "studentInfo"):
            identity = (cohort(row), student_key(row["id_student"]))
            sid = int(row["id_student"])
            if self.students.setdefault(identity, sid) != sid:
                raise ValueError("student_key collision in OULAD cohort")

    def validate(self, topic, item, weeks):
        if not isinstance(item, dict):
            return "expected JSON object"
        run_id = item.get("sim_run_id")
        if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
            return "invalid sim_run_id"
        if any(not isinstance(item.get(field), str) for field in COHORT):
            return "missing or invalid course identity"
        course = cohort(item)
        if course[0] not in MODULES or course[1] not in PRESENTATIONS or course not in self.cohorts:
            return "unknown course module/presentation"
        key = item.get("student_key")
        if not isinstance(key, str) or not STUDENT_KEY.fullmatch(key):
            return "invalid student_key"
        if (course, key) not in self.students:
            return "unknown student_key for course"
        if topic == REGISTRATIONS:
            for field, low, high in (
                ("date_registration", -322, 167), ("date_unregistration", -365, 444),
            ):
                if field not in item or not nullable_date(item[field], low, high):
                    return f"invalid {field}"
            return None

        if item.get("scenario") not in SCENARIOS:
            return "unknown scenario"
        if not aware_timestamp(item.get("event_ts")):
            return "invalid event_ts"
        week, day = item.get("sim_week"), item.get("date")
        if type(week) is not int or type(day) is not int or not (
            1 <= week <= weeks and 0 <= day < weeks * 7 and day // 7 + 1 == week
            and day <= self.cohorts[course]
        ):
            return "date outside simulation/course window or inconsistent sim_week"
        site = item.get("id_site")
        if type(site) is not int or site < 1 or (course, site) not in self.sites:
            return "unknown id_site for course"
        clicks = item.get("sum_click")
        if type(clicks) is not int or not 0 <= clicks <= 6977:
            return "sum_click must be an integer between 0 and 6977"
        return None


class KafkaPublisher:
    def __init__(self, bootstrap):
        from confluent_kafka import Producer

        self.producer = Producer({
            "bootstrap.servers": bootstrap,
            "enable.idempotence": True,
            "allow.auto.create.topics": False,
            "message.timeout.ms": 30000,
            "queue.buffering.max.kbytes": 16384,
            "compression.type": "lz4",
            "partitioner": "murmur2_random",
        })
        self.error = None

    def delivered(self, error, _message):
        if error is not None:
            self.error = error

    def send(self, topic, key, payload, run_id):
        value = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
        while True:
            self.producer.poll(0)
            if self.error is not None:
                raise RuntimeError(str(self.error))
            try:
                self.producer.produce(topic, key=key, value=value,
                                      headers={"sim_run_id": run_id}, on_delivery=self.delivered)
                return
            except BufferError:
                self.producer.poll(0.1)

    def flush(self):
        pending = self.producer.flush(35)
        if pending or self.error is not None:
            raise RuntimeError(f"Kafka delivery failed: {pending} pending, error={self.error}")
