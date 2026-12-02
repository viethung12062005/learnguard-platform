"""Unit tests for the unattended rotating demo schedule and stream request watcher."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
DAGS_DIR = REPO_ROOT / "airflow" / "dags"
STREAMING_DIR = REPO_ROOT / "deploy" / "streaming"


def _load_watch_requests():
    spec = importlib.util.spec_from_file_location("watch_requests", STREAMING_DIR / "watch_requests.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class DemoScheduleRotationTest(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("airflow"), "Airflow is not installed")
    def test_rotates_all_five_scenarios_and_wraps(self):
        with patch.object(sys, "path", [str(DAGS_DIR), str(STREAMING_DIR), *sys.path]):
            import lg_common
            import lg_demo_schedule

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "demo-schedule" / "state.json"
            base = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
            seen = []
            for step in range(len(lg_common.SCENARIOS) + 2):
                selection = lg_demo_schedule.next_scheduled_run(
                    state_path, now=base + timedelta(hours=6 * step)
                )
                seen.append(selection["scenario"])
                self.assertEqual(
                    selection["conf"]["force_retrain"],
                    selection["scenario"] == "rejected_challenger_guard",
                )
                self.assertEqual(selection["conf"]["sim_run_id"], selection["sim_run_id"])
                self.assertTrue(selection["sim_run_id"].startswith("sched-"))

            expected = list(lg_common.SCENARIOS) + list(lg_common.SCENARIOS[:2])
            self.assertEqual(seen, expected)

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["total_runs"], len(expected))
            self.assertEqual(saved["next_index"], 2)
            self.assertEqual(saved["last_scenario"], lg_common.SCENARIOS[1])

    @unittest.skipUnless(importlib.util.find_spec("airflow"), "Airflow is not installed")
    def test_parse_enabled_switch(self):
        with patch.object(sys, "path", [str(DAGS_DIR), str(STREAMING_DIR), *sys.path]):
            import lg_demo_schedule

        for truthy in (True, "true", "TRUE", "1", "yes", "on", " True "):
            self.assertTrue(lg_demo_schedule.parse_enabled(truthy))
        for falsy in (False, "false", "FALSE", "0", "no", "off", ""):
            self.assertFalse(lg_demo_schedule.parse_enabled(falsy))

    @unittest.skipUnless(importlib.util.find_spec("airflow"), "Airflow is not installed")
    def test_enqueue_and_prune_keep_demo_bounded_without_touching_prod(self):
        with patch.object(sys, "path", [str(DAGS_DIR), str(STREAMING_DIR), *sys.path]):
            import lg_demo_schedule

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prod_artifacts = root / "artifacts"
            demo_artifacts = root / "artifacts-demo"
            prod_sentinel = prod_artifacts / "model-releases" / "active_release.json"
            prod_sentinel.parent.mkdir(parents=True)
            prod_sentinel.write_text('{"champion":"prod"}\n', encoding="utf-8")

            selection = {
                "sim_run_id": "sched-20261201T000000-0",
                "scenario": "baseline_no_drift",
                "conf": {"drift_week": 3, "drift_magnitude": 1.0},
            }
            req_path = lg_demo_schedule.enqueue_replay_request(selection, data_root=root)
            self.assertTrue(req_path.is_file())
            self.assertEqual(json.loads(req_path.read_text(encoding="utf-8"))["sim_run_id"], selection["sim_run_id"])

            manifests = root / "lake" / "manifests"
            manifests.mkdir(parents=True, exist_ok=True)
            oulad_sim = root / "oulad_sim"
            oulad_sim.mkdir(parents=True, exist_ok=True)
            logs_dir = root / "airflow-logs"
            old_log = logs_dir / "dag_id=x" / "old.log"
            new_log = logs_dir / "dag_id=x" / "new.log"
            old_log.parent.mkdir(parents=True, exist_ok=True)
            old_log.write_text("old", encoding="utf-8")
            new_log.write_text("new", encoding="utf-8")

            now = datetime(2026, 12, 20, 0, 0, 0, tzinfo=UTC)
            old_ts = (now - timedelta(days=20)).timestamp()
            os.utime(old_log, (old_ts, old_ts))
            new_ts = (now - timedelta(days=1)).timestamp()
            os.utime(new_log, (new_ts, new_ts))

            for idx in range(5):
                m = manifests / f"run-{idx}.json"
                m.write_text("{}", encoding="utf-8")
                os.utime(m, (1000 + idx, 1000 + idx))
                d = oulad_sim / f"run-{idx}"
                d.mkdir()
                os.utime(d, (1000 + idx, 1000 + idx))

            counts = lg_demo_schedule.prune_old_demo_runs(
                data_root=root,
                demo_artifacts=demo_artifacts,
                keep_runs=2,
                logs_dir=logs_dir,
                log_retention_days=14,
                now=now,
            )
            self.assertEqual(counts["lake_manifests"], 3)
            self.assertEqual(counts["oulad_sim"], 3)
            self.assertEqual(counts["airflow_logs"], 1)
            self.assertEqual(sorted(p.name for p in manifests.iterdir()), ["run-3.json", "run-4.json"])
            self.assertEqual(sorted(p.name for p in oulad_sim.iterdir()), ["run-3", "run-4"])
            self.assertFalse(old_log.exists())
            self.assertTrue(new_log.exists())
            self.assertTrue(prod_sentinel.is_file())


class WatchRequestsTest(unittest.TestCase):
    def test_poll_once_processes_valid_and_rejects_invalid(self):
        watch = _load_watch_requests()
        invoked: list[list[str]] = []

        def fake_run(cmd, check=False):
            invoked.append(cmd)
            return SimpleNamespace(returncode=0)

        with tempfile.TemporaryDirectory() as tmp:
            req_dir = Path(tmp) / "requests"
            req_dir.mkdir()
            (req_dir / "01-good.json").write_text(
                json.dumps({
                    "sim_run_id": "sched-20261201T000000-1",
                    "scenario": "gradual_covariate_drift",
                    "weeks": 4,
                    "drift_week": 3,
                    "drift_magnitude": 1.0,
                }),
                encoding="utf-8",
            )
            (req_dir / "02-bad.json").write_text(
                json.dumps({"sim_run_id": "../escape", "scenario": "unknown"}),
                encoding="utf-8",
            )

            count = watch.poll_once(req_dir, runner=fake_run)
            self.assertEqual(count, 2)
            self.assertEqual(len(invoked), 1)
            self.assertIn("--scenario", invoked[0])
            self.assertIn("gradual_covariate_drift", invoked[0])
            self.assertTrue((req_dir / "done" / "01-good.json").is_file())
            self.assertTrue((req_dir / "failed" / "02-bad.json").is_file())


if __name__ == "__main__":
    unittest.main()
