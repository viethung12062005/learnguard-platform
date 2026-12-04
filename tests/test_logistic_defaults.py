from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_run_ml_uses_logistic_when_env_and_flag_are_unset():
    script = (ROOT / "scripts/oci/run-ml.sh").read_text(encoding="utf-8")
    assert 'MODEL_TYPE="${MODEL_TYPE:-logistic}"' in script


def test_compose_defaults_ml_worker_to_logistic():
    compose = yaml.safe_load(
        (ROOT / "deploy/digitalocean/docker-compose.prod.yml").read_text(encoding="utf-8")
    )
    assert compose["services"]["ml-worker"]["environment"]["LG_MODEL_TYPE"] == "${LG_MODEL_TYPE:-logistic}"


def test_airflow_demo_passes_through_logistic_default():
    compose = yaml.safe_load(
        (ROOT / "deploy/digitalocean/docker-compose.demo-airflow.yml").read_text(encoding="utf-8")
    )
    assert compose["x-airflow-env"]["LG_MODEL_TYPE"] == "${LG_MODEL_TYPE:-logistic}"
