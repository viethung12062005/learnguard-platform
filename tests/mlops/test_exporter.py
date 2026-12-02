"""Run with pytest or python3 -I -m unittest discover -s tests/mlops."""

import http.client
import importlib.util
import io
import json
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).with_name("fixtures")
SPEC = importlib.util.spec_from_file_location(
    "exporter", ROOT / "deploy/mlops/exporter.py"
)
exporter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(exporter)


class HTTPStream:
    """Run the real HTTP parser and handler without a socket in sandboxed tests."""

    def __init__(self, request):
        self.input = io.BytesIO(request)
        self.output = bytearray()

    def makefile(self, mode, *args):
        if mode != "rb":
            raise ValueError(f"Unexpected stream mode {mode}")
        return self.input

    def sendall(self, data):
        self.output.extend(data)


class ExporterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "artifacts"
        shutil.copytree(FIXTURES, self.root)
        self.server = SimpleNamespace(artifacts=exporter.ArtifactMetrics(self.root))

    def request(self, path):
        request = HTTPStream(f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
        exporter.MetricsHandler(request, ("localhost", 0), self.server)
        with http.client.HTTPResponse(HTTPStream(request.output)) as response:
            response.begin()
            return response.status, response.headers, response.read()

    def scrape(self):
        status, headers, body = self.request("/metrics")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], exporter.CONTENT_TYPE)
        payload = body.decode()
        self.assertTrue(payload.endswith("\n"))
        return payload.splitlines()

    def test_serves_real_schema_metrics_for_active_champion(self):
        now = datetime.fromisoformat("2026-11-28T04:00:00+00:00").timestamp()
        last_run = datetime.fromisoformat("2026-11-27T04:02:05+00:00").timestamp()
        with patch.object(exporter.time, "time", return_value=now):
            lines = self.scrape()
        expected = [
            "lg_drift_max_psi 0.243",
            'lg_drift_feature_psi{feature="vle_click_count"} 0.243',
            'lg_drift_status{status="DRIFT_RETRAIN_RECOMMENDED"} 1',
            'lg_drift_status{status="NO_DRIFT"} 0',
            'lg_model_release_info{release_id="release-weekly-20261120T040000Z",model_version="logistic-m3-v1"} 1',
            'lg_model_metric{metric="auc",split="validation"} 0.81',
            'lg_model_metric{metric="pr_auc",split="validation"} 0.65',
            'lg_model_metric{metric="precision_at_alert_budget",split="validation"} 0.7',
            'lg_model_metric{metric="recall_at_alert_budget",split="validation"} 0.5058',
            'lg_model_metric{metric="brier",split="validation"} 0.16',
            'lg_model_metric{metric="ece",split="validation"} 0.04',
            "lg_predictions_total 9797",
            f"lg_pipeline_last_run_timestamp_seconds {last_run}",
            "lg_pipeline_last_run_success 0",
            'lg_pipeline_last_outcome{outcome="rejected"} 1',
            "lg_pipeline_duration_seconds 125",
            "# TYPE lg_retrain_total counter",
            "lg_retrain_total 2",
            "lg_retrain_rejected_total 1",
            'lg_artifact_age_seconds{kind="drift_report"} 86400.0',
            'lg_artifact_age_seconds{kind="evaluation"} 86400.0',
            'lg_artifact_age_seconds{kind="active_release"} 691200.0',
            "lg_exporter_scrape_errors_total 0",
        ]
        for line in expected:
            with self.subTest(line=line):
                self.assertIn(line, lines)
        self.assertNotIn('lg_model_metric{metric="auc",split="validation"} 0.65', lines)

    def test_no_artifacts_still_returns_healthy_exposition(self):
        shutil.rmtree(self.root)
        lines = self.scrape()
        self.assertIn("lg_exporter_scrape_errors_total 0", lines)
        self.assertIn("lg_retrain_total 0", lines)
        self.assertFalse(
            any(line.startswith("lg_pipeline_last_run_success") for line in lines)
        )

    def test_scrape_evicts_cached_files_from_removed_run_directories(self):
        cache = self.server.artifacts.cache
        self.scrape()
        report = next(self.root.glob("drift-reports/*/drift_report.json"))
        self.assertIn(report, cache)
        shutil.rmtree(report.parent)
        lines = self.scrape()
        self.assertNotIn(report, cache)
        self.assertFalse(any(line.startswith("lg_drift_max_psi ") for line in lines))

    def test_decode_errors_are_cached_and_atomic_replacement_is_seen(self):
        last_run = self.root / "pipeline-runs/last_run.json"
        valid = last_run.read_bytes()
        last_run.write_bytes(b'{"status":')
        history = last_run.with_name("history.jsonl")
        with history.open("ab") as file:
            file.write(b'{"outcome":\n')
        first = self.scrape()
        self.assertIn("lg_exporter_scrape_errors_total 2", first)
        self.assertIn("lg_retrain_total 2", first)
        self.assertFalse(
            any(line.startswith("lg_pipeline_last_run_success") for line in first)
        )
        self.assertIn("lg_exporter_scrape_errors_total 2", self.scrape())
        staging = last_run.with_suffix(".staging")
        staging.write_bytes(valid)
        staging.replace(last_run)
        self.assertIn("lg_pipeline_last_run_success 0", self.scrape())

    def test_label_escaping_and_non_finite_values(self):
        report = next(self.root.glob("drift-reports/*/drift_report.json"))
        data = json.loads(report.read_text())
        feature = 'feature"\\\n'
        data["psi_by_feature"] = {feature: 0.1, "invalid": float("nan")}
        report.write_text(json.dumps(data))
        lines = self.scrape()
        self.assertIn(r'lg_drift_feature_psi{feature="feature\"\\\n"} 0.1', lines)
        self.assertFalse(any('feature="invalid"' in line for line in lines))

    def test_mlflow_probe_scrape_status(self):
        with patch.object(exporter, "mlflow_healthy", return_value=True):
            self.assertEqual(self.request("/probe/mlflow")[0], 200)
        with patch.object(exporter, "mlflow_healthy", return_value=False):
            self.assertEqual(self.request("/probe/mlflow")[0], 503)
