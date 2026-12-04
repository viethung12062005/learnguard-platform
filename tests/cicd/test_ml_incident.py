"""Stub-based tests for scripts/oci/ml-incident-vm.sh and ml-incident.yml.

No Docker daemon, OCI or GitHub access: stubs record every invocation.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "oci" / "ml-incident-vm.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "ml-incident.yml"

DOCKER_STUB = """#!/usr/bin/env bash
printf 'docker %s\\n' "$*" >> "$STUB_LOG"
if [[ "$1" == exec ]]; then cat "$STUB_ALERTS"; exit 0; fi
if [[ "$*" == *"--mode rollback"* ]]; then
  printf '{"current_release":{"release_id":"%s"}}' "${@: -1}" > "$STUB_POINTER"
fi
"""

PG_STATE_STUB = """#!/usr/bin/env bash
printf 'docker %s\\n' "$*" >> "$STUB_LOG"
[[ "$1" != inspect ]] || echo "$STUB_PG"
"""

RUN_ML_STUB = """#!/usr/bin/env bash
printf 'run-ml %s\\n' "$*" >> "$STUB_LOG"
if [[ "$*" == *"--mode rollback"* ]]; then
  while [[ $# -gt 0 ]]; do [[ "$1" != --target-release-id ]] || target="$2"; shift; done
  printf '{"current_release":{"release_id":"%s"}}' "$target" > "$STUB_POINTER"
  exit 0
fi
# ML lock busy or a failed pre-check: run-ml.sh exits before the worker and writes no report.
[[ -z "${STUB_ML_BUSY:-}" ]] || exit 75
champion() { sed 's/.*"release_id": *"\\([^"]*\\)".*/\\1/' "$STUB_POINTER"; }
report="" id=""
while [[ $# -gt 0 ]]; do
  [[ "$1" != --champion-report ]] || report="$2"
  [[ "$1" != --run-id ]] || id="$2"
  shift
done
id="${id:-new-run}"
before="$(champion)"
new="${STUB_NEW_CHAMPION:-}"
[[ "$new" != own ]] || new="release-$id"
[[ -z "$report" ]] || printf '{"run":"%s","before":"%s"}' "$id" "$before" > "$report"
[[ -z "$new" ]] || printf '{"current_release":{"release_id":"%s"}}' "$new" > "$STUB_POINTER"
[[ -z "$report" || -n "${STUB_NO_REPORT:-}" ]] ||
  printf '{"run":"%s","before":"%s","after":"%s"}' "$id" "$before" "${STUB_AFTER:-$(champion)}" > "$report"
artifacts="$(dirname "$(dirname "$STUB_LAST_RUN")")"
outcome="${STUB_OUTCOME:-retrained}"
if [[ "$outcome" == retrained || "$outcome" == rejected ]]; then
  mkdir -p "$artifacts/evaluations/$id"
  for gate in data ml behavioral; do echo '{"status":"pass"}' > "$artifacts/evaluations/$id/eval_$gate.json"; done
fi
publish() {
  printf '{"run_id":"%s","outcome":"%s"}\n' "$1" "$2" > "$STUB_LAST_RUN"
  cat "$STUB_LAST_RUN" >> "$(dirname "$STUB_LAST_RUN")/history.jsonl"
}
publish "$id" "$outcome"
# The weekly timer publishes its own run as soon as the ML lock is free.
[[ -z "${STUB_TIMER_RUN:-}" ]] || publish weekly-run detect_only
# Interrupt the incident script before it can update its checkpoint.
[[ -z "${STUB_KILL_CALLER:-}" ]] || kill -KILL "$PPID"
exit "${STUB_ML_RC:-0}"
"""

DEMO_STUB = """#!/usr/bin/env bash
printf 'demo %s\\n' "$*" >> "$STUB_LOG"
[[ "$1" != health ]] || echo "Overall: ${STUB_HEALTH:-HEALTHY}"
"""

REMOTE_STUB = """#!/usr/bin/env bash
while [[ $# -gt 0 ]]; do
  [[ "$1" != --command-file ]] || cp "$2" "$STUB_COMMAND"
  shift
done
echo "----- remote output (last 0 lines; exit-code=${STUB_RC:-0}) -----"
echo '{"ok":false,"rollback_needed":true}'
echo "----- end of remote output -----"
exit "${STUB_RC:-0}"
"""


def executable(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.base = self.tmp / "base"
        self.compose = self.base / "deploy" / "digitalocean"
        self.data = self.base / "data"
        self.compose.mkdir(parents=True)
        (self.compose / ".env").write_text("ENABLE_MLOPS=true\n", encoding="utf-8")
        (self.tmp / "state").mkdir()
        (self.tmp / "bin").mkdir()
        executable(self.tmp / "bin" / "docker", DOCKER_STUB)
        self.artifacts = self.data / "artifacts"
        self.pointer = self.artifacts / "model-releases" / "active_release.json"
        self.last_run = self.artifacts / "pipeline-runs" / "last_run.json"
        self.write(self.pointer, {"current_release": {"release_id": "release-old"}})
        self.write(self.last_run, {"run_id": "old-run", "outcome": "skipped"})
        self.env = {
            "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}",
            "LG_BASE": str(self.base),
            "LG_LOG_DIR": str(self.tmp / "log"),
            "LG_STATE_DIR": str(self.tmp / "state"),
            "LG_RUN_ML_SH": str(executable(self.tmp / "run-ml.sh", RUN_ML_STUB)),
            "LG_DEMO_SH": str(executable(self.tmp / "demo.sh", DEMO_STUB)),
            "LG_REMOTE_RUN": str(executable(self.tmp / "remote-run.sh", REMOTE_STUB)),
            "STUB_LOG": str(self.tmp / "calls.log"),
            "STUB_POINTER": str(self.pointer),
            "STUB_LAST_RUN": str(self.last_run),
            "STUB_COMMAND": str(self.tmp / "command.sh"),
        }

    def write(self, path: Path, data: object) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def run_script(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPT), *args], env={**self.env, **env},
            capture_output=True, text=True, timeout=30, check=False,
        )

    def ok_json(self, *args: str, **env: str):
        result = self.run_script(*args, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(len(result.stdout), 1024, "Run Command keeps only about 1 KB")
        return json.loads(result.stdout)

    def calls(self) -> str:
        log = self.tmp / "calls.log"
        return log.read_text(encoding="utf-8") if log.exists() else ""

    def drift(self, labels: bool, decision: str = "DRIFT_RETRAIN_RECOMMENDED") -> None:
        self.write(
            self.artifacts / "drift-reports" / "old-run" / "drift_report.json",
            {"decision": decision, "ground_truth_available": labels, "max_psi": 0.3,
             "psi_by_feature": {f"feature_number_{i}": i / 100 for i in range(20)}},
        )


class UnattendedMonitorTest(Base):
    def test_unattended_monitor_never_starts_services(self) -> None:
        run_ml = SCRIPT.parent / "run-ml.sh"
        oulad = self.data / "oulad"
        oulad.mkdir(parents=True)
        for name in ("assessments", "courses", "studentAssessment", "studentInfo", "studentRegistration",
                     "studentVle", "vle"):
            (oulad / f"{name}.csv").write_text("x\n", encoding="utf-8")
        executable(self.tmp / "bin" / "docker", PG_STATE_STUB)
        self.drift(labels=False)
        for state, healthy in (("exited/unhealthy", False), ("running/starting", False), ("running/healthy", True)):
            with self.subTest(state=state):
                (self.tmp / "calls.log").unlink(missing_ok=True)
                result = self.run_script("remediate", "data_drift", "prod", "old-run",
                                         LG_RUN_ML_SH=str(run_ml), STUB_PG=state)
                report = json.loads(result.stdout)
                self.assertNotRegex(self.calls(), r" (up|start|restart|create)( |$)")
                if healthy:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("run --rm --no-deps ml-worker --mode detect-only", self.calls())
                else:
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn(f"postgres is {state}", report["error"])
                    self.assertNotIn("ml-worker", self.calls())

    def test_rollback_requires_approval_and_no_deps_preserves_services(self) -> None:
        run_ml = SCRIPT.parent / "run-ml.sh"
        executable(self.tmp / "bin" / "docker", PG_STATE_STUB)
        env = {**self.env, "STUB_PG": "running/healthy"}
        def run(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["bash", str(run_ml), *args], env=env, capture_output=True,
                                  text=True, timeout=30, check=False)
        refused = run("--mode", "rollback", "--no-deps")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("approved", refused.stderr)
        result = run("--mode", "rollback", "--no-deps", "--approved")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("run --rm --no-deps ml-worker --mode rollback", self.calls())
        self.assertNotRegex(self.calls(), r" (up|start|restart|create)( |$)")


class PayloadAllowlistTest(Base):
    GOOD: ClassVar[dict[str, str]] = {"PAYLOAD_KIND": "data_drift", "PAYLOAD_SCOPE": "prod", "GITHUB_RUN_ID": "42"}

    def triage(self, **override: str) -> tuple[int, str]:
        out = self.tmp / "output"
        out.write_text("", encoding="utf-8")
        result = self.run_script("triage", GITHUB_OUTPUT=str(out), **{**self.GOOD, **override})
        return result.returncode, out.read_text(encoding="utf-8")

    def test_defaults(self) -> None:
        code, out = self.triage()
        self.assertEqual(code, 0)
        for line in ("kind=data_drift", "scope=prod", "status=firing", "run_id=gh-42",
                     "alertname=LearnGuardDataDrift"):
            self.assertIn(line, out)

    def test_run_ids_from_the_alert_relay(self) -> None:
        code, out = self.triage(PAYLOAD_KIND="service_down", PAYLOAD_RUN_ID="none")
        self.assertEqual(code, 0)
        self.assertIn("run_id=gh-42", out)
        code, out = self.triage(PAYLOAD_RUN_ID="weekly.2026-12-04")
        self.assertEqual(code, 0)
        self.assertIn("run_id=weekly.2026-12-04", out)

    def test_rejects_values_outside_the_allowlist(self) -> None:
        marker = self.tmp / "pwned"
        for key, value in (
            ("PAYLOAD_KIND", "data_drift;id"), ("PAYLOAD_SCOPE", "staging"),
            ("PAYLOAD_SEVERITY", "page"), ("PAYLOAD_STATUS", "open"),
            ("PAYLOAD_RUN_ID", f"$(touch {marker})"), ("PAYLOAD_RUN_ID", "a\nscope=demo"),
            ("PAYLOAD_RUN_ID", "x" * 129), ("PAYLOAD_RUN_ID", "../etc"), ("PAYLOAD_FINGERPRINT", "a'b"),
            ("PAYLOAD_ALERTNAME", "LearnGuardServiceDown"),
        ):
            with self.subTest(key=key, value=value):
                code, out = self.triage(**{key: value})
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
        self.assertFalse(marker.exists())

    def test_command_text_is_small_and_rejects_injection(self) -> None:
        good = self.run_script("command", "record", "service_down", "prod", "r1", "123", "success", "9")
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertLess(len(good.stdout.encode()), 3072)
        self.assertIn("ml-incident-vm.sh record service_down prod r1 123 success 9'", good.stdout)
        for args in (
            ("diagnose", "data_drift", "prod", "x';id;'"),
            ("remediate", "data_drift", "prod", "r1", "--force"),
            ("record", "data_drift", "prod", "r1", "1;id", "success", "1"),
            ("shell", "id"),
        ):
            with self.subTest(args=args):
                self.assertEqual(self.run_script("command", *args).returncode, 2)

    def test_replay_allows_only_known_scenarios(self) -> None:
        self.assertEqual(self.run_script("replay", "gradual_covariate_drift", "demo-gh-1-1").returncode, 0)
        command = (self.tmp / "command.sh").read_text(encoding="utf-8")
        self.assertIn("demo.sh scenario gradual_covariate_drift --run-id demo-gh-1-1'", command)
        self.assertEqual(self.run_script("replay", "x;id", "r1").returncode, 2)
        self.assertEqual(self.run_script("replay", "baseline_no_drift", "all").returncode, 2)


class RunnerHelperTest(Base):
    def test_remote_keeps_the_result_and_exit_code_of_a_failed_command(self) -> None:
        out = self.tmp / "verify.json"
        result = self.run_script("remote", str(out), "60", "verify", "data_drift", "prod", "r1", STUB_RC="1")
        self.assertEqual(result.returncode, 1)
        self.assertTrue(json.loads(out.read_text(encoding="utf-8"))["rollback_needed"])

    def test_dedup_skips_active_and_recent_runs(self) -> None:
        now = datetime.now(UTC)
        stamp = "%Y-%m-%dT%H:%M:%SZ"
        old = (now - timedelta(days=2)).strftime(stamp)
        firing = self.write(self.tmp / "firing.json", [
            {"kind": "data_drift", "scope": "prod"}, {"kind": "service_down", "scope": "prod"},
            {"kind": "llm_degraded", "scope": "demo"}, {"kind": "gate_rejected", "scope": "demo"},
            {"kind": "bogus", "scope": "prod"},
        ])
        runs = self.write(self.tmp / "runs.json", [
            {"displayTitle": "incident firing data_drift/prod fp=a", "status": "waiting", "createdAt": old},
            {"displayTitle": "incident firing service_down/prod fp=b", "status": "completed",
             "createdAt": now.strftime(stamp)},
            {"displayTitle": "incident firing llm_degraded/demo fp=c", "status": "completed", "createdAt": old},
            {"displayTitle": "incident resolved gate_rejected/demo fp=d", "status": "completed",
             "createdAt": now.strftime(stamp)},
        ])
        kinds = [a["kind"] for a in self.ok_json("dedup", str(firing), str(runs))]
        self.assertEqual(sorted(kinds), ["gate_rejected", "llm_degraded"])

    def test_summary_renders_tables(self) -> None:
        report = self.write(self.tmp / "d.json", {"plan": "monitor", "psi": {"clicks": 0.3},
                                                  "gates": {"ml": "fail"}})
        out = self.run_script("summary", "Diagnosis", str(report)).stdout
        for text in ("| plan | monitor |", "| clicks | 0.3 |", "| ml | fail |"):
            self.assertIn(text, out)


class VmActionTest(Base):
    def test_firing_filters_and_bounds_alerts(self) -> None:
        alerts = [{"labels": {"incident_kind": "data_drift", "scope": "prod", "severity": "critical",
                              "alertname": "LearnGuardDataDrift"}, "fingerprint": "abc123"},
                  {"labels": {"incident_kind": "x;id", "scope": "prod"}},
                  {"labels": {"alertname": "LGContainerDown"}}]
        path = self.write(self.tmp / "alerts.json", alerts)
        result = self.ok_json("firing", STUB_ALERTS=str(path))
        self.assertEqual([(a["kind"], a["fingerprint"]) for a in result], [("data_drift", "abc123")])

    def test_data_drift_retrains_only_with_labels(self) -> None:
        for labels, scope, plan, gated in ((True, "prod", "retrain", True), (False, "prod", "monitor", False),
                                           (True, "demo", "hold", False)):
            with self.subTest(labels=labels, scope=scope):
                self.drift(labels)
                result = self.ok_json("diagnose", "data_drift", scope, "r1")
                self.assertEqual((result["plan"], result["gated"]), (plan, gated))

    def test_monitor_keeps_champion_with_detect_only(self) -> None:
        self.drift(False)
        result = self.ok_json("remediate", "data_drift", "prod", "r1", STUB_OUTCOME="detect_only")
        self.assertEqual(result["action"], "monitor")
        self.assertIn("run-ml --mode detect-only --no-deps", self.calls())

    def test_prod_change_needs_approval(self) -> None:
        self.drift(True)
        result = self.run_script("remediate", "data_drift", "prod", "r1")
        self.assertEqual(result.returncode, 3)
        self.assertNotIn("run-ml", self.calls())
        result = self.run_script("remediate", "service_down", "prod", "r2")
        self.assertEqual(result.returncode, 3)
        self.assertNotIn("recover", self.calls())

    def test_llm_degraded_is_diagnosis_only_unless_override_and_approval(self) -> None:
        result = self.ok_json("diagnose", "llm_degraded", "prod", "gh-1")
        self.assertEqual((result["plan"], result["mutating"]), ("hold", False))
        (self.compose / "docker-compose.demo-llm-fail.yml").write_text("services: {}\n", encoding="utf-8")
        for scope in ("prod", "demo"):
            with self.subTest(scope=scope):
                self.assertTrue(self.ok_json("diagnose", "llm_degraded", scope, "gh-1")["gated"])
                self.assertEqual(self.run_script("remediate", "llm_degraded", scope, "gh-1").returncode, 3)
        self.assertNotIn("llm-fail", self.calls())
        self.ok_json("remediate", "llm_degraded", "prod", "gh-1", "--approved")
        self.assertIn("demo llm-fail off", self.calls())

    def test_quarantine_note_uses_the_alert_run_id(self) -> None:
        for name in ("sim-1", "sim-2"):
            self.write(self.artifacts / "data-quality" / f"{name}.json",
                       {"status": "quarantined", "errors": [f"bad {name}"]})
        result = self.ok_json("diagnose", "data_quarantine", "prod", "sim-1")
        self.assertIn("bad sim-1", result["note"])

    def test_service_down_reuses_demo_subcommands(self) -> None:
        self.ok_json("remediate", "service_down", "prod", "r1", "--approved")
        self.ok_json("remediate", "service_down", "demo", "r2")
        self.assertIn("demo recover", self.calls())
        self.assertIn("demo up", self.calls())

    def test_rejected_challenger_is_not_a_failure(self) -> None:
        self.drift(True)
        result = self.ok_json("remediate", "data_drift", "prod", "r1", "--approved",
                              STUB_ML_RC="1", STUB_OUTCOME="rejected")
        self.assertEqual(result["result"], "rejected")

    def test_failed_verify_after_promotion_rolls_back(self) -> None:
        self.drift(True)
        self.ok_json("remediate", "data_drift", "prod", "r1", "--approved", STUB_NEW_CHAMPION="release-new")
        result = self.run_script("verify", "data_drift", "prod", "r1", STUB_HEALTH="DEGRADED")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(json.loads(result.stdout)["rollback_needed"])
        self.assertEqual(self.run_script("rollback", "data_drift", "prod", "r1").returncode, 3)
        rolled = self.ok_json("rollback", "data_drift", "prod", "r1", "--approved")
        self.assertEqual((rolled["result"], rolled["champion"]), ("rolled_back", "release-old"))
        self.assertIn("run-ml --mode rollback --approved --target-release-id release-old", self.calls())

    def test_retry_preserves_first_champion_after_failed_promotion(self) -> None:
        self.drift(True)
        first = self.run_script("remediate", "data_drift", "prod", "r1", "--approved",
                                STUB_NEW_CHAMPION="release-new", STUB_ML_RC="1")
        self.assertEqual(first.returncode, 1)
        retried = self.ok_json("remediate", "data_drift", "prod", "r1", "--approved")
        self.assertEqual(retried["champion_before"], "release-old")
        rolled = self.ok_json("rollback", "data_drift", "prod", "r1", "--approved")
        self.assertEqual(rolled["champion"], "release-old")

    def test_retry_with_a_new_plan_records_that_action_and_keeps_the_first_champion(self) -> None:
        self.drift(False)
        self.ok_json("remediate", "data_drift", "prod", "r1", STUB_OUTCOME="detect_only")
        self.drift(True)
        retried = self.ok_json("remediate", "data_drift", "prod", "r1", "--approved",
                               STUB_NEW_CHAMPION="release-new")
        self.assertEqual((retried["action"], retried["champion_before"]), ("retrain", "release-old"))
        result = self.run_script("verify", "data_drift", "prod", "r1", STUB_HEALTH="DEGRADED")
        self.assertTrue(json.loads(result.stdout)["rollback_needed"], result.stdout)
        # A later non-retrain retry must not hide the champion change made by the retrain.
        self.drift(False)
        self.ok_json("remediate", "data_drift", "prod", "r1", STUB_OUTCOME="detect_only")
        state = self.data / "incidents" / "state" / "data_drift-prod-r1.json"
        checkpoint = json.loads(state.read_text())
        self.assertRegex(checkpoint["pipeline_run"], r"^incident-")
        self.assertEqual(checkpoint, {"action": "monitor", "champion_before": "release-old",
                                      "champion_produced": "release-new", "retrained": True, "unattributed": False,
                                      "pipeline_run": checkpoint["pipeline_run"],
                                      "produced_run": checkpoint["pipeline_run"], "pending_run": ""})
        result = self.run_script("verify", "data_drift", "prod", "r1", STUB_HEALTH="DEGRADED")
        self.assertTrue(json.loads(result.stdout)["rollback_needed"], result.stdout)
        rolled = self.ok_json("rollback", "data_drift", "prod", "r1", "--approved")
        self.assertEqual((rolled["result"], rolled["champion"]), ("rolled_back", "release-old"))

    def test_old_incident_rollback_keeps_a_newer_champion(self) -> None:
        self.drift(True)
        self.ok_json("remediate", "data_drift", "prod", "r1", "--approved", STUB_NEW_CHAMPION="release-b")
        self.write(self.pointer, {"current_release": {"release_id": "release-c"}})
        verified = self.run_script("verify", "data_drift", "prod", "r1", STUB_HEALTH="DEGRADED")
        self.assertFalse(json.loads(verified.stdout)["rollback_needed"], verified.stdout)
        result = self.run_script("rollback", "data_drift", "prod", "r1", "--approved")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)["result"], "superseded")
        self.assertEqual(json.loads(self.pointer.read_text())["current_release"]["release_id"], "release-c")
        self.assertNotIn("--mode rollback", self.calls())

    def test_retry_promotion_over_a_newer_champion_restores_that_champion(self) -> None:
        self.drift(True)
        self.ok_json("remediate", "data_drift", "prod", "r1", "--approved", STUB_NEW_CHAMPION="release-b")
        self.write(self.pointer, {"current_release": {"release_id": "release-c"}})
        self.ok_json("remediate", "data_drift", "prod", "r1", "--approved", STUB_NEW_CHAMPION="release-d")
        rolled = self.ok_json("rollback", "data_drift", "prod", "r1", "--approved")
        self.assertEqual((rolled["result"], rolled["champion"]), ("rolled_back", "release-c"))
        self.assertIn("--target-release-id release-c --expected-champion release-d", self.calls())

    def test_unattributed_champion_change_is_not_rolled_back(self) -> None:
        self.drift(True)
        self.ok_json("remediate", "data_drift", "prod", "r1", "--approved",
                     STUB_NEW_CHAMPION="release-new", STUB_NO_REPORT="1")
        result = self.run_script("rollback", "data_drift", "prod", "r1", "--approved")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)["result"], "unattributed")
        self.assertNotIn("--mode rollback", self.calls())

    def remediate(self, **env: str) -> subprocess.CompletedProcess[str]:
        return self.run_script("remediate", "data_drift", "prod", "r1", "--approved", **env)

    def verify(self, **env: str) -> dict:
        return json.loads(self.run_script("verify", "data_drift", "prod", "r1", **env).stdout)

    def rollback_restores(self, target: str) -> None:
        rolled = self.ok_json("rollback", "data_drift", "prod", "r1", "--approved")
        self.assertEqual((rolled["result"], rolled["champion"]), ("rolled_back", target))

    def test_verify_ignores_pipeline_runs_published_after_remediation(self) -> None:
        self.drift(True)
        self.assertEqual(self.remediate(STUB_NEW_CHAMPION="release-new").returncode, 0)
        self.write(self.last_run, {"run_id": "weekly-run", "outcome": "detect_only"})
        result = self.verify()
        self.assertEqual((result["ok"], result["rollback_needed"]), (True, False), result)

    def test_remediation_reports_its_own_run_when_another_run_follows(self) -> None:
        self.drift(True)
        result = self.ok_json("remediate", "data_drift", "prod", "r1", "--approved",
                              STUB_ML_RC="1", STUB_OUTCOME="rejected", STUB_TIMER_RUN="1")
        self.assertEqual((result["result"], result["outcome"]), ("rejected", "rejected"))
        self.assertEqual(result["gates"], {"data": "pass", "ml": "pass", "behavioral": "pass"})

    def test_retry_without_promotion_checks_the_gates_of_the_producing_run(self) -> None:
        self.drift(True)
        self.assertEqual(self.remediate(STUB_NEW_CHAMPION="release-new").returncode, 0)
        self.assertEqual(self.remediate(STUB_OUTCOME="skipped").returncode, 0)
        result = self.verify()
        self.assertEqual((result["ok"], result["rollback_needed"]), (True, False), result)

    def test_retry_merges_the_report_left_by_an_interrupted_attempt(self) -> None:
        self.drift(True)
        self.assertEqual(self.remediate(STUB_NEW_CHAMPION="release-new", STUB_KILL_CALLER="1").returncode, -9)
        retried = self.remediate(STUB_OUTCOME="skipped")
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.rollback_restores("release-old")

    def test_retry_promotion_after_an_interrupted_attempt_keeps_the_first_champion(self) -> None:
        self.drift(True)
        self.remediate(STUB_NEW_CHAMPION="release-b", STUB_KILL_CALLER="1")
        self.assertEqual(self.remediate(STUB_NEW_CHAMPION="release-c").returncode, 0)
        self.rollback_restores("release-old")

    def test_verify_and_rollback_read_a_leftover_report_without_a_retry(self) -> None:
        self.drift(True)
        self.remediate(STUB_NEW_CHAMPION="release-new", STUB_KILL_CALLER="1")
        result = self.verify(STUB_HEALTH="DEGRADED")
        self.assertTrue(result["rollback_needed"], result)
        self.assertTrue(self.verify()["ok"])
        self.rollback_restores("release-old")

    def test_run_interrupted_before_the_final_report_is_attributed_by_its_release_id(self) -> None:
        for retry in (False, True):
            with self.subTest(retry=retry):
                self.write(self.pointer, {"current_release": {"release_id": "release-old"}})
                (self.data / "incidents" / "state" / "data_drift-prod-r1.json").unlink(missing_ok=True)
                self.drift(True)
                self.remediate(STUB_NEW_CHAMPION="own", STUB_NO_REPORT="1", STUB_KILL_CALLER="1")
                if retry:
                    self.assertEqual(self.remediate(STUB_OUTCOME="skipped").returncode, 0)
                self.rollback_restores("release-old")

    def test_attempt_that_never_started_a_run_claims_no_champion(self) -> None:
        self.drift(True)
        self.assertEqual(self.remediate(STUB_ML_BUSY="1").returncode, 1)
        self.write(self.pointer, {"current_release": {"release_id": "release-other"}})
        self.assertFalse(self.verify()["rollback_needed"])
        # After a promotion, a retry that never started keeps judging the run that did.
        self.assertEqual(self.remediate(STUB_NEW_CHAMPION="release-new").returncode, 0)
        self.assertEqual(self.remediate(STUB_ML_BUSY="1").returncode, 1)
        self.assertTrue(self.verify()["ok"])
        self.rollback_restores("release-other")

    def test_unreadable_champion_after_a_run_stays_unattributed(self) -> None:
        self.drift(True)
        self.remediate(STUB_NEW_CHAMPION="release-new", STUB_AFTER="?")
        result = self.run_script("rollback", "data_drift", "prod", "r1", "--approved")
        self.assertEqual(json.loads(result.stdout)["result"], "unattributed", result.stderr)
        self.assertNotIn("--mode rollback", self.calls())

    def test_run_ml_checks_the_expected_champion_and_reports_promotions(self) -> None:
        run_ml = SCRIPT.parent / "run-ml.sh"
        executable(self.tmp / "bin" / "docker", """#!/usr/bin/env bash
printf 'docker %s\\n' "$*" >> "$STUB_LOG"
[[ "$1" != inspect ]] || echo running/healthy
if [[ "$*" == *"--mode force-retrain"* ]]; then
  [[ ! -f "$STUB_REPORT" ]] || cp "$STUB_REPORT" "$STUB_REPORT.during"
  printf '{"current_release":{"release_id":"release-new"}}' > "$STUB_POINTER"
fi
""")
        oulad = self.data / "oulad"
        oulad.mkdir(parents=True)
        for name in ("assessments", "courses", "studentAssessment", "studentInfo", "studentRegistration",
                     "studentVle", "vle"):
            (oulad / f"{name}.csv").write_text("x\n", encoding="utf-8")

        def run(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["bash", str(run_ml), "--no-deps", *args], env=self.env,
                                  capture_output=True, text=True, timeout=30, check=False)

        refused = run("--mode", "rollback", "--approved", "--target-release-id", "release-a",
                      "--expected-champion", "release-b")
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("expected release-b", refused.stdout)
        self.assertNotIn("ml-worker", self.calls())
        accepted = run("--mode", "rollback", "--approved", "--target-release-id", "release-a",
                       "--expected-champion", "release-old")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.write(self.pointer, {"current_release": {"release_id": "release-old"}})
        report = self.tmp / "report.json"
        self.env["STUB_REPORT"] = str(report)
        run("--mode", "force-retrain", "--run-id", "incident-1", "--champion-report", str(report))
        self.assertIn("ml-worker --mode force-retrain --run-id incident-1", self.calls())
        # Published before the worker starts, so an interrupted run stays attributable.
        self.assertEqual(json.loads(Path(f"{report}.during").read_text()),
                         {"run": "incident-1", "before": "release-old"})
        self.assertEqual(json.loads(report.read_text()),
                         {"run": "incident-1", "before": "release-old", "after": "release-new"})
        self.assertEqual(list(self.tmp.glob("report.json.tmp.*")), [])
        self.assertEqual(run("--mode", "auto", "--run-id", "x;id").returncode, 2)

    def test_invalid_checkpoint_fails_closed(self) -> None:
        self.drift(True)
        state = self.data / "incidents" / "state" / "data_drift-prod-r1.json"
        self.write(state, {"action": "retrain"})
        result = self.run_script("remediate", "data_drift", "prod", "r1", "--approved")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("run-ml", self.calls())
        self.assertEqual(json.loads(state.read_text()), {"action": "retrain"})

    def test_healthy_hold_verifies_without_rollback(self) -> None:
        self.ok_json("remediate", "data_quarantine", "prod", "r1")
        result = self.ok_json("verify", "data_quarantine", "prod")
        self.assertTrue(result["ok"])
        self.assertFalse(result["rollback_needed"])
        self.assertEqual(self.ok_json("rollback", "data_quarantine", "prod", "r1")["result"], "noop")

    def test_verify_without_remediation_fails_without_rollback(self) -> None:
        result = self.run_script("verify", "service_down", "prod", "never")
        self.assertEqual(result.returncode, 1)
        self.assertFalse(json.loads(result.stdout)["rollback_needed"])

    def test_record_appends_world_readable_lines(self) -> None:
        self.ok_json("record", "data_drift", "prod", "r1", "100", "success", "12")
        self.ok_json("record", "service_down", "demo", "r2", "101", "failure", "0009")
        log = self.data / "incidents" / "incidents.jsonl"
        lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(
            list(lines[0]), ["ts", "kind", "scope", "run_id", "github_run_id", "conclusion", "duration_s"])
        self.assertEqual([line["duration_s"] for line in lines], [12, 9])
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o644)

    def test_data_root_comes_from_env_file(self) -> None:
        other = self.tmp / "other-data"
        (self.compose / ".env").write_text(f"LG_DATA_ROOT={other}\n", encoding="utf-8")
        self.ok_json("record", "data_drift", "prod", "r1", "100", "success", "1")
        self.assertTrue((other / "incidents" / "incidents.jsonl").is_file())


class WorkflowContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))

    def test_event_values_never_reach_run_text(self) -> None:
        for name, job in self.workflow["jobs"].items():
            for step in job["steps"]:
                self.assertNotIn("${{", step.get("run", ""), f"{name}: expression inside run")

    def test_gates_and_chain(self) -> None:
        jobs = self.workflow["jobs"]
        self.assertIn("'production'", jobs["remediate"]["environment"])
        self.assertIn("'production'", jobs["rollback"]["environment"])
        self.assertEqual(jobs["verify"]["needs"], ["triage", "diagnose", "remediate"])
        self.assertIn("rollback_needed", jobs["rollback"]["if"])
        self.assertIn("always()", jobs["record"]["if"])
        self.assertEqual(self.workflow[True]["repository_dispatch"]["types"], ["ml_incident"])

    def test_record_classifies_by_the_remediate_job_result(self) -> None:
        step = next(s for s in self.workflow["jobs"]["record"]["steps"] if "conclusion=" in s.get("run", ""))
        self.assertEqual(step["env"]["REMEDIATE_JOB"], "${{ needs.remediate.result }}")
        # (remediate job, remediate output, verify, rollback, plan) -> conclusion
        cases = (
            (("failure", "failed", "success", "skipped", "monitor"), "failure"),
            (("failure", "failed", "success", "skipped", "retrain"), "failure"),
            (("failure", "", "success", "skipped", "hold"), "failure"),
            (("cancelled", "", "success", "skipped", "retrain"), "failure"),
            (("failure", "failed", "failure", "success", "retrain"), "rolled_back"),
            (("failure", "failed", "failure", "failure", "retrain"), "rollback_failed"),
            (("success", "rejected", "success", "skipped", "retrain"), "rejected"),
            (("success", "rejected", "failure", "skipped", "retrain"), "failure"),
            (("success", "noop", "success", "skipped", "monitor"), "monitored"),
            (("success", "ok", "success", "skipped", "retrain"), "success"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "scripts" / "oci" / "ml-incident-vm.sh"
            stub.parent.mkdir(parents=True)
            stub.write_text('printf "%s" "$9" > conclusion\n', encoding="utf-8")
            for (job, output, verify, rollback, plan), expected in cases:
                with self.subTest(job=job, output=output, verify=verify, rollback=rollback, plan=plan):
                    env = {"PATH": os.environ["PATH"], "STATUS": "firing", "STARTED": "0", "KIND": "data_drift",
                           "SCOPE": "prod", "RUN_ID": "r1", "GITHUB_RUN_ID": "1", "PLAN": plan,
                           "GITHUB_STEP_SUMMARY": str(Path(tmp) / "summary.md"), "REMEDIATE_JOB": job,
                           "REMEDIATION": output, "VERIFY": verify, "ROLLBACK": rollback}
                    result = subprocess.run(["bash", "-c", step["run"]], cwd=tmp, env=env,
                                            capture_output=True, text=True, timeout=30, check=False)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual((Path(tmp) / "conclusion").read_text(), expected)


if __name__ == "__main__":
    unittest.main()
