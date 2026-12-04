"""OCI ML runner checks with a stub Docker daemon."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RUN_ML = REPO_ROOT / "scripts" / "oci" / "run-ml.sh"

DOCKER_STUB = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_LOG"
if [[ "$1" == inspect ]]; then
  echo running/healthy
fi
if [[ "$*" == *"run --rm ml-worker --mode rollback"* ]]; then
  [[ "${STUB_FAIL:-}" != true ]] || exit 1
  echo '{"current_release":{"release_id":"release-old"}}' > "$LG_BASE/data/artifacts/model-releases/active_release.json"
fi
"""


class RunMlRollbackTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        base = root / "base"
        releases = base / "data" / "artifacts" / "model-releases"
        compose = base / "deploy" / "digitalocean"
        for directory in (releases, compose, root / "bin"):
            directory.mkdir(parents=True)
        (compose / ".env").write_text("ENABLE_MLOPS=true\n", encoding="utf-8")
        (releases / "active_release.json").write_text(
            '{"current_release":{"release_id":"release-new"}}', encoding="utf-8",
        )
        (root / "bin" / "docker").write_text(DOCKER_STUB, encoding="utf-8")
        (root / "bin" / "docker").chmod(0o755)
        self.log = root / "docker.log"
        self.log.write_text("", encoding="utf-8")
        self.env = {
            **os.environ, "PATH": f"{root / 'bin'}:{os.environ['PATH']}", "LG_BASE": str(base),
            "LG_LOG_DIR": str(root / "logs"), "STUB_LOG": str(self.log),
        }

    def run_ml(self, *args, **extra):
        return subprocess.run(
            ["bash", str(RUN_ML), *args], env={**self.env, **extra},
            capture_output=True, text=True, check=False,
        )

    def test_rollback_needs_no_dataset_and_reports_the_champion_change(self):
        result = self.run_ml("--mode", "rollback", "--approved", "--target-release-id", "release-old")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("champion_before=release-new champion_after=release-old", result.stdout)
        calls = self.log.read_text(encoding="utf-8")
        self.assertIn("run --rm ml-worker --mode rollback --target-release-id release-old", calls)
        self.assertIn("docker-compose.mlops.yml", calls)

    def test_scheduled_detection_waits_on_the_shared_lock_and_keeps_services_running(self):
        base = Path(self.env["LG_BASE"])
        dataset = base / "data" / "oulad"
        dataset.mkdir()
        for name in (
            "assessments", "courses", "studentAssessment", "studentInfo",
            "studentRegistration", "studentVle", "vle",
        ):
            (dataset / f"{name}.csv").write_text("data", encoding="utf-8")
        flock = self.log.parent / "bin" / "flock"
        flock.write_text(
            '#!/usr/bin/env bash\nprintf "flock %s\\n" "$*" >> "$STUB_LOG"\n'
            'readlink /proc/self/fd/9 >> "$STUB_LOG"\n',
            encoding="utf-8",
        )
        flock.chmod(0o755)

        result = self.run_ml("--mode", "detect-only", "--no-deps", "--wait-for-lock")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.log.read_text(encoding="utf-8")
        self.assertTrue(calls.startswith(f"flock -w 3600 -E 75 9\n{base}/.ml.lock\n"), calls)
        self.assertIn("run --rm --no-deps ml-worker --mode detect-only", calls)
        self.assertNotIn(" up ", calls)

    def test_worker_failure_is_reported(self):
        result = self.run_ml("--mode", "rollback", "--approved", STUB_FAIL="true")
        self.assertEqual(result.returncode, 1)
        self.assertIn("FAILED mode=rollback", result.stdout)

    def test_target_is_validated_and_only_allowed_for_rollback(self):
        for args in (
            ("--mode", "rollback", "--target-release-id", "x;rm"),
            ("--mode", "auto", "--target-release-id", "release-old"),
        ):
            with self.subTest(args=args):
                self.assertEqual(self.run_ml(*args).returncode, 2)
        self.assertEqual(self.log.read_text(encoding="utf-8"), "")


if __name__ == "__main__":
    unittest.main()
