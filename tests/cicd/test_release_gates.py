"""Release gates: platform tests, pins, backup before migration, last-good promotion."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"

DOCKER_STUB = """#!/usr/bin/env bash
printf 'docker %s\\n' "$*" >> "$STUB_LOG"
case "$*" in
  *"config --services"*) printf '%s\\n' ${STUB_SERVICES:-api} ;;
  *psql*) echo "${STUB_ROWS:-5}" ;;
  *State.Running*) echo true ;;
  *State.Status*) echo running/healthy ;;
  *State.Health*) echo healthy ;;
esac
"""

OLD = "ghcr.io/o/x@sha256:" + "a" * 64
NEW = "ghcr.io/o/x@sha256:" + "b" * 64


def executable(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class DeployScriptTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        scripts = self.tmp / "scripts" / "cd"
        scripts.mkdir(parents=True)
        (self.tmp / "bin").mkdir()
        self.compose = self.tmp / "compose"
        self.compose.mkdir()
        self.deploy = scripts / "deploy-do.sh"
        shutil.copy(ROOT / "scripts" / "cd" / "deploy-do.sh", self.deploy)
        executable(scripts / "backup-db.sh", '#!/usr/bin/env bash\nexit "${STUB_BACKUP_RC:-0}"\n')
        executable(scripts / "smoke-test.sh", "#!/usr/bin/env bash\nexit 0\n")
        executable(self.tmp / "bin" / "docker", DOCKER_STUB)
        (self.compose / "docker-compose.prod.yml").write_text("services: {}\n", encoding="utf-8")
        self.env_file = self.compose / ".env"
        self.env_file.write_text(
            f"LG_API_IMAGE={OLD}\nLG_FE_IMAGE={OLD}\nLG_ML_IMAGE={OLD}\n", encoding="utf-8")
        self.last_good = self.compose / "last_good_release.env"

    def run_deploy(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.deploy), "--compose-dir", str(self.compose), "--api-image", NEW,
             "--fe-image", NEW, "--ml-image", NEW, *args],
            env={"PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}",
                 "STUB_LOG": str(self.tmp / "calls.log"), "LG_POLL_SECONDS": "0", **env},
            capture_output=True, text=True, timeout=60, check=False,
        )

    def calls(self) -> str:
        return (self.tmp / "calls.log").read_text(encoding="utf-8")

    def seed_last_good(self) -> None:
        self.last_good.write_text(f"LG_API_IMAGE={OLD}\n", encoding="utf-8")

    def test_backup_failure_aborts_before_any_change(self) -> None:
        for known_good, rows in ((True, "0"), (False, "5"), (False, "")):
            with self.subTest(known_good=known_good, rows=rows):
                self.last_good.unlink(missing_ok=True)
                if known_good:
                    self.seed_last_good()
                result = self.run_deploy(STUB_BACKUP_RC="1", STUB_ROWS=rows or "error")
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("Pre-deploy backup failed", result.stdout)
                self.assertNotIn("db-migrate", self.calls())
                self.assertNotIn(NEW, self.env_file.read_text(encoding="utf-8"))

    def test_first_install_with_empty_database_continues(self) -> None:
        result = self.run_deploy(STUB_BACKUP_RC="1", STUB_ROWS="0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("db-migrate", self.calls())

    def test_deferred_last_good_is_only_pending(self) -> None:
        self.seed_last_good()
        result = self.run_deploy("--defer-last-good")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(NEW, self.last_good.read_text(encoding="utf-8"))
        pending = self.compose / "last_good_release.env.pending"
        self.assertIn(NEW, pending.read_text(encoding="utf-8"))
        self.assertNotIn("--remove-orphans", self.calls())

    def test_declared_alert_services_are_started(self) -> None:
        self.env_file.write_text(self.env_file.read_text(encoding="utf-8") + "ENABLE_MLOPS=true\n",
                                 encoding="utf-8")
        for declared, expected in (("api db-stats alert-relay", True), ("api", False)):
            with self.subTest(declared=declared):
                (self.tmp / "calls.log").unlink(missing_ok=True)
                self.run_deploy("--skip-backup", STUB_SERVICES=declared)
                ups = [line for line in self.calls().splitlines() if " up -d mlflow" in line]
                self.assertEqual(len(ups), 1, self.calls())
                self.assertEqual(ups[0].endswith("cadvisor db-stats alert-relay"), expected, ups[0])

    def test_rollback_restarts_declared_alert_services(self) -> None:
        rollback = self.deploy.with_name("rollback-do.sh")
        shutil.copy(ROOT / "scripts" / "cd" / "rollback-do.sh", rollback)
        self.env_file.write_text(self.env_file.read_text(encoding="utf-8") + "ENABLE_MLOPS=true\n",
                                 encoding="utf-8")
        self.seed_last_good()
        self.last_good.write_text(f"LG_API_IMAGE={OLD}\nLG_FE_IMAGE={OLD}\n", encoding="utf-8")
        for declared, expected in (("api db-stats alert-relay", True), ("api", False)):
            with self.subTest(declared=declared):
                (self.tmp / "calls.log").unlink(missing_ok=True)
                result = subprocess.run(
                    ["bash", str(rollback), "--compose-dir", str(self.compose)],
                    env={"PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}",
                         "STUB_LOG": str(self.tmp / "calls.log"), "STUB_SERVICES": declared},
                    capture_output=True, text=True, timeout=60, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                ups = [line for line in self.calls().splitlines() if "--no-recreate --no-deps" in line]
                self.assertEqual(len(ups), 1, self.calls())
                self.assertEqual(ups[0].endswith("cadvisor db-stats alert-relay"), expected, ups[0])

    def test_alert_services_exist_in_the_compose_overlay(self) -> None:
        compose = yaml.safe_load(
            (ROOT / "deploy" / "digitalocean" / "docker-compose.mlops.yml").read_text(encoding="utf-8"))
        for name in ("db-stats", "alert-relay"):
            self.assertIn("mlops", compose["services"][name]["profiles"])
            self.assertEqual(compose["services"][name]["container_name"], f"lg-{name}")

    def test_run_deploy_promotes_only_after_https(self) -> None:
        script = ROOT / "scripts" / "oci" / "run-deploy.sh"
        text = script.read_text(encoding="utf-8")
        self.assertIn("--defer-last-good", text)
        self.assertRegex(text, r'check_https \|\| die [^\n]+\n\s+promote_last_good\n')
        pending = self.compose / "last_good_release.env.pending"
        pending.write_text("new\n", encoding="utf-8")
        result = subprocess.run(
            ["bash", "-c", 'source "$1"; COMPOSE_DIR="$2"; promote_last_good', "bash",
             str(script), str(self.compose)],
            capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.last_good.read_text(encoding="utf-8"), "new\n")
        self.assertFalse(pending.exists())


class WorkflowGateTest(unittest.TestCase):
    def load(self, name: str) -> dict:
        return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))

    def test_release_deploy_needs_platform_tests(self) -> None:
        jobs = self.load("release-oci.yml")["jobs"]
        self.assertIn("platform-tests", jobs["deploy"]["needs"])
        self.assertEqual(jobs["platform-tests"]["uses"], "./.github/workflows/ci-platform.yml")
        self.assertIn("workflow_call", self.load("ci-platform.yml")[True])

    def test_ci_takes_upstream_pins_from_sources(self) -> None:
        for name in ("ci-platform.yml", "mlops-drift-retrain.yml"):
            text = (WORKFLOWS / name).read_text(encoding="utf-8")
            self.assertIn("deploy/releases/sources.yaml", text)
            self.assertIsNone(re.search(r"ref:\s*[0-9a-f]{40}", text), name)

    def test_no_legacy_cloud_workflows_or_calls(self) -> None:
        for name in ("cd-dev-app", "cd-dev-frontend", "cd-dev-infra", "cd-digitalocean-prod",
                     "ci-build-and-scan"):
            self.assertFalse((WORKFLOWS / f"{name}.yml").exists(), name)
        text = (WORKFLOWS / "mlops-drift-retrain.yml").read_text(encoding="utf-8")
        for marker in ("DO_HOST", "DigitalOcean", "ssh "):
            self.assertNotIn(marker, text)


if __name__ == "__main__":
    unittest.main()
