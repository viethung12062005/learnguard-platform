"""Release gates: platform tests, pins, backup before migration, last-good promotion."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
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
JWT = "unit-test-only-" + "j" * 32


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
        (self.compose / "init-db.sh").write_text("", encoding="utf-8")  # fed to postgres on stdin
        self.env_file = self.compose / ".env"
        self.env_file.write_text(
            f"LG_API_IMAGE={OLD}\nLG_FE_IMAGE={OLD}\nLG_ML_IMAGE={OLD}\nJWT_SECRET={JWT}\n",
            encoding="utf-8")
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

    def test_unusable_backend_auth_aborts_before_any_change(self) -> None:
        base = self.env_file.read_text(encoding="utf-8").replace(f"JWT_SECRET={JWT}\n", "")
        short = "unit-test-short"
        for extra, expected in (
            ("", "JWT_SECRET"),
            (f"JWT_SECRET={short}\n", "JWT_SECRET"),
            (f"JWT_SECRET='{short}{' ' * 40}'\n", "JWT_SECRET"),
            (f"JWT_SECRET={JWT}\nAUTH_REQUIRED=false\n", "AUTH_REQUIRED"),
        ):
            with self.subTest(extra=extra):
                self.env_file.write_text(base + extra, encoding="utf-8")
                result = self.run_deploy()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"ERROR: {expected}", result.stdout)
                self.assertNotIn(short, result.stdout + result.stderr)
                self.assertNotIn(JWT, result.stdout + result.stderr)
                self.assertFalse((self.tmp / "calls.log").exists())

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


BOOTSTRAP_STUB = """#!/usr/bin/env bash
compose_tls() { docker compose-tls "$@"; }
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  printf 'bootstrap %s\\n' "$*" >> "$STUB_LOG"
  if [[ "$2" == tls ]]; then
    mkdir -p "$LG_BASE/certs"
    printf new > "$LG_BASE/certs/fullchain.pem"
    [[ "${STUB_TLS_RC:-0}" == 0 ]] || exit "$STUB_TLS_RC"
    printf new > "$LG_BASE/certs/privkey.pem"
    sed -i 's/^ENABLE_TLS=.*/ENABLE_TLS=true/' "$LG_BASE/deploy/digitalocean/.env"
  fi
fi
"""

# run-deploy.sh with the network steps (git sync, public HTTPS probe, image prune) replaced.
RUN_DEPLOY = (
    'source "$1"; shift; sync_repo() { :; }; cleanup_old() { :; }; '
    'check_https() { return "${STUB_HTTPS_RC:-0}"; }; main "$@"'
)
PLACEHOLDER = "ghcr.io/o/x@sha256:" + "1" * 64
ML_UNIT = "learnguard-ml-batch.service"
OLD_UNIT = "[Service]\nExecStart=/opt/learnguard/scripts/oci/run-ml.sh --mode auto\n"
# `show` reports the installed file like systemd does, unless STUB_EXEC simulates an override.
SYSTEMCTL_STUB = """#!/usr/bin/env bash
printf 'systemctl %s\\n' "$*" >> "$STUB_LOG"
if [[ "$1" == show ]]; then
  cmd="${STUB_EXEC:-$(sed -n 's/^ExecStart=//p' "$LG_SYSTEMD_DIR/learnguard-ml-batch.service")}"
  printf '{ path=%s ; argv[]=%s ; ignore_errors=no ; }\\n' "${cmd%% *}" "$cmd"
fi
"""


class RunDeployRestoreTest(unittest.TestCase):
    """A TLS-phase or HTTPS failure must not leave the new release deployed."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.base = self.tmp / "base"
        scripts = self.base / "scripts"
        (scripts / "cd").mkdir(parents=True)
        (scripts / "oci").mkdir()
        (self.tmp / "bin").mkdir()
        self.compose = self.base / "deploy" / "digitalocean"
        self.compose.mkdir(parents=True)
        for name in ("deploy-do.sh", "rollback-do.sh"):
            shutil.copy(ROOT / "scripts" / "cd" / name, scripts / "cd" / name)
            (scripts / "cd" / name).chmod(0o755)
        executable(scripts / "cd" / "backup-db.sh", "#!/usr/bin/env bash\nexit 0\n")
        executable(scripts / "cd" / "smoke-test.sh", "#!/usr/bin/env bash\nexit 0\n")
        executable(scripts / "oci" / "bootstrap-app.sh", BOOTSTRAP_STUB)
        executable(self.tmp / "bin" / "docker", DOCKER_STUB)
        executable(self.tmp / "bin" / "sudo", '#!/usr/bin/env bash\nexec "$@"\n')
        executable(self.tmp / "bin" / "systemctl", SYSTEMCTL_STUB)
        self.units = self.tmp / "units"
        self.units.mkdir()
        (self.compose / "docker-compose.prod.yml").write_text("services: {}\n", encoding="utf-8")
        (self.compose / "init-db.sh").write_text("", encoding="utf-8")  # fed to postgres on stdin
        self.env_file = self.compose / ".env"
        self.last_good = self.compose / "last_good_release.env"

    def write_env(self, image: str, tls: str) -> None:
        self.env_file.write_text(
            f"LG_API_IMAGE={image}\nLG_FE_IMAGE={image}\nLG_ML_IMAGE={image}\nENABLE_TLS={tls}\n"
            f"JWT_SECRET={JWT}\n",
            encoding="utf-8")

    def run_deploy(self, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", RUN_DEPLOY, "bash", str(ROOT / "scripts" / "oci" / "run-deploy.sh"),
             "--sha", "c" * 40, "--api-image", NEW, "--fe-image", NEW, "--ml-image", NEW],
            env={"PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}", "LG_BASE": str(self.base),
                 "LG_LOG_DIR": str(self.tmp / "log"), "LG_STATE_DIR": str(self.tmp / "state"),
                 "STUB_LOG": str(self.tmp / "calls.log"), "LG_POLL_SECONDS": "0",
                 "LG_SYSTEMD_DIR": str(self.units), **env},
            capture_output=True, text=True, timeout=90, check=False,
        )

    def log(self) -> str:
        return (self.tmp / "log" / f"deploy-{'c' * 40}.log").read_text(encoding="utf-8")

    def status(self) -> str:
        return json.loads((self.tmp / "state" / "last-deploy.json").read_text(encoding="utf-8"))["status"]

    def test_tls_or_https_failure_restores_the_previous_release(self) -> None:
        for failure, tls in (("STUB_TLS_RC", "true"), ("STUB_HTTPS_RC", "true"), ("STUB_HTTPS_RC", "false")):
            with self.subTest(failure=failure, tls=tls):
                self.write_env(OLD, tls)
                self.last_good.write_text(
                    f"LG_API_IMAGE={OLD}\nLG_FE_IMAGE={OLD}\nLG_ML_IMAGE={OLD}\n", encoding="utf-8")
                certs = self.base / "certs"
                certs.mkdir(exist_ok=True)
                (certs / "fullchain.pem").write_text("old-cert", encoding="utf-8")
                (certs / "privkey.pem").write_text("old-key", encoding="utf-8")
                result = self.run_deploy(**{failure: "1"})
                self.assertEqual((certs / "fullchain.pem").read_text(), "old-cert")
                self.assertEqual((certs / "privkey.pem").read_text(), "old-key")
                self.assertNotEqual(result.returncode, 0, result.stdout)
                env_text = self.env_file.read_text(encoding="utf-8")
                self.assertNotIn(NEW, env_text, self.log())
                self.assertIn(f"ENABLE_TLS={tls}", env_text)
                self.assertNotIn(NEW, self.last_good.read_text(encoding="utf-8"))
                self.assertFalse((self.compose / "last_good_release.env.pending").exists())
                self.assertIn("Rollback completed and verified healthy", self.log())
                self.assertEqual(self.status(), "failed")

    def test_first_install_failure_stops_the_unverified_release(self) -> None:
        for failure in ("STUB_TLS_RC", "STUB_HTTPS_RC"):
            with self.subTest(failure=failure):
                (self.tmp / "calls.log").unlink(missing_ok=True)
                self.write_env(PLACEHOLDER, "false")
                result = self.run_deploy(**{failure: "1"})
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertFalse((self.base / "certs/fullchain.pem").exists())
                self.assertFalse((self.base / "certs/privkey.pem").exists())
                self.assertIn("docker stop lg-frontend lg-api",
                              (self.tmp / "calls.log").read_text(encoding="utf-8"))
                self.assertNotIn(NEW, self.env_file.read_text(encoding="utf-8"), self.log())
                self.assertFalse(self.last_good.exists())
                self.assertFalse((self.compose / "last_good_release.env.pending").exists())
                self.assertEqual(self.status(), "failed")

    def test_success_promotes_and_restores_nothing(self) -> None:
        self.write_env(OLD, "true")
        result = self.run_deploy()
        self.assertEqual(result.returncode, 0, result.stdout + self.log())
        self.assertIn(NEW, self.last_good.read_text(encoding="utf-8"))
        self.assertIn(NEW, self.env_file.read_text(encoding="utf-8"))
        self.assertNotIn("Rolling back", self.log())
        self.assertEqual(self.status(), "success")


    def test_deploy_installs_detect_only_ml_unit_or_restores_it_and_fails(self) -> None:
        unit = self.units / ML_UNIT
        cloud = yaml.safe_load((ROOT / "infra/oci/cloud-init.yaml").read_text(encoding="utf-8"))
        expected = next(e["content"] for e in cloud["write_files"] if e["path"].endswith(ML_UNIT))
        for name, env, ok in (("upgrade", {}, True), ("repeat", {}, True),
                              ("override", {"STUB_EXEC": "/x/run-ml.sh --mode auto"}, False)):
            with self.subTest(name):
                self.write_env(OLD, "false")
                if name != "repeat":
                    unit.write_text(OLD_UNIT, encoding="utf-8")
                (self.tmp / "calls.log").unlink(missing_ok=True)
                result = self.run_deploy(**env)
                calls = (self.tmp / "calls.log").read_text(encoding="utf-8")
                self.assertEqual(result.returncode == 0, ok, result.stdout + self.log())
                self.assertEqual(unit.read_text(encoding="utf-8"), expected if ok else OLD_UNIT)
                self.assertIn("systemctl daemon-reload", calls)
                if not ok:
                    self.assertIn("Could not install the detect-only", self.log())
                    self.assertNotIn("docker", calls)
                    self.assertIn(OLD, self.env_file.read_text(encoding="utf-8"))


REPO = "o/platform"
GATE = "Platform tests (gate for publication and deploy) / "
GH_STUB = """#!/usr/bin/env bash
case "$2" in
  repos/o/platform/actions/runs/42) cat "$STUB_DIR/run.json" ;;
  repos/o/platform/actions/runs/42/jobs*)cat "$STUB_DIR/jobs.json" ;;
  repos/o/platform/actions/jobs/*/logs) cat "$STUB_DIR/deploy.log" ;;
  repos/o/platform/actions/workflows/ci-platform.yml/runs\\?*) cat "$STUB_DIR/ci.json" ;;
  *) exit 1 ;;
esac
"""
# A later rebuild moved every per-commit tag: tags must never decide what a release deployed.
REGISTRY_STUB = """#!/usr/bin/env bash
printf 'sha256:%064d\\n' 0
"""


class ManualDeployGateTest(unittest.TestCase):
    """cd-oci-prod.yml: manual runs are tested and limited to releases recorded on main."""

    def setUp(self) -> None:
        self.workflow = yaml.safe_load((WORKFLOWS / "cd-oci-prod.yml").read_text(encoding="utf-8"))
        step = next(s for s in self.workflow["jobs"]["deploy"]["steps"] if s.get("id") == "inputs")
        self.resolver = step["run"].split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.stubs = self.repo / ".stubs"
        self.stubs.mkdir()
        executable(self.stubs / "gh", GH_STUB)
        executable(self.stubs / "docker", REGISTRY_STUB)
        self.builds: dict[str, str] = {}
        self.digits: dict[str, str] = {}
        self.git("init", "-q", "-b", "main")
        self.old = self.release("a")
        self.new = self.release("b")
        self.git("checkout", "-q", "-b", "side")
        self.side = self.release("d")
        self.git("checkout", "-q", "main")

    def git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
             "-c", "gc.auto=0", "-c", "maintenance.auto=false", *args],
            cwd=self.repo, capture_output=True, text=True, timeout=30, check=False,
            env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
        )
        self.assertEqual(result.returncode, 0, f"git {args}: {result.stdout}{result.stderr}")
        return result.stdout.strip()

    def commit(self, message: str) -> str:
        # Releases rewrite files with same-sized content; drop the index entries so git re-reads
        # them instead of trusting cached file timestamps.
        self.git("rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", ".github", "deploy")
        self.git("add", "-A", "--", ".github", "deploy")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def release(self, digit: str, label: str = "", recorder: str = "(?m)") -> str:
        """Build commit plus the manifest commit its release run records; returns the latter."""
        releases = self.repo / "deploy" / "releases"
        releases.mkdir(parents=True, exist_ok=True)
        workflow = self.repo / ".github" / "workflows" / "release-oci.yml"
        workflow.parent.mkdir(parents=True, exist_ok=True)
        workflow.write_text(f'# {digit}\npattern = r"{recorder}(^  "\n', encoding="utf-8")
        ref = digit * 40
        (releases / "sources.yaml").write_text(yaml.safe_dump({"components": {
            name: {"image_name": name, "repo": "org/repo", "ref": ref} for name in ("api", "ml", "fe")
        }}), encoding="utf-8")
        built = self.commit(f"build {digit}")
        components = {}
        for component, name in (("api", "api"), ("frontend", "fe"), ("ml_batch", "ml")):
            components[component] = {"image": f"ghcr.io/o/{name}@sha256:{digit * 64}",
                                     "source_repo": "org/repo",
                                     "source_commit": label if label and component == "api" else ref}
        (releases / "prod.yaml").write_text(yaml.safe_dump(
            {"schema": "release-manifest.v2", "components": components}), encoding="utf-8")
        recorded = self.commit(f"record {digit}\n\nDeployed to OCI by workflow run 42; pinned.")
        self.builds[recorded] = built
        self.digits[built] = digit
        self.evidence(built)
        return recorded

    def evidence(self, built: str, gate: str | None = "success", deploy: str = "success",
                 ci: str | None = None, deployed: str = "", rerun: bool = False) -> None:
        """What GitHub keeps about release run 42 and the platform CI run of the same commit."""
        (self.stubs / "run.json").write_text(json.dumps({
            "path": ".github/workflows/release-oci.yml", "conclusion": "failure" if rerun else "success",
            "head_branch": "main", "event": "push", "head_sha": built,
            "head_repository": {"full_name": REPO}}), encoding="utf-8")
        names = {f"Build & scan ({c}, arm64)": "success" for c in ("api", "ml", "fe")}
        names["Deploy to OCI (production) / deploy"] = deploy
        if gate:
            names[GATE + "L1"] = "success"
            names[GATE + "L2"] = gate
        jobs = [{"id": i, "run_attempt": 1, "name": k, "conclusion": v} for i, (k, v) in enumerate(names.items())]
        if rerun:  # a second attempt rebuilt and failed before deploying
            jobs.append({"id": 90, "run_attempt": 2, "name": "Build & scan (api, arm64)", "conclusion": "failure"})
            jobs.append({"id": 91, "run_attempt": 2, "name": "Deploy to OCI (production) / deploy",
                         "conclusion": "skipped"})
        (self.stubs / "jobs.json").write_text(json.dumps({"jobs": jobs}), encoding="utf-8")
        digit = deployed or self.digits[built]
        (self.stubs / "deploy.log").write_text("".join(
            f"2026-01-01T00:00:00.0000000Z   {key}_IMAGE: ghcr.io/o/{name}@sha256:{digit * 64}\n"
            for key, name in (("API", "api"), ("FE", "fe"), ("ML", "ml"))), encoding="utf-8")
        (self.stubs / "ci.json").write_text(json.dumps({"workflow_runs": [
            {"head_sha": built, "conclusion": ci}] if ci else []}), encoding="utf-8")

    def resolve(self, **env: str) -> tuple[int, str]:
        output = self.repo / "output"
        output.write_text("", encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-c", self.resolver], cwd=self.repo, capture_output=True, text=True,
            timeout=30, check=False,
            env={"PATH": f"{self.stubs}:{os.environ['PATH']}", "STUB_DIR": str(self.stubs),
                 "GITHUB_REPOSITORY": REPO, "API_IMAGE": "", "FE_IMAGE": "", "ML_IMAGE": "", "SHA": "",
                 "MANIFEST_COMMIT": "", "HOST_IP": "192.0.2.1", "GITHUB_SHA": self.new,
                 "GITHUB_REF": "refs/heads/main", "GITHUB_OUTPUT": str(output), **env},
        )
        return result.returncode, output.read_text(encoding="utf-8")

    def test_manual_dispatch_is_tested_and_takes_no_images(self) -> None:
        inputs = self.workflow[True]["workflow_dispatch"]["inputs"]
        self.assertEqual(set(inputs), {"manifest_commit", "dry_run", "install_monitoring"})
        jobs = self.workflow["jobs"]
        self.assertEqual(jobs["platform-tests"]["uses"], "./.github/workflows/ci-platform.yml")
        self.assertEqual(jobs["platform-tests"]["if"], "inputs.api_image == ''")
        self.assertIn("platform-tests", jobs["deploy"]["needs"])
        self.assertIn("needs.platform-tests.result == 'success'", jobs["deploy"]["if"])
        callers = [p.name for p in WORKFLOWS.glob("*.yml")
                   if "uses: ./.github/workflows/cd-oci-prod.yml" in p.read_text(encoding="utf-8")]
        self.assertEqual(callers, ["release-oci.yml"])

    def test_manual_dispatch_redeploys_only_releases_recorded_on_main(self) -> None:
        for commit, digit in (("", "b"), (self.old, "a")):
            with self.subTest(commit=commit):
                self.evidence(self.builds[commit or self.new])
                rc, output = self.resolve(MANIFEST_COMMIT=commit)
                self.assertEqual(rc, 0)
                self.assertIn(f"api_image=ghcr.io/o/api@sha256:{digit * 64}", output)
                self.assertIn(f"sha={self.new}", output)
        arbitrary = f"ghcr.io/o/x@sha256:{'e' * 64}"
        for name, env in (
            ("off-main manifest", {"MANIFEST_COMMIT": self.side}),
            ("ref name", {"MANIFEST_COMMIT": "side"}),
            ("branch run", {"GITHUB_REF": "refs/heads/side"}),
            ("injected image", {"API_IMAGE": arbitrary}),
        ):
            with self.subTest(name):
                rc, output = self.resolve(**env)
                self.assertNotEqual(rc, 0)
                self.assertNotIn("api_image", output)

    def accepts(self, **env: str) -> bool:
        rc, output = self.resolve(**env)
        self.assertEqual(rc == 0, "api_image=" in output)
        return rc == 0

    def test_manual_rollback_requires_platform_test_evidence(self) -> None:
        built = self.builds[self.old]
        # Even a tag that still matches the manifest is not test evidence.
        executable(self.stubs / "docker", "#!/usr/bin/env bash\necho sha256:" + "a" * 64 + "\n")
        for name, evidence in (("no gate", {"gate": None}), ("gate failed", {"gate": "failure"}),
                               ("only another CI run", {"gate": None, "ci": "success"})):
            with self.subTest(name):
                self.evidence(built, **evidence)
                self.assertFalse(self.accepts(MANIFEST_COMMIT=self.old))

    def test_manual_rollback_trusts_the_recording_run_not_the_tag(self) -> None:
        built = self.builds[self.old]
        for name, evidence, accepted in (
            ("tag since overwritten", {}, True),
            ("later attempt failed", {"rerun": True}, True),
            ("never deployed", {"deploy": "skipped"}, False),
            ("run deployed other digests", {"deployed": "0"}, False),
        ):
            with self.subTest(name):
                self.evidence(built, **evidence)
                self.assertEqual(self.accepts(MANIFEST_COMMIT=self.old), accepted)

    def test_stale_source_labels_are_accepted_only_for_legacy_releases(self) -> None:
        # Legacy releases have no gate inside the run: the platform CI run of the same commit counts.
        for recorder, digit, evidence, accepted in (
            ("(?m)", "e", {}, False),
            ("(?ms)", "f", {"gate": None, "ci": "success"}, True),
            ("(?ms)", "1", {"gate": None, "ci": "failure"}, False),
            ("(?ms)", "2", {"gate": None}, False),
        ):
            with self.subTest(recorder=recorder, digit=digit):
                commit = self.release(digit, label="9" * 40, recorder=recorder)
                self.evidence(self.builds[commit], **evidence)
                self.assertEqual(self.accepts(GITHUB_SHA=commit), accepted)

    def test_release_recorder_updates_each_component_block(self) -> None:
        jobs = yaml.safe_load((WORKFLOWS / "release-oci.yml").read_text(encoding="utf-8"))["jobs"]
        run = next(s["run"] for s in jobs["record"]["steps"] if "prod.yaml" in s.get("name", ""))
        script = run.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        releases = self.repo / "deploy" / "releases"
        for name in ("prod.yaml", "sources.yaml"):
            shutil.copy(ROOT / "deploy" / "releases" / name, releases / name)
        image = "ghcr.io/o/x@sha256:" + "7" * 64
        subprocess.run([sys.executable, "-c", script], cwd=self.repo, check=True, timeout=30,
                       env={"PATH": os.environ["PATH"], "API_IMAGE": image, "ML_IMAGE": image, "FE_IMAGE": image})
        manifest = yaml.safe_load((releases / "prod.yaml").read_text(encoding="utf-8"))["components"]
        pins = yaml.safe_load((releases / "sources.yaml").read_text(encoding="utf-8"))["components"]
        for component, key in (("api", "api"), ("ml_batch", "ml"), ("frontend", "fe")):
            self.assertEqual(manifest[component]["source_commit"], pins[key]["ref"], component)

    def test_gated_release_call_passes_its_digests(self) -> None:
        image = f"ghcr.io/o/x@sha256:{'e' * 64}"
        rc, output = self.resolve(API_IMAGE=image, FE_IMAGE=image, ML_IMAGE=image, SHA=self.new)
        self.assertEqual(rc, 0)
        self.assertIn(f"ml_image={image}", output)


class WorkflowGateTest(unittest.TestCase):
    def load(self, name: str) -> dict:
        return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))

    def test_weekly_ml_timer_runs_detection_only_with_the_shared_lock(self) -> None:
        cloud_init = ROOT / "infra" / "oci" / "cloud-init.yaml"
        files = yaml.safe_load(cloud_init.read_text(encoding="utf-8"))["write_files"]
        service = next(
            entry["content"] for entry in files
            if entry["path"] == "/etc/systemd/system/learnguard-ml-batch.service"
        )
        exec_start = [line for line in service.splitlines() if line.startswith("ExecStart=")]
        self.assertEqual(
            exec_start,
            ["ExecStart=/opt/learnguard/scripts/oci/run-ml.sh --mode detect-only --no-deps --wait-for-lock"],
        )
        runbook = (ROOT / "runbooks" / "ml-incident.md").read_text(encoding="utf-8")
        self.assertIn(exec_start[0], runbook)
        # Editing cloud-init must never replace the running VM.
        main_tf = (ROOT / "infra" / "oci" / "main.tf").read_text(encoding="utf-8")
        self.assertRegex(main_tf, r"ignore_changes\s*=\s*\[metadata")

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
