"""The pipeline installs and verifies the monitoring timer (cd-oci-prod.yml) and checks it weekly."""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CD = yaml.safe_load((ROOT / ".github/workflows/cd-oci-prod.yml").read_text())
CI = yaml.safe_load((ROOT / ".github/workflows/ci-platform.yml").read_text())
HEALTH_TEXT = (ROOT / ".github/workflows/monitoring-health.yml").read_text()
HEALTH = yaml.safe_load(HEALTH_TEXT)
STEP_NAME = "Install and verify the monitoring timer"
UNITS = ("learnguard-monitoring.service", "learnguard-monitoring.timer")
SHA = "a" * 40

REMOTE_STUB = r"""#!/usr/bin/env bash
while (( $# )); do
  case "$1" in
    --command-file) cp "$2" "$STUB_COMMAND"; shift 2 ;;
    *) shift ;;
  esac
done
cat "$STUB_OUTPUT"
exit "${STUB_RC:-0}"
"""

SYSTEMCTL_STUB = r"""#!/usr/bin/env bash
case "$1" in
  is-enabled) echo "${STUB_ENABLED:-enabled}" ;;
  is-active) echo "${STUB_ACTIVE:-active}" ;;
  show) echo "${STUB_NEXT:-Tue 2026-12-15 03:00:00 UTC}" ;;
esac
"""


def _steps() -> list[dict]:
    return CD["jobs"]["deploy"]["steps"]


def _monitoring_step() -> dict:
    return next(step for step in _steps() if step.get("name", "").startswith(STEP_NAME))


class CdStepTests(unittest.TestCase):
    def test_step_runs_after_deploy_and_health_check(self) -> None:
        names = [step.get("name", "") for step in _steps()]
        index = next(i for i, name in enumerate(names) if name.startswith(STEP_NAME))
        self.assertGreater(index, names.index("Deploy through OCI Run Command"))
        self.assertGreater(index, names.index("Check public health endpoint"))
        self.assertEqual(index, len(names) - 1)

    def test_input_defaults_true_in_both_triggers(self) -> None:
        on = CD[True]
        self.assertTrue(on["workflow_call"]["inputs"]["install_monitoring"]["default"])
        self.assertTrue(on["workflow_dispatch"]["inputs"]["install_monitoring"]["default"])
        self.assertEqual(on["workflow_dispatch"]["inputs"]["install_monitoring"]["type"], "boolean")

    def test_guards_are_kept(self) -> None:
        job = CD["jobs"]["deploy"]
        step = _monitoring_step()
        self.assertEqual(job["environment"], "production")
        self.assertEqual(CD["permissions"], {"contents": "read"})
        self.assertEqual(job["permissions"], {"contents": "read", "actions": "read"})
        self.assertIn("inputs.dry_run != true", step["if"])
        self.assertIn("inputs.install_monitoring != false", step["if"])
        # Non-fatal for the deploy job only; MonitoringStaysVisibleTests checks the red job.
        self.assertIs(step["continue-on-error"], True)

    def test_uses_the_deploy_transport_and_sends_a_small_command(self) -> None:
        run = _monitoring_step()["run"]
        self.assertIn("scripts/oci/remote-run.sh", run)
        self.assertIn("verify-monitoring-timer.sh --install --sha $SHA", run)
        self.assertIn("-lt 3000", run)
        self.assertNotIn("rollback", run.replace("NOT rolled back", "").replace("not rolled back", ""))

    def _run(self, rc: int, output: str):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "scripts/oci").mkdir(parents=True)
        stub = root / "scripts/oci/remote-run.sh"
        stub.write_text(REMOTE_STUB)
        (root / "output").write_text(output)
        env = dict(
            os.environ, INSTANCE_ID="auto", SHA=SHA, GITHUB_STEP_SUMMARY=str(root / "summary"),
            STUB_COMMAND=str(root / "command"), STUB_OUTPUT=str(root / "output"), STUB_RC=str(rc),
        )
        res = subprocess.run(
            ["bash", "-c", _monitoring_step()["run"]], cwd=root, env=env, capture_output=True, text=True, check=False
        )
        read = lambda name: (root / name).read_text() if (root / name).exists() else ""
        return res, read("command"), read("summary")

    def test_success_writes_summary_and_sends_sha(self) -> None:
        res, command, summary = self._run(0, "[monitoring] OK next=Tue 2026-12-15 03:00:00 UTC\n")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn(f"--install --sha {SHA}", command)
        self.assertIn("sudo -n bash /opt/learnguard/scripts/oci/verify-monitoring-timer.sh", command)
        self.assertIn("Monitoring timer: installed and verified", summary)

    def test_failure_fails_visibly_without_claiming_rollback(self) -> None:
        res, _, summary = self._run(1, "[monitoring] FAIL: is-active learnguard-monitoring.timer = inactive\n")
        self.assertEqual(res.returncode, 1)
        self.assertIn("::error title=Monitoring timer not verified::", res.stdout)
        self.assertIn("is-active learnguard-monitoring.timer = inactive", summary)
        self.assertIn("was not rolled back", summary)

    def test_remote_error_without_marker_still_fails(self) -> None:
        res, _, summary = self._run(1, "[remote-run] ERROR: Remote command ended with FAILED\n")
        self.assertEqual(res.returncode, 1)
        self.assertIn("NOT verified", summary)

    def test_success_exit_without_ok_marker_fails(self) -> None:
        res, _, _ = self._run(0, "nothing useful\n")
        self.assertEqual(res.returncode, 1)


class VerifyScriptTests(unittest.TestCase):
    def _run(self, *args: str, make_units: bool = True, **stub_env: str):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        base, etc = root / "lg", root / "etc"
        for rel in ("scripts/cd", "scripts/oci", "deploy/oci/systemd"):
            (base / rel).mkdir(parents=True)
        etc.mkdir()
        (base / "scripts/cd/monitoring-daily.sh").write_text("#!/bin/sh\n")
        (base / "scripts/oci/install-monitoring-timer.sh").write_text("#!/bin/sh\necho installed >> \"$INSTALL_LOG\"\n")
        if make_units:
            for unit in UNITS:
                (base / "deploy/oci/systemd" / unit).write_text(f"# {unit}\n")
                (etc / unit).write_text(f"# {unit}\n")
        systemctl = root / "systemctl"
        systemctl.write_text(SYSTEMCTL_STUB)
        systemctl.chmod(systemctl.stat().st_mode | stat.S_IXUSR)
        env = dict(
            os.environ, LG_BASE=str(base), LG_SYSTEMD_DIR=str(etc), SYSTEMCTL=str(systemctl),
            INSTALL_LOG=str(root / "install.log"), **stub_env,
        )
        script = ROOT / "scripts/oci/verify-monitoring-timer.sh"
        res = subprocess.run(["bash", str(script), *args], env=env, capture_output=True, text=True, check=False)
        return res, root

    def test_ok_installs_once_and_reports_next(self) -> None:
        res, root = self._run("--install")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("[monitoring] OK next=", res.stdout)
        self.assertEqual((root / "install.log").read_text().count("installed"), 1)

    def test_without_install_flag_does_not_run_the_installer(self) -> None:
        res, root = self._run()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse((root / "install.log").exists())

    def test_each_bad_state_fails_with_a_reason(self) -> None:
        for env, reason in (
            ({"STUB_ENABLED": "disabled"}, "is-enabled"),
            ({"STUB_ACTIVE": "inactive"}, "is-active"),
            ({"STUB_NEXT": "n/a"}, "no next trigger"),
        ):
            with self.subTest(reason=reason):
                res, _ = self._run(**env)
                self.assertEqual(res.returncode, 1)
                self.assertIn("[monitoring] FAIL: ", res.stdout)
                self.assertIn(reason, res.stdout)

    def test_missing_units_and_wrong_sha_fail(self) -> None:
        res, _ = self._run(make_units=False)
        self.assertEqual(res.returncode, 1)
        self.assertIn("missing on the VM", res.stdout)
        res, _ = self._run("--sha", SHA)
        self.assertEqual(res.returncode, 1)
        self.assertIn("expected", res.stdout)

    def test_drifted_installed_unit_fails(self) -> None:
        # Same layout as _run, but the installed timer differs from the deployed one.
        res, root = self._run()
        self.assertEqual(res.returncode, 0)
        (root / "etc" / UNITS[1]).write_text("# edited by hand\n")
        env = dict(
            os.environ, LG_BASE=str(root / "lg"), LG_SYSTEMD_DIR=str(root / "etc"), SYSTEMCTL=str(root / "systemctl"),
        )
        again = subprocess.run(
            ["bash", str(ROOT / "scripts/oci/verify-monitoring-timer.sh")], env=env, capture_output=True, text=True, check=False
        )
        self.assertEqual(again.returncode, 1)
        self.assertIn("differs from the deployed copy", again.stdout)


class UnitCheckTests(unittest.TestCase):
    def _run(self, service: str, timer: str):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        unit_dir = Path(tmp.name)
        (unit_dir / UNITS[0]).write_text(service)
        (unit_dir / UNITS[1]).write_text(timer)
        return subprocess.run(
            ["bash", str(ROOT / "scripts/cd/verify-systemd-units.sh"), str(unit_dir)],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )

    GOOD_SERVICE = (
        "[Unit]\nDescription=x\n[Service]\nType=oneshot\n"
        "ExecStart=/opt/learnguard/scripts/cd/verify-systemd-units.sh\n"
    )
    GOOD_TIMER = "[Unit]\nDescription=x\n[Timer]\nOnCalendar=*-*-* 03:00:00\nPersistent=true\n[Install]\nWantedBy=timers.target\n"

    def test_accepts_a_well_formed_pair(self) -> None:
        res = self._run(self.GOOD_SERVICE, self.GOOD_TIMER)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_rejects_missing_oncalendar_and_missing_script(self) -> None:
        res = self._run(self.GOOD_SERVICE, self.GOOD_TIMER.replace("OnCalendar=*-*-* 03:00:00\n", ""))
        self.assertEqual(res.returncode, 1)
        self.assertIn("OnCalendar", res.stderr)
        res = self._run(self.GOOD_SERVICE.replace("verify-systemd-units.sh", "nope.sh"), self.GOOD_TIMER)
        self.assertEqual(res.returncode, 1)
        self.assertIn("does not exist in the repo", res.stderr)


RELEASE = yaml.safe_load((ROOT / ".github/workflows/release-oci.yml").read_text())
BUMP = yaml.safe_load((ROOT / ".github/workflows/bump-sources.yml").read_text())


class MonitoringStaysVisibleTests(unittest.TestCase):
    def test_outcome_is_an_output_of_the_called_workflow(self) -> None:
        self.assertEqual(_monitoring_step()["id"], "monitoring")
        self.assertEqual(CD["jobs"]["deploy"]["outputs"]["monitoring"], "${{ steps.monitoring.outcome }}")
        self.assertEqual(CD[True]["workflow_call"]["outputs"]["monitoring"]["value"],
                         "${{ jobs.deploy.outputs.monitoring }}")

    def test_a_separate_job_goes_red_without_a_second_approval(self) -> None:
        for job in (CD["jobs"]["monitoring-check"], RELEASE["jobs"]["monitoring"]):
            self.assertEqual(job["needs"], ["deploy"])
            self.assertIn("needs.deploy.result == 'success'", job["if"])
            self.assertIn("needs.deploy.outputs.monitoring == 'failure'", job["if"])
            self.assertIn("exit 1", job["steps"][0]["run"])
            self.assertNotIn("environment", job)
        # In the called workflow it must not run: that would fail the release's deploy call.
        self.assertIn("inputs.api_image == ''", CD["jobs"]["monitoring-check"]["if"])
        approvals = [n for n, j in CD["jobs"].items() if j.get("environment") == "production"]
        self.assertEqual(approvals, ["deploy"])

    def test_record_depends_only_on_the_application_deploy(self) -> None:
        record = RELEASE["jobs"]["record"]
        self.assertNotIn("monitoring", record["needs"])
        self.assertEqual(record["if"], "needs.deploy.result == 'success'")


class AutomaticReleaseSwitchTests(unittest.TestCase):
    def test_push_to_main_triggers_the_release(self) -> None:
        push = RELEASE[True]["push"]
        self.assertEqual(push["branches"], ["main"])
        # Everything run-deploy.sh syncs to the VM starts a release; the recorded manifest does not.
        for path in ("deploy/**", "scripts/**", "airflow/**", "!deploy/releases/prod.yaml"):
            self.assertIn(path, push["paths"])
        self.assertGreater(push["paths"].index("!deploy/releases/prod.yaml"), push["paths"].index("deploy/**"))
        self.assertTrue(set(push["paths"]) <= set(RELEASE[True]["pull_request"]["paths"]))

    def test_automatic_deploy_is_fail_safe(self) -> None:
        condition = RELEASE["jobs"]["deploy"]["if"]
        self.assertIn("(github.event_name == 'push' && vars.AUTO_DEPLOY_PROD == 'true')", condition)
        self.assertIn("inputs.deploy == true && github.ref == 'refs/heads/main'", condition)
        notice = RELEASE["jobs"]["auto-deploy-off"]
        self.assertEqual(notice["if"], "github.event_name == 'push' && vars.AUTO_DEPLOY_PROD != 'true'")
        self.assertIn("AUTO_DEPLOY_PROD=true", notice["steps"][0]["run"])
        self.assertIn("::notice", notice["steps"][0]["run"])

    def test_bump_auto_merge_is_opt_in_and_honours_the_deploy_switch(self) -> None:
        step = next(s for s in BUMP["jobs"]["bump"]["steps"] if "auto-merge" in s.get("name", ""))
        self.assertIn("vars.AUTO_MERGE_BUMPS == 'true'", step["if"])
        self.assertEqual(step["env"]["AUTO_DEPLOY"], "${{ vars.AUTO_DEPLOY_PROD == 'true' }}")
        self.assertIn('-f "deploy=${AUTO_DEPLOY}"', step["run"])
        self.assertNotIn("deploy=true", step["run"])


class CiAndHealthWorkflowTests(unittest.TestCase):
    def test_ci_lint_job_checks_monitoring_files(self) -> None:
        steps = CI["jobs"]["lint-and-validate"]["steps"]
        run = next(s["run"] for s in steps if s.get("name", "").startswith("Monitoring scripts and systemd units"))
        for needle in (
            "scripts/oci/install-monitoring-timer.sh", "scripts/oci/verify-monitoring-timer.sh",
            "scripts/cd/monitoring-daily.sh", "bash -n", "shellcheck", "verify-systemd-units.sh deploy/oci/systemd",
        ):
            self.assertIn(needle, run)

    def test_ci_pytest_invocation_covers_tests_dir(self) -> None:
        text = (ROOT / ".github/workflows/ci-platform.yml").read_text()
        self.assertIn("pytest -v tests/ --ignore=tests/airflow", text)

    def test_health_workflow_is_read_only_and_secretless(self) -> None:
        self.assertEqual(HEALTH["permissions"], {"contents": "read"})
        job = HEALTH["jobs"]["check"]
        self.assertNotIn("environment", job)
        self.assertNotIn("secrets.", HEALTH_TEXT)
        self.assertNotIn("actions/checkout", HEALTH_TEXT)
        on = HEALTH[True]
        self.assertIn("schedule", on)
        self.assertIn("workflow_dispatch", on)
        self.assertEqual(len(on["schedule"]), 1)

    def test_health_workflow_is_a_noop_without_prod_base_url(self) -> None:
        steps = HEALTH["jobs"]["check"]["steps"]
        skip, check = steps[0], steps[1]
        self.assertEqual(skip["if"], "env.PROD_BASE_URL == ''")
        self.assertIn("::notice", skip["run"])
        self.assertEqual(check["if"], "env.PROD_BASE_URL != ''")
        self.assertIn("MAX_AGE_HOURS = 36", check["run"])
        self.assertEqual(HEALTH["jobs"]["check"]["env"]["PROD_BASE_URL"], "${{ vars.PROD_BASE_URL }}")


if __name__ == "__main__":
    unittest.main()
