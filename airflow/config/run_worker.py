"""Adapt LearnGuard CLI exit codes for orchestration using the recorded run outcome."""

import argparse
import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path

WORKER = "/opt/learnguard/deploy/ml/retrain_pipeline.py"
ML_LOCK = Path("/opt/learnguard/.ml.lock")
QUALITY_FAILURE = "DATA_QUALITY_OR_SEMANTIC_FAILURE"


def find_run(root, run_id):
    directory = root / "pipeline-runs"
    try:
        latest = json.loads((directory / "last_run.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        latest = {}
    if latest.get("run_id") == run_id:
        return latest

    history_path = directory / "history.jsonl"
    if history_path.is_file():
        with history_path.open(encoding="utf-8") as history:
            for line in history:
                record = json.loads(line)
                if record.get("run_id") == run_id:
                    return record
    raise RuntimeError(f"No pipeline history found for {run_id}")


def champion_id(root):
    path = root / "model-releases" / "active_release.json"
    if not path.is_file():
        return None
    pointer = json.loads(path.read_text(encoding="utf-8"))
    return (pointer.get("current_release") or {}).get("release_id")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", required=True, choices=("detect-only", "auto", "force-retrain"))
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    root = Path(os.environ["LEARNGUARD_ARTIFACTS_DIR"])
    with ML_LOCK.open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"[airflow-worker] Another ML run holds {ML_LOCK}.", file=sys.stderr)
            return 75
        before = champion_id(root)
        result = subprocess.run(
            [sys.executable, WORKER, *sys.argv[1:]], check=False, pass_fds=(lock.fileno(),),
        )
        record = find_run(root, args.run_id)
        record.update(champion_before=before, champion_after=champion_id(root))
    if record["mode"] != args.mode:
        raise RuntimeError("Pipeline history contains the wrong mode")
    if result.returncode != 0 and not (
        result.returncode == 1
        and (record["outcome"] == "rejected" or record["drift_status"] == QUALITY_FAILURE)
    ):
        return result.returncode if result.returncode > 0 else 1

    if args.mode == "detect-only":
        # The worker reports NO_DRIFT and does not emit a drift file without a baseline.
        # Stop on unrecognized defects rather than guessing from an older report.
        try:
            drift = json.loads(
                (root / "drift-reports" / args.run_id / "drift_report.json").read_text(encoding="utf-8")
            )
            if drift["decision"] != record["drift_status"]:
                raise RuntimeError("Drift and pipeline reports disagree")
        except FileNotFoundError:
            if record["drift_status"] != "NO_DRIFT":
                raise
            record["bootstrap"] = True
    # DockerOperator stores the last log line as this task's return value.
    print(json.dumps(record, allow_nan=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
