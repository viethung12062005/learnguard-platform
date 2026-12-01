"""Pure OULAD contract checks and operational helpers for both LearnGuard DAGs."""

import csv
import json
import math
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import Request, urlopen

from contract import DEFAULT_MAX_INVALID_RATIO, invalid_ratio

SCENARIOS = (
    "baseline_no_drift",
    "gradual_covariate_drift",
    "new_semester_cohort",
    "corrupted_feed_quarantine",
    "rejected_challenger_guard",
)
RUN_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
DATA_ROOT = Path("/mnt/data")
ARTIFACTS = DATA_ROOT / "artifacts"
DEMO_ARTIFACTS = DATA_ROOT / "artifacts-demo"
DRIFT_QUARANTINE = "DATA_QUALITY_OR_SEMANTIC_FAILURE"

# CSV encodings follow the M1 contract. A question mark marks an allowed blank.
PRESENTATION = {"code_module": "text", "code_presentation": "text"}
STUDENT = {**PRESENTATION, "id_student": "int"}
CSV_SCHEMAS = {
    "courses": {**PRESENTATION, "module_presentation_length": "int"},
    "assessments": {
        **PRESENTATION, "id_assessment": "int", "assessment_type": "text",
        "date": "number?", "weight": "number",
    },
    "vle": {
        **PRESENTATION, "id_site": "int", "activity_type": "text",
        "week_from": "number?", "week_to": "number?",
    },
    "studentInfo": {
        **STUDENT, "gender": "text", "region": "text", "highest_education": "text",
        "imd_band": "text?", "age_band": "text", "num_of_prev_attempts": "int",
        "studied_credits": "int", "disability": "text", "final_result": "text",
    },
    "studentRegistration": {
        **STUDENT, "date_registration": "number?", "date_unregistration": "number?",
    },
    "studentAssessment": {
        "id_student": "int", "id_assessment": "int", "date_submitted": "int",
        "is_banked": "int", "score": "number?",
    },
    "studentVle": {**STUDENT, "id_site": "int", "date": "int", "sum_click": "int"},
}


def validate_run_id(value):
    if not isinstance(value, str) or not re.fullmatch(RUN_ID_PATTERN, value):
        raise ValueError("sim_run_id must contain 1–64 ASCII letters, digits, hyphens or underscores")
    return value


def read_object(path):
    with path.open(encoding="utf-8") as stream:
        result = json.load(stream)
    if not isinstance(result, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return result


def manifest_path(run_id):
    return DATA_ROOT / "lake" / "manifests" / f"{validate_run_id(run_id)}.json"


def ingest_ready(dataset, *, run_id=None):
    if run_id is None:
        return all((dataset / f"{table}.csv").is_file() for table in CSV_SCHEMAS)
    path = manifest_path(run_id)
    if not path.is_file():
        return False
    try:
        manifest = read_object(path)
    except (ValueError, UnicodeError):
        # A published but malformed manifest must be recorded by the quality gate.
        return True
    return manifest.get("status") not in {"pending", "running", "in_progress"}


def check_manifest(manifest, run_id, scenario, max_invalid_ratio):
    errors = []
    if manifest.get("sim_run_id") != run_id or manifest.get("scenario") != scenario:
        errors.append("manifest identity differs from the requested run")
    if manifest.get("status") != "complete":
        errors.append("manifest status must be complete")
    if type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 1:
        errors.append("manifest requires stream schema version 1")
    counts = manifest.get("counts")
    if not isinstance(counts, dict) or any(
        type(counts.get(key)) is not int or counts[key] < 0
        for key in ("events", "registrations", "invalid", "dlq")
    ):
        return errors + ["manifest counts must be nonnegative integers"], None
    ratio = invalid_ratio(counts)
    if not counts["events"] or not counts["registrations"]:
        errors.append("manifest requires both event and registration rows")
    if ratio is None or ratio > max_invalid_ratio:
        errors.append(f"invalid/DLQ ratio exceeds {max_invalid_ratio:.1%} or cannot be computed")
    return errors, ratio


def check_csv(path, columns):
    row_count = 0
    try:
        with path.open(encoding="utf-8-sig", newline="") as source:
            rows = csv.reader(source, strict=True)
            header = next(rows, [])
            if len(set(header)) != len(header) or not columns.keys() <= set(header):
                return 0, "missing required columns or duplicate column names"
            indices = [(header.index(name), name, kind) for name, kind in columns.items()]
            click_index = header.index("sum_click") if "sum_click" in columns else None
            for row in rows:
                row_count += 1
                if len(row) != len(header):
                    return row_count, f"row {rows.line_num}: incorrect column count"
                for index, name, kind in indices:
                    value = row[index].strip()
                    if not valid_value(value, kind):
                        return row_count, f"row {rows.line_num}: {name} must be {kind}"
                if click_index is not None:
                    clicks = int(row[click_index])
                    if not 1 <= clicks <= 6977:
                        return row_count, f"row {rows.line_num}: sum_click outside OULAD bounds"
    except (OSError, ValueError, csv.Error) as exc:
        return row_count, f"{type(exc).__name__} reading {path.name}"
    if not row_count:
        return 0, "no data rows"
    return row_count, None


def valid_value(value, kind):
    if value.casefold() in ("", "null", "none", "nan", "na", "<na>", "n/a"):
        return kind.endswith("?")
    kind = kind.removesuffix("?")
    if kind == "text":
        return True
    if kind == "int":
        return bool(re.fullmatch(r"[+-]?[0-9]+", value))
    try:
        return math.isfinite(float(value))
    except ValueError:
        return False


def quality_report(dataset, run_id, scenario, *, demo, max_invalid_ratio=DEFAULT_MAX_INVALID_RATIO):
    if not 0 <= max_invalid_ratio <= 1:
        raise ValueError("DLQ_MAX_RATIO must be within [0, 1]")
    errors = []
    invalid_ratio = None
    row_counts = {}
    if demo:
        try:
            manifest = read_object(manifest_path(run_id))
            errors, invalid_ratio = check_manifest(manifest, run_id, scenario, max_invalid_ratio)
        except (OSError, ValueError) as exc:
            errors = [f"invalid manifest ({type(exc).__name__})"]
    # The manifest is the publication marker. A rejected manifest may precede the CSVs.
    if not errors:
        for table, columns in CSV_SCHEMAS.items():
            filename = f"{table}.csv"
            count, error = check_csv(dataset / filename, columns)
            row_counts[filename] = count
            if error:
                errors.append(f"{filename}: {error}")
    return {
        "sim_run_id": run_id, "scenario": scenario,
        "checked_at": datetime.now(UTC).isoformat(),
        "status": "quarantined" if errors else "passed",
        "invalid_ratio": invalid_ratio, "max_invalid_ratio": max_invalid_ratio,
        "row_counts": row_counts, "errors": errors,
    }


def write_report(report, root=ARTIFACTS):
    target = root / "data-quality" / f"{validate_run_id(report['sim_run_id'])}.json"
    write_json(target, report)
    return target


def write_json(target, data):
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=target.parent, encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(data, stream, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            temporary.chmod(0o644)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)


def drift_route(run, *, force_retrain):
    decision = run.get("drift_status")
    if decision == DRIFT_QUARANTINE:
        return "quarantine"
    if run.get("outcome") != "detect_only" or decision not in {
        "NO_DRIFT", "WARN_MONITOR", "DRIFT_RETRAIN_RECOMMENDED",
    }:
        raise ValueError("detect-only did not produce a recognized drift decision")
    if force_retrain or decision == "DRIFT_RETRAIN_RECOMMENDED" or run.get("bootstrap"):
        return "retrain"
    return "no_action"


def release_result(run):
    champion = run.get("champion_after")
    outcome = run.get("outcome")
    if run.get("drift_status") == DRIFT_QUARANTINE:
        return "quarantine", "quarantined", "ML worker blocked training on a quality or semantic failure"
    if outcome == "retrained":
        release = f"release-{run['run_id']}"
        if champion == release and "champion_before" in run and champion != run["champion_before"]:
            return "promote_or_reject", "promoted", f"Promoted {release}"
        if "champion_before" not in run:
            return "promote_or_reject", "no_action", "Run did not record a champion transition"
        return "promote_or_reject", "no_action", f"Run did not promote a new champion; current champion={champion or 'none'}"
    if outcome == "rejected":
        return "promote_or_reject", "rejected", f"Challenger rejected; current champion={champion or 'none'}"
    if outcome == "skipped":
        return "promote_or_reject", "no_action", f"ML worker kept champion={champion or 'none'}"
    raise ValueError(f"unexpected ML outcome: {outcome}")


def post_alert(event):
    timestamp = datetime.fromisoformat(event["ts"])
    alert = {
        "labels": {
            "alertname": "LGDemoPipelineEvent", "severity": "info",
            **{key: event[key] for key in ("sim_run_id", "stage", "status")},
        },
        "annotations": {"summary": event["detail"]},
        "startsAt": event["ts"],
        "endsAt": (timestamp + timedelta(hours=1)).isoformat(),
    }
    request = Request(
        "http://alertmanager:9093/api/v2/alerts", data=json.dumps([alert]).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urlopen(request, timeout=10):
        pass


def publish_event(event):
    from confluent_kafka import Producer

    delivery_errors = []
    producer = Producer({
        "bootstrap.servers": "kafka:9092",
        "enable.idempotence": True,
        "message.timeout.ms": 10000,
    })
    producer.produce(
        "lg.pipeline.events", key=f"{event['sim_run_id']}:{event['stage']}",
        value=json.dumps(event).encode(),
        on_delivery=lambda error, _message: delivery_errors.append(error) if error else None,
    )
    if producer.flush(12) or delivery_errors:
        raise RuntimeError("Kafka did not acknowledge the pipeline event")


def deliver_notification(event, token, root=ARTIFACTS):
    path = root / "demo-notifications" / f"{validate_run_id(token)}.json"
    try:
        receipt = read_object(path)
    except FileNotFoundError:
        receipt = {"event": {**event, "ts": datetime.now(UTC).isoformat()}, "delivered": []}
        write_json(path, receipt)

    errors = []
    for name, send in (("Kafka", publish_event), ("Alertmanager", post_alert)):
        if name in receipt["delivered"]:
            continue
        try:
            send(receipt["event"])
        except Exception as exc:
            errors.append(f"{name} ({type(exc).__name__})")
        else:
            receipt["delivered"].append(name)
            write_json(path, receipt)
    if errors:
        raise RuntimeError("Notification delivery failed: " + ", ".join(errors))
