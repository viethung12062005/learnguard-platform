"""Demo data extras: LLM call log, assessments, earlier-term results and the training date."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "demo" / "seed_demo_data.py"
spec = importlib.util.spec_from_file_location("seed_demo_data_extras", SCRIPT)
assert spec and spec.loader
seed = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = seed
spec.loader.exec_module(seed)

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
FORBIDDEN = ("simulat", "mô phỏng", "giả lập")


def _all_text(value) -> str:
    return json.dumps(value, ensure_ascii=False).lower()


def test_llm_call_plan_gives_the_health_tile_real_numbers() -> None:
    plan = seed.llm_call_plan(NOW)
    statuses = Counter(call["status"] for call in plan)
    assert len(plan) == 100
    assert statuses == {"ok": 97, "api_error": 1, "validation_failed": 2}
    assert all(NOW - timedelta(days=7) < call["called_at"] <= NOW for call in plan)
    latencies = sorted(call["latency_ms"] for call in plan)
    p50, p95 = latencies[49], latencies[94]  # nearest rank, as the backend computes it
    assert 1200 <= p50 <= 2600 and 2800 <= p95 <= 4200
    assert sum(call["with_brief"] for call in plan) >= 10
    assert all(call["with_brief"] for call in plan if call["status"] != "ok")


def test_brief_content_is_plain_and_marks_the_fallback() -> None:
    prediction = SimpleNamespace(
        features_json='{"n_clicks_before_cutoff": 12}',
        top_signals_json='[{"feature_name": "n_clicks_before_cutoff", "contribution": 0.2}]')
    good = seed.brief_content(prediction, fallback=False)
    bad = seed.brief_content(prediction, fallback=True)
    assert (good["generation_status"], bad["generation_status"]) == ("generated", "fallback_review")
    assert good["reasons"][0]["evidence_features"] == ["n_clicks_before_cutoff"]
    assert good["evidence"][0]["observed_value"] == 12
    assert not any(word in _all_text([good, bad]) for word in FORBIDDEN)
    broken = SimpleNamespace(features_json="not json", top_signals_json=None)
    assert seed.brief_content(broken, fallback=False)["reasons"] == []


def test_visible_demo_text_has_no_simulation_label() -> None:
    visible = [seed.NOTE, seed.CLOSE_OUTCOMES, [case.get("outcome") for case in seed.CASES.values()]]
    assert not any(word in _all_text(visible) for word in FORBIDDEN)


def test_training_date_is_written_once_and_never_overwritten(tmp_path) -> None:
    path = tmp_path / "monitoring" / "active_release.json"
    assert seed.ensure_trained_at(str(path), "xgb-20261201", NOW) == "created"
    release = json.loads(path.read_text("utf-8"))["current_release"]
    assert release["model_version"] == "xgb-20261201"
    assert release["trained_at"] == "2026-12-01T12:00:00Z"
    assert seed.ensure_trained_at(str(path), "other", NOW + timedelta(days=3)) == "unchanged"

    release.pop("trained_at")
    path.write_text(json.dumps({"schema_version": "active-model-release.v1",
                               "current_release": release}), "utf-8")
    assert seed.ensure_trained_at(str(path), "x", NOW) == "updated"
    assert "trained_at" in json.loads(path.read_text("utf-8"))["current_release"]

    path.write_text("{broken", "utf-8")
    assert seed.ensure_trained_at(str(path), "x", NOW) == "unreadable"
    assert path.read_text("utf-8") == "{broken"


# --- Database level: a throwaway in-memory SQLite, never the running database --------------

BACKEND = Path(os.environ.get("LEARNGUARD_BACKEND_DIR", Path(__file__).resolve().parents[3] / "gap-be"))
backend_missing = not (BACKEND / "tests" / "test_ai_failure_controls.py").is_file()
try:
    import learnguard_backend  # noqa: F401
except ImportError:
    backend_missing = True
needs_backend = pytest.mark.skipif(backend_missing, reason="backend checkout is required")

MODULES = ("AAA", "BBB", "CCC", "DDD", "EEE")
SCORED_AT = datetime(2026, 12, 1, tzinfo=UTC)


def _factory():
    sys.path.insert(0, str(BACKEND / "tests"))
    from test_ai_failure_controls import _sqlite_factory
    return _sqlite_factory()


def _load(session, term: str, per_module: int) -> None:
    from learnguard_backend.db import entities as db

    for m, module in enumerate(MODULES):
        for n in range(per_module):
            key = f"{module}{term[-2:]}{n:011d}"
            session.add(db.MLPrediction(
                code_module=module, code_presentation=term, student_key=key, split="test",
                risk_score=0.8 if n % 2 == 0 else 0.2, predicted_label=int(n % 2 == 0),
                threshold=0.5, uncertainty=0.3, status="scored", review_reason=None,
                model_version="xgb-20261201", snapshot_version="20261201T000000", cutoff_day=27,
                top_signals_json='[{"feature_name": "n_clicks_before_cutoff", "contribution": 0.2}]',
                features_json='{"n_clicks_before_cutoff": 30}', run_id="run-1", scored_at=SCORED_AT))
            session.flush()
            session.add(db.AdvisorAssignment(
                code_module=module, code_presentation=term, student_key=key,
                advisor_id=2 + m % 2, assigned_by=1, assigned_at=SCORED_AT))


@pytest.fixture
def seeded(monkeypatch):
    from learnguard_backend.db import entities as db

    monkeypatch.setenv("CURRENT_PRESENTATION", "2014J")  # 2014B is then the earlier term
    factory = _factory()
    with factory.begin() as session:
        for user_id, role in ((1, "admin"), (2, "advisor"), (3, "advisor")):
            session.add(db.User(user_id=user_id, email=f"u{user_id}@example.invalid", full_name="x",
                                role=role, password_hash="!", active=True))
        session.flush()
        _load(session, "2014J", 40)
        _load(session, "2014B", 30)
    users = {seed.ACCOUNTS[0][0]: 1, seed.ACCOUNTS[1][0]: 2}

    def fake_results(module: str, presentation: str) -> dict[str, str]:
        # No query here: the in-memory database has one shared connection.
        return {f"{module}{presentation[-2:]}{n:011d}": ("Pass", "Fail", "Distinction", "Withdrawn")[n % 4]
                for n in range(30)}

    return SimpleNamespace(factory=factory, users=users, results=fake_results, db=db)


def _run(seeded):
    with seeded.factory.begin() as session:
        return seed.seed_extras(session, seeded.users, NOW, seeded.results)


def _count(seeded, model) -> int:
    from sqlalchemy import func, select

    with seeded.factory() as session:
        return session.scalar(select(func.count()).select_from(model))


@needs_backend
def test_extras_fill_every_empty_section_and_are_idempotent(seeded) -> None:
    from learnguard_backend.services import llm_health
    from sqlalchemy import select

    db = seeded.db
    report = _run(seeded)
    assert report["written"] is True
    assert report["llm"] == {"llm_calls": 100, "briefs": report["llm"]["briefs"]}
    assert report["llm"]["briefs"] >= 10

    with seeded.factory() as session:
        calls = [(r.status, r.latency_ms) for r in session.execute(
            select(db.LLMCall.status, db.LLMCall.latency_ms))]
        briefs = [b.content["generation_status"] for b in session.scalars(select(db.Brief))]
        health = llm_health.summarize(calls, briefs)
        assert health["calls"] == 100
        assert (health["ok_rate"], health["api_error_rate"], health["validation_failed_rate"]) == (
            0.97, 0.01, 0.02)
        assert health["latency_ms_p50"] and health["latency_ms_p95"]
        assert health["briefs"] >= 10 and 0.05 <= health["fallback_rate"] <= 0.15
        failed_briefs = session.scalars(select(db.LLMCall.brief_id).where(db.LLMCall.status != "ok")).all()
        assert None not in failed_briefs

        modules = Counter(a.code_module for a in session.scalars(select(db.PredictionAssessment)))
        assert len(report["feedback"]["modules"]) == 4
        assert all(modules[m] >= 10 for m in report["feedback"]["modules"])
        assert {a.verdict for a in session.scalars(select(db.PredictionAssessment))} == {"agree", "disagree"}
        reasons = {a.reason_code for a in session.scalars(select(db.PredictionAssessment))}
        assert len(reasons - {None}) >= 3
        closed = session.scalars(select(db.Intervention).where(
            db.Intervention.status == "closed", db.Intervention.code_presentation == "2014J")).all()
        assert len(closed) >= 80
        assert {c.outcome_code for c in closed} >= {"resolved", "referred", "declined", "withdrawn"}
        assert all(c.outcome and c.contacted_at and c.needs_support for c in closed)
        assert {i.status for i in session.scalars(select(db.Intervention))} >= {
            "closed", "contacted", "no_response", "planned"}

        outcomes = session.scalars(select(db.StudentOutcome)).all()
        assert len(outcomes) == 150 and {o.code_presentation for o in outcomes} == {"2014B"}
        assert {o.final_result for o in outcomes} == {"Pass", "Fail", "Distinction", "Withdrawn"}
        assert not any(o.simulated for o in outcomes)
        earlier = session.scalars(select(db.Intervention).where(
            db.Intervention.code_presentation == "2014B")).all()
        assert report["earlier_term"]["contacts"] == len(earlier) > 0
        assert all(s.risk_score >= s.threshold for s in session.scalars(select(db.MLPrediction).where(
            db.MLPrediction.student_key.in_([i.student_key for i in earlier]))))

        text = _all_text([[b.content for b in session.scalars(select(db.Brief))],
                          [i.note for i in session.scalars(select(db.Intervention))],
                          [i.outcome for i in session.scalars(select(db.Intervention))]])
        assert not any(word in text for word in FORBIDDEN)

    before = {m: _count(seeded, m) for m in (db.LLMCall, db.Brief, db.PredictionAssessment,
                                             db.Intervention, db.StudentOutcome, db.AuditLog)}
    again = _run(seeded)
    assert again["written"] is False
    assert before == {m: _count(seeded, m) for m in before}


@needs_backend
def test_demo_aliases_and_small_group_are_left_alone(seeded) -> None:
    from sqlalchemy import select

    db = seeded.db
    alias_key = ("AAA", "2014J", "AAA14" + "0" * 11)
    with seeded.factory.begin() as session:
        session.add(db.AuditLog(user_id=1, action=seed.MARKER, entity=seed.MARKER, entity_id=None,
                                payload={"aliases": {"SV01": "/".join(alias_key)}}))
        # "EEE" is the demo's small group: 6 assessments, under the 10-student cut-off.
        for n in range(6):
            session.add(db.PredictionAssessment(
                code_module="EEE", code_presentation="2014J", student_key=f"EEE14{n:011d}",
                advisor_id=2, verdict="agree", reason_code=None, reason=None,
                prediction_run_id="run-1", model_version="xgb-20261201", risk_score=0.8,
                threshold=0.5, created_at=NOW))
    report = _run(seeded)
    assert "EEE" not in report["feedback"]["modules"]
    with seeded.factory() as session:
        touched = {(i.code_module, i.code_presentation, i.student_key)
                   for i in session.scalars(select(db.Intervention))}
        assert alias_key not in touched
        assert session.scalar(select(db.PredictionAssessment.student_key).where(
            db.PredictionAssessment.student_key == alias_key[2])) is None


@needs_backend
def test_missing_earlier_term_data_is_reported_not_invented(seeded) -> None:
    with seeded.factory.begin() as session:
        report = seed.seed_extras(session, seeded.users, NOW, None)
    assert report["earlier_term"]["outcomes"] == 0
    assert "OULAD_DATA_DIR" in report["earlier_term"]["warning"]
    assert _count(seeded, seeded.db.StudentOutcome) == 0


@needs_backend
def test_demo_advisors_keep_current_students_and_reruns_converge() -> None:
    from learnguard_backend.db import entities as db
    from learnguard_backend.services.auto_assignment import assign_unassigned
    from sqlalchemy import select

    demo, others, admin = {2, 3, 4}, [5, 6], 1
    factory = _factory()
    keys = {
        "current": ("AAA", "2014J", "current"), "old": ("AAA", "2014B", "old"),
        "repeat_now": ("AAA", "2014J", "repeat-j"), "repeat_old": ("AAA", "2014B", "repeat-b"),
        "manual": ("AAA", "2014B", "manual"), "new_old": ("AAA", "2014B", "new-old"),
        "new_now": ("AAA", "2014J", "new-now"),
        "past_only": ("AAA", "2014B", "past-only"),
        "new_repeat_old": ("AAA", "2014B", "new-repeat-b"), "new_repeat_now": ("AAA", "2014J", "new-repeat-j"),
    }
    with factory.begin() as session:
        for user_id in (admin, *sorted(demo), *others):
            session.add(db.User(user_id=user_id, email=f"u{user_id}@example.invalid", full_name="x",
                                role="admin" if user_id == admin else "advisor",
                                password_hash="!", active=True))
        session.flush()
        for name, person in (("repeat_now", "p1"), ("repeat_old", "p1"),
                             ("new_repeat_now", "p2"), ("new_repeat_old", "p2")):
            session.add(db.StudentPerson(student_key=keys[name][2], person_key=person))
        for name, advisor, by in (("current", 2, 2), ("old", 3, 3), ("repeat_now", 4, 4),
                                  ("repeat_old", 4, 4), ("manual", 2, admin)):
            module, term, student = keys[name]
            session.add(db.AdvisorAssignment(code_module=module, code_presentation=term,
                                             student_key=student, advisor_id=advisor,
                                             assigned_by=by, assigned_at=SCORED_AT))
        # Demo work on a student who is current and also has an earlier-term enrolment.
        module, term, student = keys["repeat_now"]
        session.add(db.Intervention(
            code_module=module, code_presentation=term, student_key=student, advisor_id=4,
            **seed.intervention_values(seed.CASES["SV03"], NOW)))
        for name in ("new_old", "new_now", "new_repeat_old", "new_repeat_now"):
            module, term, student = keys[name]
            session.add(db.MLPrediction(
                code_module=module, code_presentation=term, student_key=student, split="test",
                risk_score=0.8, predicted_label=1, threshold=0.5, uncertainty=0.3, status="scored",
                review_reason=None, model_version="m", snapshot_version="s", cutoff_day=27,
                top_signals_json="[]", features_json="{}", run_id="r", scored_at=SCORED_AT))

    def owners() -> dict[str, int]:
        with factory() as session:
            rows = {a.student_key: a.advisor_id for a in session.scalars(select(db.AdvisorAssignment))}
        return {name: rows.get(key[2]) for name, key in keys.items()}

    with factory.begin() as session:
        assert seed.assign_other_terms(session, demo, others, "2014J", 300) == 1  # "old"; a row is never created
        module, term, student = keys["past_only"]
        session.add(db.MLPrediction(
            code_module=module, code_presentation=term, student_key=student, split="test",
            risk_score=0.8, predicted_label=1, threshold=0.5, uncertainty=0.3, status="scored",
            review_reason=None, model_version="m", snapshot_version="s", cutoff_day=27,
            top_signals_json="[]", features_json="{}", run_id="r", scored_at=SCORED_AT))
        assert assign_unassigned(session, "2014J") == 3
    first = owners()
    assert first["current"] == 2 and first["new_now"] in demo.union(others)
    assert first["old"] in others and first["new_old"] is None
    assert first["repeat_now"] == first["repeat_old"] == 4  # current student stays, with the demo work
    assert first["new_repeat_now"] == first["new_repeat_old"] and first["new_repeat_now"] in demo.union(others)
    assert first["past_only"] is None
    with factory() as session:
        assert session.scalar(select(db.Intervention.advisor_id)) == 4
    assert first["manual"] == 2  # an admin's choice is not undone

    with factory.begin() as session:
        assert assign_unassigned(session, "2014J") == 0
    assert owners() == first

    with factory.begin() as session:  # a rerun, then the API's own reconciliation
        assert seed.assign_other_terms(session, demo, others, "2014J", 300) == 0
        assert assign_unassigned(session, "2014J") == 0
    assert owners() == first


@needs_backend
def test_earlier_term_is_not_written_over_the_current_term(seeded, monkeypatch) -> None:
    monkeypatch.delenv("CURRENT_PRESENTATION")
    assert seed.current_term() == "2014B"
    with seeded.factory.begin() as session:
        report = seed.seed_extras(session, seeded.users, NOW, seeded.results)
    assert report["earlier_term"]["outcomes"] == report["earlier_term"]["contacts"] == 0
    assert _count(seeded, seeded.db.StudentOutcome) == 0
