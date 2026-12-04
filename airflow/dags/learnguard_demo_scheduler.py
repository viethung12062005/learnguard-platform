"""Unattended rotating demo scheduler DAG (isolated demo copy only)."""

from airflow.sdk import DAG
from lg_demo_schedule import build_scheduler_dag

dag: DAG = build_scheduler_dag("learnguard_demo_scheduler")
