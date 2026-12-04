"""The champion pointer may only move after the new champion has scored successfully."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

ML_DEPENDENCIES = {"joblib", "numpy", "pandas", "sklearn", "learnguard", "shap"}


class PromotionPointerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from deploy.ml import retrain_pipeline
            from deploy.ml.data_simulator import generate_oulad_dataset
        except ModuleNotFoundError as exc:
            if exc.name not in ML_DEPENDENCIES:
                raise
            raise unittest.SkipTest("Requires the ML dependencies installed by CI Platform") from exc
        cls.pipeline = retrain_pipeline
        environment = patch.dict(os.environ, {"MLFLOW_TRACKING_URI": "", "LEARNGUARD_PG_DSN": ""})
        environment.start()
        cls.addClassCleanup(environment.stop)
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        root = Path(temporary.name)
        cls.data = root / "data"
        generate_oulad_dataset(cls.data, "baseline_no_drift", seed=42)
        cls.artifacts = root / "artifacts"
        assert cls.run_pipeline("champion-one")[0] == 0
        assert cls.run_pipeline("champion-two", mode="force-retrain")[0] == 0

    @classmethod
    def run_pipeline(cls, run_id, *, artifacts=None, **kwargs):
        return cls.pipeline.run_continual_pipeline(
            cls.data, artifacts or cls.artifacts, run_id=run_id, **kwargs,
        )

    def pointer(self):
        return self.pipeline.get_active_release_pointer_path(self.artifacts).read_bytes()

    def canonical_snapshot(self):
        return (self.artifacts / "feature_snapshot_m2" / "snapshot.ledger.json").read_bytes()

    def test_failed_scoring_of_a_challenger_keeps_the_champion(self):
        before = self.pointer(), self.canonical_snapshot()
        with (
            patch.object(self.pipeline, "score_snapshot", side_effect=RuntimeError("scoring broke")),
            self.assertRaisesRegex(RuntimeError, "scoring broke"),
        ):
            self.run_pipeline("scoring-fails", mode="force-retrain")
        self.assertEqual((self.pointer(), self.canonical_snapshot()), before)

    def test_failed_database_write_of_a_challenger_keeps_the_champion(self):
        before = self.pointer()
        with (
            patch.object(self.pipeline, "_maybe_write_to_database", side_effect=OSError("db down")),
            self.assertRaisesRegex(OSError, "db down"),
        ):
            self.run_pipeline("database-fails", mode="force-retrain")
        self.assertEqual(self.pointer(), before)

    def test_failed_bootstrap_scoring_publishes_no_champion(self):
        with tempfile.TemporaryDirectory() as empty:
            with (
                patch.object(self.pipeline, "score_snapshot", side_effect=RuntimeError("scoring broke")),
                self.assertRaises(RuntimeError),
            ):
                self.run_pipeline("bootstrap-fails", artifacts=Path(empty))
            self.assertIsNone(self.pipeline.load_active_release_pointer(empty))

    def test_failed_scoring_during_rollback_keeps_the_current_champion(self):
        before = self.pointer()
        with (
            patch.object(
                self.pipeline, "_score_snapshot_with_champion_release",
                side_effect=RuntimeError("scoring broke"),
            ),
            self.assertRaisesRegex(RuntimeError, "scoring broke"),
        ):
            self.run_pipeline("rollback-fails", mode="rollback")
        self.assertEqual(self.pointer(), before)


if __name__ == "__main__":
    unittest.main()
