"""XGBoost champion: approval gate, release, scoring, rollback and settings."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("xgboost")
pytest.importorskip("shap")
pytest.importorskip("learnguard.ml.xgboost_training")

from deploy.ml import xgboost_release
from deploy.ml.data_simulator import generate_oulad_dataset
from deploy.ml.retrain_pipeline import (
    load_active_release_pointer,
    run_continual_pipeline,
)
from deploy.ml.seed_demo_champion import seed_champion
from deploy.ml.xgboost_release import APPROVAL_ID_ENV, APPROVER_ENV, resolve_model_type

XGB = "xgboost.sklearn.XGBClassifier"


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    for name in (APPROVER_ENV, APPROVAL_ID_ENV, "LG_MODEL_TYPE", "MLFLOW_TRACKING_URI", "LEARNGUARD_PG_DSN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LG_DATA_SOURCE", "test")  # the seed script sets it; restore afterwards


def _approve(monkeypatch):
    monkeypatch.setenv(APPROVER_ENV, "github-production:reviewer")
    monkeypatch.setenv(APPROVAL_ID_ENV, "github-run:1/1")


@pytest.fixture(scope="module")
def cohorts(tmp_path_factory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("cohorts")
    paths = {}
    for name in ("baseline_no_drift", "gradual_covariate_drift"):
        paths[name] = root / name
        generate_oulad_dataset(paths[name], name, students_per_presentation=260, seed=42)
    return paths


def _champion(artifacts: Path) -> dict:
    return load_active_release_pointer(artifacts)["current_release"]


def test_model_type_setting(monkeypatch):
    assert resolve_model_type() == "logistic"
    monkeypatch.setenv("LG_MODEL_TYPE", "XGBoost")
    assert resolve_model_type() == "xgboost"
    assert resolve_model_type("logistic") == "logistic"
    with pytest.raises(ValueError, match="model_type_unsupported"):
        resolve_model_type("random_forest")


def test_xgboost_needs_approval_then_serves_scores_and_rolls_back(tmp_path, cohorts, monkeypatch):
    artifacts = tmp_path / "artifacts"
    data = cohorts["gradual_covariate_drift"]
    code, _ = run_continual_pipeline(cohorts["baseline_no_drift"], artifacts, run_id="boot")
    assert code == 0
    logistic = _champion(artifacts)["release_id"]

    # An approver without an approval id is no approval: gates run, nothing is released.
    monkeypatch.setenv(APPROVER_ENV, "someone")
    code, report = run_continual_pipeline(data, artifacts, run_id="unapproved", model_type="xgboost")
    assert code == 1
    assert report.outcome == "REJECT_CHALLENGER_KEEP_CHAMPION"
    assert "no production approval" in report.details
    assert _champion(artifacts)["release_id"] == logistic
    assert not (artifacts / "model-releases" / "release-unapproved").exists()

    _approve(monkeypatch)
    code, report = run_continual_pipeline(data, artifacts, run_id="xgb", model_type="xgboost")
    assert (code, report.outcome) == (0, "PROMOTE_CHALLENGER")
    champion = _champion(artifacts)
    assert champion["model_type"] == XGB
    assert champion["approved_by"] == "github-production:reviewer"
    release = Path(champion["release_dir"])
    manifest = json.loads((release / "release.manifest.json").read_text())
    assert manifest["release_status"] == "production"
    assert manifest["rollback_release_id"] == "release-xgb-logistic"
    batch = pd.read_parquet(Path(report.prediction_batch_dir) / "predictions.parquet")
    assert set(batch["model_version"]) == {champion["model_version"]}
    signals = json.loads(batch["top_signals_json"].iloc[0])
    assert 0 < len(signals) <= 5
    assert {"feature_name", "contribution", "direction"} <= set(signals[0])

    # Scoring only, with the XGBoost champion.
    monkeypatch.delenv(APPROVAL_ID_ENV)
    code, scored = run_continual_pipeline(
        data, artifacts, run_id="score", model_type="xgboost", labels_pending=True,
    )
    assert (code, scored.outcome) == (0, "SCORED_WITH_CHAMPION")
    assert scored.scored_rows > 0

    # Previous champion first, then back to XGBoost, then the embedded fallback by id.
    code, back = run_continual_pipeline(data, artifacts, mode="rollback", run_id="rb1")
    assert (code, back.active_release_id) == (0, logistic)
    code, forward = run_continual_pipeline(
        data, artifacts, mode="rollback", run_id="rb2", target_release_id="release-xgb",
    )
    assert (code, forward.active_release_id) == (0, "release-xgb")
    code, fallback = run_continual_pipeline(
        data, artifacts, mode="rollback", run_id="rb3", target_release_id="release-xgb-logistic",
    )
    assert (code, fallback.active_release_id) == (0, "release-xgb-logistic")


def test_tampered_xgboost_champion_is_not_scored(tmp_path, cohorts, monkeypatch):
    artifacts = tmp_path / "artifacts"
    data = cohorts["gradual_covariate_drift"]
    assert run_continual_pipeline(cohorts["baseline_no_drift"], artifacts, run_id="boot")[0] == 0
    _approve(monkeypatch)
    assert run_continual_pipeline(data, artifacts, run_id="xgb", model_type="xgboost")[0] == 0

    decision = Path(_champion(artifacts)["release_dir"]) / "promotion_decision.json"
    decision.write_text(decision.read_text().replace("github-production:reviewer", "x"))
    with pytest.raises(ValueError, match="hash_mismatch"):
        run_continual_pipeline(data, artifacts, run_id="score", labels_pending=True)


def test_seeding_xgboost_without_approval_is_refused(tmp_path):
    assert seed_champion(tmp_path / "artifacts", "seed", model_type="xgboost") == 2
    assert load_active_release_pointer(tmp_path / "artifacts") is None


def test_cold_start_is_always_logistic(tmp_path, cohorts, monkeypatch):
    _approve(monkeypatch)
    artifacts = tmp_path / "artifacts"
    code, report = run_continual_pipeline(
        cohorts["baseline_no_drift"], artifacts, run_id="boot", model_type="xgboost",
    )
    assert (code, report.outcome) == (0, "BOOTSTRAPPED_CHAMPION")
    assert _champion(artifacts)["model_type"].endswith("LogisticRegression")


def test_rejected_xgboost_challenger_keeps_logistic_even_when_approved(tmp_path, cohorts, monkeypatch):
    artifacts = tmp_path / "artifacts"
    assert run_continual_pipeline(cohorts["baseline_no_drift"], artifacts, run_id="boot")[0] == 0
    _approve(monkeypatch)
    code, report = run_continual_pipeline(
        cohorts["gradual_covariate_drift"], artifacts, run_id="strict",
        model_type="xgboost", min_roc_auc=0.9999,
    )
    assert (code, report.outcome) == (1, "REJECT_CHALLENGER_KEEP_CHAMPION")
    assert "gate failure" in report.details
    assert _champion(artifacts)["release_id"] == "release-boot"


def test_tied_xgboost_scores_fail_the_alert_budget_gate(tmp_path, cohorts, monkeypatch):
    artifacts = tmp_path / "artifacts"
    assert run_continual_pipeline(cohorts["baseline_no_drift"], artifacts, run_id="boot")[0] == 0
    champion = _champion(artifacts)

    class Tied:
        def predict_positive_proba(self, frame):
            return np.full(len(frame), 0.5)

    monkeypatch.setattr(xgboost_release, "load_scoring_model", lambda *_: Tied())
    check = xgboost_release.alert_budget_scalar_check(
        Path(champion["model_dir"]), Path(champion["preprocessing_dir"]),
        Path(champion["baseline_snapshot_path"]),
    )
    assert (check.id, check.status) == ("alert_budget_scalar", "fail")


def test_seeding_xgboost_with_approval_ends_with_a_released_or_a_logistic_champion(tmp_path, monkeypatch):
    # Whether the seed cohort passes depends on the pinned XGBoost build; either way nothing is forced.
    _approve(monkeypatch)
    artifacts = tmp_path / "artifacts"
    code = seed_champion(artifacts, "seed", model_type="xgboost")
    champion = _champion(artifacts)
    if code == 0:
        assert champion["release_id"] == "release-seed-xgb"
        assert load_active_release_pointer(artifacts)["previous_release"]["release_id"] == "release-seed"
    else:
        assert (code, champion["release_id"]) == (1, "release-seed")
