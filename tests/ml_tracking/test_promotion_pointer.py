"""The champion pointer may only move after the new champion has scored successfully."""

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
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

    def release_manifest(self, artifacts, release_id):
        path = artifacts / "model-releases" / release_id / "release.manifest.json"
        return path, json.loads(path.read_text(encoding="utf-8"))

    def test_published_release_uses_the_upstream_release_schema(self):
        _, manifest = self.release_manifest(self.artifacts, "release-champion-two")
        self.assertEqual(manifest["schema_version"], self.pipeline.MODEL_RELEASE_SCHEMA_VERSION)
        self.assertTrue(manifest["database_write_allowed"])

    def test_rollback_to_a_release_written_by_the_previous_ml_pin(self):
        """Production champions predate model-release.v4 and must stay restorable."""
        with tempfile.TemporaryDirectory() as temporary:
            artifacts = Path(temporary) / "artifacts"
            self.assertEqual(self.run_pipeline("first", artifacts=artifacts)[0], 0)
            self.assertEqual(self.run_pipeline("second", artifacts=artifacts, mode="force-retrain")[0], 0)
            path, manifest = self.release_manifest(artifacts, "release-first")
            for key in (
                "deployment_eligible", "database_write_allowed", "allowed_score_splits",
                "operational_role", "evidence_status", "promotion_basis",
                "scientific_superiority_claim", "model_contract_hash",
            ):
                del manifest[key]
            manifest.update(
                schema_version="model-release.v1",
                production_model_status="incumbent_production",
                random_forest_b_status="validation_release_candidate",
            )
            path.write_text(json.dumps(manifest), encoding="utf-8")
            success_path = path.with_name("release.success.json")
            success = json.loads(success_path.read_text(encoding="utf-8"))
            success.update(
                schema_version="model-release.v1",
                manifest_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            )
            success_path.write_text(json.dumps(success), encoding="utf-8")

            code, report = self.run_pipeline("undo", artifacts=artifacts, mode="rollback")
            self.assertEqual((code, report.outcome), (0, "ROLLED_BACK_RELEASE"), report.details)
            self.assertEqual(report.active_release_id, "release-first")

    def test_a_champion_of_another_model_type_is_never_scored(self):
        champion = self.pipeline.load_active_release_pointer(self.artifacts)["current_release"]
        with tempfile.TemporaryDirectory() as temporary:
            model_dir = Path(temporary)
            (model_dir / "model.manifest.json").write_text(
                json.dumps({"model_type": "sklearn.ensemble.RandomForestClassifier"}), encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "champion_model_type_unsupported"):
                self.pipeline._score_snapshot_with_champion_release(
                    self.artifacts / "feature_snapshot_m2" / "snapshot.parquet",
                    {**champion, "model_dir": str(model_dir)},
                    model_dir / "batch" / "predictions.parquet", run_id="xgb",
                )

    def test_a_report_without_database_permission_is_never_written(self):
        report = SimpleNamespace(status="ok", database_write_allowed=False)
        with self.assertRaisesRegex(ValueError, "prediction_store_candidate_release_forbidden"):
            self.pipeline._maybe_write_to_database(report, "candidate", "postgresql://unused")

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

    def test_rollback_copy_failure_is_resumable(self):
        with tempfile.TemporaryDirectory() as temporary:
            artifacts = Path(temporary) / "artifacts"
            self.assertEqual(self.run_pipeline("first", artifacts=artifacts)[0], 0)
            self.assertEqual(self.run_pipeline("second", artifacts=artifacts, mode="force-retrain")[0], 0)
            pointer = self.pipeline.get_active_release_pointer_path(artifacts)
            before = pointer.read_bytes()
            original = self.pipeline.shutil.copy2
            def fail_ledger(src, dst, *args, **kwargs):
                if str(dst).endswith("snapshot.ledger.json"):
                    raise OSError("ledger copy failed")
                return original(src, dst, *args, **kwargs)
            with (patch.object(self.pipeline.shutil, "copy2", side_effect=fail_ledger),
                  self.assertRaisesRegex(OSError, "ledger copy failed")):
                self.run_pipeline("failed-rollback", artifacts=artifacts, mode="rollback")
            self.assertEqual(pointer.read_bytes(), before)
            code, report = self.run_pipeline("retry-rollback", artifacts=artifacts, mode="rollback")
            self.assertEqual((code, report.outcome), (0, "ROLLED_BACK_RELEASE"))
            self.assertEqual(report.active_release_id, "release-first")

    def test_rollback_restores_the_previous_champion_once_and_records_lineage(self):
        with tempfile.TemporaryDirectory() as temporary:
            artifacts = Path(temporary) / "artifacts"
            self.assertEqual(self.run_pipeline("first", artifacts=artifacts)[0], 0)
            self.assertEqual(self.run_pipeline("second", artifacts=artifacts, mode="force-retrain")[0], 0)

            code, report = self.run_pipeline("undo", artifacts=artifacts, mode="rollback")
            self.assertEqual((code, report.outcome), (0, "ROLLED_BACK_RELEASE"), report.details)
            self.assertEqual(report.active_release_id, "release-first")
            record = json.loads((artifacts / "pipeline-runs" / "last_run.json").read_text())
            self.assertEqual(record["champion_release_id"], "release-first")
            self.assertEqual(record["rolled_back_from"], "release-second")
            pointer = self.pipeline.get_active_release_pointer_path(artifacts)
            rolled_back = pointer.read_bytes()

            for run_id, target in (("again", None), ("named", "release-first")):
                with self.subTest(target=target):
                    code, report = self.run_pipeline(
                        run_id, artifacts=artifacts, mode="rollback", target_release_id=target,
                    )
                    self.assertEqual((code, report.outcome), (0, "ROLLBACK_ALREADY_APPLIED"))
                    self.assertEqual(report.active_release_id, "release-first")
                    self.assertEqual(pointer.read_bytes(), rolled_back)
                    record = json.loads((artifacts / "pipeline-runs" / "last_run.json").read_text())
                    self.assertEqual(record["run_id"], run_id)
                    self.assertEqual(record["outcome"], "skipped")
                    self.assertEqual(record["champion_release_id"], "release-first")
                    self.assertEqual(record["rolled_back_from"], "release-second")


if __name__ == "__main__":
    unittest.main()
