"""Drift without labels keeps the champion; each new label batch triggers one run."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pipeline_support import REPO_ROOT, replay

sys.path.insert(0, str(REPO_ROOT / "airflow" / "dags"))

import lg_labels

ML_DEPENDENCIES = {"joblib", "numpy", "pandas", "sklearn", "learnguard", "shap"}


class LabelBatchTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def manifest(self, run_id, status):
        path = self.root / "lake" / "manifests" / f"{run_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"status": status, "scenario": "gradual_covariate_drift"}))

    def pending(self):
        return lg_labels.pending_label_batches(data_root=self.root)

    def test_one_trigger_per_batch(self):
        for run_id in ("cohort-a", "cohort-b"):
            self.manifest(run_id, "complete")
            lg_labels.publish_label_batch(run_id, data_root=self.root)
        triggers = self.pending()
        self.assertEqual(
            [item["trigger_run_id"] for item in triggers], ["labels-cohort-a", "labels-cohort-b"],
        )
        self.assertEqual(triggers[0]["conf"], {
            "scenario": "gradual_covariate_drift", "sim_run_id": "cohort-a",
            "force_retrain": False, "labels": "available",
        })
        lg_labels.mark_processed(triggers, data_root=self.root)
        self.assertEqual(self.pending(), [])
        # Publishing an already processed batch again must not retrigger it.
        lg_labels.publish_label_batch("cohort-a", data_root=self.root)
        self.assertEqual(self.pending(), [])
        lg_labels.publish_label_batch("cohort-a", "second-delivery", data_root=self.root)
        self.assertEqual([item["trigger_run_id"] for item in self.pending()], ["labels-second-delivery"])

    def test_early_labels_wait_and_bad_batches_are_parked(self):
        lg_labels.publish_label_batch("not-yet", data_root=self.root)
        self.manifest("bad-feed", "quarantined")
        lg_labels.publish_label_batch("bad-feed", data_root=self.root)
        (lg_labels.labels_dir(self.root) / "junk.json").write_text("{")
        self.assertEqual(self.pending(), [])
        remaining = sorted(path.name for path in lg_labels.labels_dir(self.root).glob("*.json"))
        self.assertEqual(remaining, ["not-yet.json"])
        failed = sorted(path.name for path in (lg_labels.labels_dir(self.root) / "failed").iterdir())
        self.assertEqual(failed, ["bad-feed.json", "junk.json"])


class LabelsPendingPipelineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from deploy.ml import retrain_pipeline, seed_demo_champion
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
        cls.root = Path(temporary.name)
        cls.artifacts = cls.root / "artifacts-demo"
        assert seed_demo_champion.seed_champion(cls.artifacts, "demo-seed-labels") == 0
        manifest, cls.dataset, _ = replay(cls.root, "gradual_covariate_drift", "late")
        assert manifest["status"] == "complete"

    def test_drift_without_labels_keeps_the_champion_until_labels_arrive(self):
        pointer = self.pipeline.get_active_release_pointer_path(self.artifacts)
        seeded = pointer.read_bytes()
        with patch.dict(os.environ, {"LG_REPLAY_RUN_ID": "late"}):
            for run_id, mode in (("waiting", "auto"), ("forced", "force-retrain")):
                code, report = self.pipeline.run_continual_pipeline(
                    self.dataset, self.artifacts, mode=mode, run_id=run_id, labels_pending=True,
                )
                self.assertEqual((code, report.outcome), (0, "SCORED_WITH_CHAMPION"), report.details)
                self.assertEqual(report.drift_decision, "WARN_MONITOR")
                self.assertEqual(report.recommended_action, "SCORE_WITH_CHAMPION_AWAIT_LABELS")
                self.assertEqual(pointer.read_bytes(), seeded)
            code, report = self.pipeline.run_continual_pipeline(
                self.dataset, self.artifacts, run_id="arrived",
            )
        self.assertEqual((code, report.outcome), (0, "PROMOTE_CHALLENGER"), report.details)
        history = (self.artifacts / "pipeline-runs" / "history.jsonl").read_text().splitlines()
        records = {record["run_id"]: record for record in map(json.loads, history)}
        self.assertEqual(
            [(records[name]["replay_run_id"], records[name]["labels"]) for name in ("waiting", "arrived")],
            [("late", "pending"), ("late", "available")],
        )

    def test_first_champion_is_never_trained_without_labels(self):
        with tempfile.TemporaryDirectory() as empty:
            code, report = self.pipeline.run_continual_pipeline(
                self.dataset, empty, run_id="cold", labels_pending=True,
            )
        self.assertEqual((code, report.outcome), (1, "NO_CHAMPION_AWAITING_LABELS"))


if __name__ == "__main__":
    unittest.main()
