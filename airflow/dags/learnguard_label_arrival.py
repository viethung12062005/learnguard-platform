"""Trigger the demo retraining DAG once for every newly arrived label batch."""

import os
from datetime import UTC, datetime, timedelta

from airflow.providers.standard.operators.python import PythonOperator
from airflow.providers.standard.operators.trigger_dagrun import TriggerDagRunOperator
from airflow.sdk import DAG
from lg_labels import mark_processed, pending_label_batches


def _find():
    return pending_label_batches()


def _mark(ti):
    mark_processed(ti.xcom_pull(task_ids="find_label_batches") or [])


with DAG(
    "learnguard_label_arrival",
    description="Mỗi lô nhãn mới kích hoạt đúng một lượt đánh giá/huấn luyện lại trên bản sao demo",
    schedule=os.environ.get("LG_LABEL_POLL_CRON", "* * * * *"),
    is_paused_upon_creation=False,
    start_date=datetime(2025, 1, 1, tzinfo=UTC),
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 1, "retry_delay": timedelta(seconds=20)},
    tags=["learnguard", "demo", "labels"],
) as dag:
    find = PythonOperator(
        task_id="find_label_batches",
        doc_md="Đọc các lô nhãn mới trong `/mnt/data/lake/labels/` có cohort đã hoàn tất.",
        python_callable=_find,
    )
    # Run IDs derive from the batch ID, so a batch can never start a second run.
    trigger = TriggerDagRunOperator.partial(
        task_id="trigger_retrain",
        doc_md="Kích hoạt `learnguard_drift_retrain` với run ID `labels-<batch_id>`.",
        trigger_dag_id="learnguard_drift_retrain",
        skip_when_already_exists=True,
        wait_for_completion=False,
    ).expand_kwargs(find.output)
    mark = PythonOperator(
        task_id="mark_processed",
        doc_md="Chuyển lô nhãn đã xử lý sang `labels/done/`.",
        python_callable=_mark,
        trigger_rule="none_failed",
    )
    find >> trigger >> mark
