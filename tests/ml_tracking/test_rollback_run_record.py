import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

try:
    from deploy.ml import retrain_pipeline as pipeline
except ModuleNotFoundError as exc:
    # CI Data Engineering runs this folder without the ML dependencies.
    if exc.name not in {"joblib", "numpy", "pandas", "sklearn", "learnguard", "shap"}:
        raise
    raise unittest.SkipTest("Requires the ML dependencies installed by CI Platform") from exc


def test_rollback_records_report_lineage_when_pointer_is_unavailable(tmp_path):
    report = pipeline.PipelineExecutionReport(
        status="ok", run_id="undo", mode="rollback", outcome="ROLLED_BACK_RELEASE",
        active_release_id="release-first", previous_release_id="release-second",
    )
    with (
        patch.object(pipeline, "rollback_active_release", return_value=(0, report)),
        patch.object(pipeline, "load_active_release_pointer", return_value=None),
        patch.dict("os.environ", {"MLFLOW_TRACKING_URI": ""}),
    ):
        pipeline.run_continual_pipeline(tmp_path, tmp_path, mode="rollback", run_id="undo")
    record = json.loads((tmp_path / "pipeline-runs" / "last_run.json").read_text())
    assert record["outcome"] == "skipped"
    assert record["champion_release_id"] == "release-first"
    assert record["rolled_back_from"] == "release-second"
