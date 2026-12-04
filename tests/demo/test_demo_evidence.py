import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/oci/demo-evidence.sh"
SCENARIOS = ("baseline_no_drift", "gradual_covariate_drift", "new_semester_cohort",
             "corrupted_feed_quarantine", "rejected_challenger_guard")


def check_evidence(tmp_path):
    live = tmp_path / "deploy/digitalocean"
    live.mkdir(parents=True)
    (live / ".env").write_text("HTTP_PORT=80\n")
    (live / ".app-accounts").write_text("advisor@learnguard.vn:fake-password\n")
    (live / ".app-accounts").chmod(0o600)
    data = tmp_path / "data"
    quality = data / "artifacts-demo/data-quality"
    quality.mkdir(parents=True)
    history = data / "artifacts-demo/pipeline-runs"
    history.mkdir()
    runs, records = [], []
    for index, scenario in enumerate(SCENARIOS):
        run_id = f"demo-{index}"
        (quality / f"{run_id}.json").write_text(json.dumps({"sim_run_id": run_id, "scenario": scenario}))
        token = hashlib.sha256(f"learnguard_drift_retrain:{run_id}".encode()).hexdigest()[:20]
        runs.append({"run_id": run_id, "state": "success", "start_date": "2026-01-01T00:00:00Z", "end_date": f"2026-01-0{index + 1}T00:00:00Z"})
        records.append({"run_id": f"af-{token}-drift_check-1", "finished_at": "2026-01-01", "outcome": "detect_only", "drift_status": "NO_DRIFT"})
    token = hashlib.sha256(b"learnguard_drift_retrain:demo-4").hexdigest()[:20]
    rejected_id = f"af-{token}-retrain-1"
    records.append({"run_id": rejected_id, "finished_at": "2026-01-02", "outcome": "rejected", "drift_status": "NO_DRIFT"})
    gates = data / "artifacts-demo/evaluations" / rejected_id
    gates.mkdir(parents=True)
    (gates / "eval_ml.json").write_text(json.dumps({"checks": [{"status": "fail"}]}))
    (history / "history.jsonl").write_text("\n".join(map(json.dumps, records)))
    release = data / "artifacts/model-releases"
    release.mkdir(parents=True)
    (release / "active_release.json").write_text(json.dumps({"current_release": {"release_id": "release-prod"}}))
    bins = tmp_path / "bin"
    bins.mkdir()
    (bins / "docker").write_text("#!/bin/sh\nprintf '%s' " + "'" + json.dumps(runs) + "'\n")
    (bins / "curl").write_text("#!/bin/sh\npython3 -c 'import sys; sys.stdin.read()'\ncase \"$*\" in *auth/login*) printf '%s' '{\"access_token\":\"fake-token\"}';; *) printf '%s' '{\"total\":42}';; esac\n")
    for stub in bins.iterdir():
        stub.chmod(0o755)
    env = os.environ | {"PATH": f"{bins}:{os.environ['PATH']}", "LG_BASE": str(tmp_path)}
    result = subprocess.run([str(SCRIPT), "last-runs", "--json"], env=env, capture_output=True, text=True, check=True)
    payload = json.loads(result.stdout)
    assert {row["scenario"] for row in payload} == set(SCENARIOS)
    assert all(row["dag_run_id"].startswith("demo-") for row in payload)
    assert payload[4]["worker_run_id"] == rejected_id
    assert payload[4]["pipeline_outcome"] == "rejected"
    assert payload[4]["champion_changed"] == "false"
    assert payload[4]["failed_gates"] == "ml"
    (quality / "demo-0.json").unlink()
    result = subprocess.run([str(SCRIPT), "last-runs", "--json"], env=env, capture_output=True, text=True, check=True)
    assert json.loads(result.stdout)[0]["dag_run_id"] == "not found"
    result = subprocess.run([str(SCRIPT), "prod-release"], env=env, capture_output=True, text=True, check=True)
    assert "release-prod" in result.stdout and "42" in result.stdout
    assert "fake-password" not in result.stdout + result.stderr
    assert "fake-token" not in result.stdout + result.stderr


class DemoEvidenceTest(unittest.TestCase):
    def test_last_runs_and_prod_release_are_read_only_and_never_leak_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            check_evidence(Path(tmp))


if __name__ == "__main__":
    unittest.main()
