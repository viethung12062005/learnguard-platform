"""Schedule the Kafka-fed demo workflow on demand."""

from airflow.sdk import DAG

from lg_dag import build_dag

dag: DAG = build_dag("learnguard_drift_retrain", demo=True)
