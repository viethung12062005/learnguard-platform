import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, call, patch

spec = importlib.util.spec_from_file_location(
    "mlflow_tracking",
    Path(__file__).resolve().parents[2] / "deploy/ml/mlflow_tracking.py",
)
tracking = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tracking)


class MLflowError(Exception):
    error_code = "RESOURCE_DOES_NOT_EXIST"


class TrackingTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.record = {
            "run_id": "run-1",
            "mode": "force-retrain",
            "started_at": "2026-11-29T00:00:00.000000+00:00",
            "finished_at": "2026-11-29T00:01:00.000000+00:00",
            "status": "ok",
            "outcome": "retrained",
            "duration_s": 60.0,
            "drift_status": "NO_DRIFT",
            "max_psi": 0.08,
            "champion_version": "model-2",
            "challenger_version": "model-2",
            "mlflow_run_id": None,
        }
        self.active_release = self.root / "active_release.json"
        self.active_release.write_text('{"current_release":{"release_id":"release-run-1"}}')
        self.eval_ml = self.root / "eval_ml.json"
        self.eval_ml.write_text(json.dumps({"checks": [
            {"id": "validation_metrics", "observed": {"metrics": {
                "roc_auc": 0.91, "pr_auc": 0.87, "brier_score": 0.14, "ece": 0.03,
                "precision_at_top_20_pct": 0.8, "recall_at_top_20_pct": 0.6,
                "top_20_pct_count": 5, "student_id": 1234,
            }}},
        ]}))
        self.eval_data = self.root / "eval_data.json"
        self.eval_data.write_text(json.dumps({"checks": [
            {"id": "drift_vs_baseline", "observed": {"max_psi": 0.07}},
        ]}))
        self.model_dir = self.root / "model"
        self.model_dir.mkdir()
        self.payload = {
            "record": self.record,
            "params": {"cutoff_day": 27, "snapshot_version": "snap-1"},
            "tags": {"git_sha": "abc", "image_digest": "sha256:def"},
            "artifact_paths": [str(p) for p in (self.active_release, self.eval_ml, self.eval_data)],
            "model_dir": str(self.model_dir),
            "registry_alias": "champion",
            "rejection_reason": None,
            "scored_rows": 23,
        }
        self.client = Mock()
        self.client.search_runs.return_value = []
        self.client.get_experiment_by_name.return_value = SimpleNamespace(experiment_id="1")
        self.client.create_run.return_value = SimpleNamespace(
            info=SimpleNamespace(run_id="mlflow-id", artifact_uri="mlflow-artifacts:/1/id/artifacts")
        )
        self.client.get_run.return_value = self.client.create_run.return_value
        self.client.create_model_version.return_value = SimpleNamespace(version="8")
        self.client.get_registered_model.return_value = SimpleNamespace(aliases={"champion": "7"})
        self.client.create_registered_model.return_value = SimpleNamespace(aliases={})
        mlflow = ModuleType("mlflow")
        mlflow.MlflowClient = Mock(return_value=self.client)
        entities = ModuleType("mlflow.entities")
        entities.Metric = lambda key, value, timestamp, step: SimpleNamespace(key=key, value=value)
        entities.Param = lambda key, value: SimpleNamespace(key=key, value=value)
        dependencies = patch.dict(sys.modules, {"mlflow": mlflow, "mlflow.entities": entities})
        dependencies.start()
        self.addCleanup(dependencies.stop)

    def publish(self):
        def worker(command, *, input, **kwargs):
            with redirect_stdout(io.StringIO()) as output:
                try:
                    tracking._worker(command[-1], json.loads(input))
                except Exception:  # noqa: BLE001 — simulate subprocess non-zero exit
                    return subprocess.CompletedProcess(command, 1, output.getvalue().encode())
            return subprocess.CompletedProcess(command, 0, output.getvalue().encode())

        with (
            patch.dict(os.environ, {"MLFLOW_TRACKING_URI": "http://mlflow:5000"}),
            patch.object(tracking.subprocess, "run", side_effect=worker),
        ):
            return tracking.publish_tracking(self.payload)

    def test_disabled_tracking_does_not_spawn_or_import_mlflow(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.dict(sys.modules, {"mlflow": None}),
            patch.object(tracking.subprocess, "run") as run,
        ):
            self.assertIsNone(tracking.publish_tracking(self.payload))
            run.assert_not_called()

    def test_tracking_outage_is_best_effort(self):
        with (
            patch.dict(os.environ, {"MLFLOW_TRACKING_URI": "http://mlflow:5000"}),
            patch.object(tracking.subprocess, "run") as run,
            self.assertLogs("mlflow_tracking", "WARNING"),
        ):
            for error in (
                OSError("tracking executable unavailable"),
                subprocess.TimeoutExpired("tracking", 8),
            ):
                with self.subTest(error=error):
                    run.side_effect = error
                    self.assertIsNone(tracking.publish_tracking(self.payload))
                    options = run.call_args.kwargs
                    self.assertLessEqual(options["timeout"], 8)
                    self.assertEqual(options["env"]["MLFLOW_HTTP_REQUEST_TIMEOUT"], "2")
                    self.assertEqual(options["env"]["MLFLOW_HTTP_REQUEST_MAX_RETRIES"], "0")

    def test_timeout_after_creation_retains_run_id(self):
        timeout = subprocess.TimeoutExpired(
            "tracking", 8, output=b"learnguard-mlflow-run:mlflow-id\n"
        )
        with (
            patch.dict(os.environ, {"MLFLOW_TRACKING_URI": "http://mlflow:5000"}),
            patch.object(tracking.subprocess, "run", side_effect=[
                timeout, subprocess.CompletedProcess([], 0, b""),
            ]) as run,
            self.assertLogs("mlflow_tracking", "WARNING"),
        ):
            self.assertEqual(tracking.publish_tracking(self.payload), "mlflow-id")
            self.assertEqual(run.call_count, 2)
            final = json.loads(run.call_args.kwargs["input"])
            self.assertEqual((final["run_id"], final["status"]), ("mlflow-id", "FAILED"))

    def test_artifact_upload_has_its_own_budget_and_still_finalizes_on_timeout(self):
        for configured, expected in ((None, 60), ("95", 95), ("inf", 60), ("0", 60)):
            with self.subTest(configured=configured):
                env = {"MLFLOW_TRACKING_URI": "http://mlflow:5000"}
                if configured is not None:
                    env["MLFLOW_ARTIFACT_TIMEOUT_SECONDS"] = configured
                with (
                    patch.dict(os.environ, env, clear=True),
                    patch.object(tracking.subprocess, "run", side_effect=[
                        subprocess.CompletedProcess([], 0, b"learnguard-mlflow-run:mlflow-id\n"),
                        subprocess.TimeoutExpired("artifacts", expected),
                        subprocess.CompletedProcess([], 0, b""),
                    ]) as run,
                    self.assertLogs("mlflow_tracking", "WARNING"),
                ):
                    self.assertEqual(tracking.publish_tracking(self.payload), "mlflow-id")
                first, upload, final = (c.kwargs for c in run.call_args_list)
                self.assertEqual([first["timeout"], upload["timeout"], final["timeout"]], [8, expected, 8])
                self.assertEqual(upload["env"]["MLFLOW_ARTIFACT_UPLOAD_DOWNLOAD_TIMEOUT"], str(expected))
                self.assertEqual(json.loads(final["input"])["status"], "FAILED")

    def test_success_logs_one_run_with_metrics_tags_and_artifacts(self):
        self.assertEqual(self.publish(), "mlflow-id")
        self.client.create_run.assert_called_once()
        self.assertEqual(self.client.create_run.call_args.kwargs["run_name"], "force-retrain-run-1")
        batch = self.client.log_batch.call_args.kwargs
        params = {param.key: param.value for param in batch["params"]}
        self.assertEqual(params["cutoff_day"], "27")
        self.assertEqual(params["snapshot_version"], "snap-1")
        self.assertEqual(params["run_id"], "run-1")
        tags = self.client.create_run.call_args.kwargs["tags"]
        self.assertEqual(tags["outcome"], "retrained")
        self.assertEqual(tags["git_sha"], "abc")
        self.assertEqual(tags["image_digest"], "sha256:def")
        metrics = {metric.key: metric.value for metric in batch["metrics"]}
        self.assertEqual(metrics, {
            "validation.auc": 0.91, "validation.pr_auc": 0.87,
            "validation.brier": 0.14, "validation.ece": 0.03,
            "validation.precision_at_alert_budget": 0.8,
            "validation.recall_at_alert_budget": 0.6,
            "validation.workload": 5, "max_psi": 0.08, "scored_rows": 23,
        })
        self.assertEqual(self.client.log_artifact.call_count, 3)
        self.assertEqual(self.client.set_terminated.call_args.args[:2], ("mlflow-id", "FINISHED"))

    def test_promotion_shifts_previous_champion(self):
        self.publish()
        self.client.log_artifacts.assert_called_once_with("mlflow-id", str(self.model_dir), "model")
        self.assertEqual(self.client.create_model_version.call_args.kwargs["await_creation_for"], 0)
        aliases = [c.args for c in self.client.set_registered_model_alias.call_args_list]
        self.assertEqual(aliases, [
            ("learnguard-risk-model", "previous", "7"),
            ("learnguard-risk-model", "champion", "8"),
        ])

    def test_first_champion_handles_missing_model_and_alias(self):
        self.client.get_registered_model.side_effect = MLflowError()
        self.publish()
        self.client.create_registered_model.assert_called_once_with("learnguard-risk-model")
        self.client.set_registered_model_alias.assert_called_once_with(
            "learnguard-risk-model", "champion", "8"
        )

    def test_rejection_creates_challenger_version_and_preserves_champion(self):
        self.record.update(status="failed", outcome="rejected")
        self.payload.update(registry_alias="challenger", rejection_reason="ML gate")
        self.publish()
        self.client.set_registered_model_alias.assert_called_once_with(
            "learnguard-risk-model", "challenger", "8"
        )
        self.assertEqual(self.client.create_model_version.call_args.kwargs["tags"]["rejection_reason"], "ML gate")
        self.assertEqual(self.client.set_terminated.call_args.args[:2], ("mlflow-id", "FAILED"))

    def test_trained_run_with_failed_evaluation_keeps_artifact_without_alias(self):
        self.record.update(status="failed", outcome="failed")
        self.payload["registry_alias"] = None
        self.publish()
        self.client.log_artifacts.assert_called_once_with("mlflow-id", str(self.model_dir), "model")
        self.client.create_model_version.assert_not_called()
        self.client.set_terminated.assert_called_once()

    def test_artifact_failure_marks_a_successful_pipeline_run_failed_in_mlflow(self):
        self.client.log_artifacts.side_effect = OSError("upload failed")
        with self.assertLogs("mlflow_tracking", "WARNING"):
            self.assertEqual(self.publish(), "mlflow-id")
        self.client.set_registered_model_alias.assert_not_called()
        self.assertEqual(self.client.set_terminated.call_args.args, ("mlflow-id", "FAILED"))

    def test_stale_runs_are_failed_only_in_the_current_experiment(self):
        now = 1_800_000_000
        stale = SimpleNamespace(info=SimpleNamespace(run_id="abandoned"))
        self.client.search_runs.return_value = [stale]
        with patch.object(tracking.time, "time", return_value=now):
            self.assertEqual(self.publish(), "mlflow-id")
        self.client.search_runs.assert_called_once_with(
            ["1"], filter_string="attributes.status = 'RUNNING' AND attributes.start_time < 1799992800000",
            max_results=100, order_by=["attributes.start_time ASC"],
        )
        self.assertEqual(self.client.set_terminated.call_args_list[-1],
                         call("abandoned", "FAILED", end_time=now * 1000))

    def test_history_schema_append_and_atomic_replacement(self):
        tracking.write_run_history(self.root, self.record)
        directory = self.root / "pipeline-runs"
        last = directory / "last_run.json"
        history = directory / "history.jsonl"
        second = dict(self.record, run_id="run-2", status="failed", outcome="failed",
                      finished_at="2026-11-29T00:02:00.000000+00:00")
        replace = os.replace
        fsync = os.fsync
        synced = []

        def check_sync(fd):
            synced.append(Path(os.readlink(f"/proc/self/fd/{fd}")))
            fsync(fd)

        def check_replace(source, target):
            self.assertEqual(target, last)
            self.assertEqual(json.loads(last.read_text()), self.record)
            self.assertEqual(json.loads(source.read_text()), second)
            self.assertCountEqual(synced, [source, history, directory])
            replace(source, target)

        with (patch.object(tracking.os, "replace", side_effect=check_replace) as atomic_replace,
              patch.object(tracking.os, "fsync", side_effect=check_sync)):
            tracking.write_run_history(self.root, second)
            atomic_replace.assert_called_once()
        self.assertEqual(synced[-1], directory)
        self.assertEqual(synced.count(directory), 2)
        self.assertEqual(json.loads(last.read_text()), second)
        self.assertEqual([json.loads(line) for line in history.read_text().splitlines()], [self.record, second])
        self.assertCountEqual(directory.iterdir(), [last, history])

    def test_older_completion_is_appended_without_replacing_latest(self):
        tracking.write_run_history(self.root, self.record)
        older = dict(self.record, run_id="run-older", finished_at=self.record["started_at"])
        tracking.write_run_history(self.root, older)
        directory = self.root / "pipeline-runs"
        self.assertEqual(json.loads((directory / "last_run.json").read_text()), self.record)
        history = (directory / "history.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line) for line in history], [self.record, older])
