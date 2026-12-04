"""The simulator-seeded demo champion must understand the replays it scores."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pipeline_support import replay

ML_DEPENDENCIES = {"joblib", "numpy", "pandas", "sklearn", "learnguard", "shap"}


class DemoChampionReplayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from deploy.ml import retrain_pipeline, seed_demo_champion
        except ModuleNotFoundError as exc:
            if exc.name not in ML_DEPENDENCIES:
                raise
            raise unittest.SkipTest("Requires the ML dependencies installed by CI Platform") from exc
        cls.pipeline = retrain_pipeline
        cls.seeder = seed_demo_champion
        cls.environment = patch.dict(os.environ, {"MLFLOW_TRACKING_URI": "", "LEARNGUARD_PG_DSN": ""})
        cls.environment.start()
        cls.addClassCleanup(cls.environment.stop)
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.root = Path(temporary.name)
        cls.artifacts = cls.root / "artifacts-demo"
        assert cls.seeder.seed_champion(cls.artifacts, "demo-seed-test") == 0
        cls.pointer = cls.pipeline.get_active_release_pointer_path(cls.artifacts)
        cls.seed_pointer = cls.pointer.read_bytes()

    def setUp(self):
        self.pointer.write_bytes(self.seed_pointer)

    def run_replay(self, scenario, run_id, mode="auto"):
        manifest, dataset, _ = replay(self.root, scenario, run_id)
        self.assertEqual(manifest["status"], "complete", manifest)
        return self.pipeline.run_continual_pipeline(
            dataset, self.artifacts, mode=mode, run_id=f"ml-{run_id}",
        )

    def test_seed_does_not_replace_an_existing_champion(self):
        self.assertEqual(self.seeder.seed_champion(self.artifacts, "demo-seed-again"), 2)
        self.assertEqual(self.pointer.read_bytes(), self.seed_pointer)

    def test_baseline_replay_keeps_the_champion_instead_of_quarantining(self):
        code, report = self.run_replay("baseline_no_drift", "base")
        self.assertEqual((code, report.outcome), (0, "SCORED_WITH_CHAMPION"), report.details)
        self.assertEqual(report.drift_decision, "NO_DRIFT")
        self.assertEqual(self.pointer.read_bytes(), self.seed_pointer)

    def test_gradual_replay_recommends_retraining_instead_of_quarantining(self):
        code, report = self.run_replay("gradual_covariate_drift", "gradual", mode="detect-only")
        self.assertEqual((code, report.outcome), (0, "DETECT_ONLY_COMPLETED"), report.details)
        drift_path = self.artifacts / "drift-reports" / report.run_id / "drift_report.json"
        drift = json.loads(drift_path.read_text(encoding="utf-8"))
        self.assertEqual(drift["decision"], "DRIFT_RETRAIN_RECOMMENDED")
        self.assertIs(drift["ground_truth_available"], True)
        self.assertEqual(self.pointer.read_bytes(), self.seed_pointer)


if __name__ == "__main__":
    unittest.main()
