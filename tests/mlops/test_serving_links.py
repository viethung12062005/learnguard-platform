"""Stable serving and monitoring paths that the API reads through a read-only mount."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

from deploy.ml.serving_links import (
    backfill,
    copy_canonical_snapshot,
    publish_evaluation_report,
    publish_monitoring_report,
    publish_serving_links,
)

SERVED = {
    "model/model.manifest.json": "model",
    "preprocessing/preprocessor.manifest.json": "preprocessor",
    "scoring/snapshot.parquet": "scoring",
    "scoring/snapshot.ledger.json": "scoring-ledger",
    "training/snapshot.parquet": "training",
    "training/snapshot.ledger.json": "training-ledger",
}


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _release(artifacts: Path, name: str) -> dict[str, str]:
    release = artifacts / "model-releases" / name
    _write(release / "model" / "model.manifest.json", "model")
    _write(release / "preprocessor" / "preprocessor.manifest.json", "preprocessor")
    snapshot = _write(artifacts / "snapshots" / name / "snapshot.parquet", "training")
    _write(snapshot.with_name("snapshot.ledger.json"), "training-ledger")
    return {
        "release_id": name,
        "model_dir": str(release / "model"),
        "preprocessing_dir": str(release / "preprocessor"),
        "baseline_snapshot_path": str(snapshot),
    }


def _snapshot(artifacts: Path, run_id: str, text: str = "scoring") -> Path:
    path = _write(artifacts / "snapshots" / run_id / "snapshot.parquet", text)
    _write(path.with_name("snapshot.ledger.json"), f"{text}-ledger")
    return path


def _read_all(serving: Path) -> dict[str, str]:
    return {name: (serving / name).read_text(encoding="utf-8") for name in SERVED}


def test_links_are_relative_so_every_mount_of_the_artifacts_resolves_them(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    publish_serving_links(artifacts, _release(artifacts, "r1"), _snapshot(artifacts, "run-1"))

    moved = tmp_path / "elsewhere"
    shutil.move(artifacts, moved)

    assert _read_all(moved / "serving") == SERVED


def test_republishing_repoints_atomically_and_prunes_old_versions(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    entry = _release(artifacts, "r1")
    for index in range(4):
        text = f"cohort-{index}"
        publish_serving_links(artifacts, entry, _snapshot(artifacts, f"run-{index}", text))
        assert (artifacts / "serving" / "scoring" / "snapshot.parquet").read_text() == text

    assert (artifacts / "serving").is_symlink()
    # The current version and the one an in-flight request may still be reading.
    versions = [p for p in artifacts.glob(".serving-*") if p.is_dir() and not p.is_symlink()]
    assert len(versions) == 2


def test_display_facts_sidecar_is_served_next_to_the_scoring_snapshot(tmp_path: Path) -> None:
    """The ML pin finds it by the snapshot's own name, without resolving the symlink."""
    artifacts = tmp_path / "artifacts"
    entry = _release(artifacts, "r1")
    scoring = _snapshot(artifacts, "run-1")
    _write(scoring.with_name("snapshot.display_facts.parquet"), "facts")
    served = artifacts / "serving" / "scoring" / "snapshot.display_facts.parquet"

    publish_serving_links(artifacts, entry, scoring)
    assert served.read_text() == "facts"

    # An older ML pin writes no sidecar: still served, and no other cohort's facts remain.
    publish_serving_links(artifacts, entry, _snapshot(artifacts, "run-2"))
    assert not os.path.lexists(served)


def test_canonical_snapshot_copy_carries_its_own_display_facts(tmp_path: Path) -> None:
    canonical = tmp_path / "feature_snapshot_m2"
    first = _snapshot(tmp_path, "run-1")
    _write(first.with_name("snapshot.display_facts.parquet"), "facts")

    copy_canonical_snapshot(first, first.with_name("snapshot.ledger.json"), canonical)
    assert (canonical / "snapshot.display_facts.parquet").read_text() == "facts"

    second = _snapshot(tmp_path, "run-2", "next")
    copy_canonical_snapshot(second, second.with_name("snapshot.ledger.json"), canonical)
    assert sorted(p.name for p in canonical.iterdir()) == ["snapshot.ledger.json", "snapshot.parquet"]
    assert (canonical / "snapshot.parquet").read_text() == "next"


def test_an_incomplete_release_removes_the_serving_path_instead_of_serving_an_old_model(
    tmp_path: Path,
) -> None:
    artifacts = tmp_path / "artifacts"
    publish_serving_links(artifacts, _release(artifacts, "r1"), _snapshot(artifacts, "run-1"))
    broken = _release(artifacts, "r2")
    shutil.rmtree(broken["model_dir"])

    with pytest.raises(FileNotFoundError):
        publish_serving_links(artifacts, broken, _snapshot(artifacts, "run-2"))

    assert not os.path.lexists(artifacts / "serving")


def test_monitoring_report_is_a_plain_copy_at_a_stable_path(tmp_path: Path) -> None:
    source = _write(tmp_path / "drift-reports" / "run-1" / "drift_report.json", '{"run_id": "run-1"}')

    target = publish_monitoring_report(tmp_path, source, "drift_report.json")

    assert target == tmp_path / "monitoring" / "drift_report.json"
    assert not target.is_symlink()
    assert json.loads(target.read_text()) == {"run_id": "run-1"}
    assert list(target.parent.iterdir()) == [target]


def test_evaluation_report_follows_the_active_release_and_never_describes_another_model(
    tmp_path: Path,
) -> None:
    source = _write(tmp_path / "evaluations" / "run-1" / "model_evaluation_report.json", '{"run_id": "run-1"}')
    published = tmp_path / "monitoring" / "evaluation_report.json"

    publish_evaluation_report(tmp_path, {"release_id": "release-run-1"})
    assert published.read_bytes() == source.read_bytes()

    # A release without its own report (older ML pin, or a rollback to one) is "not available".
    publish_evaluation_report(tmp_path, {"release_id": "release-run-0"})
    assert not published.exists()


@pytest.mark.parametrize("module_present", [True, False])
def test_scorecard_run_carries_the_model_report_only_when_the_ml_pin_provides_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module_present: bool,
) -> None:
    from deploy.ml.behavioral_gate import publish_all_evaluation_scorecards

    module = None
    if module_present:
        module = types.ModuleType("learnguard.evaluation.model_report")
        module.REPORT_FILENAME = "model_evaluation_report.json"
        module.build_model_evaluation_report = lambda card: (
            {"run_id": card["run_id"], "value": float("nan")} if card["subject"] == "ml" else None
        )
    # `None` in sys.modules makes the import raise, as with an ML pin that lacks the module.
    monkeypatch.setitem(sys.modules, "learnguard.evaluation.model_report", module)
    card = types.SimpleNamespace(
        subject="ml", worst_status=lambda: "pass",
        to_dict=lambda: {"subject": "ml", "run_id": "run-1"},
    )

    target = publish_all_evaluation_scorecards(tmp_path, "run-1", [card])

    report = target / "model_evaluation_report.json"
    assert report.is_file() is module_present
    if module_present:
        assert json.loads(report.read_text()) == {"run_id": "run-1", "value": None}
        manifest = json.loads((target / "manifest.json").read_text())
        assert list(manifest["reports"]) == [report.name]


def test_backfill_publishes_an_existing_champion_with_its_latest_scored_cohort(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    entry = _release(artifacts, "r1")
    _write(artifacts / "model-releases" / "active_release.json", json.dumps({"current_release": entry}))
    _snapshot(artifacts, "run-2")
    for order, run_id in enumerate(("r1", "run-2")):
        batch = artifacts / "prediction-batches" / run_id
        _write(batch / "success.json", "{}")
        os.utime(batch / "success.json", (1000 + order, 1000 + order))
    report = _write(artifacts / "drift-reports" / "run-2" / "drift_report.json", '{"run_id": "run-2"}')
    _write(report.with_name("success.json"), "{}")

    backfill(artifacts)

    assert _read_all(artifacts / "serving") == SERVED
    assert json.loads((artifacts / "monitoring" / "drift_report.json").read_text())["run_id"] == "run-2"
    # No behavioral scorecard exists, so none is invented.
    assert not (artifacts / "monitoring" / "eval_behavioral.json").exists()


def test_backfill_keeps_the_published_cohort_of_the_current_champion(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    entry = _release(artifacts, "r1")
    _write(artifacts / "model-releases" / "active_release.json", json.dumps({"current_release": entry}))
    publish_serving_links(artifacts, entry, _snapshot(artifacts, "run-9"))

    backfill(artifacts)

    assert (artifacts / "serving" / "scoring" / "snapshot.parquet").read_text() == "scoring"


def test_backfill_without_a_champion_does_nothing(tmp_path: Path) -> None:
    backfill(tmp_path)

    assert list(tmp_path.iterdir()) == []


def test_pipeline_serving_paths_run_the_pinned_rescore_module(tmp_path: Path) -> None:
    """Promotion, champion scoring and rollback must leave paths `learnguard.ml.rescore` accepts."""
    from deploy.ml.data_simulator import generate_oulad_dataset
    from deploy.ml.retrain_pipeline import run_continual_pipeline

    artifacts = tmp_path / "artifacts"
    data = tmp_path / "base"
    generate_oulad_dataset(data, scenario="baseline_no_drift", seed=42)
    serving = artifacts / "serving"

    code, report = run_continual_pipeline(data, artifacts, mode="auto", run_id="serve-1")
    assert (code, report.outcome) == (0, "BOOTSTRAPPED_CHAMPION")
    _rescore_matches_batch(serving, Path(report.prediction_batch_dir))
    first_model = (serving / "model").resolve()
    behavioral = artifacts / "monitoring" / "eval_behavioral.json"
    assert behavioral.read_bytes() == (artifacts / "evaluations" / "serve-1" / "eval_behavioral.json").read_bytes()

    code, report = run_continual_pipeline(data, artifacts, mode="auto", run_id="serve-2")
    assert (code, report.outcome) == (0, "SCORED_WITH_CHAMPION")
    assert (serving / "model").resolve() == first_model
    assert (serving / "scoring" / "snapshot.parquet").resolve() == Path(report.snapshot_path).resolve()
    # Served exactly when the ML pin writes it (an older pin writes none).
    facts = Path(report.snapshot_path).with_name("snapshot.display_facts.parquet")
    assert (serving / "scoring" / facts.name).is_file() is facts.is_file()
    drift = json.loads((artifacts / "monitoring" / "drift_report.json").read_text())
    assert drift["run_id"] == "serve-2"
    _rescore_matches_batch(serving, Path(report.prediction_batch_dir))

    code, report = run_continual_pipeline(data, artifacts, mode="force-retrain", run_id="serve-3")
    assert (code, report.outcome) == (0, "PROMOTE_CHALLENGER")
    assert (serving / "model").resolve() != first_model

    code, report = run_continual_pipeline(data, artifacts, mode="rollback", run_id="serve-4")
    assert code == 0
    assert (serving / "model").resolve() == first_model
    _rescore_matches_batch(serving, Path(report.prediction_batch_dir))


def _rescore_matches_batch(serving: Path, batch_dir: Path) -> None:
    import pandas as pd

    predictions = next(batch_dir.glob("predictions*"))
    frame = (pd.read_parquet(predictions) if predictions.suffix == ".parquet"
             else pd.read_json(predictions, lines=predictions.suffix == ".jsonl"))
    row = frame[frame["risk_score"].notna()].iloc[0]
    request = {key: str(row[key]) for key in ("code_module", "code_presentation", "student_key", "split")}
    request |= {"threshold": float(row["threshold"]), "cutoff_day": int(row["cutoff_day"])}
    result = subprocess.run(
        [sys.executable, "-m", "learnguard.ml.rescore",
         "--snapshot", str(serving / "scoring" / "snapshot.parquet"),
         "--model-dir", str(serving / "model"),
         "--preprocessing-dir", str(serving / "preprocessing"),
         "--training-snapshot", str(serving / "training" / "snapshot.parquet")],
        check=False, input=json.dumps(request), text=True, capture_output=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["risk_score"] == pytest.approx(float(row["risk_score"]))


class _TrajectoryFake:
    """Stands in for `learnguard.ml.trajectory`; the store has no `ensure_schema` on purpose."""

    def __init__(self, rows_path: Path, fail: bool = False) -> None:
        self.calls: list[tuple] = []
        self.written: list[int] = []
        self.closed = False
        fake = self

        def run_trajectory(processed_dir, artifacts_dir, run_id, *, day27_predictions):
            fake.calls.append((processed_dir, artifacts_dir, run_id, day27_predictions))
            if fail:
                raise ValueError("trajectory_leakage_audit_failed:day=13")
            return types.SimpleNamespace(rows_path=rows_path)

        class TrajectoryStore:
            def __init__(self, dsn: str) -> None:
                self.dsn = dsn

            def write(self, frame) -> int:
                fake.written.append(len(frame))
                return len(frame)

            def close(self) -> None:
                fake.closed = True

        self.module = types.ModuleType("learnguard.ml.trajectory")
        self.module.run_trajectory = run_trajectory
        self.module.TrajectoryStore = TrajectoryStore


@pytest.mark.parametrize(
    ("dsn", "fail", "present", "written"),
    [("postgresql://x", False, True, [2]), ("", False, True, []),
     ("postgresql://x", True, True, []), ("postgresql://x", False, False, [])],
)
def test_trajectory_is_published_after_scoring_and_never_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dsn: str, fail: bool, present: bool, written: list,
) -> None:
    import pandas as pd

    from deploy.ml import retrain_pipeline

    rows = tmp_path / "trajectory.parquet"
    pd.DataFrame({"cutoff_day": [13, 27]}).to_parquet(rows)
    fake = _TrajectoryFake(rows, fail=fail)
    monkeypatch.setitem(sys.modules, "learnguard.ml.trajectory", fake.module if present else None)
    monkeypatch.delenv("LEARNGUARD_PG_DSN", raising=False)
    scoring = types.SimpleNamespace(
        status="ok", database_write_allowed=True, output_path=tmp_path / "predictions.parquet",
    )

    retrain_pipeline._publish_trajectory(tmp_path, tmp_path / "ingest", "run-1", scoring, dsn)

    assert fake.written == written
    assert fake.closed is bool(written)
    if written:
        assert fake.calls == [(tmp_path / "ingest", tmp_path, "run-1", scoring.output_path)]


def test_backfill_looks_past_a_newer_run_that_has_no_behavioral_card(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    entry = _release(artifacts, "r1")
    _write(artifacts / "model-releases" / "active_release.json", json.dumps({"current_release": entry}))
    older = artifacts / "evaluations" / "monitoring-1"
    _write(older / "eval_behavioral.json", '{"run_id": "monitoring-1"}')
    # `evaluate release` publishes data/ML/LLM cards only, in a newer run directory.
    newer = artifacts / "evaluations" / "monitoring-1-release"
    for order, run in enumerate((older, newer)):
        _write(run / "success.json", "{}")
        os.utime(run / "success.json", (1000 + order, 1000 + order))

    backfill(artifacts)

    published = artifacts / "monitoring" / "eval_behavioral.json"
    assert json.loads(published.read_text())["run_id"] == "monitoring-1"
