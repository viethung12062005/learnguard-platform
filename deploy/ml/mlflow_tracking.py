"""Best-effort MLflow publishing and local run history for the batch pipeline."""

from __future__ import annotations

import fcntl
import json
import logging
import math
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

_LOG = logging.getLogger(__name__)
_MODEL_NAME = "learnguard-risk-model"
_EXPERIMENT_NAME = "learnguard-early-warning"
_METADATA_TIMEOUT_SECONDS = 8
_FINALIZE_TIMEOUT_SECONDS = 8
_DEFAULT_ARTIFACT_TIMEOUT_SECONDS = 60
_RUN_ID_PREFIX = b"learnguard-mlflow-run:"
_VALIDATION_METRICS = {
    "roc_auc": "auc",
    "pr_auc": "pr_auc",
    "brier_score": "brier",
    "ece": "ece",
    "precision_at_top_20_pct": "precision_at_alert_budget",
    "recall_at_top_20_pct": "recall_at_alert_budget",
    "top_20_pct_count": "workload",
}


def write_run_history(artifacts_dir: Path, record: dict[str, Any]) -> None:
    """Append a complete JSON line and atomically publish the latest completed run."""
    directory = artifacts_dir / "pipeline-runs"
    directory.mkdir(parents=True, exist_ok=True)
    latest = directory / "last_run.json"
    staging = directory / f".last_run-{uuid.uuid4().hex}.tmp"
    line = json.dumps(record, allow_nan=False) + "\n"

    with (directory / "history.jsonl").open("a", encoding="utf-8") as history:
        fcntl.flock(history, fcntl.LOCK_EX)
        try:
            last_finished = json.loads(latest.read_text(encoding="utf-8"))["finished_at"]
        except (FileNotFoundError, ValueError, TypeError, KeyError):
            last_finished = ""
        try:
            if record["finished_at"] >= last_finished:
                with staging.open("x", encoding="utf-8") as stream:
                    stream.write(line)
                    stream.flush()
                    os.fsync(stream.fileno())
            history.write(line)
            history.flush()
            os.fsync(history.fileno())
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
                if staging.exists():
                    os.replace(staging, latest)
                    os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            staging.unlink(missing_ok=True)


def publish_tracking(payload: dict[str, Any]) -> str | None:
    """Spend at most 8s on metadata, 60s on uploads/aliases, and 8s on finalization.

    MLFLOW_ARTIFACT_TIMEOUT_SECONDS sets the upload budget as a positive integer.
    Total subprocess time is bounded by that budget plus 16s (76s by default).
    """
    if not os.environ.get("MLFLOW_TRACKING_URI"):
        return None
    run_id = None
    status = "FAILED"
    try:
        complete, output = _run_phase("metadata", payload, _METADATA_TIMEOUT_SECONDS)
        for line in output.splitlines():
            if line.startswith(_RUN_ID_PREFIX):
                run_id = line[len(_RUN_ID_PREFIX):].decode("ascii")
                break
        if complete and run_id:
            if payload["artifact_paths"] or payload["model_dir"]:
                complete, _ = _run_phase(
                    "artifacts", {**payload, "mlflow_run_id": run_id}, _artifact_timeout(),
                )
            if complete and payload["record"]["status"] == "ok":
                status = "FINISHED"
    finally:
        if run_id:
            _run_phase("finalize", {
                "run_id": run_id, "status": status,
                "finished_at": payload["record"]["finished_at"],
            }, _FINALIZE_TIMEOUT_SECONDS)
    return run_id


def _artifact_timeout() -> int:
    try:
        seconds = int(os.environ.get("MLFLOW_ARTIFACT_TIMEOUT_SECONDS", ""))
        if seconds > 0:
            return seconds
    except ValueError:
        pass
    return _DEFAULT_ARTIFACT_TIMEOUT_SECONDS


def _run_phase(phase: str, payload: dict[str, Any], timeout: int) -> tuple[bool, bytes]:
    env = {
        **os.environ,
        "MLFLOW_HTTP_REQUEST_TIMEOUT": "2",
        "MLFLOW_HTTP_REQUEST_MAX_RETRIES": "0",
    }
    if phase == "artifacts":
        env["MLFLOW_ARTIFACT_UPLOAD_DOWNLOAD_TIMEOUT"] = str(timeout)
    try:
        result = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve()), phase],
            input=json.dumps(payload, allow_nan=False).encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=timeout,
            check=False,
        )
        if result.returncode:
            _LOG.warning("MLflow %s failed or was incomplete", phase)
        return result.returncode == 0, result.stdout
    except subprocess.TimeoutExpired as exc:
        _LOG.warning("MLflow %s exceeded its %s-second deadline", phase, timeout)
        return False, exc.stdout or b""
    except Exception as exc:  # noqa: BLE001 — tracking must preserve the pipeline result.
        _LOG.warning("MLflow %s could not start (%s)", phase, type(exc).__name__)
        return False, b""


def _number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _evaluation_metrics(payload: dict[str, Any]) -> dict[str, float]:
    record = payload["record"]
    metrics = {"scored_rows": payload["scored_rows"]}
    if _number(record["max_psi"]):
        metrics["max_psi"] = record["max_psi"]

    for path in map(Path, payload["artifact_paths"]):
        if path.name not in {"eval_data.json", "eval_ml.json"}:
            continue
        checks = {
            check["id"]: check.get("observed", {})
            for check in json.loads(path.read_text(encoding="utf-8")).get("checks", [])
        }
        if path.name == "eval_data.json":
            max_psi = checks.get("drift_vs_baseline", {}).get("max_psi")
            if _number(max_psi):
                metrics.setdefault("max_psi", max_psi)
        else:
            validation = checks.get("validation_metrics", {}).get("metrics", {})
            for source, metric in _VALIDATION_METRICS.items():
                value = validation.get(source)
                if _number(value):
                    metrics[f"validation.{metric}"] = value
    return metrics


def _model_version(client: Any, run: Any, payload: dict[str, Any]) -> None:
    alias = payload["registry_alias"]
    try:
        model = client.get_registered_model(_MODEL_NAME)
    except Exception as exc:
        if getattr(exc, "error_code", None) != "RESOURCE_DOES_NOT_EXIST":
            raise
        try:
            model = client.create_registered_model(_MODEL_NAME)
        except Exception as create_exc:
            if getattr(create_exc, "error_code", None) != "RESOURCE_ALREADY_EXISTS":
                raise
            model = client.get_registered_model(_MODEL_NAME)

    tags = {"model_version": payload["record"]["challenger_version"]}
    if payload["rejection_reason"]:
        tags["rejection_reason"] = payload["rejection_reason"]
    version = client.create_model_version(
        _MODEL_NAME,
        f"{run.artifact_uri.rstrip('/')}/model",
        run_id=run.run_id,
        tags=tags,
        await_creation_for=0,
    ).version

    if alias == "champion" and (previous := model.aliases.get("champion")) is not None:
        client.set_registered_model_alias(_MODEL_NAME, "previous", previous)
    client.set_registered_model_alias(_MODEL_NAME, alias, version)


def _log_metadata(client: Any, payload: dict[str, Any]) -> None:
    from mlflow.entities import Metric, Param

    record = payload["record"]
    name = os.environ.get("MLFLOW_EXPERIMENT_NAME") or _EXPERIMENT_NAME
    experiment = client.get_experiment_by_name(name)
    if experiment is None:
        try:
            experiment_id = client.create_experiment(name)
        except Exception as exc:
            if getattr(exc, "error_code", None) != "RESOURCE_ALREADY_EXISTS":
                raise
            experiment_id = client.get_experiment_by_name(name).experiment_id
    else:
        experiment_id = experiment.experiment_id

    started_ms = int(datetime.fromisoformat(record["started_at"]).timestamp() * 1000)
    finished_ms = int(datetime.fromisoformat(record["finished_at"]).timestamp() * 1000)
    tags = {
        **payload["tags"],
        "status": record["status"],
        "outcome": record["outcome"],
    }
    run = client.create_run(
        experiment_id,
        run_name=f"{record['mode']}-{record['run_id']}",
        start_time=started_ms,
        tags=tags,
    ).info
    print(_RUN_ID_PREFIX.decode("ascii") + run.run_id, flush=True)
    params = {**payload["params"], "mode": record["mode"], "run_id": record["run_id"]}
    client.log_batch(
        run.run_id,
        metrics=[
            Metric(key, value, finished_ms, 0)
            for key, value in _evaluation_metrics(payload).items()
        ],
        params=[Param(key, str(value)) for key, value in params.items() if value is not None],
        synchronous=True,
    )


def _log_artifacts(client: Any, payload: dict[str, Any]) -> None:
    run_id = payload["mlflow_run_id"]
    for path in payload["artifact_paths"]:
        client.log_artifact(run_id, path)
    if payload["model_dir"]:
        client.log_artifacts(run_id, payload["model_dir"], "model")
        if payload["registry_alias"]:
            _model_version(client, client.get_run(run_id).info, payload)


def _finalize_run(client: Any, payload: dict[str, Any]) -> None:
    run_id = payload["run_id"]
    finished_ms = int(datetime.fromisoformat(payload["finished_at"]).timestamp() * 1000)
    client.set_terminated(run_id, payload["status"], end_time=finished_ms)

    name = os.environ.get("MLFLOW_EXPERIMENT_NAME") or _EXPERIMENT_NAME
    experiment = client.get_experiment_by_name(name)
    if experiment is None:
        return
    now_ms = int(time.time() * 1000)
    cutoff_ms = now_ms - 2 * 60 * 60 * 1000
    while True:
        stale = client.search_runs(
            [experiment.experiment_id],
            filter_string=f"attributes.status = 'RUNNING' AND attributes.start_time < {cutoff_ms}",
            max_results=100,
            order_by=["attributes.start_time ASC"],
        )
        for run in stale:
            client.set_terminated(run.info.run_id, "FAILED", end_time=now_ms)
        # The query shrinks as runs terminate, so restart from the oldest remaining run.
        if not getattr(stale, "token", None):
            break


def _worker(phase: str, payload: dict[str, Any]) -> None:
    from mlflow import MlflowClient

    {"metadata": _log_metadata, "artifacts": _log_artifacts, "finalize": _finalize_run}[
        phase
    ](MlflowClient(), payload)


if __name__ == "__main__":
    _worker(sys.argv[1], json.load(sys.stdin))
