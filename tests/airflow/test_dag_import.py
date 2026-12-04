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
        self.assertEqual(
            set(bag.dags),
            {
                "learnguard_drift_retrain", "learnguard_weekly_batch",
                "learnguard_demo_scheduler", "learnguard_label_arrival",
            },
        )
        labels = bag.dags["learnguard_label_arrival"]
        self.assertFalse(labels.catchup)
        self.assertEqual(labels.max_active_runs, 1)
        trigger = labels.get_task("trigger_retrain")
        self.assertEqual(trigger.upstream_task_ids, {"find_label_batches"})
        self.assertEqual(trigger.downstream_task_ids, {"mark_processed"})
        for dag_id in ("learnguard_drift_retrain", "learnguard_weekly_batch"):
            dag = bag.dags[dag_id]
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

        sched = bag.dags["learnguard_demo_scheduler"]
        self.assertFalse(sched.is_paused_upon_creation)
        self.assertFalse(sched.catchup)
        self.assertEqual(sched.max_active_runs, 1)
        self.assertEqual(sched.get_task("check_enabled").downstream_task_ids, {"select_scenario"})
        self.assertEqual(sched.get_task("select_scenario").downstream_task_ids, {"trigger_pipeline"})
        trigger_task = sched.get_task("trigger_pipeline")
        self.assertEqual(trigger_task.trigger_dag_id, "learnguard_drift_retrain")
        self.assertFalse(trigger_task.wait_for_completion)
        self.assertEqual(trigger_task.downstream_task_ids, {"enqueue_stream_replay"})
        self.assertEqual(sched.get_task("enqueue_stream_replay").downstream_task_ids, {"cleanup_old_runs"})


if __name__ == "__main__":
    unittest.main()
