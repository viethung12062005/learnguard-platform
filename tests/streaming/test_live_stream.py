"""Live stream helpers: day spooling, week boundaries, no leakage, backup, workflow."""

import json
import sys
import types
from pathlib import Path

import pandas as pd
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "deploy/ml"), str(ROOT / "deploy/streaming")]

import live
import live_trajectory as scorer

HEADER = "code_module,code_presentation,id_student,id_site,date,sum_click\n"


def test_spool_keeps_only_the_replayed_presentation_and_days(tmp_path):
    (tmp_path / "studentVle.csv").write_text(
        HEADER + "AAA,2014B,1,2,28,3\nAAA,2014B,1,2,29,4\nAAA,2013J,1,2,28,9\n",
        encoding="utf-8",
    )
    live.spool_days(tmp_path, tmp_path / "work", 28, 28)
    events = (tmp_path / "work/day-28.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["sum_click"] for line in events] == [3]


def test_next_days_covers_one_week_and_resumes_a_partial_one():
    assert scorer.next_days(27) == (28, 34)
    assert scorer.next_days(30) == (31, 34)
    assert scorer.next_days(48) == (49, 55)
    with pytest.raises(ValueError):
        scorer.next_days(55)


def test_features_only_see_streamed_days(tmp_path):
    vle = pd.DataFrame({
        "code_module": ["AAA"] * 3, "code_presentation": ["2013J", "2014B", "2014B"],
        "id_student": [1, 2, 2], "id_site": [1] * 3, "date": [50, 27, 28], "sum_click": [1] * 3,
    })
    seen = scorer.observed_base(vle, 27, 55)
    assert seen[seen.code_presentation == "2014B"].date.tolist() == [27]
    (tmp_path / "day-28.csv").write_text(HEADER + "AAA,2014B,2,1,28,5\n", encoding="utf-8")
    assert scorer.append_day(seen, tmp_path / "day-28.csv", 28).sum_click.sum() == 7
    with pytest.raises(ValueError):
        scorer.append_day(seen, tmp_path / "day-28.csv", 29)


def test_backup_is_written_once_and_only_from_week4_rows(tmp_path):
    path = tmp_path / "backup.jsonl"
    with pytest.raises(ValueError):
        scorer.save_backup(path, ['{"cutoff_day": 34}'])
    scorer.save_backup(path, ['{"cutoff_day": 27}'])
    scorer.save_backup(path, ['{"cutoff_day": 34}'])
    assert scorer.load_backup(path) == ['{"cutoff_day": 27}']


def test_movement_counts_rises_and_new_flags():
    old = pd.DataFrame({"code_module": ["A", "A"], "student_key": ["x", "y"],
                        "risk_score": [0.2, 0.9], "threshold": [0.5, 0.5]})
    new = old.assign(risk_score=[0.7, 0.3])
    moved = scorer.movement(old, new)
    assert (moved["up"], moved["down"], moved["newly_flagged"], moved["unflagged"]) == (1, 1, 1, 1)


def test_workflow_is_manual_approved_and_serialised():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/live-stream-oci.yml").read_text(encoding="utf-8")
    )
    assert list(workflow[True]) == ["workflow_dispatch"]
    assert workflow["concurrency"] == {"group": "oci-ml", "cancel-in-progress": False}
    job = workflow["jobs"]["live-stream"]
    assert job["environment"] == "production"
    assert job["if"] == "github.ref == 'refs/heads/main'"


def test_backup_is_written_atomically_and_never_overwritten(tmp_path):
    path = tmp_path / "live-stream" / "trajectory.jsonl"
    scorer.write_once(path, ['{"a": 1}'])
    scorer.write_once(path, ['{"a": 2}'])

    assert scorer.load_backup(path) == ['{"a": 1}']
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize(("decision", "status", "writes"), [
    ("NO_DRIFT", "ok", True),
    ("WARN_MONITOR", "ok", True),
    ("DRIFT_RETRAIN_RECOMMENDED", "ok", True),
    ("DATA_QUALITY_OR_SEMANTIC_FAILURE", "quarantined", False),
])
def test_only_a_data_quality_failure_stops_weekly_scoring(
    tmp_path, monkeypatch, decision, status, writes
):
    """Distribution drift is recorded and the champion still scores; no retraining."""
    # CI has no parquet engine; only the decision handling is under test here.
    monkeypatch.setattr(pd.DataFrame, "to_parquet",
                        lambda frame, path, **kwargs: frame.to_pickle(path))
    monkeypatch.setattr(pd, "read_parquet", lambda path, **kwargs: pd.read_pickle(path))
    written = []
    columns = ["code_module", "code_presentation", "student_key", "cutoff_day", "risk_score",
               "threshold", "status", "model_version"]

    def module(name, **values):
        fake = types.ModuleType(name)
        fake.__dict__.update(values)
        monkeypatch.setitem(sys.modules, name, fake)

    class Store:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): return None
        def write_predictions(self, frame, run_id):
            written.append("predictions")
            return len(frame)
        def write(self, frame):
            written.append("trajectory")

    def build(processed, snapshot, day):
        pd.DataFrame({"split": ["train", "validation"], "code_module": ["A", "A"]}).to_parquet(
            snapshot
        )
        (snapshot.parent / "snapshot.ledger.json").write_text("{}", encoding="utf-8")

    def champion_score(snapshot, champion, batch, run_id):
        batch.parent.mkdir()
        pd.DataFrame([["A", "2014B", "x", 34, 0.7, 0.5, "scored", "champion"]],
                     columns=columns).to_parquet(batch)

    report = types.SimpleNamespace(decision=decision, max_psi=3.0)
    monitor = types.SimpleNamespace(evaluate=lambda *args, **kwargs: report)
    for name in ("learnguard", "learnguard.data", "learnguard.ml"):
        module(name)
    module("learnguard.data.features", build_feature_snapshot=build)
    module("learnguard.data.leakage",
           audit_snapshot=lambda *args: types.SimpleNamespace(status="ok"))
    module("learnguard.ml.predictions_store", PredictionStore=Store,
           PredictionStoreConfig=lambda **kwargs: None)
    module("learnguard.ml.trajectory", TrajectoryStore=Store, TRAJECTORY_COLUMNS=columns)
    module("drift_monitor", DriftMonitor=lambda: monitor,
           publish_drift_report=lambda *args: None)
    module("retrain_pipeline", _score_snapshot_with_champion_release=champion_score,
           load_active_release_pointer=lambda path: {"current_release": {"id": "r1"}})

    (tmp_path / "live-stream").mkdir()
    keys = pd.DataFrame({"code_module": ["A"], "student_key": ["x"]})
    previous = keys.assign(risk_score=0.2, threshold=0.5)
    result = scorer.score_week(tmp_path, tmp_path, tmp_path, 34, "run", "dsn", keys, previous)

    assert (result["status"], result["drift_decision"], result["max_psi"]) == (
        status, decision, 3.0)
    assert written == (["predictions", "trajectory"] if writes else [])
    assert result["scored"] == int(writes)


def test_the_api_reads_the_day_files_where_the_service_writes_them():
    """The backend reads `artifacts/live-stream/days` beside its OULAD directory."""
    root = Path(__file__).resolve().parents[2] / "deploy" / "digitalocean"
    api = (root / "docker-compose.prod.yml").read_text(encoding="utf-8")
    api = api.split("\n  api:\n")[1].split("\n  frontend:\n")[0]
    live = (root / "docker-compose.live-stream.yml").read_text(encoding="utf-8")
    artifacts = "${LG_DATA_ROOT:-/opt/learnguard/data}/artifacts:/mnt/data/artifacts"

    assert "OULAD_DATA_DIR: /mnt/data/oulad" in api
    assert f"{artifacts}:ro" in api
    assert f"{artifacts}:rw" in live
