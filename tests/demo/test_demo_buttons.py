"""Stub-based tests for the one-button demo commands (prepare, llm-window, api-outage, restore)."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
import unittest

try:
    from tests.demo import test_demo_sh as base
except ImportError:  # `unittest discover -s tests/demo` puts only this directory on sys.path
    import test_demo_sh as base

DEMO_SCRIPT = base.DEMO_SCRIPT
_write_executable = base._write_executable

# Stands in for the child processes of 'prepare' and 'restore'.
CHILD_STUB = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_CHILD_LOG"
key="$1"; [[ "$1" != run ]] || key="$2"
if [[ " ${STUB_CHILD_FAIL:-} " == *" $key "* ]]; then
  echo "  champion  expected=a  observed=b  MISMATCH"; exit 1
fi
case "$1" in
  journey-prep)
    printf '  %-18s %s | %s\n    URL: %s\n' high_risk_scored DDD/2014B/aaaa1111bbbb2222 "status=scored" \
      https://demo.example.invalid/predictions/DDD/2014B/aaaa1111bbbb2222
    ;;
  health) printf '  /api/health   HTTP 200 (db=reachable)\nOverall: HEALTHY\n' ;;
  run) [[ " ${STUB_CHILD_BUSY:-} " != *" $2 "* ]] || exit 75 ;;
esac
exit 0
"""


class _Base(unittest.TestCase):
    setUp_stubs = base.DemoShStubTests.setUp
    _set_container = base.DemoShStubTests._set_container
    _run_demo = base.DemoShStubTests._run_demo

    def setUp(self) -> None:
        self.setUp_stubs()
        self.override = self.live_dir / "docker-compose.demo-llm-fail.yml"
        self.child_log = self.root / "child.log"
        self.child_log.write_text("", encoding="utf-8")
        self.child_stub = self.root / "child.sh"
        _write_executable(self.child_stub, CHILD_STUB)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _stubbed(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return self._run_demo(
            *args,
            extra_env={
                "LG_DEMO_SELF": str(self.child_stub),
                "STUB_CHILD_LOG": str(self.child_log),
                "LG_BUSY_WAIT": "0",
                "LG_READY_POLL": "0",
                **env,
            },
        )

    def _calls(self) -> list[str]:
        return self.child_log.read_text(encoding="utf-8").splitlines()

    def _docker_calls(self) -> str:
        return self.docker_log.read_text(encoding="utf-8")

    def _interrupt(self, args: list[str], ready, **extra: str) -> str:
        env = os.environ.copy()
        env.update(
            PATH=f"{self.bin_dir}:{env['PATH']}",
            LG_BASE=str(self.lg_base),
            LG_LOG_DIR=str(self.log_dir),
            LG_HEALTH_TIMEOUT="3",
            STUB_DOCKER_LOG=str(self.docker_log),
            STUB_CURL_LOG=str(self.curl_log),
            STUB_SUDO_LOG=str(self.sudo_log),
            STUB_STATE_DIR=str(self.state_dir),
            **extra,
        )
        proc = subprocess.Popen(
            ["bash", str(DEMO_SCRIPT), *args], env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )
        try:
            deadline = time.time() + 20
            while not ready():
                self.assertLess(time.time(), deadline, "fault never became active")
                threading.Event().wait(0.1)
            os.killpg(proc.pid, signal.SIGTERM)
            out, _ = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
        self.assertNotEqual(proc.returncode, 0)
        return out


class PrepareTests(_Base):
    CASES = ("baseline", "late-labels", "bad-feed", "gate-rejection", "rollback")

    def test_all_pass_report_is_short_and_has_no_credentials(self) -> None:
        res = self._stubbed("prepare")
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        self.assertEqual(
            self._calls(),
            ["init-db", "up", "doctor", "journey-prep", *[f"run {c}" for c in self.CASES]],
        )
        self.assertIn("V PREPARE PASS", res.stdout)
        self.assertIn("B https://demo.example.invalid", res.stdout)
        self.assertIn("S high_risk_scored /predictions/DDD/2014B/aaaa1111bbbb2222", res.stdout)
        self.assertLess(len(res.stdout.encode()), 1000)
        self.assertNotIn(self.advisor_password, res.stdout)

    def test_a_failed_case_still_reports_all_and_exits_non_zero(self) -> None:
        res = self._stubbed("prepare", STUB_CHILD_FAIL="late-labels")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("R late-labels FAIL", res.stdout)
        self.assertIn("MISMATCH", res.stdout)
        for case in ("baseline", "bad-feed", "gate-rejection", "rollback"):
            self.assertIn(f"R {case} PASS", res.stdout)

    def test_everything_failing_stays_within_the_output_limit(self) -> None:
        res = self._stubbed(
            "prepare", STUB_CHILD_FAIL="init-db up doctor journey-prep " + " ".join(self.CASES),
            LG_READY_TIMEOUT="0",
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertLess(len(res.stdout.encode()), 1024)
        self.assertEqual(res.stdout.count(" FAIL\n"), 9, msg=res.stdout)

    def test_busy_case_is_retried_a_bounded_number_of_times(self) -> None:
        res = self._stubbed("prepare", STUB_CHILD_BUSY="baseline")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._calls().count("run baseline"), 21)
        self.assertIn("R rollback PASS", res.stdout)

    def test_exhausted_budget_skips_but_reports(self) -> None:
        res = self._stubbed("prepare", LG_PREPARE_BUDGET="0", LG_READY_TIMEOUT="0")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("R rollback SKIP", res.stdout)


class LlmWindowTests(_Base):
    def test_minutes_are_bounded(self) -> None:
        for bad in ("0", "11", "1.5", "x"):
            self.assertNotEqual(self._run_demo("llm-window", bad).returncode, 0)
        self.assertFalse(self.override.exists())

    def test_window_enables_then_reverts(self) -> None:
        res = self._run_demo("llm-window", "10", extra_env={"LG_MINUTE_SECONDS": "0"})
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        self.assertIn("LLM FAULT WINDOW PASS", res.stdout)
        self.assertFalse(self.override.exists())

    def test_failed_enable_is_reverted(self) -> None:
        _write_executable(
            self.bin_dir / "docker",
            (self.bin_dir / "docker").read_text().replace(
                "  compose)\n", '  compose)\n    [[ "$*" != *demo-llm-fail.yml* ]] || exit 1\n', 1
            ),
        )
        res = self._run_demo("llm-window", "1", extra_env={"LG_MINUTE_SECONDS": "0"})
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("could not be enabled", res.stdout)
        self.assertIn("reverted after an error", res.stdout)
        self.assertFalse(self.override.exists())

    def test_interruption_reverts(self) -> None:
        out = self._interrupt(
            ["llm-window", "1"],
            lambda: "--force-recreate" in self._docker_calls(),
        )
        self.assertIn("reverted after an error or interruption", out)
        self.assertFalse(self.override.exists())


class ApiOutageTests(_Base):
    def test_requires_yes(self) -> None:
        self.assertNotEqual(self._run_demo("api-outage").returncode, 0)
        self.assertEqual(self._docker_calls(), "")

    def test_records_health_and_recovers(self) -> None:
        res = self._run_demo("api-outage", "--yes", extra_env={"LG_OUTAGE_HOLD": "0"})
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        for line in ("H before HEALTHY", "H during DEGRADED", "H after HEALTHY"):
            self.assertIn(line, res.stdout)
        self.assertIn("docker start lg-api", self._docker_calls())

    def test_refuses_when_already_degraded(self) -> None:
        res = self._run_demo("api-outage", "--yes", extra_env={"STUB_HEALTHZ_CODE": "500"})
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn("docker stop", self._docker_calls())

    def test_interruption_recovers(self) -> None:
        status = self.state_dir / "lg-api.status"
        out = self._interrupt(
            ["api-outage", "--yes"],
            lambda: "docker inspect" in self._docker_calls().partition("docker stop lg-api")[2],
            LG_OUTAGE_HOLD="60",
        )
        self.assertIn("API recovered after an error or interruption", out)
        self.assertEqual(status.read_text().strip(), "running")


class RestoreTests(_Base):
    def test_restore_runs_every_step_and_never_the_destructive_reset(self) -> None:
        res = self._stubbed("restore", STUB_CHILD_FAIL="llm-fail")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._calls(), ["llm-fail off", "recover", "health", "doctor"])
        self.assertIn("R llm-fail-off FAIL", res.stdout)
        self.assertIn("R doctor PASS", res.stdout)

    def test_real_children_run_under_the_parent_lock(self) -> None:
        res = self._run_demo("restore")
        self.assertIn("R llm-fail-off PASS", res.stdout, msg=res.stdout + res.stderr)
        self.assertIn("R recover PASS", res.stdout)
        self.assertIn("R health PASS", res.stdout)
        self.assertNotIn("Another demo command", res.stdout)

    def test_restore_pass(self) -> None:
        res = self._stubbed("restore")
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        self.assertIn("V RESET PASS", res.stdout)


if __name__ == "__main__":
    unittest.main()
