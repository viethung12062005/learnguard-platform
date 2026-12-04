"""Stub-based tests of the demo champion seeding script (no Docker, no root)."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SEED_SCRIPT = REPO_ROOT / "airflow" / "config" / "seed_demo.sh"

# Drops ownership flags, which need root.
INSTALL_STUB = """#!/usr/bin/env bash
args=()
while (( $# )); do
  case "$1" in -o|-g) shift 2 ;; *) args+=("$1"); shift ;; esac
done
exec /usr/bin/install "${args[@]}"
"""

# `docker run` stands for the seed container: it publishes a pointer in the mounted volume.
DOCKER_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$STUB_LOG"
[[ "$1" == run ]] || exit 0
[[ "${STUB_SEED_FAIL:-}" != true ]] || exit 1
for arg in "$@"; do
  [[ "$arg" != *:/mnt/data/artifacts ]] || volume="${arg%:/mnt/data/artifacts}"
done
run_id="${!#}"
printf '{"current_release":{"release_id":"release-%s"}}\\n' "$run_id" > "$volume/model-releases/active_release.json"
"""


class SeedDemoScriptTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        for name, body in (("install", INSTALL_STUB), ("docker", DOCKER_STUB)):
            path = bin_dir / name
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)
        self.data = root / "data"
        self.releases = self.data / "artifacts-demo" / "model-releases"
        self.pointer = self.releases / "active_release.json"
        self.log = root / "docker.log"
        self.log.write_text("", encoding="utf-8")
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "STUB_LOG": str(self.log)}

    def seed(self, action="ensure", **extra):
        args = [action, str(self.data)]
        if action == "ensure":
            args += ["registry.invalid/ml@sha256:" + "0" * 64, str(REPO_ROOT)]
        return subprocess.run(
            ["bash", str(SEED_SCRIPT), *args], env={**self.env, **extra},
            capture_output=True, text=True, check=False,
        )

    def champion(self):
        return json.loads(self.pointer.read_text(encoding="utf-8"))["current_release"]["release_id"]

    def runs(self):
        return [line for line in self.log.read_text(encoding="utf-8").splitlines() if line.startswith("run ")]

    def test_empty_state_seeds_once_and_never_mounts_production(self):
        result = self.seed()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.champion().startswith("release-demo-seed-"))
        again = self.seed()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(len(self.runs()), 1)
        self.assertNotIn(f"{self.data}/artifacts:", self.runs()[0])
        self.assertFalse((self.data / "artifacts").exists())

    def test_a_copied_production_pointer_is_replaced(self):
        self.releases.mkdir(parents=True)
        self.pointer.write_text('{"current_release":{"release_id":"release-prod"}}', encoding="utf-8")
        self.assertEqual(self.seed().returncode, 0)
        self.assertTrue(self.champion().startswith("release-demo-seed-"))

    def test_a_promoted_demo_champion_is_kept_until_restore(self):
        self.assertEqual(self.seed().returncode, 0)
        seeded = self.champion()
        self.pointer.write_text('{"current_release":{"release_id":"release-promoted"}}', encoding="utf-8")
        self.assertEqual(self.seed().returncode, 0)
        self.assertEqual(self.champion(), "release-promoted")
        self.assertEqual(self.seed("restore").returncode, 0)
        self.assertEqual(self.champion(), seeded)

    def test_a_failed_seed_is_reported_and_retried(self):
        self.assertNotEqual(self.seed(STUB_SEED_FAIL="true").returncode, 0)
        self.assertFalse((self.releases / "demo_seed.json").exists())
        self.assertEqual(self.seed().returncode, 0)
        self.assertEqual(len(self.runs()), 2)

    def test_restore_without_a_seed_fails(self):
        self.assertNotEqual(self.seed("restore").returncode, 0)


if __name__ == "__main__":
    unittest.main()
