"""Build both LearnGuard DAG graphs around the shared data and ML contracts."""

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from airflow.providers.docker.operators.docker import DockerOperator
from airflow.providers.standard.operators.python import BranchPythonOperator, PythonOperator
from airflow.providers.standard.sensors.python import PythonSensor
from airflow.sdk import DAG, Param
from docker.types import Mount

from lg_common import (
    ARTIFACTS,
    DATA_ROOT,
    DEFAULT_MAX_INVALID_RATIO,
    DEMO_ARTIFACTS,
    RUN_ID_PATTERN,
    SCENARIOS,
    deliver_notification,
    drift_route,
    ingest_ready,
    quality_report,
    release_result,
    validate_run_id,
    write_report,
)

DOCS = {
    "stream_ingest_sensor": "Chờ consumer công bố manifest hoặc chờ đủ bảy CSV OULAD cho lịch tuần.",
    "data_contract_gate": "Kiểm tra manifest, tỉ lệ bản ghi lỗi, kiểu cột, khóa và số dòng. Ghi báo cáo JSON.",
    "drift_check": "Chạy ML worker ở chế độ detect-only và đối chiếu báo cáo drift của đúng lần chạy.",
    "branch_on_drift": "Cô lập dữ liệu lỗi, retrain khi có drift hoặc được yêu cầu, hoặc báo không cần hành động.",
    "retrain": "Chạy các cổng champion/challenger của ML worker trước khi xuất bản mô hình.",
    "promote_or_reject": "Đọc lịch sử pipeline và con trỏ champion để báo kết quả đánh giá.",
    "quarantine": "Ghi quyết định cô lập theo chất lượng đầu vào hoặc kiểm tra ngữ nghĩa của ML worker.",
    "no_action": "Báo quyết định giữ mô hình hiện tại khi tín hiệu chưa cần retrain.",
    "notify": "Gửi sự kiện pipeline tới Kafka và gửi thông báo mức info tới Alertmanager.",
}

ML_ENTRYPOINT = "/opt/airflow-worker/run_worker.py"
CONF_XCOM = "lg_config"
OUTCOME_TASKS = ("promote_or_reject", "quarantine", "no_action")


def dataset_config(demo, context):
    dag_run = context["dag_run"]
    params = context["params"]
    token = hashlib.sha256(
        f"{dag_run.dag_id}:{dag_run.run_id}".encode()
    ).hexdigest()[:20]
    run_id = validate_run_id(params["sim_run_id"] if demo else f"weekly-{token}")
    data_dir = DATA_ROOT / "oulad_sim" / run_id if demo else DATA_ROOT / "oulad"
    return {
        "run_id": run_id,
        "data_dir": str(data_dir),
        "scenario": params["scenario"] if demo else "weekly_batch",
        "force_retrain": params["force_retrain"],
        "token": token,
        # ML run ids are derived from the Airflow run; this ties them back to the replayed cohort.
        "replay_id": run_id if demo else "",
        "labels": params["labels"] if demo else "available",
        "artifacts": str(DEMO_ARTIFACTS if demo else ARTIFACTS),
    }


def ingest_sensor(demo, **context):
    config = dataset_config(demo, context)
    return ingest_ready(Path(config["data_dir"]), run_id=config["run_id"] if demo else None)


def data_gate(demo, ti, **context):
    config = dataset_config(demo, context)
    report = quality_report(
        Path(config["data_dir"]), config["run_id"], config["scenario"], demo=demo,
        max_invalid_ratio=float(os.environ.get("DLQ_MAX_RATIO", DEFAULT_MAX_INVALID_RATIO)),
    )
    write_report(report, Path(config["artifacts"]))
    ti.xcom_push(key=CONF_XCOM, value=config)
    ti.xcom_push(key="quality", value=report)
    return "drift_check" if report["status"] == "passed" else "quarantine"


def ml_record(ti, task_id):
    result = ti.xcom_pull(task_ids=task_id)
    return json.loads(result) if result is not None else None


def branch_drift(ti):
    config = ti.xcom_pull(task_ids="data_contract_gate", key=CONF_XCOM)
    return drift_route(ml_record(ti, "drift_check"), force_retrain=config["force_retrain"])


def promote_or_reject(ti):
    return release_result(ml_record(ti, "retrain"))


def quarantine(ti):
    quality = ti.xcom_pull(task_ids="data_contract_gate", key="quality")
    if quality["errors"]:
        detail = "; ".join(quality["errors"])
    else:
        detail = "Drift monitor detected a quality or semantic failure"
    return "quarantine", "quarantined", detail


def no_action(ti):
    run = ml_record(ti, "drift_check")
    return "drift_check", "no_action", f"Drift decision={run['drift_status']}; no action required"


def notify(ti):
    config = ti.xcom_pull(task_ids="data_contract_gate", key=CONF_XCOM)
    outcomes = [ti.xcom_pull(task_ids=task_id) for task_id in OUTCOME_TASKS]
    chosen = [outcome for outcome in outcomes if outcome is not None]
    if len(chosen) != 1:
        raise ValueError("Exactly one LearnGuard outcome is required")
    stage, status, detail = chosen[0]
    event = {
        "sim_run_id": config["run_id"], "stage": stage, "status": status,
        "detail": detail,
    }
    deliver_notification(event, config["token"], Path(config["artifacts"]))


def ml_task(task_id, *, demo, mode):
    data_root = Path(os.environ.get("LG_DATA_ROOT", "/opt/learnguard/data"))
    scripts = os.environ.get("LG_ML_HOST_SCRIPTS", "/opt/learnguard/repo/deploy/ml")
    worker = os.environ.get("LG_AIRFLOW_HOST_CONFIG", "/opt/learnguard/repo/airflow/config")
    data_dir = "{{ ti.xcom_pull(task_ids='data_contract_gate', key='lg_config')['data_dir'] }}"
    token = "{{ ti.xcom_pull(task_ids='data_contract_gate', key='lg_config')['token'] }}"
    replay_id = "{{ ti.xcom_pull(task_ids='data_contract_gate', key='lg_config')['replay_id'] }}"
    labels = "{{ ti.xcom_pull(task_ids='data_contract_gate', key='lg_config')['labels'] }}"
    if demo:
        role, db = "lg_demo_ml_writer", "learnguard_demo"
        password = os.environ.get("LG_DEMO_ML_WRITER_PASSWORD", "")
    else:
        role, db = "lg_ml_writer", os.environ.get("POSTGRES_DB", "learnguard")
        password = os.environ.get("LG_ML_WRITER_PASSWORD", "")
    mounts = [
        Mount(str(ARTIFACTS), str(data_root / ("artifacts-demo" if demo else "artifacts")), type="bind"),
        Mount("/opt/learnguard/deploy/ml", scripts, type="bind", read_only=True),
        Mount("/opt/airflow-worker", worker, type="bind", read_only=True),
        Mount("/opt/learnguard/.ml.lock", os.environ.get("LG_ML_LOCK", "/opt/learnguard/.ml.lock"),
              type="bind", read_only=True),
    ]
    dataset = "oulad_sim" if demo else "oulad"
    mounts.append(Mount(str(DATA_ROOT / dataset), str(data_root / dataset), type="bind", read_only=True))
    private_environment = {
        "LEARNGUARD_PG_DSN": f"postgresql://{role}:{quote(password, safe='')}@postgres:5432/{quote(db, safe='')}",
    }
    model_environment = {"LG_MODEL_TYPE": os.environ.get("LG_MODEL_TYPE") or "logistic"}
    if demo:
        private_environment["MLFLOW_REGISTRY_URI"] = "http://mlflow-demo-registry:5000"
        # Simulated data only: an operator may name a demo approver. Production XGBoost
        # promotion goes through the ml-oci workflow, never through a scheduled DAG.
        for name in ("LG_PROMOTION_APPROVED_BY", "LG_PROMOTION_APPROVAL_ID"):
            if os.environ.get("LG_DEMO_" + name[3:]):
                model_environment[name] = os.environ["LG_DEMO_" + name[3:]]
    return DockerOperator(
        task_id=task_id,
        doc_md=DOCS[task_id],
        image=os.environ.get("LG_ML_IMAGE", ""),
        entrypoint=["python", ML_ENTRYPOINT],
        command=["--mode", mode, "--run-id", f"af-{token}-{task_id}-{{{{ ti.try_number }}}}"],
        environment={
            "LEARNGUARD_DATA_DIR": data_dir,
            "LEARNGUARD_ARTIFACTS_DIR": str(ARTIFACTS),
            "LEARNGUARD_CUTOFF_DAY": os.environ.get("LEARNGUARD_CUTOFF_DAY", "27"),
            "LG_REPLAY_RUN_ID": replay_id,
            "LEARNGUARD_LABELS": labels,
            "MPLCONFIGDIR": "/tmp/learnguard-matplotlib",
            "MLFLOW_TRACKING_URI": "http://mlflow:5000",
            "MLFLOW_EXPERIMENT_NAME": "learnguard-demo" if demo else "learnguard-early-warning",
            **model_environment,
        },
        private_environment=private_environment,
        mounts=mounts,
        docker_url="tcp://docker-socket-proxy:2375",
        api_version="auto",
        network_mode="lg_backend_net",
        mount_tmp_dir=False,
        auto_remove="force",
        mem_limit="8g",
        cpus=2.0,
        pool="lg_ml_worker",
        retries=0,
        timeout=3600,
        execution_timeout=timedelta(hours=1),
    )


def build_dag(dag_id, *, demo):
    params = {"force_retrain": Param(False, type="boolean")}
    if demo:
        params.update({
            "scenario": Param(SCENARIOS[0], enum=list(SCENARIOS)),
            "sim_run_id": Param("demo", type="string", pattern=RUN_ID_PATTERN),
            "drift_week": Param(3, type="integer", minimum=1, maximum=4),
            "drift_magnitude": Param(1.0, type="number", exclusiveMinimum=0, maximum=10),
            "labels": Param("available", enum=["available", "pending"]),
        })

    with DAG(
        dag_id,
        description="Điều phối chất lượng dữ liệu, drift và champion/challenger của LearnGuard",
        schedule=None,
        is_paused_upon_creation=not demo,
        start_date=datetime(2025, 1, 1, tzinfo=UTC),
        catchup=False,
        max_active_runs=1,
        params=params,
        default_args={"retries": 1, "retry_delay": timedelta(seconds=20)},
        tags=["learnguard", "demo" if demo else "batch"],
    ) as dag:
        def task(operator, task_id, function, **kwargs):
            return operator(task_id=task_id, doc_md=DOCS[task_id], python_callable=function, **kwargs)

        sensor = task(
            PythonSensor, "stream_ingest_sensor", ingest_sensor, op_kwargs={"demo": demo},
            mode="reschedule", poke_interval=10, timeout=600,
        )
        gate = task(BranchPythonOperator, "data_contract_gate", data_gate, op_kwargs={"demo": demo})
        drift = ml_task("drift_check", demo=demo, mode="detect-only")
        branch = task(BranchPythonOperator, "branch_on_drift", branch_drift)
        mode = "{{ 'force-retrain' if ti.xcom_pull(task_ids='data_contract_gate', key='lg_config')['force_retrain'] else 'auto' }}"
        retrain = ml_task("retrain", demo=demo, mode=mode)
        release = task(PythonOperator, "promote_or_reject", promote_or_reject)
        isolated = task(
            PythonOperator, "quarantine", quarantine, trigger_rule="none_failed_min_one_success",
        )
        skipped = task(PythonOperator, "no_action", no_action)
        notification = task(
            PythonOperator, "notify", notify, trigger_rule="none_failed_min_one_success",
        )

        sensor >> gate >> drift >> branch
        gate >> isolated
        branch >> [retrain, isolated, skipped]
        retrain >> release
        [release, isolated, skipped] >> notification
    return dag
