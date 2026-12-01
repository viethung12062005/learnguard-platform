"""Production path on real OULAD. Trigger manually."""

from airflow.sdk import DAG

from lg_dag import build_dag

dag: DAG = build_dag("learnguard_weekly_batch", demo=False)
