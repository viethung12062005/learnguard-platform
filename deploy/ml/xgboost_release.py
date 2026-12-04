#!/usr/bin/env python3
"""XGBoost champion support for the platform ml-worker.

Upstream allows an XGBoost production release only with: a validation benchmark and evaluation
artifact, a passing ML gate against a Logistic release of the same snapshot (the embedded rollback
release) and a promotion decision that names a human approver. This module builds that evidence.
It never invents an approver: without `LG_PROMOTION_APPROVED_BY` and `LG_PROMOTION_APPROVAL_ID`
no XGBoost release is built.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import joblib
import numpy as np
from learnguard.data.loading import load_snapshot_partitions
from learnguard.evaluation.ml_gate import run_ml_gate
from learnguard.evaluation.scorecard import GateCheck
from learnguard.ml.adapters import LOGISTIC_MODEL_TYPE, XGBoostScoringModel
from learnguard.ml.benchmark import run_benchmark
from learnguard.ml.evaluation import select_alert_budget_threshold
from learnguard.ml.model_interface import load_scoring_model
from learnguard.ml.preprocessing import _file_hash, _prepare_split
from learnguard.ml.release import (
    ALERT_BUDGET_FRACTION,
    MAX_ALERT_BUDGET_DEVIATION,
    PROMOTION_DECISION_SCHEMA_VERSION,
    build_model_release,
    build_validation_evaluation_artifact,
    load_and_verify_model_release,
)
from learnguard.ml.scoring import _pseudonymous_key
from learnguard.ml.xgboost_training import (
    XGBOOST_MODEL_FILENAME,
    XGBOOST_MODEL_TYPE,
    LoadedXGBoostModel,
)
from xgboost import XGBClassifier

from deploy.ml.behavioral_gate import publish_all_evaluation_scorecards

MODEL_TYPES = ("logistic", "xgboost")
MODEL_TYPE_ENV = "LG_MODEL_TYPE"
APPROVER_ENV = "LG_PROMOTION_APPROVED_BY"
APPROVAL_ID_ENV = "LG_PROMOTION_APPROVAL_ID"


def resolve_model_type(value: str | None = None) -> str:
    """The model type new challengers are trained with; unset means Logistic."""
    chosen = (value or os.environ.get(MODEL_TYPE_ENV) or "logistic").strip().lower()
    if chosen not in MODEL_TYPES:
        raise ValueError(f"model_type_unsupported:{chosen}")
    return chosen


def production_approval() -> tuple[str, str] | None:
    """(approver, approval id) handed over by an approved workflow, or None."""
    approver = os.environ.get(APPROVER_ENV, "").strip()
    approval_id = os.environ.get(APPROVAL_ID_ENV, "").strip()
    return (approver, approval_id) if approver and approval_id else None


def run_rollback_gate(
    model_dir: Path,
    preprocessing_dir: Path,
    snapshot_path: Path,
    fallback: dict[str, Any],
    run_id: str,
    min_roc_auc: float,
) -> Any:
    """Upstream ML gate of the XGBoost challenger against its Logistic rollback release."""
    return run_ml_gate(
        model_dir,
        preprocessing_dir,
        snapshot_path,
        run_id=run_id,
        min_roc_auc=min_roc_auc,
        baseline_model_dir=Path(fallback["model_dir"]),
        baseline_preprocessing_artifact_dir=Path(fallback["preprocessing_dir"]),
    )


def alert_budget_scalar_check(
    model_dir: Path, preprocessing_dir: Path, snapshot_path: Path
) -> GateCheck:
    """Upstream refuses a release whose scalar threshold cannot realise the Top-20% budget.

    Tree ensembles can tie many validation scores; report that as a failed gate up front.
    """
    model = load_scoring_model(model_dir, snapshot_path, preprocessing_dir)
    selected = load_snapshot_partitions(snapshot_path, ("validation",))
    prepared = _prepare_split("validation", selected.frame("validation"))
    scores = np.asarray(model.predict_positive_proba(prepared.X), dtype=np.float64)
    keys = prepared.keys.copy()
    keys["student_key"] = [
        _pseudonymous_key(str(module), str(presentation), student)
        for module, presentation, student in zip(
            keys["code_module"], keys["code_presentation"], keys["id_student"], strict=True
        )
    ]
    budget = select_alert_budget_threshold(scores, keys, ALERT_BUDGET_FRACTION)
    allowed = max(MAX_ALERT_BUDGET_DEVIATION, 1.0 / max(len(scores), 1))
    status = "pass" if budget.absolute_deviation <= allowed else "fail"
    observed = {
        "realized_alert_rate": budget.realized_alert_rate,
        "absolute_deviation": budget.absolute_deviation,
        "boundary_tie_count": budget.boundary_tie_count,
    }
    return GateCheck(
        "alert_budget_scalar",
        "One scalar threshold realises the validation Top-20% alert budget",
        status, observed, f"absolute deviation <= {allowed:.4f}",
        f"realized alert rate {budget.realized_alert_rate:.4f} for target {ALERT_BUDGET_FRACTION}",
    )


def package_xgboost_release(
    snapshot_path: Path,
    model_dir: Path,
    preprocessing_dir: Path,
    artifacts: Path,
    run_id: str,
    release_id: str,
    fallback: dict[str, Any],
    rollback_card: Any,
    approval: tuple[str, str],
) -> dict[str, Any]:
    """Build the governed XGBoost production release and return its pointer entry."""
    approver, approval_id = approval
    gate_dir = publish_all_evaluation_scorecards(
        artifacts / "governance" / run_id, run_id, [rollback_card]
    )
    benchmark = run_benchmark(
        snapshot_path, preprocessing_dir, artifacts, run_id=run_id,
        evaluation_scope="validation_only",
    )
    evaluation = build_validation_evaluation_artifact(
        snapshot_path, benchmark.artifact_dir, model_dir, preprocessing_dir,
        artifacts, run_id=run_id,
    )
    report = _json(evaluation.artifact_dir / "evaluation_report.json")
    model = _json(model_dir / "model.manifest.json")
    fallback_root = Path(fallback["release_dir"])
    fallback_model_manifest = Path(fallback["model_dir"]) / "model.manifest.json"
    decision = {
        "schema_version": PROMOTION_DECISION_SCHEMA_VERSION,
        "decision_id": approval_id,
        "approved_by": approver,
        "approved_at": datetime.now(UTC).isoformat(),
        "basis": "operational_primary_validation_only",
        "acknowledges_consumed_holdout": True,
        "scientific_superiority_claim": False,
        "model_type": model["model_type"],
        "model_version": model["model_semantic_version"],
        "model_contract_hash": model["model_contract_hash"],
        "snapshot_version": model["snapshot_version"],
        "preprocessor_version": model["preprocessor_version"],
        "benchmark_manifest_sha256": report["validation_benchmark_manifest_sha256"],
        "evaluation_manifest_sha256": _file_hash(evaluation.artifact_dir / "manifest.json"),
        "ml_gate_manifest_sha256": _file_hash(gate_dir / "manifest.json"),
        "rollback_release_id": fallback["release_id"],
        "rollback_release_manifest_sha256": _file_hash(fallback_root / "release.manifest.json"),
        "rollback_model_version": fallback["model_version"],
        "rollback_model_manifest_sha256": _file_hash(fallback_model_manifest),
        "rollback_model_artifact_sha256": _json(fallback_model_manifest)["model_artifact_sha256"],
    }
    decision_path = artifacts / "governance" / run_id / "promotion_decision.json"
    decision_path.write_text(json.dumps(decision, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    built = build_model_release(
        snapshot_path, model_dir, preprocessing_dir, evaluation.artifact_dir, artifacts,
        run_id=release_id, release_status="production", promotion_decision_path=decision_path,
        ml_gate_artifact_dir=gate_dir, rollback_release_artifact_dir=fallback_root,
    )
    verified = load_and_verify_model_release(built.artifact_dir, snapshot_path)
    return {
        "release_id": verified.release_id,
        "release_dir": str(built.artifact_dir),
        "model_dir": str(verified.model_artifact_dir),
        "preprocessing_dir": str(verified.preprocessing_artifact_dir),
        "model_type": XGBOOST_MODEL_TYPE,
        "model_version": verified.model_version,
        "preprocessor_version": built.preprocessor_version,
        "snapshot_version": verified.snapshot_version,
        "baseline_snapshot_path": str(snapshot_path),
        "production_threshold": verified.production_threshold,
        "approved_by": approver,
        "approval_id": approval_id,
        "logistic_fallback": fallback,
        "promoted_at": datetime.now(UTC).isoformat(),
    }


def load_xgboost_champion(champion_release: dict[str, Any]) -> XGBoostScoringModel:
    """Load a released XGBoost champion for scoring a snapshot it was not trained on.

    The release is verified in full (hashes, governance, rollback release) against its own
    training snapshot; the upstream adapter then supplies probabilities and Tree SHAP.
    """
    release_dir = champion_release.get("release_dir")
    baseline = champion_release.get("baseline_snapshot_path")
    if not release_dir or not baseline:
        raise ValueError("champion_release_unverifiable")
    verified = load_and_verify_model_release(release_dir, baseline)
    if verified.release_status != "production" or verified.database_write_allowed is not True:
        raise ValueError("champion_release_not_production")
    model_dir = verified.model_artifact_dir
    if (
        verified.manifest.get("model_type") != XGBOOST_MODEL_TYPE
        or model_dir.resolve() != Path(champion_release["model_dir"]).resolve()
    ):
        raise ValueError("champion_release_mismatch")
    manifest = dict(_json(model_dir / "model.manifest.json"))
    manifest["artifact_dir"] = str(model_dir.resolve())
    estimator = XGBClassifier()
    estimator.load_model(model_dir / XGBOOST_MODEL_FILENAME)
    transformer = joblib.load(verified.preprocessing_artifact_dir / "preprocessor.joblib")
    return XGBoostScoringModel(LoadedXGBoostModel(estimator, transformer, manifest, None))


def champion_scores(champion_release: dict[str, Any], frame: Any) -> np.ndarray:
    """Positive-class probabilities of the serving champion, Logistic or XGBoost."""
    model_dir = Path(champion_release["model_dir"])
    manifest_path = model_dir / "model.manifest.json"
    model_type = _json(manifest_path).get("model_type") if manifest_path.is_file() else None
    if model_type == XGBOOST_MODEL_TYPE:
        return np.asarray(
            load_xgboost_champion(champion_release).predict_positive_proba(frame), dtype=np.float64
        )
    if model_type not in (None, LOGISTIC_MODEL_TYPE):
        raise ValueError(f"champion_model_type_unsupported:{model_type}")
    estimator = joblib.load(model_dir / "model.joblib")
    transformer = joblib.load(Path(champion_release["preprocessing_dir"]) / "preprocessor.joblib")
    matrix = np.ascontiguousarray(transformer.transform(frame), dtype=np.float64)
    return np.asarray(estimator.predict_proba(matrix)[:, 1], dtype=np.float64)


def _json(path: Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))

