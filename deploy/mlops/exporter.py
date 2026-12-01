"""Serve LearnGuard artifacts as Prometheus text exposition (0.0.4).

File (relative to the artifacts root)                 JSON path / meaning
drift-reports/*/drift_report.json                      $.max_psi, $.psi_by_feature.*, $.decision
model-releases/active_release.json                    $.current_release.{release_id,model_version}
evaluations/<active release_id minus release->/eval_ml.json
  checks[id=validation_metrics].observed.metrics:
    roc_auc, pr_auc                                   auc, pr_auc
    precision_at_top_20_pct, recall_at_top_20_pct      precision_at_alert_budget, recall_at_alert_budget
    brier_score, ece                                  brier, ece
prediction-batches/*/manifest.json                    $.row_count (latest published batch, a gauge)
pipeline-runs/last_run.json                           $.finished_at, $.status, $.outcome, $.duration_s
pipeline-runs/history.jsonl                           $.outcome per row (retrained/rejected count as attempts)

Latest drift, evaluation age and prediction batch use the producer's $.created_at.
Age of the active release pointer uses $.updated_at (also set on rollback).
"""

import http.client
import json
import math
import os
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
OUTCOMES = ("retrained", "skipped", "rejected", "detect_only", "failed")
DRIFT_STATUSES = (
    "NO_DRIFT",
    "WARN_MONITOR",
    "DRIFT_RETRAIN_RECOMMENDED",
    "DATA_QUALITY_OR_SEMANTIC_FAILURE",
)
MODEL_METRICS = {
    "auc": "roc_auc",
    "pr_auc": "pr_auc",
    "precision_at_alert_budget": "precision_at_top_20_pct",
    "recall_at_alert_budget": "recall_at_top_20_pct",
    "brier": "brier_score",
    "ece": "ece",
}


def as_object(value):
    return value if isinstance(value, dict) else {}


def number(value):
    if type(value) not in (int, float):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:
        return None


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            return parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    return None


def decode_object(data):
    value = json.loads(data)
    if not isinstance(value, dict):
        raise TypeError("expected a JSON object")
    return value


def decode_document(source):
    return decode_object(source.read())


def escape_label(value):
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class Metrics:
    def __init__(self):
        self.lines = []

    def family(self, name, help_text, samples, kind="gauge"):
        name = "lg_" + name
        self.lines.extend((f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"))
        for value, labels in samples:
            if value is None:
                continue
            pairs = ",".join(
                f'{key}="{escape_label(label)}"' for key, label in labels.items()
            )
            suffix = "{" + pairs + "}" if pairs else ""
            self.lines.append(f"{name}{suffix} {value}")

    def scalar(self, name, help_text, value, kind="gauge"):
        self.family(name, help_text, [(value, {})], kind)


class ArtifactMetrics:
    def __init__(self, root):
        self.root = Path(root)
        self.cache = {}
        self.errors = 0
        self.lock = Lock()

    def read(self, path, parser=decode_document):
        try:
            with path.open("rb") as source:
                state = os.fstat(source.fileno())
                revision = (state.st_ino, state.st_mtime_ns, state.st_size)
                cached = self.cache.get(path)
                if cached is not None and cached[0] == revision:
                    return cached[1]
                try:
                    value = parser(source)
                except (TypeError, ValueError, RecursionError):
                    self.errors += 1
                    value = None
                self.cache[path] = (revision, value)
                return value
        except FileNotFoundError:
            self.cache.pop(path, None)
        except OSError:
            self.errors += 1
        return None

    def latest(self, directory, filename, schema):
        collection = self.root / directory
        latest = None
        try:
            for run_dir in collection.iterdir():
                if run_dir.name.startswith("."):
                    continue
                document = self.read(run_dir / filename)
                if document is None:
                    continue
                created = timestamp(document.get("created_at"))
                if document.get("schema_version") != schema or created is None:
                    continue
                candidate = (created, run_dir.name, document)
                if latest is None or candidate[:2] > latest[:2]:
                    latest = candidate
        except FileNotFoundError:
            pass
        except OSError:
            self.errors += 1
        return latest[2] if latest else {}

    def count_history(self, source):
        counts = dict.fromkeys(OUTCOMES, 0)
        for line in source:
            if not line.strip():
                continue
            try:
                outcome = decode_object(line).get("outcome")
                if isinstance(outcome, str) and outcome in counts:
                    counts[outcome] += 1
                else:
                    self.errors += 1
            except (TypeError, ValueError, RecursionError):
                self.errors += 1
        return counts

    def drift_metrics(self, metrics, drift):
        metrics.scalar(
            "drift_max_psi", "Maximum feature PSI.", number(drift.get("max_psi"))
        )
        metrics.family(
            "drift_feature_psi",
            "PSI per input feature.",
            [
                (number(value), {"feature": feature})
                for feature, value in sorted(
                    as_object(drift.get("psi_by_feature")).items()
                )
            ],
        )
        decision = drift.get("decision")
        metrics.family(
            "drift_status",
            "Latest drift decision (one-hot).",
            [
                (int(decision == status), {"status": status})
                for status in DRIFT_STATUSES
                if decision in DRIFT_STATUSES
            ],
        )

    def champion_metrics(self, metrics, pointer):
        release = as_object(pointer.get("current_release"))
        release_id = release.get("release_id")
        model_version = release.get("model_version")
        identity = []
        if isinstance(release_id, str) and isinstance(model_version, str):
            identity.append(
                (1, {"release_id": release_id, "model_version": model_version})
            )
        metrics.family("model_release_info", "Active champion model release.", identity)
        scores = {}
        if isinstance(release_id, str) and release_id.startswith("release-"):
            run_id = release_id.removeprefix("release-")
            if run_id and not run_id.startswith(".") and Path(run_id).name == run_id:
                scorecard = (
                    self.read(self.root / "evaluations" / run_id / "eval_ml.json") or {}
                )
                checks = scorecard.get("checks")
                if scorecard.get("schema_version") == "eval-report.v1" and isinstance(
                    checks, list
                ):
                    for check in map(as_object, checks):
                        if check.get("id") == "validation_metrics":
                            scores = as_object(
                                as_object(check.get("observed")).get("metrics")
                            )
                            break
        metrics.family(
            "model_metric",
            "Active champion validation metric.",
            [
                (number(scores.get(key)), {"metric": metric, "split": "validation"})
                for metric, key in MODEL_METRICS.items()
            ],
        )

    def pipeline_metrics(self, metrics):
        runs = self.root / "pipeline-runs"
        last = self.read(runs / "last_run.json") or {}
        counts = self.read(runs / "history.jsonl", self.count_history) or dict.fromkeys(
            OUTCOMES, 0
        )
        metrics.scalar(
            "pipeline_last_run_timestamp_seconds",
            "Last pipeline finish time.",
            timestamp(last.get("finished_at")),
        )
        status = last.get("status")
        metrics.scalar(
            "pipeline_last_run_success",
            "Last pipeline run completed successfully.",
            int(status == "ok") if status in ("ok", "failed") else None,
        )
        outcome = last.get("outcome")
        metrics.family(
            "pipeline_last_outcome",
            "Latest pipeline outcome (one-hot).",
            [
                (int(outcome == candidate), {"outcome": candidate})
                for candidate in OUTCOMES
                if outcome in OUTCOMES
            ],
        )
        metrics.scalar(
            "pipeline_duration_seconds",
            "Duration of last pipeline run.",
            number(last.get("duration_s")),
        )
        metrics.scalar(
            "retrain_total",
            "Completed retraining attempts recorded in history.",
            counts["retrained"] + counts["rejected"],
            "counter",
        )
        metrics.scalar(
            "retrain_rejected_total",
            "Rejected challengers recorded in history.",
            counts["rejected"],
            "counter",
        )

    def render(self):
        with self.lock:
            for path in list(self.cache):
                try:
                    if not path.parent.is_dir():
                        del self.cache[path]
                except OSError:
                    pass
            drift = self.latest("drift-reports", "drift_report.json", "drift-report.v1")
            evaluation = self.latest("evaluations", "eval_ml.json", "eval-report.v1")
            batch = self.latest(
                "prediction-batches", "manifest.json", "prediction-batch.v1"
            )
            pointer = (
                self.read(self.root / "model-releases" / "active_release.json") or {}
            )
            metrics = Metrics()
            self.drift_metrics(metrics, drift)
            self.champion_metrics(metrics, pointer)
            rows = batch.get("row_count")
            metrics.scalar(
                "predictions_total",
                "Rows in the latest published prediction batch.",
                number(rows) if type(rows) is int and rows >= 0 else None,
            )
            self.pipeline_metrics(metrics)
            now = time.time()
            artifacts = {
                "drift_report": drift.get("created_at"),
                "evaluation": evaluation.get("created_at"),
                "active_release": pointer.get("updated_at"),
            }
            metrics.family(
                "artifact_age_seconds",
                "Time since artifact publication.",
                [
                    (max(0.0, now - published), {"kind": kind})
                    for kind, date in artifacts.items()
                    if (published := timestamp(date)) is not None
                ],
            )
            metrics.scalar(
                "exporter_scrape_errors_total",
                "Artifact read and decode errors.",
                self.errors,
                "counter",
            )
            return ("\n".join(metrics.lines) + "\n").encode("utf-8", errors="replace")


def mlflow_healthy():
    # Fixed internal target. Support versions serving /health under the UI prefix.
    connection = http.client.HTTPConnection("mlflow", 5000, timeout=2)
    try:
        for path in ("/mlflow/health", "/health"):
            connection.request("GET", path)
            with connection.getresponse() as response:
                if response.status == 200 and response.read(3) == b"OK":
                    return True
    except (OSError, http.client.HTTPException):
        pass
    finally:
        connection.close()
    return False


class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/metrics":
            self.reply(200, self.server.artifacts.render())
        elif self.path == "/probe/mlflow":
            healthy = mlflow_healthy()
            self.reply(200 if healthy else 503, b"# MLflow HTTP health probe\n")
        else:
            self.send_error(404)

    def reply(self, status, payload):
        self.send_response(status)
        self.send_header("Content-Type", CONTENT_TYPE)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        # Avoid logging one access line per scrape.
        pass


def main():
    root = os.environ.get("LG_ARTIFACTS_DIR", "/mnt/data/artifacts")
    with ThreadingHTTPServer(("0.0.0.0", 9108), MetricsHandler) as server:
        server.artifacts = ArtifactMetrics(root)
        server.serve_forever()


if __name__ == "__main__":
    main()
