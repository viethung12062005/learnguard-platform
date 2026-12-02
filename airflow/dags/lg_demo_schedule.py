"""Unattended rotating demo simulation DAG and bounded retention helpers.

Runs strictly against the isolated demo copy (``artifacts-demo``, ``lake``,
``oulad_sim``, ``learnguard_drift_retrain``). Never touches production
``/mnt/data/artifacts``, ``/mnt/data/oulad``, or ``learnguard_weekly_batch``.
"""

from __future__ import annotations

import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

from airflow.providers.standard.operators.python import (
    PythonOperator,
    ShortCircuitOperator,
)
from airflow.providers.standard.operators.trigger_dagrun import TriggerDagRunOperator
from airflow.sdk import DAG, Variable
from lg_common import (
    DATA_ROOT,
    DEMO_ARTIFACTS,
    SCENARIOS,
    read_object,
    validate_run_id,
    write_json,
)

DEMO_SCHEDULE_VAR = "demo_schedule_enabled"
DEMO_SCHEDULE_STATE_REL = Path("demo-schedule") / "state.json"
DEFAULT_SCHEDULE_CRON = "0 */6 * * *"
DEFAULT_KEEP_RUNS = 20
DEFAULT_LOG_RETENTION_DAYS = 14
DEFAULT_AIRFLOW_LOGS_DIR = Path("/opt/airflow/logs")

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def parse_enabled(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().casefold() in _TRUE_VALUES


def is_schedule_enabled() -> bool:
    raw = Variable.get(DEMO_SCHEDULE_VAR, default="true")
    return parse_enabled(raw)


def next_scheduled_run(state_path: Path, *, now: datetime | None = None) -> dict:
    """Advance the 5-scenario rotation atomically and return run metadata."""
    ts = now or datetime.now(UTC)
    try:
        state = read_object(state_path)
    except (FileNotFoundError, ValueError):
        state = {}

    raw_index = state.get("next_index", 0)
    index = raw_index % len(SCENARIOS) if isinstance(raw_index, int) and not isinstance(raw_index, bool) else 0
    scenario = SCENARIOS[index]
    next_index = (index + 1) % len(SCENARIOS)
    sim_run_id = validate_run_id(f"sched-{ts.strftime('%Y%m%dT%H%M%S')}-{index}")
    conf = {
        "scenario": scenario,
        "sim_run_id": sim_run_id,
        "force_retrain": scenario == "rejected_challenger_guard",
        "drift_week": 3,
        "drift_magnitude": 1.0,
    }
    total_runs = state.get("total_runs", 0)
    if not isinstance(total_runs, int) or isinstance(total_runs, bool) or total_runs < 0:
        total_runs = 0

    updated_state = {
        "next_index": next_index,
        "last_index": index,
        "last_scenario": scenario,
        "last_run_id": sim_run_id,
        "last_run_at": ts.isoformat(),
        "total_runs": total_runs + 1,
    }
    write_json(state_path, updated_state)
    return {
        "sim_run_id": sim_run_id,
        "scenario": scenario,
        "conf": conf,
        "index": index,
        "next_index": next_index,
    }


def enqueue_replay_request(selection: dict, *, data_root: Path = DATA_ROOT) -> Path:
    """Write a replay request for lg-stream-producer's idle watcher."""
    conf = selection["conf"]
    run_id = validate_run_id(selection["sim_run_id"])
    request = {
        "sim_run_id": run_id,
        "scenario": selection["scenario"],
        "weeks": 4,
        "drift_week": conf.get("drift_week", 3),
        "drift_magnitude": conf.get("drift_magnitude", 1.0),
    }
    target = data_root / "lake" / "requests" / f"{run_id}.json"
    write_json(target, request)
    return target


def _prune_entries(directory: Path, *, keep: int, pattern: str | None = None, dirs_only: bool = False) -> int:
    if keep < 0 or not directory.is_dir():
        return 0
    if dirs_only:
        entries = [p for p in directory.iterdir() if p.is_dir()]
    elif pattern:
        entries = [p for p in directory.glob(pattern) if p.is_file()]
    else:
        entries = [p for p in directory.iterdir() if p.is_file()]

    entries.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    removed = 0
    for stale in entries[keep:]:
        if stale.is_dir():
            shutil.rmtree(stale, ignore_errors=True)
        else:
            stale.unlink(missing_ok=True)
        removed += 1
    return removed


def _prune_old_logs(logs_dir: Path, *, retention_days: int, now: datetime) -> int:
    if retention_days < 0 or not logs_dir.is_dir():
        return 0
    cutoff = (now - timedelta(days=retention_days)).timestamp()
    removed = 0
    for path in list(logs_dir.rglob("*")):
        if path.is_file():
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
    for path in sorted((p for p in logs_dir.rglob("*") if p.is_dir()), reverse=True):
        try:
            path.rmdir()
        except OSError:
            continue
    return removed


def prune_old_demo_runs(
    *,
    data_root: Path = DATA_ROOT,
    demo_artifacts: Path = DEMO_ARTIFACTS,
    keep_runs: int = DEFAULT_KEEP_RUNS,
    logs_dir: Path | None = DEFAULT_AIRFLOW_LOGS_DIR,
    log_retention_days: int = DEFAULT_LOG_RETENTION_DAYS,
    now: datetime | None = None,
) -> dict[str, int]:
    """Keep disk usage bounded for an always-on demo stack."""
    ts = now or datetime.now(UTC)
    counts = {
        "lake_manifests": _prune_entries(data_root / "lake" / "manifests", keep=keep_runs, pattern="*.json"),
        "lake_raw": _prune_entries(data_root / "lake" / "raw", keep=keep_runs, dirs_only=True),
        "lake_requests_done": _prune_entries(data_root / "lake" / "requests" / "done", keep=keep_runs, pattern="*.json"),
        "lake_requests_failed": _prune_entries(data_root / "lake" / "requests" / "failed", keep=keep_runs, pattern="*.json"),
        "oulad_sim": _prune_entries(data_root / "oulad_sim", keep=keep_runs, dirs_only=True),
        "demo_quality": _prune_entries(demo_artifacts / "data-quality", keep=keep_runs, pattern="*.json"),
        "demo_notifications": _prune_entries(demo_artifacts / "demo-notifications", keep=keep_runs, pattern="*.json"),
        "airflow_logs": _prune_old_logs(logs_dir, retention_days=log_retention_days, now=ts) if logs_dir else 0,
    }
    return counts


def _select_scenario_task() -> dict:
    return next_scheduled_run(DEMO_ARTIFACTS / DEMO_SCHEDULE_STATE_REL)


def _enqueue_replay_task(ti) -> str:
    selection = ti.xcom_pull(task_ids="select_scenario")
    return str(enqueue_replay_request(selection))


def _cleanup_task() -> dict[str, int]:
    keep = int(os.environ.get("LG_DEMO_KEEP_RUNS", str(DEFAULT_KEEP_RUNS)))
    log_days = int(os.environ.get("LG_AIRFLOW_LOG_RETENTION_DAYS", str(DEFAULT_LOG_RETENTION_DAYS)))
    return prune_old_demo_runs(keep_runs=keep, log_retention_days=log_days)


def build_scheduler_dag(dag_id: str = "learnguard_demo_scheduler") -> DAG:
    schedule = os.environ.get("LG_DEMO_SCHEDULE_CRON", DEFAULT_SCHEDULE_CRON)
    with DAG(
        dag_id,
        description="Xoay vòng tự động 5 kịch bản mô phỏng trên bản sao demo (mặc định mỗi 6 giờ)",
        schedule=schedule,
        is_paused_upon_creation=False,
        start_date=datetime(2025, 1, 1, tzinfo=UTC),
        catchup=False,
        max_active_runs=1,
        render_template_as_native_obj=True,
        default_args={"retries": 1, "retry_delay": timedelta(seconds=20)},
        tags=["learnguard", "demo", "schedule"],
    ) as dag:
        check = ShortCircuitOperator(
            task_id="check_enabled",
            doc_md="Kiểm tra Airflow Variable `demo_schedule_enabled` (mặc định true); bỏ qua nhẹ nhàng nếu tạm dừng.",
            python_callable=is_schedule_enabled,
        )
        select = PythonOperator(
            task_id="select_scenario",
            doc_md="Chọn kịch bản kế tiếp trong vòng xoay 5 kịch bản demo và ghi trạng thái vào `artifacts-demo/demo-schedule/state.json`.",
            python_callable=_select_scenario_task,
        )
        trigger = TriggerDagRunOperator(
            task_id="trigger_pipeline",
            doc_md="Kích hoạt DAG `learnguard_drift_retrain` trên bản sao demo cô lập với run ID và conf vừa tạo.",
            trigger_dag_id="learnguard_drift_retrain",
            trigger_run_id="{{ ti.xcom_pull(task_ids='select_scenario')['sim_run_id'] }}",
            conf="{{ ti.xcom_pull(task_ids='select_scenario')['conf'] }}",
            wait_for_completion=False,
        )
        replay = PythonOperator(
            task_id="enqueue_stream_replay",
            doc_md="Đưa yêu cầu phát lại 4 tuần dữ liệu mô phỏng vào `/mnt/data/lake/requests/` để `lg-stream-producer` đẩy qua Kafka.",
            python_callable=_enqueue_replay_task,
        )
        cleanup = PythonOperator(
            task_id="cleanup_old_runs",
            doc_md="Dọn bớt các lượt chạy demo cũ và log Airflow quá hạn để đảm bảo ổ đĩa không bị đầy.",
            python_callable=_cleanup_task,
        )

        check >> select >> trigger >> replay >> cleanup
    return dag
