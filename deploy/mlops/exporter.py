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

The lg_* series above describe the production artifacts. The learnguard_* series carry a
scope label (prod|demo) and drive the incident alerts. Extra inputs:
  <root>/data-quality/*.json                             $.sim_run_id, $.status, $.checked_at
  <root>/pipeline-runs/history.jsonl                     latest retrained/rejected row
  LG_DB_STATS_DIR/{prod,demo}.json                       aggregate counts from db-stats.sh
  LG_INCIDENTS_FILE                                      one JSON line per incident action
"""

import http.client
import json
import math
import os
import re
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
QUALITY_FAILURE = "DATA_QUALITY_OR_SEMANTIC_FAILURE"
RETRAIN_RECOMMENDED = "DRIFT_RETRAIN_RECOMMENDED"
GATE_DECISIONS = {"retrained": "promoted", "rejected": "rejected"}
# Closed value sets (backend entities.py); anything else is never turned into a label.
PREDICTION_STATUSES = ("scored", "insufficient_data", "manual_review", "no_prediction")
REVIEW_REASONS = ("insufficient_data", "high_uncertainty", "no_prediction")
BRIEF_SOURCES = ("llm", "fallback_review", "unavailable", "other")
LLM_CALL_STATUSES = ("ok", "validation_failed", "api_error")
DB_STATS_MAX_AGE_S = 180
INCIDENT_KINDS = (
    "data_drift",
    "data_quarantine",
    "gate_rejected",
    "llm_degraded",
    "uncertainty_spike",
    "service_down",
)
SCOPES = ("prod", "demo")
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
CONCLUSION = re.compile(r"[a-z_]{1,32}")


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


def run_label(value):
    return value if isinstance(value, str) and RUN_ID.fullmatch(value) else "none"


def known_counts(value, keys):
    source = as_object(value)
    return {
        key: source[key] if type(source.get(key)) is int and source[key] >= 0 else 0
        for key in keys
    }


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

    def family(self, name, help_text, samples, kind="gauge", prefix="lg_"):
        name = prefix + name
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
    def __init__(self, root, demo_root=None, stats_dir=None, incidents_file=None):
        self.root = Path(root)
        self.scopes = {"prod": self.root}
        if demo_root:
            self.scopes["demo"] = Path(demo_root)
        self.stats_dir = Path(stats_dir) if stats_dir else None
        self.incidents_file = Path(incidents_file) if incidents_file else None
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

    def latest(self, directory, filename, schema, root=None):
        collection = (root or self.root) / directory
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

    def parse_history(self, source):
        counts = dict.fromkeys(OUTCOMES, 0)
        gate = {}
        for line in source:
            if not line.strip():
                continue
            try:
                row = decode_object(line)
                outcome = row.get("outcome")
                if isinstance(outcome, str) and outcome in counts:
                    counts[outcome] += 1
                    if outcome in GATE_DECISIONS:
                        gate = row
                else:
                    self.errors += 1
            except (TypeError, ValueError, RecursionError):
                self.errors += 1
        return counts, gate

    def history(self, root):
        parsed = self.read(root / "pipeline-runs" / "history.jsonl", self.parse_history)
        return parsed or (dict.fromkeys(OUTCOMES, 0), {})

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
        counts = self.history(self.root)[0]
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

    def latest_quality(self, root):
        """Return (latest data-gate report, number of quarantined reports)."""
        latest, quarantined = None, 0
        try:
            for path in (root / "data-quality").iterdir():
                if path.name.startswith(".") or path.suffix != ".json":
                    continue
                document = self.read(path)
                if document is None:
                    continue
                checked = timestamp(document.get("checked_at"))
                if checked is None:
                    continue
                quarantined += document.get("status") == "quarantined"
                if latest is None or (checked, path.name) > latest[:2]:
                    latest = (checked, path.name, document)
        except FileNotFoundError:
            pass
        except OSError:
            self.errors += 1
        return (latest[2] if latest else {}), quarantined

    def scoped_artifact_metrics(self, metrics):
        families = {
            "drift_max_psi": "Maximum feature PSI of the latest drift report.",
            "drift_feature_psi": "PSI per input feature.",
            "drift_detected": "Latest drift report recommends retraining.",
            "quarantine_active": "Latest data gate or drift report quarantined the data.",
            "quarantine_records": "Data-gate reports with status quarantined.",
            "gate_rejected": "Latest retraining gate decision rejected the challenger.",
            "gate_decision_info": "Latest retraining gate decision.",
            "release_info": "Active model release.",
        }
        samples = {name: [] for name in families}
        for scope, root in self.scopes.items():
            drift = self.latest(
                "drift-reports", "drift_report.json", "drift-report.v1", root
            )
            decision = drift.get("decision")
            drift_run = run_label(drift.get("run_id"))
            labels = {"scope": scope, "run_id": drift_run}
            if drift:
                samples["drift_max_psi"].append((number(drift.get("max_psi")), labels))
                samples["drift_detected"].append(
                    (int(decision == RETRAIN_RECOMMENDED), labels)
                )
                for feature, value in sorted(
                    as_object(drift.get("psi_by_feature")).items()
                ):
                    samples["drift_feature_psi"].append(
                        (number(value), {"scope": scope, "feature": feature})
                    )
            quality, quarantined = self.latest_quality(root)
            sources = []
            if quality.get("status") == "quarantined":
                sources.append(
                    (timestamp(quality["checked_at"]), quality.get("sim_run_id"))
                )
            if decision == QUALITY_FAILURE:
                sources.append((timestamp(drift["created_at"]), drift.get("run_id")))
            if sources or quality or drift:
                run = run_label(max(sources, key=lambda s: s[0])[1]) if sources else "none"
                samples["quarantine_active"].append(
                    (int(bool(sources)), {"scope": scope, "run_id": run})
                )
            samples["quarantine_records"].append((quarantined, {"scope": scope}))
            gate = self.history(root)[1]
            if gate:
                verdict = GATE_DECISIONS[gate["outcome"]]
                run = run_label(gate.get("run_id"))
                samples["gate_rejected"].append(
                    (int(verdict == "rejected"), {"scope": scope, "run_id": run})
                )
                samples["gate_decision_info"].append(
                    (1, {"scope": scope, "decision": verdict, "run_id": run})
                )
            pointer = self.read(root / "model-releases" / "active_release.json") or {}
            release = as_object(pointer.get("current_release"))
            release_id = release.get("release_id")
            version = release.get("model_version")
            if isinstance(release_id, str) and isinstance(version, str):
                samples["release_info"].append(
                    (1, {"scope": scope, "release_id": release_id, "model_version": version})
                )
        for name, help_text in families.items():
            metrics.family(name, help_text, samples[name], prefix="learnguard_")

    def database_metrics(self, metrics):
        if self.stats_dir is None:
            return
        families = {
            "db_stats_up": "Fresh aggregate database statistics are available.",
            "predictions": "Rows in ml_predictions by status.",
            "prediction_review_reasons": "Rows in ml_predictions by review reason.",
            "uncertainty_ratio": "Share of predictions with status manual_review.",
            "missing_data_ratio": "Share of predictions with status insufficient_data.",
            "briefs": "Stored briefs by generation source.",
            "briefs_recent": "Briefs (re)generated inside the collection window.",
            "llm_calls_recent": "LLM calls inside the collection window by status.",
            "llm_fallback_ratio": "Share of recent briefs without LLM content.",
            "llm_call_error_ratio": "Share of recent LLM calls that did not succeed.",
        }
        samples = {name: [] for name in families}
        for scope in SCOPES:
            data = self.read(self.stats_dir / f"{scope}.json") or {}
            collected = number(data.get("collected_at"))
            fresh = (
                data.get("schema") == "db-stats.v1"
                and collected is not None
                and time.time() - collected <= DB_STATS_MAX_AGE_S
            )
            samples["db_stats_up"].append((int(fresh), {"scope": scope}))
            if not fresh:
                continue

            def tally(name, field, keys, label, scope=scope, data=data):
                if field not in data:
                    return {}
                counts = known_counts(data[field], keys)
                samples[name].extend(
                    (value, {"scope": scope, label: key}) for key, value in counts.items()
                )
                return counts

            predictions = tally("predictions", "predictions", PREDICTION_STATUSES, "status")
            tally("prediction_review_reasons", "review_reasons", REVIEW_REASONS, "reason")
            total = sum(predictions.values())
            if total:
                samples["uncertainty_ratio"].append(
                    (
                        predictions["manual_review"] / total,
                        {"scope": scope, "run_id": run_label(data.get("run_id"))},
                    )
                )
                samples["missing_data_ratio"].append(
                    (predictions["insufficient_data"] / total, {"scope": scope})
                )
            tally("briefs", "briefs", BRIEF_SOURCES, "source")
            recent = tally("briefs_recent", "briefs_recent", BRIEF_SOURCES, "source")
            if sum(recent.values()):
                degraded = recent["fallback_review"] + recent["unavailable"]
                samples["llm_fallback_ratio"].append(
                    (degraded / sum(recent.values()), {"scope": scope})
                )
            calls = tally("llm_calls_recent", "llm_calls_recent", LLM_CALL_STATUSES, "status")
            if sum(calls.values()):
                samples["llm_call_error_ratio"].append(
                    (1 - calls["ok"] / sum(calls.values()), {"scope": scope})
                )
        for name, help_text in families.items():
            metrics.family(name, help_text, samples[name], prefix="learnguard_")

    def parse_incidents(self, source):
        totals, latest = {}, {}
        for line in source:
            if not line.strip():
                continue
            try:
                row = decode_object(line)
                kind, scope = row.get("kind"), row.get("scope")
                conclusion, moment = row.get("conclusion"), row.get("ts")
                moment = timestamp(moment) if isinstance(moment, str) else number(moment)
                if not (
                    kind in INCIDENT_KINDS
                    and scope in SCOPES
                    and isinstance(conclusion, str)
                    and CONCLUSION.fullmatch(conclusion)
                    and moment is not None
                ):
                    raise ValueError("invalid incident record")
            except (TypeError, ValueError, RecursionError):
                self.errors += 1
                continue
            key = (kind, scope, conclusion)
            totals[key] = totals.get(key, 0) + 1
            if (kind, scope) not in latest or moment >= latest[kind, scope][0]:
                latest[kind, scope] = (moment, number(row.get("duration_s")))
        return totals, latest

    def incident_metrics(self, metrics):
        if self.incidents_file is None:
            return
        totals, latest = self.read(self.incidents_file, self.parse_incidents) or ({}, {})
        metrics.family(
            "incident_actions_total",
            "Recorded incident actions.",
            [
                (value, {"kind": kind, "scope": scope, "conclusion": conclusion})
                for (kind, scope, conclusion), value in sorted(totals.items())
            ],
            "counter",
            prefix="learnguard_",
        )
        for name, index, help_text in (
            ("incident_last_timestamp_seconds", 0, "Time of the latest incident action."),
            ("incident_last_duration_seconds", 1, "Duration of the latest incident action."),
        ):
            metrics.family(
                name,
                help_text,
                [
                    (value[index], {"kind": kind, "scope": scope})
                    for (kind, scope), value in sorted(latest.items())
                ],
                prefix="learnguard_",
            )

    def render(self):
        with self.lock:
            for path in list(self.cache):
                try:
                    if not path.exists():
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
            self.scoped_artifact_metrics(metrics)
            self.database_metrics(metrics)
            self.incident_metrics(metrics)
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
        server.artifacts = ArtifactMetrics(
            root,
            demo_root=os.environ.get("LG_DEMO_ARTIFACTS_DIR"),
            stats_dir=os.environ.get("LG_DB_STATS_DIR"),
            incidents_file=os.environ.get("LG_INCIDENTS_FILE"),
        )
        server.serve_forever()


if __name__ == "__main__":
    main()
