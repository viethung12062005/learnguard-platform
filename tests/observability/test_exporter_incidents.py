"""Scoped incident signals served by the artifact exporter."""

import importlib.util
import json
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "exporter", ROOT / "deploy/mlops/exporter.py"
)
exporter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(exporter)


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = data if isinstance(data, str) else json.dumps(data)
    path.write_text(text, encoding="utf-8")


def drift(root, run_id, decision, psi, created="2026-12-01T00:00:00+00:00"):
    write(
        root / "drift-reports" / run_id / "drift_report.json",
        {
            "schema_version": "drift-report.v1",
            "run_id": run_id,
            "created_at": created,
            "decision": decision,
            "max_psi": psi,
            "psi_by_feature": {"clicks": psi},
        },
    )


def quality(root, run_id, status, checked):
    write(
        root / "data-quality" / f"{run_id}.json",
        {"sim_run_id": run_id, "status": status, "checked_at": checked},
    )


def history(root, *rows):
    write(
        root / "pipeline-runs" / "history.jsonl",
        "".join(json.dumps(row) + "\n" for row in rows),
    )


class IncidentExporterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.prod = base / "artifacts"
        self.demo = base / "artifacts-demo"
        self.stats = base / "dbstats"
        self.incidents = base / "incidents" / "incidents.jsonl"
        self.artifacts = exporter.ArtifactMetrics(
            self.prod,
            demo_root=self.demo,
            stats_dir=self.stats,
            incidents_file=self.incidents,
        )

    def scrape(self):
        return self.artifacts.render().decode().splitlines()

    def assert_lines(self, *expected):
        lines = self.scrape()
        for line in expected:
            with self.subTest(line=line):
                self.assertIn(line, lines)
        return lines

    def test_drift_is_scoped(self):
        drift(self.prod, "weekly-1", "NO_DRIFT", 0.01)
        drift(self.demo, "af-demo-1", "DRIFT_RETRAIN_RECOMMENDED", 0.4)
        self.assert_lines(
            'learnguard_drift_detected{scope="prod",run_id="weekly-1"} 0',
            'learnguard_drift_detected{scope="demo",run_id="af-demo-1"} 1',
            'learnguard_drift_feature_psi{scope="demo",feature="clicks"} 0.4',
            'learnguard_drift_max_psi{scope="prod",run_id="weekly-1"} 0.01',
            # Existing production series stay unchanged.
            "lg_drift_max_psi 0.01",
        )

    def test_quarantine_from_data_gate_and_from_drift_monitor(self):
        quality(self.demo, "demo-bad", "quarantined", "2026-12-02T00:00:00+00:00")
        quality(self.demo, "demo-ok", "passed", "2026-12-01T00:00:00+00:00")
        drift(self.prod, "weekly-2", "DATA_QUALITY_OR_SEMANTIC_FAILURE", 0.9)
        self.assert_lines(
            'learnguard_quarantine_active{scope="demo",run_id="demo-bad"} 1',
            'learnguard_quarantine_active{scope="prod",run_id="weekly-2"} 1',
            'learnguard_quarantine_records{scope="demo"} 1',
            'learnguard_drift_detected{scope="prod",run_id="weekly-2"} 0',
        )
        quality(self.demo, "demo-new", "passed", "2026-12-03T00:00:00+00:00")
        lines = self.assert_lines('learnguard_quarantine_records{scope="demo"} 1')
        self.assertFalse(
            any(line.startswith('learnguard_quarantine_active{scope="demo",run_id="demo-bad"} 1') for line in lines)
        )

    def test_gate_decision_survives_later_detect_only_runs(self):
        history(
            self.demo,
            {"run_id": "r1", "outcome": "retrained"},
            {"run_id": "r2", "outcome": "rejected"},
            {"run_id": "r3", "outcome": "detect_only"},
        )
        write(
            self.demo / "model-releases" / "active_release.json",
            {"current_release": {"release_id": "release-r1", "model_version": "m1"}},
        )
        self.assert_lines(
            'learnguard_gate_rejected{scope="demo",run_id="r2"} 1',
            'learnguard_gate_decision_info{scope="demo",decision="rejected",run_id="r2"} 1',
            'learnguard_release_info{scope="demo",release_id="release-r1",model_version="m1"} 1',
        )

    def db(self, scope, **data):
        data.setdefault("schema", "db-stats.v1")
        data.setdefault("collected_at", time.time())
        write(self.stats / f"{scope}.json", data)

    def test_database_counts_and_ratios_use_only_known_values(self):
        self.db(
            "prod",
            predictions={"scored": 5, "manual_review": 4, "insufficient_data": 1, "student": 9},
            review_reasons={"high_uncertainty": 4, "abc123": 1},
            run_id="weekly-3",
            briefs={"llm": 3, "fallback_review": 1},
            briefs_recent={"llm": 1, "fallback_review": 3},
            llm_calls_recent={"ok": 1, "api_error": 1},
        )
        self.db("demo", predictions={"scored": 1}, run_id="demo-3")
        lines = self.assert_lines(
            'learnguard_db_stats_up{scope="prod"} 1',
            'learnguard_predictions{scope="prod",status="manual_review"} 4',
            'learnguard_predictions{scope="prod",status="no_prediction"} 0',
            'learnguard_prediction_review_reasons{scope="prod",reason="high_uncertainty"} 4',
            'learnguard_uncertainty_ratio{scope="prod",run_id="weekly-3"} 0.4',
            'learnguard_missing_data_ratio{scope="prod"} 0.1',
            'learnguard_briefs{scope="prod",source="llm"} 3',
            'learnguard_llm_fallback_ratio{scope="prod"} 0.75',
            'learnguard_llm_call_error_ratio{scope="prod"} 0.5',
            'learnguard_uncertainty_ratio{scope="demo",run_id="demo-3"} 0.0',
        )
        self.assertFalse(any("abc123" in line or 'status="student"' in line for line in lines))
        self.assertFalse(any(line.startswith('learnguard_briefs{scope="demo"') for line in lines))

    def test_stale_or_missing_database_stats_clear_signals(self):
        self.db("prod", predictions={"manual_review": 9}, collected_at=time.time() - 3600)
        lines = self.assert_lines(
            'learnguard_db_stats_up{scope="prod"} 0',
            'learnguard_db_stats_up{scope="demo"} 0',
        )
        self.assertFalse(any(line.startswith("learnguard_uncertainty_ratio{") for line in lines))

    def test_incident_records(self):
        base = {"kind": "data_drift", "scope": "demo", "run_id": "r", "github_run_id": 1}
        rows = [
            {**base, "ts": "2026-12-01T00:00:00+00:00", "conclusion": "success", "duration_s": 10},
            {**base, "ts": 1796083300, "conclusion": "success", "duration_s": 20},
            {**base, "ts": "2026-12-01T00:00:00Z", "conclusion": "failure", "duration_s": 5},
            {**base, "kind": "bogus", "ts": 1, "conclusion": "success", "duration_s": 1},
        ]
        write(self.incidents, "".join(json.dumps(r) + "\n" for r in rows) + "{broken\n")
        self.assert_lines(
            "# TYPE learnguard_incident_actions_total counter",
            'learnguard_incident_actions_total{kind="data_drift",scope="demo",conclusion="success"} 2',
            'learnguard_incident_actions_total{kind="data_drift",scope="demo",conclusion="failure"} 1',
            'learnguard_incident_last_timestamp_seconds{kind="data_drift",scope="demo"} 1796083300',
            'learnguard_incident_last_duration_seconds{kind="data_drift",scope="demo"} 20',
            "lg_exporter_scrape_errors_total 2",
        )


if __name__ == "__main__":
    unittest.main()
