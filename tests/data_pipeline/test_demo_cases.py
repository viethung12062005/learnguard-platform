"""`demo.sh run <case>`: every case passes on the real pipeline and fails on a mismatch."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pipeline_support import REPO_ROOT
from test_seed_demo_sh import INSTALL_STUB

DEMO_SCRIPT = REPO_ROOT / "scripts" / "oci" / "demo.sh"
FAKE_DOCKER = Path(__file__).with_name("fake_demo_docker.py")
ML_DEPENDENCIES = {"joblib", "numpy", "pandas", "sklearn", "learnguard", "shap"}

CURL_STUB = """#!/usr/bin/env bash
if grep -q exited "$STUB_STATE/containers.json" 2>/dev/null; then printf 502; else printf 200; fi
"""


def write_stubs(bin_dir):
    stubs = {
        "docker": f'#!/usr/bin/env bash\nexec "{sys.executable}" -W ignore "{FAKE_DOCKER}" "$@"\n',
        "sudo": '#!/usr/bin/env bash\n[[ "$1" != -n ]] || shift\nexec "$@"\n',
        "install": INSTALL_STUB,
        "curl": CURL_STUB,
    }
    bin_dir.mkdir()
    for name, body in stubs.items():
        (bin_dir / name).write_text(body, encoding="utf-8")
        (bin_dir / name).chmod(0o755)


class DemoCaseHarness(unittest.TestCase):
    def prepare(self, root):
        self.base = root / "opt" / "learnguard"
        live = self.base / "deploy" / "digitalocean"
        self.data = self.base / "data"
        self.state = root / "state"
        for directory in (live, self.data, self.state):
            directory.mkdir(parents=True)
        write_stubs(root / "bin")
        (live / ".env").write_text("LG_ML_IMAGE=registry.invalid/ml@sha256:" + "0" * 64 + "\n")
        self.env = {
            **os.environ,
            "PATH": f"{root / 'bin'}:{os.environ['PATH']}",
            "LG_BASE": str(self.base), "LG_DATA_ROOT": str(self.data),
            "LG_LOG_DIR": str(root / "logs"), "STUB_STATE": str(self.state),
            "LG_POLL_SECONDS": "0", "LG_SCENARIO_TIMEOUT": "5", "LG_HEALTH_TIMEOUT": "3",
            "MLFLOW_TRACKING_URI": "", "LEARNGUARD_PG_DSN": "",
        }

    def case(self, *args, **extra):
        return subprocess.run(
            ["bash", str(DEMO_SCRIPT), "run", *args], env={**self.env, **extra},
            capture_output=True, text=True, check=False,
        )

    def calls(self):
        path = self.state / "calls.log"
        return path.read_text().splitlines() if path.is_file() else []


class ModelCaseTest(DemoCaseHarness):
    @classmethod
    def setUpClass(cls):
        try:
            from deploy.ml import seed_demo_champion
        except ModuleNotFoundError as exc:
            if exc.name not in ML_DEPENDENCIES:
                raise
            raise unittest.SkipTest("Requires the ML dependencies installed by CI Platform") from exc
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.template = Path(temporary.name) / "artifacts-demo"
        with patch.dict(os.environ, {"MLFLOW_TRACKING_URI": "", "LEARNGUARD_PG_DSN": ""}):
            assert seed_demo_champion.seed_champion(cls.template, "demo-seed-cases") == 0
        pointer = cls.template / "model-releases" / "active_release.json"
        shutil.copy(pointer, pointer.with_name("demo_seed.json"))

    def setUp(self):
        # Release pointers hold absolute paths, so every test rewrites them for its own root.
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.prepare(Path(temporary.name))
        target = self.data / "artifacts-demo"
        shutil.copytree(self.template, target)
        for path in (target / "model-releases").glob("*.json"):
            path.write_text(path.read_text().replace(str(self.template), str(target)))

    def assert_passes(self, name, *expected_lines):
        result = self.case(name)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"CASE {name}: PASS", result.stdout)
        self.assertNotIn("MISMATCH", result.stdout)
        for fragment in expected_lines:
            self.assertIn(fragment, result.stdout)
        # The rotation schedule is paused during the case and restored afterwards.
        self.assertIn("exec lg-airflow-scheduler airflow variables set demo_schedule_enabled false", self.calls())
        self.assertEqual((self.state / "schedule.json").read_text(), '"true"')
        self.assertFalse((self.data / "artifacts").exists())

    def test_baseline(self):
        self.assert_passes("baseline", "expected=NO_DRIFT")

    def test_drift_without_labels(self):
        self.assert_passes("drift-no-labels", "expected=WARN_MONITOR")

    def test_late_labels(self):
        self.assert_passes("late-labels", "label_triggered_run", "expected=promoted")

    def test_bad_feed(self):
        self.assert_passes("bad-feed", "dead_letters_recorded", "expected=quarantined")

    def test_gate_rejection(self):
        self.assert_passes("gate-rejection", "expected=rejected")

    def test_promotion(self):
        self.assert_passes("promotion", "lineage_replay_id")

    def test_rollback(self):
        self.assert_passes("rollback", "champion_after_rollback", "champion_after_repeat")

    def test_a_mismatch_exits_non_zero(self):
        result = self.case("baseline", STUB_FORCE_STATUS="promoted")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r"outcome +expected=no_action +observed=promoted +MISMATCH")
        self.assertIn("CASE baseline: FAIL (1 mismatch(es))", result.stdout)


class ServiceRecoveryCaseTest(DemoCaseHarness):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.prepare(Path(temporary.name))

    def test_needs_yes_and_touches_nothing_without_it(self):
        result = self.case("service-recovery")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), [])

    def test_outage_and_recovery(self):
        result = self.case("service-recovery", "--yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("CASE service-recovery: PASS", result.stdout)
        self.assertIn("stop lg-api", self.calls())
        self.assertIn("start lg-api", self.calls())


if __name__ == "__main__":
    unittest.main()
