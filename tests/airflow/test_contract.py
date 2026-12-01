import csv
import fcntl
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "airflow" / "dags"))
sys.path.insert(0, str(ROOT / "airflow" / "config"))
sys.path.insert(0, str(ROOT / "deploy" / "streaming"))

import lg_common as lg
import run_worker
from run_worker import find_run

RUN_ID = "demo-test"
SCENARIO = "baseline_no_drift"


class QualityGateTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.dataset = self.root / "oulad_sim" / RUN_ID
        self.dataset.mkdir(parents=True)
        root_patch = patch.object(lg, "DATA_ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        for table, columns in lg.CSV_SCHEMAS.items():
            with (self.dataset / f"{table}.csv").open("w", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(columns)
                writer.writerow(
                    "" if kind.endswith("?") else "AAA" if kind == "text" else "1"
                    for kind in columns.values()
                )
        self.manifest = {
            "sim_run_id": RUN_ID, "scenario": SCENARIO, "schema_version": 1,
            "status": "complete",
            "counts": {"events": 80, "registrations": 20, "invalid": 0, "dlq": 0},
        }

    def put_manifest(self):
        path = lg.manifest_path(RUN_ID)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.manifest), encoding="utf-8")

    def report(self, *, demo=True):
        return lg.quality_report(self.dataset, RUN_ID, SCENARIO, demo=demo)

    def test_complete_run_has_seven_valid_files_and_atomic_report(self):
        self.put_manifest()
        self.assertTrue(lg.ingest_ready(self.dataset, run_id=RUN_ID))
        report = self.report()
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["invalid_ratio"], 0)
        self.assertEqual(set(report["row_counts"].values()), {1})
        self.assertEqual(len(report["row_counts"]), 7)
        target = lg.write_report(report, self.root)
        self.assertEqual(json.loads(target.read_text()), report)
        self.assertEqual(list(target.parent.iterdir()), [target])

    def test_terminal_quarantine_manifest_short_circuits_csv_validation(self):
        self.assertFalse(lg.ingest_ready(self.dataset, run_id=RUN_ID))
        self.manifest["status"] = "running"
        self.put_manifest()
        self.assertFalse(lg.ingest_ready(self.dataset, run_id=RUN_ID))
        self.manifest["status"] = "quarantined"
        self.put_manifest()
        self.assertTrue(lg.ingest_ready(self.dataset, run_id=RUN_ID))
        self.assertEqual(self.report()["status"], "quarantined")
        self.assertEqual(self.report()["row_counts"], {})

    def test_invalid_ratio_and_unrecognized_schema_quarantine_complete_runs(self):
        self.manifest["counts"].update(invalid=10, dlq=10)
        self.manifest["schema_version"] = 2
        self.put_manifest()
        report = self.report()
        self.assertEqual(report["status"], "quarantined")
        self.assertAlmostEqual(report["invalid_ratio"], 10 / 110)
        self.assertEqual(len(report["errors"]), 2)

    def test_corrupt_manifest_is_routed_to_gate(self):
        self.put_manifest()
        lg.manifest_path(RUN_ID).write_text("{", encoding="utf-8")
        self.assertTrue(lg.ingest_ready(self.dataset, run_id=RUN_ID))
        self.assertEqual(self.report()["status"], "quarantined")

    def test_missing_header_wrong_dtype_and_null_key_are_rejected(self):
        (self.dataset / "courses.csv").write_text("code_module\nAAA\n")
        (self.dataset / "studentVle.csv").write_text(
            "code_module,code_presentation,id_student,id_site,date,sum_click\nAAA,2013B,42,1,4,4.2\n"
        )
        (self.dataset / "studentRegistration.csv").write_text(
            "code_module,code_presentation,id_student,date_registration,date_unregistration\nAAA,2013B,,10,\n"
        )
        errors = self.report(demo=False)["errors"]
        self.assertTrue(any("courses.csv" in error and "columns" in error for error in errors))
        self.assertTrue(any("sum_click must be int" in error for error in errors))
        self.assertTrue(any("id_student must be int" in error for error in errors))

    def test_weekly_uses_csvs_without_a_stream_manifest(self):
        self.assertTrue(lg.ingest_ready(self.dataset))
        self.assertEqual(self.report(demo=False)["status"], "passed")
        (self.dataset / "vle.csv").unlink()
        self.assertFalse(lg.ingest_ready(self.dataset))
        self.assertEqual(self.report(demo=False)["status"], "quarantined")

    def test_run_id_rejects_paths(self):
        for value in ("../escape", "contains/slash", "", "invalid\n"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                lg.validate_run_id(value)


class OutcomeTest(unittest.TestCase):
    def test_retrain_skip_and_quarantine(self):
        baseline = {"outcome": "detect_only", "drift_status": "NO_DRIFT"}
        self.assertEqual(lg.drift_route(baseline, force_retrain=False), "no_action")
        self.assertEqual(lg.drift_route(baseline, force_retrain=True), "retrain")
        self.assertEqual(lg.drift_route(baseline | {"bootstrap": True}, force_retrain=False), "retrain")
        drifted = baseline | {"drift_status": "DRIFT_RETRAIN_RECOMMENDED"}
        self.assertEqual(lg.drift_route(drifted, force_retrain=False), "retrain")
        bad = {"outcome": "failed", "drift_status": lg.DRIFT_QUARANTINE}
        self.assertEqual(lg.drift_route(bad, force_retrain=True), "quarantine")

    def test_promotion_and_rejection_describe_champion(self):
        run = {"champion_before": "release-af-000", "champion_after": "release-af-123"}
        result = lg.release_result(run | {"run_id": "af-123", "outcome": "retrained"})
        self.assertEqual(result, ("promote_or_reject", "promoted", "Promoted release-af-123"))
        run["champion_before"] = "release-af-123"
        result = lg.release_result(run | {"run_id": "af-456", "outcome": "rejected"})
        self.assertEqual(result[1], "rejected")
        self.assertIn("release-af-123", result[2])
        for run_id in ("af-456", "af-123"):
            result = lg.release_result(run | {"run_id": run_id, "outcome": "retrained"})
            self.assertEqual(result[1], "no_action")

    def test_notification_retry_delivers_only_the_failed_channel(self):
        event = {"sim_run_id": "demo-a", "stage": "quarantine", "status": "quarantined"}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with (
                patch.object(lg, "publish_event") as kafka,
                patch.object(lg, "post_alert", side_effect=[TimeoutError, None]) as alert,
            ):
                with self.assertRaisesRegex(RuntimeError, "Alertmanager"):
                    lg.deliver_notification(event, "run-a", root)
                lg.deliver_notification(event, "run-a", root)
                kafka.assert_called_once()
                self.assertEqual(alert.call_count, 2)
                self.assertEqual(kafka.call_args, alert.call_args)

    def test_history_confirms_the_correct_run_if_latest_has_advanced(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runs = root / "pipeline-runs"
            runs.mkdir()
            older = {"run_id": "af-1", "outcome": "rejected"}
            newer = {"run_id": "af-2", "outcome": "retrained"}
            (runs / "last_run.json").write_text(json.dumps(newer), encoding="utf-8")
            (runs / "history.jsonl").write_text(
                json.dumps(older) + "\n" + json.dumps(newer) + "\n", encoding="utf-8",
            )
            self.assertEqual(find_run(root, "af-2"), newer)
            self.assertEqual(find_run(root, "af-1"), older)
            with self.assertRaises(RuntimeError):
                find_run(root, "af-3")

    def test_ml_worker_fails_fast_when_host_lock_is_held(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / ".ml.lock"
            with (
                path.open("wb") as lock,
                patch.object(run_worker, "ML_LOCK", path),
                patch.dict(run_worker.os.environ, {"LEARNGUARD_ARTIFACTS_DIR": temporary}),
                patch.object(sys, "argv", ["run_worker.py", "--mode", "auto", "--run-id", "af-1"]),
                patch.object(run_worker.subprocess, "run") as worker,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(run_worker.main(), 75)
                self.assertIn("Another ML run holds", stderr.getvalue())
                worker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
