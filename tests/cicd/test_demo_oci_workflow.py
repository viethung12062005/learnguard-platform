"""The one-button actions of .github/workflows/demo-oci.yml, run with a stubbed Run Command."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/demo-oci.yml").read_text())

REMOTE_STUB = r"""#!/usr/bin/env bash
while (( $# )); do
  case "$1" in
    --command-file) cp "$2" "$STUB_COMMAND"; shift 2 ;;
    --timeout) printf '%s' "$2" > "$STUB_TIMEOUT"; shift 2 ;;
    *) shift ;;
  esac
done
cat "$STUB_OUTPUT"
exit "${STUB_RC:-0}"
"""

REPORT = """----- remote output (last 0 lines; exit-code=1) -----
V PREPARE FAIL (1 step(s))
B https://demo.example.invalid
R baseline PASS
R rollback FAIL
S high_risk_scored /predictions/DDD/2014B/aaaa1111bbbb2222
D rollback: rc=1 MISMATCH
----- end of remote output -----
"""


class DemoWorkflowTests(unittest.TestCase):
    def _run(self, action: str, minutes: str = "3", rc: int = 0, report: str = REPORT):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "scripts/oci").mkdir(parents=True)
        shutil.copy(ROOT / "scripts/oci/demo.sh", root / "scripts/oci/demo.sh")
        (root / "scripts/oci/remote-run.sh").write_text(REMOTE_STUB)
        (root / "output").write_text(report)
        env = dict(
            os.environ, INSTANCE_ID="auto", DEMO_ACTION=action, DEMO_SCENARIO="", DEMO_WEEK="",
            DEMO_MAGNITUDE="", DEMO_MINUTES=minutes, GITHUB_RUN_ID="1", GITHUB_RUN_ATTEMPT="1",
            GITHUB_STEP_SUMMARY=str(root / "summary"), STUB_COMMAND=str(root / "command"),
            STUB_TIMEOUT=str(root / "timeout"), STUB_OUTPUT=str(root / "output"), STUB_RC=str(rc),
        )
        script = WORKFLOW["jobs"]["demo"]["steps"][-1]["run"]
        res = subprocess.run(["bash", "-c", script], cwd=root, env=env, capture_output=True, text=True, check=False)
        read = lambda name: (root / name).read_text() if (root / name).exists() else ""
        return res, read("command"), read("timeout"), read("summary")

    def test_guards_are_kept(self) -> None:
        job = WORKFLOW["jobs"]["demo"]
        self.assertEqual(job["environment"], "production")
        self.assertEqual(job["if"], "github.ref == 'refs/heads/main'")
        self.assertEqual(WORKFLOW["concurrency"], {"group": "oci-ml", "cancel-in-progress": False})
        self.assertIn("150", str(job["timeout-minutes"]))
        options = WORKFLOW[True]["workflow_dispatch"]["inputs"]["action"]["options"]
        for action in ("prepare", "llm-fault", "api-outage", "reset", "init-db", "up", "scenario", "status", "down"):
            self.assertIn(action, options)

    def test_each_button_sends_a_small_allowlisted_command(self) -> None:
        for action, command, timeout in (
            ("prepare", "' demo prepare\n", "7200"),
            ("llm-fault", "' demo llm-window 10\n", "1500"),
            ("api-outage", "' demo api-outage --yes\n", "1200"),
            ("reset", "' demo restore\n", "1200"),
            ("status", "' demo status\n", "3000"),
        ):
            with self.subTest(action=action):
                res, sent, limit, _ = self._run(action, minutes="10")
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                self.assertTrue(sent.endswith(command), sent)
                self.assertLess(len(sent.encode()), 3072)
                self.assertEqual(limit, timeout)

    def test_bad_inputs_are_rejected_before_any_command(self) -> None:
        for action, minutes in (("llm-fault", "0"), ("llm-fault", "11"), ("llm-fault", "3; id"), ("restore", "3")):
            res, sent, _, _ = self._run(action, minutes=minutes)
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual(sent, "")

    def test_summary_table_and_urls_survive_a_failed_run(self) -> None:
        res, _, _, summary = self._run("prepare", rc=1)
        self.assertEqual(res.returncode, 1)
        for text in (
            "| baseline | PASS |", "| rollback | FAIL |", "https://demo.example.invalid/grafana/",
            "https://demo.example.invalid/predictions/DDD/2014B/aaaa1111bbbb2222", "MISMATCH",
        ):
            self.assertIn(text, summary)

    def test_missing_report_is_explained(self) -> None:
        res, _, _, summary = self._run("prepare", rc=1, report="Usage: demo.sh <command> [args]\n")
        self.assertEqual(res.returncode, 1)
        self.assertIn("No report came back", summary)


if __name__ == "__main__":
    unittest.main()
