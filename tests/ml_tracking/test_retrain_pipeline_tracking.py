import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


class PipelineTrackingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from deploy.ml import retrain_pipeline
        except ModuleNotFoundError as exc:
            if exc.name not in {"joblib", "numpy", "pandas", "sklearn", "learnguard"}:
                raise
            raise unittest.SkipTest("Requires the ML dependencies installed by CI Platform") from exc
        cls.pipeline = retrain_pipeline

    def setUp(self):
        self.enterContext(patch.dict("os.environ", {"MLFLOW_TRACKING_URI": ""}))

    def test_incomplete_drift_report_preserves_original_exception(self):
        pipeline = self.pipeline
        original = RuntimeError("pipeline failure")

        def fail(*args):
            args[-1].drift_report = SimpleNamespace(decision="UNKNOWN")
            raise original

        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(pipeline, "_run_continual_pipeline", side_effect=fail),
            self.assertRaises(RuntimeError) as caught,
        ):
            pipeline.run_continual_pipeline(root, root)
        self.assertIs(caught.exception, original)

    def test_invalid_tracking_record_preserves_pipeline_exit_code(self):
        pipeline = self.pipeline
        result = (7, SimpleNamespace())
        with tempfile.TemporaryDirectory() as root, patch.object(
            pipeline, "_run_continual_pipeline", return_value=result
        ):
            self.assertEqual(pipeline.run_continual_pipeline(root, root), result)

    def test_failure_to_write_history_or_warning_preserves_pipeline_exit_code(self):
        pipeline = self.pipeline
        report = pipeline.PipelineExecutionReport("failed", "test-run", "auto", "FAILED")
        result = (7, report)
        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(pipeline, "_run_continual_pipeline", return_value=result),
            patch.object(pipeline, "write_run_history", side_effect=OSError),
            patch.object(pipeline, "_log", side_effect=BrokenPipeError),
        ):
            self.assertEqual(pipeline.run_continual_pipeline(root, root), result)

    def test_rollback_generates_and_records_its_own_default_id(self):
        pipeline = self.pipeline
        with tempfile.TemporaryDirectory() as root, patch.object(
            pipeline, "rollback_active_release", wraps=pipeline.rollback_active_release
        ) as rollback, patch.object(pipeline, "write_run_history") as history:
            code, report = pipeline.run_continual_pipeline(root, root, mode="rollback")
            rollback.assert_called_once_with(
                Path(root), target_release_id=None, run_id=None, pg_dsn=None,
            )
            self.assertEqual(code, 1)
            self.assertRegex(report.run_id, r"^rollback-\d{8}T\d{6}Z$")
            self.assertEqual(history.call_args.args[1]["run_id"], report.run_id)
