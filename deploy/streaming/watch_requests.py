"""Idle loop for lg-stream-producer that processes queued replay requests.

Airflow's scheduled demo DAG writes a small JSON file into
``/mnt/data/lake/requests/<sim_run_id>.json``. This watcher claims each
request atomically, invokes ``producer.py`` with the same arguments as
``scripts/oci/demo.sh scenario``, and moves the request to ``done/`` or
``failed/``. ``demo.sh scenario`` can still ``docker exec`` ``producer.py``
directly at any time.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

SCENARIOS = frozenset({
    "baseline_no_drift",
    "gradual_covariate_drift",
    "new_semester_cohort",
    "corrupted_feed_quarantine",
    "rejected_challenger_guard",
})
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

_STOP = False


def _handle_stop(_signum: int, _frame: object) -> None:
    global _STOP
    _STOP = True


def validate_request(payload: dict) -> dict:
    run_id = payload.get("sim_run_id")
    scenario = payload.get("scenario")
    weeks = payload.get("weeks", 4)
    drift_week = payload.get("drift_week", 3)
    drift_magnitude = payload.get("drift_magnitude", 1.0)
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise ValueError(f"Invalid sim_run_id: {run_id!r}")
    if scenario not in SCENARIOS:
        raise ValueError(f"Invalid scenario: {scenario!r}")
    if type(weeks) is not int or not 1 <= weeks <= 12:
        raise ValueError(f"Invalid weeks: {weeks!r}")
    if type(drift_week) is not int or not 1 <= drift_week <= 4:
        raise ValueError(f"Invalid drift_week: {drift_week!r}")
    if not isinstance(drift_magnitude, (int, float)) or isinstance(drift_magnitude, bool) or not 0 < float(drift_magnitude) <= 10:
        raise ValueError(f"Invalid drift_magnitude: {drift_magnitude!r}")
    return {
        "sim_run_id": run_id,
        "scenario": scenario,
        "weeks": weeks,
        "drift_week": drift_week,
        "drift_magnitude": float(drift_magnitude),
    }


def producer_command(request: dict, *, python_bin: str = sys.executable, producer_script: str = "/opt/learnguard/streaming/producer.py") -> list[str]:
    return [
        python_bin,
        producer_script,
        "--source", "simulator",
        "--scenario", request["scenario"],
        "--run-id", request["sim_run_id"],
        "--weeks", str(request["weeks"]),
        "--drift-week", str(request["drift_week"]),
        "--drift-magnitude", str(request["drift_magnitude"]),
    ]


def process_one(req_file: Path, *, requests_dir: Path, runner=subprocess.run, producer_script: str = "/opt/learnguard/streaming/producer.py") -> bool:
    processing_dir = requests_dir / "processing"
    done_dir = requests_dir / "done"
    failed_dir = requests_dir / "failed"
    for directory in (processing_dir, done_dir, failed_dir):
        directory.mkdir(parents=True, exist_ok=True)

    claimed = processing_dir / req_file.name
    try:
        req_file.replace(claimed)
    except FileNotFoundError:
        return False

    try:
        raw = json.loads(claimed.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError("Request file must contain a JSON object")
        req = validate_request(raw)
        cmd = producer_command(req, producer_script=producer_script)
        result = runner(cmd, check=False)
        ok = result.returncode == 0
    except (OSError, ValueError, TypeError) as exc:
        print(f"[watch_requests] Failed {req_file.name}: {exc}", file=sys.stderr, flush=True)
        ok = False

    target_dir = done_dir if ok else failed_dir
    claimed.replace(target_dir / claimed.name)
    return ok


def poll_once(requests_dir: Path, *, runner=subprocess.run, producer_script: str = "/opt/learnguard/streaming/producer.py") -> int:
    requests_dir.mkdir(parents=True, exist_ok=True)
    processed = 0
    for entry in sorted(requests_dir.glob("*.json")):
        if entry.is_file():
            process_one(entry, requests_dir=requests_dir, runner=runner, producer_script=producer_script)
            processed += 1
    return processed


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    requests_dir = Path(os.environ.get("LG_LAKE_REQUESTS_DIR", "/mnt/data/lake/requests"))
    interval = float(os.environ.get("LG_REQUEST_POLL_SECONDS", "2"))
    while not _STOP:
        try:
            poll_once(requests_dir)
        except OSError as exc:
            print(f"[watch_requests] Poll error: {exc}", file=sys.stderr, flush=True)
        time.sleep(interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
