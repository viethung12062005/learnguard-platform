import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


class DagImportTest(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("airflow"), "Airflow is not installed")
    def test_both_dags_load_and_quarantine_precedes_training(self):
        # Airflow 3 moved DagBag and dropped include_examples; only dag_folder is parsed.
        from airflow.dag_processing.dagbag import DagBag

        folder = Path(__file__).resolve().parents[2] / "airflow" / "dags"
        streaming = folder.parents[1] / "deploy" / "streaming"
        with patch.object(sys, "path", [str(folder), str(streaming), *sys.path]):
            bag = DagBag(dag_folder=str(folder), safe_mode=True)
        self.assertEqual(bag.import_errors, {})
        self.assertEqual(set(bag.dags), {"learnguard_drift_retrain", "learnguard_weekly_batch"})
        for dag in bag.dags.values():
            with self.subTest(dag=dag.dag_id):
                demo = dag.dag_id == "learnguard_drift_retrain"
                self.assertEqual(dag.is_paused_upon_creation, not demo)
                worker = dag.get_task("drift_check")
                mounts = {mount["Target"]: mount["Source"] for mount in worker.mounts}
                self.assertEqual(Path(mounts["/mnt/data/artifacts"]).name,
                                 "artifacts-demo" if demo else "artifacts")
                self.assertEqual(worker.environment["MLFLOW_EXPERIMENT_NAME"],
                                 "learnguard-demo" if demo else "learnguard-early-warning")
                self.assertEqual(dag.get_task("data_contract_gate").downstream_task_ids,
                                 {"drift_check", "quarantine"})
                self.assertEqual(dag.get_task("branch_on_drift").downstream_task_ids,
                                 {"retrain", "quarantine", "no_action"})
                self.assertEqual(dag.get_task("notify").upstream_task_ids,
                                 {"promote_or_reject", "quarantine", "no_action"})


if __name__ == "__main__":
    unittest.main()
