#!/usr/bin/env python3
"""Seed demo accounts and advisor workflows after predictions are loaded.

Set DEMO_SEED_CONFIRM=simulated-demo-data, DEMO_ACCOUNT_PASSWORD and
OULAD_DATA_DIR (containing studentInfo.csv). Uses the backend assignment service;
repeated runs preserve existing demo cases and reconcile new predictions.

The demo advisors (covan.a/b/c) only get current students: people with at least
one enrolment in CURRENT_PRESENTATION. People with none (other terms only) who sit on a demo advisor go
to the other advisor accounts, and a rerun moves them off the demo advisors.

A second, separately marked step (``seed_extras``) fills the sections that would
otherwise be empty: LLM call log and briefs, more advisor assessments and closed
contacts in several modules, final results of the earlier term, and the training
date of the active model release. Set MONITORING_ACTIVE_RELEASE to the release file
the API reads to have that date written. Every value is demo data, never a person.
"""

from __future__ import annotations

import json
import os
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any

CONFIRM = "simulated-demo-data"
MARKER = "demo_seed_v2"  # audit_logs action and entity of the single row that marks a seeded database
NOTE = "Đã liên hệ qua email và ghi nhận phản hồi của sinh viên."
BOARD_MARKER = "demo_board_seed_v1"
LOCAL_TZ = timezone(timedelta(hours=7))  # the calendar the API uses for follow-up dates
NEAR_THRESHOLD = 0.15
ACCOUNTS = (
    ("admin.demo@example.invalid", "admin", "Quản trị Demo"),
    ("covan.a@example.invalid", "advisor", "Cố vấn Demo A"),
    ("covan.b@example.invalid", "advisor", "Cố vấn Demo B"),
    ("covan.c@example.invalid", "advisor", "Cố vấn Demo C"),
    ("quanly.demo@example.invalid", "manager", "Quản lý Demo"),
)
# Days are relative to the seeding day. SV03 is also due today, so the demo has a "due" case.
CASES: dict[str, dict[str, Any]] = {
    "SV02": {"status": "no_response", "created_ago": 3},
    "SV03": {"status": "contacted", "created_ago": 3, "follow_up_in": 0},
    "SV04": {"status": "planned", "created_ago": 3, "follow_up_in": -1},
    "SV10": {"status": "planned", "created_ago": 10, "follow_up_in": -8},
    "SV11": {"status": "closed", "created_ago": 12, "changed_ago": 10,
             "outcome": "referred", "outcome_code": "referred"},
    "SV06": {"status": "closed", "created_ago": 12, "changed_ago": 10,
             "outcome": "declined", "outcome_code": "declined", "source": "manual"},
    "SV07": {"status": "closed", "created_ago": 12, "changed_ago": 10,
             "outcome": "withdrawn", "outcome_code": "withdrawn"},
}
DEFERRALS = {"SV08": "not_needed", "SV09": "overloaded"}
# Ten assessments and ten observed students in one module, so group rates are not suppressed.
VERDICTS = [("agree", None)] * 6 + [("disagree", code) for code in
                                    ("not_at_risk", "valid_circumstance", "data_incomplete",
                                     "already_supported")]
OBSERVATIONS = [
    ("yes", "work", "study_guidance"), ("yes", "course_difficulty", "study_guidance"),
    ("yes", "technical", "referral"), ("yes", "motivation", "reminder"),
    ("yes", "work", "extension"), ("yes", "course_difficulty", "extension"),
    ("no", "other", "reminder"), ("no", "other", "reminder"),
    ("unclear", "motivation", "reminder"), ("unclear", "technical", "study_guidance"),
]

EXTRAS_MARKER = "demo_seed_extras_v1"  # audit_logs action and entity of the row that marks the extras
EARLIER_TERM = "2014B"
DEMO_ADVISORS = tuple(email for email, role, _ in ACCOUNTS if role == "advisor")
EARLIER_PER_MODULE = 300  # final results seeded per module of the earlier term
# LLM call log: 100 calls over the last 6.5 days, so the 7-day health tile has real numbers.
LLM_MODEL = "qwen2.5:7b-instruct"
LLM_CALLS = 100
LLM_FAILURES = {17: "api_error", 52: "validation_failed", 83: "validation_failed"}  # 97 / 1 / 2 %
BRIEF_EVERY = 4  # every 4th call, and every failed call, belongs to a brief
# Several modules get enough assessed students that group cells are not suppressed (>= 10).
EXTRA_GROUP = 36
EXTRA_MODULES = 4
EXTRA_OTHER_STATUSES = ("contacted", "no_response", "planned")  # every 6th student: still open
DISAGREE_CODES = ("not_at_risk", "valid_circumstance", "data_incomplete", "already_supported", "other")
CLOSE_OUTCOMES = (
    ("resolved", "Sinh viên đã quay lại học đều sau buổi trao đổi."),
    ("resolved", "Đã thống nhất lịch ôn tập và sinh viên nộp bài đúng hạn."),
    ("referred", "Đã chuyển sinh viên tới bộ phận hỗ trợ học tập."),
    ("resolved", "Sinh viên cho biết đã sắp xếp lại thời gian học."),
    ("declined", "Sinh viên từ chối hỗ trợ thêm."),
    ("withdrawn", "Sinh viên đã rút khỏi học phần."),
)
_NEEDS = ["yes"] * 13 + ["no"] * 11 + ["unclear"] * 6
_BARRIERS = (["work"] * 10 + ["course_difficulty"] * 9 + ["technical"] * 5
             + ["motivation"] * 3 + ["other"] * 3)
_SUPPORT = ["reminder"] * 11 + ["study_guidance"] * 10 + ["extension"] * 5 + ["referral"] * 4
BRIEF_SUPPORT = ["support_advisor_followup"]


def current_term() -> str:
    """The term advisors work on, the same setting the API reads."""
    return os.getenv("CURRENT_PRESENTATION") or "2014B"


def demo_accounts(predictions: int, cap: int) -> tuple[tuple[str, str, str], ...]:
    """Provision enough advisors even if every prediction is a different person."""
    # The extra ones keep room for people of other terms only, which the demo advisors never take.
    count = max(30, (predictions + cap - 1) // cap + len(DEMO_ADVISORS))
    return ACCOUNTS + tuple(
        (f"covan.{i:03d}@example.invalid", "advisor", f"Cố vấn Demo {i:03d}")
        for i in range(4, count + 1)
    )


def assign_other_terms(session: Any, demo: set[int], others: list[int], term: str, cap: int) -> int:
    """Move assignments of people without a current enrolment off the demo advisors; return rows changed.

    A person with any current-term enrolment is a current student and is left as is: the API keeps
    all enrolments of one person with one advisor. Only automatic assignments (``assigned_by``
    is the advisor) leave a demo advisor; a person an admin gave to one by hand stays. Run before
    ``assign_unassigned``; running it again changes nothing.
    """
    from learnguard_backend.db import entities as db
    from learnguard_backend.services.auto_assignment import (
        lock_assignments,
        person_groups,
    )
    from sqlalchemy import select, update

    lock_assignments(session)
    rows = {(a.code_module, a.code_presentation, a.student_key): a
            for a in session.scalars(select(db.AdvisorAssignment))}
    groups = person_groups(session)
    loads = Counter(advisor for keys in groups.values()
                    for advisor in {rows[key].advisor_id for key in keys if key in rows})
    changed = 0
    for keys in groups.values():
        if any(key[1] == term for key in keys):
            continue
        found = [rows[key] for key in keys if key in rows]
        if any(row.advisor_id in demo and row.assigned_by != row.advisor_id for row in found):
            continue
        # Only move existing rows: the seed never creates assignments outside the current term.
        pending = [key for key in keys if key in rows and rows[key].advisor_id in demo]
        if not pending:
            continue
        kept = Counter(row.advisor_id for row in found if row.advisor_id not in demo)
        if kept:
            owner = min(kept, key=lambda advisor: (-kept[advisor], advisor))
        else:
            eligible = [advisor for advisor in others if loads[advisor] < cap]
            if not eligible:
                raise ValueError("Insufficient advisor capacity for students of other terms")
            owner = min(eligible, key=lambda advisor: (loads[advisor], advisor))
            loads[owner] += 1
        for key in pending:
            module, presentation, student = key
            row = rows.get(key)
            previous = row.advisor_id if row else None
            now = datetime.now(UTC)
            if row is None:
                session.add(db.AdvisorAssignment(
                    code_module=module, code_presentation=presentation, student_key=student,
                    advisor_id=owner, assigned_by=owner, assigned_at=now))
            else:
                row.advisor_id, row.assigned_by, row.assigned_at = owner, owner, now
                if hasattr(db.Intervention, "owner_id"):
                    session.execute(update(db.Intervention).where(
                        db.Intervention.code_module == module,
                        db.Intervention.code_presentation == presentation,
                        db.Intervention.student_key == student,
                        db.Intervention.status != "closed").values(owner_id=owner))
            session.add(db.AuditLog(
                user_id=None, action="assignment_auto", entity="assignment", entity_id=student,
                payload={"code_module": module, "code_presentation": presentation,
                         "advisor_id": owner, "previous_advisor_id": previous}))
            changed += 1
    session.flush()
    return changed


def board_sample(items: list[Any]) -> dict[str, list[Any]]:
    """Choose only untouched week items, retaining at least six in the week."""
    eligible = sorted((item for item in items if item.board_column == "week" and not item.touched),
                      key=lambda item: item.id)
    count = min(6, max(0, len(eligible) - 6))
    if count < 6:
        selected: dict[str, list[Any]] = {"backlog": [], "snoozed": [], "done": []}
        for item, column in zip(eligible[:count], ("snoozed", "done", "snoozed", "done", "backlog")):
            selected[column].append(item)
        return selected
    return {column: eligible[start:min(start + 2, count)]
            for column, start in (("backlog", 0), ("snoozed", 2), ("done", 4))}


def seed_boards(session: Any, users: dict[str, int], data_dir: str, demo_clock: bool) -> dict[str, Any]:
    """Recompute each board and seed example actions once without changing existing items."""
    from learnguard_backend.db import entities as db
    from learnguard_backend.services.person_work import load_modules
    from learnguard_backend.services.work_board import (
        apply_change,
        board_view,
        read_clock,
        refresh_board,
    )
    from sqlalchemy import select

    results = {}
    for email, _, _ in ACCOUNTS[1:4]:
        advisor = users[email]
        clock = read_clock(session, demo_clock)
        roster = load_modules(session, advisor_id=advisor, code_presentation=current_term())
        existing = set(session.scalars(select(db.WorkItem.id).where(db.WorkItem.advisor_id == advisor)))
        refresh_board(session, advisor, clock, data_dir, roster)
        session.flush()
        marker = session.scalar(select(db.AuditLog.log_id).where(
            db.AuditLog.action == BOARD_MARKER, db.AuditLog.user_id == advisor).limit(1))
        if marker is None:
            created = [item for item in session.scalars(select(db.WorkItem).where(
                db.WorkItem.advisor_id == advisor, db.WorkItem.done_kind.is_(None))) if item.id not in existing]
            sample = board_sample(created)
            for column, items in sample.items():
                for item in items:
                    if column == "snoozed":
                        apply_change(session, item, advisor, clock, snoozed_until=clock.today + timedelta(days=3))
                    else:
                        apply_change(session, item, advisor, clock, column=column)
            session.add(db.AuditLog(user_id=advisor, action=BOARD_MARKER, entity=BOARD_MARKER,
                                    entity_id=None, payload={}))
        session.flush()
        results[email] = board_view(session, advisor, clock, roster)["totals"]
    return results


@dataclass(frozen=True)
class Profile:
    code_module: str
    code_presentation: str
    student_key: str
    status: str
    risk_score: float | None
    threshold: float | None
    has_14d: bool = False
    clicks_14d: float | None = None
    weeks: frozenset[int] = frozenset()
    prediction_run_id: str = ""
    model_version: str = ""

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.code_module, self.code_presentation, self.student_key)


@dataclass
class Choice:
    aliases: dict[str, Profile] = field(default_factory=dict)
    filler_a: list[Profile] = field(default_factory=list)
    advisor_b: list[Profile] = field(default_factory=list)
    advisor_c: list[Profile] = field(default_factory=list)
    small: list[Profile] = field(default_factory=list)
    modules: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def band(profile: Profile) -> str:
    """Spec assumption GD-04; anything not scored is its own status."""
    if profile.status != "scored" or profile.risk_score is None or profile.threshold is None:
        return profile.status
    if profile.risk_score >= profile.threshold:
        return "high"
    return "medium" if profile.risk_score >= profile.threshold - NEAR_THRESHOLD else "low"


def _wanted() -> list[tuple[str, list[tuple[str, Callable[[Profile], bool]]]]]:
    """Alias -> conditions, best first. The most restrictive aliases choose first."""
    def is_(name: str) -> Callable[[Profile], bool]:
        return lambda p: band(p) == name

    high = is_("high")

    def zero(p: Profile) -> bool:
        return high(p) and p.has_14d and p.clicks_14d == 0

    plain = [(name, [("high", high)]) for name in ("SV03", "SV04", "SV09", "SV10", "SV11")]
    return [
        ("SV01", [("high, 0 clicks in 14 days, trajectory at days 13 and 27",
                   lambda p: zero(p) and {13, 27} <= p.weeks),
                  ("high, 0 clicks in 14 days", zero), ("high", high)]),
        ("SV02", [("high without the 14-day field", lambda p: high(p) and not p.has_14d),
                  ("high", high)]),
        ("SV05", [("insufficient_data", is_("insufficient_data"))]),
        ("SV12", [("manual_review", is_("manual_review"))]),
        ("SV06", [("medium", is_("medium"))]),
        ("SV08", [("medium", is_("medium"))]),
        ("SV07", [("low", is_("low"))]),
        *plain,
    ]


def choose(profiles: list[Profile]) -> Choice:
    counts = Counter(p.code_module for p in profiles)
    modules = sorted(counts, key=lambda m: (-counts[m], m))
    result = Choice(modules=modules)
    if not modules:
        result.warnings.append("predictions: none are free for the demo")
        return result
    first, second = modules[0], modules[min(1, len(modules) - 1)]
    third = modules[min(2, len(modules) - 1)]
    small_module = next((m for m in modules[3:] if counts[m] >= 6), None)
    if small_module is None:
        result.warnings.append("small module: fewer than 4 modules with data; no group under 10")
    pool = sorted((p for p in profiles if p.code_module != small_module),
                  key=lambda p: (p.code_module != first, p.key))
    taken: set[tuple[str, str, str]] = set()

    def take(candidates: list[Profile], count: int) -> list[Profile]:
        picked = [p for p in candidates if p.key not in taken][:count]
        taken.update(p.key for p in picked)
        return picked

    for alias, conditions in _wanted():
        for index, (label, matches) in enumerate(conditions):
            found = take([p for p in pool if matches(p)], 1)
            if found:
                result.aliases[alias] = found[0]
                if index:
                    result.warnings.append(f"{alias}: no '{conditions[0][0]}'; used '{label}'")
                break
        else:
            result.warnings.append(f"{alias}: no prediction is '{conditions[0][0]}'; skipped")
    result.aliases = dict(sorted(result.aliases.items()))

    def of(module: str) -> list[Profile]:
        return sorted((p for p in pool if p.code_module == module), key=lambda p: p.student_key)

    result.filler_a = take(of(first), 18)
    result.filler_a += take(of(second), 28 - len(result.filler_a))
    if small_module is not None:
        result.small = take(sorted((p for p in profiles if p.code_module == small_module),
                                   key=lambda p: p.key), 6)
    result.advisor_b = take(of(third), 10)
    result.advisor_b += take(of(second), 25 - len(result.small) - len(result.advisor_b))
    result.advisor_c = take(pool, 10)
    for name, got, want in (("advisor A filler", len(result.filler_a), 28),
                            ("advisor B", len(result.advisor_b) + len(result.small), 25),
                            ("advisor C", len(result.advisor_c), 10)):
        if got < want:
            result.warnings.append(f"{name}: only {got} of {want} students available")
    return result


def intervention_values(case: dict[str, Any], now: datetime) -> dict[str, Any]:
    created = now - timedelta(days=case["created_ago"])
    changed = now - timedelta(days=case.get("changed_ago", case["created_ago"]))
    follow_up = case.get("follow_up_in")
    today = now.astimezone(LOCAL_TZ).date()
    return {
        "channel": "email",
        "note": NOTE,
        "status": case["status"],
        "outcome": case.get("outcome"),
        "follow_up_date": None if follow_up is None else today + timedelta(days=follow_up),
        "contacted_at": created if case["status"] in ("contacted", "closed") else None,
        "created_at": created,
        "status_changed_at": changed,
        "updated_at": changed,
    }


def _load_profiles(session: Any, advisor_id: int) -> list[Profile]:
    from learnguard_backend.db import entities as db
    from sqlalchemy import inspect, select

    weeks: dict[tuple[str, str, str], set[int]] = {}
    if inspect(session.connection()).has_table(db.MLRiskTrajectory.__tablename__):
        for row in session.scalars(select(db.MLRiskTrajectory)):
            key = (row.code_module, row.code_presentation, row.student_key)
            weeks.setdefault(key, set()).add(row.cutoff_day)
    used: set[tuple[str, str, str]] = set()
    for model in (db.Intervention, db.PredictionAssessment, db.StudentDeferral):
        statement = select(model.code_module, model.code_presentation, model.student_key)
        used.update((row[0], row[1], row[2]) for row in session.execute(statement))
    profiles = []
    for row in session.scalars(select(db.MLPrediction).join(
        db.AdvisorAssignment,
        (db.AdvisorAssignment.code_module == db.MLPrediction.code_module)
        & (db.AdvisorAssignment.code_presentation == db.MLPrediction.code_presentation)
        & (db.AdvisorAssignment.student_key == db.MLPrediction.student_key),
    ).where(db.AdvisorAssignment.advisor_id == advisor_id,
            db.MLPrediction.code_presentation == current_term())):
        key = (row.code_module, row.code_presentation, row.student_key)
        if key in used:
            continue
        features = json.loads(row.features_json or "{}")
        clicks = features.get("n_clicks_last_14d")
        profiles.append(Profile(
            *key, row.status, row.risk_score, row.threshold, has_14d=clicks is not None,
            clicks_14d=clicks, weeks=frozenset(weeks.get(key, ())),
            prediction_run_id=row.run_id, model_version=row.model_version,
        ))
    return profiles


def _write_demo_data(session: Any, users: dict[str, int], now: datetime) -> dict[str, Any]:
    from learnguard_backend.db import entities as db
    from sqlalchemy import func, select

    admin, advisor_a = (users[ACCOUNTS[i][0]] for i in (0, 1))
    chosen = choose(_load_profiles(session, advisor_a))

    def ids(p: Profile) -> dict[str, str]:
        return {"code_module": p.code_module, "code_presentation": p.code_presentation,
                "student_key": p.student_key}

    def prediction(p: Profile) -> dict[str, Any]:
        return {"prediction_run_id": p.prediction_run_id, "model_version": p.model_version,
                "risk_score": p.risk_score, "threshold": p.threshold}

    def contact(p: Profile, values: dict[str, Any], outcome_code: str | None, **extra: Any) -> None:
        row = db.Intervention(**ids(p), advisor_id=advisor_a, **values, **extra)
        # Columns of a later backend migration (spec GD-07/GD-08), set only when they exist.
        if outcome_code and hasattr(db.Intervention, "outcome_code"):
            row.outcome_code = outcome_code
        if hasattr(db.Intervention, "owner_id"):
            row.owner_id = advisor_a
        session.add(row)

    for alias, case in CASES.items():
        if alias in chosen.aliases:
            extra = {"source": case["source"]} if case.get("source") and hasattr(db.Intervention, "source") else {}
            contact(chosen.aliases[alias], intervention_values(case, now), case.get("outcome_code"), **extra)
    for alias, reason in DEFERRALS.items():
        if alias in chosen.aliases:
            p = chosen.aliases[alias]
            session.add(db.StudentDeferral(
                **ids(p), advisor_id=advisor_a, reason_code=reason, prediction_status=p.status,
                created_at=now - timedelta(days=2), **prediction(p)))

    def assess(p: Profile, advisor: int, verdict: str, code: str | None) -> None:
        session.add(db.PredictionAssessment(
            **ids(p), advisor_id=advisor, verdict=verdict, reason_code=code, reason=None,
            created_at=now - timedelta(days=5), **prediction(p)))

    first = [p for p in chosen.filler_a if p.code_module == chosen.modules[0]] if chosen.modules else []
    for index, (p, (verdict, code), seen) in enumerate(zip(first, VERDICTS, OBSERVATIONS)):
        assess(p, advisor_a, verdict, code)
        case = {"status": "closed", "created_ago": 21 - index, "changed_ago": 12, "outcome": "resolved"}
        contact(p, intervention_values(case, now), "resolved",
                needs_support=seen[0], main_barrier=seen[1], support_given=seen[2])
    if len(first) < len(VERDICTS):
        chosen.warnings.append(f"group rates: only {len(first)} students in the main module")
    for p in chosen.small:
        assess(p, advisor_a, "agree", None)

    counts = session.execute(
        select(db.User.email, func.count(func.distinct(db.StudentPerson.person_key)))
        .join(db.AdvisorAssignment, db.AdvisorAssignment.advisor_id == db.User.user_id)
        .join(db.StudentPerson, db.StudentPerson.student_key == db.AdvisorAssignment.student_key)
        .where(db.AdvisorAssignment.code_presentation == current_term())
        .group_by(db.User.email).order_by(db.User.email)
    ).all()
    report = {
        "seeded_on": now.astimezone(LOCAL_TZ).date().isoformat(),
        "aliases": {name: "/".join(p.key) for name, p in chosen.aliases.items()},
        "advisor_counts": dict(counts),
        "presentations": sorted({p.key[:2] for p in _load_profiles(session, advisor_a)}),
        "warnings": chosen.warnings,
    }
    session.add(db.AuditLog(user_id=admin, action=MARKER, entity=MARKER, entity_id=None, payload=report))
    return report


def _used_keys(session: Any) -> set[tuple[str, str, str]]:
    """Students that already have a contact, an assessment or a deferral."""
    from learnguard_backend.db import entities as db
    from sqlalchemy import select

    used: set[tuple[str, str, str]] = set()
    for model in (db.Intervention, db.PredictionAssessment, db.StudentDeferral):
        statement = select(model.code_module, model.code_presentation, model.student_key)
        used.update((row[0], row[1], row[2]) for row in session.execute(statement))
    return used


def _bucket(key: str) -> int:
    """A stable 0-99 number for a student key (no randomness, so reruns agree)."""
    return int(sha256(key.encode()).hexdigest(), 16) % 100


def llm_call_plan(now: datetime) -> list[dict[str, Any]]:
    """The demo LLM call log: 97 ok, 1 api_error, 2 validation_failed, all inside 7 days."""
    plan = []
    for i in range(LLM_CALLS):
        status = LLM_FAILURES.get(i, "ok")
        latency = 800 + int(2800 * (((i * 61) % 97) / 97) ** 1.6)
        prompt, completion = 1100 + (i * 37) % 600, 250 + (i * 53) % 200
        if status == "api_error":
            latency, prompt, completion = 30000 + i, 0, 0  # request timed out
        plan.append({
            "model": LLM_MODEL, "status": status, "latency_ms": latency,
            "prompt_tokens": prompt, "completion_tokens": completion, "cost_usd": 0,
            "called_at": now - timedelta(minutes=95 * i + 20),
            "with_brief": i % BRIEF_EVERY == 0 or status != "ok",
        })
    return plan


def brief_content(prediction: Any, fallback: bool) -> dict[str, Any]:
    """A rule-written advisor brief: only the student's own features, no identity."""
    def load(raw: str | None, kind: type) -> Any:
        try:
            value = json.loads(raw or "")
        except ValueError:
            return kind()
        return value if isinstance(value, kind) else kind()

    features, signals = load(prediction.features_json, dict), load(prediction.top_signals_json, list)
    names = [s["feature_name"] for s in signals
             if isinstance(s, dict) and isinstance(s.get("feature_name"), str)][:3]
    if fallback:
        return {
            "summary": ("Hệ thống chưa tạo được bản phân tích tự động cho sinh viên này. "
                        "Vui lòng xem dữ liệu dự đoán và tự đánh giá trước khi quyết định hỗ trợ."),
            "reasons": [], "support_suggestions": BRIEF_SUPPORT, "evidence": [],
            "limitations": ["Không tạo được brief bằng LLM (lý do: llm_response_not_parseable)."],
            "generation_status": "fallback_review",
        }
    return {
        "summary": ("Mức tham gia học tập trước mốc đánh giá thấp hơn so với nhóm cùng học phần; "
                    "nên liên hệ để tìm hiểu khó khăn của sinh viên."),
        "reasons": [{"text": f"Tín hiệu {name} góp phần vào mức rủi ro hiện tại.",
                     "evidence_features": [name]} for name in names],
        "support_suggestions": BRIEF_SUPPORT,
        "evidence": [{"feature_name": name, "observed_value": features.get(name), "contribution": None}
                     for name in names],
        "limitations": ["Dự đoán chỉ mang tính tham khảo; cố vấn cần xem xét thủ công."],
        "generation_status": "generated",
    }


def seed_llm_log(session: Any, creator: int, now: datetime) -> dict[str, int]:
    """Briefs of the last week and the LLM calls behind them (health tile needs >= 10 of each)."""
    from learnguard_backend.db import entities as db
    from sqlalchemy import select

    taken = {(row[0], row[1], row[2]) for row in session.execute(
        select(db.Brief.code_module, db.Brief.code_presentation, db.Brief.student_key))}
    candidates = [row for row in session.scalars(
        select(db.MLPrediction).where(db.MLPrediction.code_presentation == current_term(),
                                      db.MLPrediction.status == "scored")
        .order_by(db.MLPrediction.student_key).limit(500))
        if (row.code_module, row.code_presentation, row.student_key) not in taken]
    briefs = 0
    for call in llm_call_plan(now):
        wanted = call.pop("with_brief")
        brief_id = None
        if wanted and candidates:
            row = candidates.pop(0)
            brief = db.Brief(
                code_module=row.code_module, code_presentation=row.code_presentation,
                student_key=row.student_key, version=1, citations=[], status="awaiting_review",
                content=brief_content(row, fallback=call["status"] != "ok"),
                created_by=creator, created_at=call["called_at"])
            session.add(brief)
            session.flush()
            brief_id, briefs = brief.brief_id, briefs + 1
        session.add(db.LLMCall(brief_id=brief_id, **call))
    return {"llm_calls": LLM_CALLS, "briefs": briefs}


def seed_feedback(session: Any, now: datetime, reserved: set[tuple[str, str, str]]) -> dict[str, Any]:
    """Assessments and contacts for several modules, so group cells are not suppressed."""
    from learnguard_backend.db import entities as db
    from sqlalchemy import select

    used = _used_keys(session) | reserved
    assessed = Counter(session.scalars(select(db.PredictionAssessment.code_module)))
    kept_small = {module for module, count in assessed.items() if 0 < count < 10}
    pool: dict[str, list[tuple[Any, int]]] = {}
    for prediction, advisor in session.execute(
        select(db.MLPrediction, db.AdvisorAssignment.advisor_id).join(
            db.AdvisorAssignment,
            (db.AdvisorAssignment.code_module == db.MLPrediction.code_module)
            & (db.AdvisorAssignment.code_presentation == db.MLPrediction.code_presentation)
            & (db.AdvisorAssignment.student_key == db.MLPrediction.student_key),
        ).where(db.MLPrediction.code_presentation == current_term(), db.MLPrediction.status == "scored")
        .order_by(db.MLPrediction.student_key)
    ):
        key = (prediction.code_module, prediction.code_presentation, prediction.student_key)
        if key not in used and prediction.code_module not in kept_small:
            pool.setdefault(prediction.code_module, []).append((prediction, advisor))
    modules = sorted((m for m, rows in pool.items() if len(rows) >= 10),
                     key=lambda m: (-len(pool[m]), m))[:EXTRA_MODULES]

    def snapshot(p: Any) -> dict[str, Any]:
        return {"prediction_run_id": p.run_id, "model_version": p.model_version,
                "risk_score": p.risk_score, "threshold": p.threshold}

    channels = ("email", "phone", "in_person", "online_meeting")
    students = assessments = contacts = 0
    for r, module in enumerate(modules):
        closed = 0
        for p, (prediction, advisor) in enumerate(pool[module][:EXTRA_GROUP]):
            ids = {"code_module": prediction.code_module,
                   "code_presentation": prediction.code_presentation,
                   "student_key": prediction.student_key}
            disagree = (p + r) % 3 == 2
            session.add(db.PredictionAssessment(
                **ids, advisor_id=advisor, verdict="disagree" if disagree else "agree",
                reason_code=DISAGREE_CODES[(p + r) % len(DISAGREE_CODES)] if disagree else None,
                reason=None, created_at=now - timedelta(days=4 + p % 3, hours=p % 7),
                **snapshot(prediction)))
            extra: dict[str, Any] = {}
            if p % 6 == 5:
                status = EXTRA_OTHER_STATUSES[(p // 6) % len(EXTRA_OTHER_STATUSES)]
                case: dict[str, Any] = {"status": status, "created_ago": 2 + p % 5}
                if status != "no_response":
                    case["follow_up_in"] = 2 + p % 4
                outcome_code = None
            else:
                outcome_code, outcome = CLOSE_OUTCOMES[(p + r) % len(CLOSE_OUTCOMES)]
                case = {"status": "closed", "created_ago": 20 + p % 10,
                        "changed_ago": 8 + p % 8, "outcome": outcome}
                extra = {"needs_support": _NEEDS[closed % 30],
                         "main_barrier": _BARRIERS[(closed * 7 + r) % 30],
                         "support_given": _SUPPORT[(closed * 11 + r * 3) % 30]}
                closed += 1
            values = {**intervention_values(case, now), "channel": channels[(p + r) % len(channels)]}
            row = db.Intervention(**ids, advisor_id=advisor, **values, **extra)
            if outcome_code and hasattr(db.Intervention, "outcome_code"):
                row.outcome_code = outcome_code
            if hasattr(db.Intervention, "owner_id"):
                row.owner_id = advisor
            session.add(row)
            students += 1
            assessments += 1
            contacts += 1
    return {"modules": modules, "students": students, "assessments": assessments, "contacts": contacts}


def seed_earlier_term(
    session: Any, admin: int, fallback_advisor: int, now: datetime,
    results_for: Callable[[str, str], dict[str, str]] | None,
) -> dict[str, Any]:
    """Final results of the earlier term (and who was contacted), for the outcome comparison."""
    from learnguard_backend.db import entities as db
    from sqlalchemy import select

    if EARLIER_TERM >= current_term():  # "2014B" < "2014J": codes sort by time
        return {"outcomes": 0, "contacts": 0,
                "warning": f"{EARLIER_TERM} is not earlier than the current term; skipped"}
    predictions = session.scalars(select(db.MLPrediction).where(
        db.MLPrediction.code_presentation == EARLIER_TERM
    ).order_by(db.MLPrediction.code_module, db.MLPrediction.student_key)).all()
    if not predictions:
        return {"outcomes": 0, "contacts": 0, "warning": f"{EARLIER_TERM}: no predictions loaded; skipped"}
    if results_for is None:
        return {"outcomes": 0, "contacts": 0, "warning": "OULAD_DATA_DIR is not set; outcomes skipped"}
    have = {(r[0], r[1], r[2]) for r in session.execute(select(
        db.StudentOutcome.code_module, db.StudentOutcome.code_presentation,
        db.StudentOutcome.student_key).where(db.StudentOutcome.code_presentation == EARLIER_TERM))}
    contacted = {(r[0], r[1], r[2]) for r in session.execute(select(
        db.Intervention.code_module, db.Intervention.code_presentation,
        db.Intervention.student_key).where(db.Intervention.code_presentation == EARLIER_TERM))}
    advisors = {(r[0], r[1], r[2]): r[3] for r in session.execute(select(
        db.AdvisorAssignment.code_module, db.AdvisorAssignment.code_presentation,
        db.AdvisorAssignment.student_key, db.AdvisorAssignment.advisor_id).where(
        db.AdvisorAssignment.code_presentation == EARLIER_TERM))}
    results: dict[str, dict[str, str]] = {}
    taken: Counter[str] = Counter()
    outcomes = contacts = 0
    for prediction in predictions:
        module = prediction.code_module
        key = (module, prediction.code_presentation, prediction.student_key)
        if taken[module] >= EARLIER_PER_MODULE or key in have:
            continue
        if module not in results:
            try:
                results[module] = results_for(module, EARLIER_TERM)
            except (OSError, ValueError) as exc:
                return {"outcomes": outcomes, "contacts": contacts,
                        "warning": f"studentInfo.csv is unusable ({exc})"}
        final = results[module].get(prediction.student_key)
        if final is None:
            continue
        taken[module] += 1
        outcomes += 1
        ids = {"code_module": module, "code_presentation": prediction.code_presentation,
               "student_key": prediction.student_key}
        snapshot = {"prediction_run_id": prediction.run_id, "model_version": prediction.model_version,
                    "risk_score": prediction.risk_score, "threshold": prediction.threshold,
                    "prediction_status": prediction.status}
        session.add(db.StudentOutcome(
            **ids, **snapshot, final_result=final, source="oulad_replay", simulated=False,
            imported_by=admin, imported_at=now - timedelta(days=30)))
        flagged = (prediction.status == "scored" and prediction.risk_score is not None
                   and prediction.threshold is not None and prediction.risk_score >= prediction.threshold)
        bucket = _bucket(prediction.student_key)
        if flagged and key not in contacted and bucket < 55:
            advisor = advisors.get(key, fallback_advisor)
            values = intervention_values({
                "status": "closed", "created_ago": 120 + bucket % 20, "changed_ago": 100 + bucket % 10,
                "outcome": "Đã hỗ trợ và theo dõi đến cuối học phần."}, now)
            row = db.Intervention(**ids, advisor_id=advisor, **values)
            if hasattr(db.Intervention, "outcome_code"):
                row.outcome_code = "resolved"
            if hasattr(db.Intervention, "owner_id"):
                row.owner_id = advisor
            session.add(row)
            contacts += 1
    return {"outcomes": outcomes, "contacts": contacts}


def seed_extras(
    session: Any, users: dict[str, int], now: datetime,
    results_for: Callable[[str, str], dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Fill the empty sections once; a second run changes nothing."""
    from learnguard_backend.db import entities as db
    from sqlalchemy import select

    done = session.scalar(select(db.AuditLog.payload).where(db.AuditLog.action == EXTRAS_MARKER).limit(1))
    if done is not None:
        return {**done, "written": False}
    admin, advisor_a = users[ACCOUNTS[0][0]], users[ACCOUNTS[1][0]]
    seeded = session.scalar(select(db.AuditLog.payload).where(db.AuditLog.action == MARKER).limit(1)) or {}
    reserved = {tuple(value.split("/")) for value in (seeded.get("aliases") or {}).values()}
    report = {
        "llm": seed_llm_log(session, advisor_a, now),
        "feedback": seed_feedback(session, now, reserved),
        "earlier_term": seed_earlier_term(session, admin, advisor_a, now, results_for),
    }
    session.add(db.AuditLog(user_id=admin, action=EXTRAS_MARKER, entity=EXTRAS_MARKER,
                            entity_id=None, payload=report))
    return {**report, "written": True}


def ensure_trained_at(path: str, model_version: str, now: datetime) -> str:
    """Make the release file the API reads carry ``trained_at`` (the "Ngày huấn luyện" field)."""
    def stamp(days: float) -> str:
        return (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    file = Path(path)
    if not file.is_file():
        file.parent.mkdir(parents=True, exist_ok=True)
        day = (now - timedelta(days=9)).date().isoformat()
        data: Any = {
            "schema_version": "active-model-release.v1", "updated_at": stamp(8.8),
            "current_release": {
                "release_id": f"rel-{day}", "model_version": model_version,
                "snapshot_version": day.replace("-", "") + "T000000", "production_threshold": 0.5,
                "promoted_at": stamp(8.8), "trained_at": stamp(9),
            },
        }
        file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", "utf-8")
        return "created"
    try:
        data = json.loads(file.read_text("utf-8"))
    except (OSError, ValueError):
        return "unreadable"
    current = data.get("current_release") if isinstance(data, dict) else None
    if not isinstance(current, dict):
        return "unreadable"
    if isinstance(current.get("trained_at"), str):
        return "unchanged"
    current["trained_at"] = stamp(9)
    file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", "utf-8")
    return "updated"


def check_oulad(data_dir: str, presentations: list[list[str]]) -> list[str]:
    """POST /outcomes/replay needs studentInfo.csv with the students of these predictions."""
    from learnguard_backend.services.outcomes import replayed_results

    if not data_dir:
        return ["OULAD: WARNING OULAD_DATA_DIR is not set; outcome replay will fail"]
    lines = []
    for module, presentation in presentations:
        try:
            found = len(replayed_results(Path(data_dir), module, presentation))
        except (OSError, ValueError) as exc:
            return [f"OULAD: WARNING studentInfo.csv in {data_dir} is unusable ({exc})"]
        prefix = "" if found else "WARNING "
        lines.append(f"OULAD: {prefix}{module}/{presentation} has {found} final results")
    return lines


def main() -> int:
    if os.getenv("DEMO_SEED_CONFIRM") != CONFIRM:
        print(f"Refused: set DEMO_SEED_CONFIRM={CONFIRM} (demo or test stack only).", file=sys.stderr)
        return 2
    password = os.getenv("DEMO_ACCOUNT_PASSWORD", "")
    if len(password) < 12 or len(password.encode("utf-8")) > 72:
        print("DEMO_ACCOUNT_PASSWORD must be 12 characters to 72 UTF-8 bytes.", file=sys.stderr)
        return 2

    from learnguard_backend.db import entities as db
    from learnguard_backend.db.models import UserRecord
    from learnguard_backend.db.repository import SQLUserRepository
    from learnguard_backend.db.session import create_session_factory
    from learnguard_backend.services.auto_assignment import (
        assign_unassigned,
        fill_person_mapping,
        max_students,
        person_groups,
        unassigned_count,
    )
    from learnguard_backend.settings import BackendSettings
    from passlib.hash import bcrypt
    from sqlalchemy import func, select

    sessions = create_session_factory(BackendSettings.from_environment().database_url)
    data_dir = os.getenv("OULAD_DATA_DIR", "")
    if not (Path(data_dir) / "studentInfo.csv").is_file():
        print("OULAD_DATA_DIR must contain studentInfo.csv", file=sys.stderr)
        return 1
    with sessions.begin() as session:
        total = session.scalar(select(func.count()).select_from(db.MLPrediction)) or 0
        term_total = session.scalar(select(func.count()).select_from(db.MLPrediction).where(
            db.MLPrediction.code_presentation == current_term())) or 0
        if not term_total:
            print(f"No {current_term()} predictions loaded", file=sys.stderr)
            return 1
        cap = min(300, max_students(session))
        setting = session.get(db.AssignmentSettings, 1)
        if setting is None:
            session.add(db.AssignmentSettings(id=1, max_students_per_advisor=cap))
        else:
            setting.max_students_per_advisor = cap
    accounts = demo_accounts(total, cap)
    hashed = bcrypt.using(truncate_error=True).hash(password)
    statuses = SQLUserRepository(sessions).seed(
        [UserRecord(None, email, name, role, hashed) for email, role, name in accounts], force=False)
    for email, role, _ in accounts:
        print(f"account {statuses[email]} {email} ({role})")

    with sessions.begin() as session:
        rows = session.execute(select(db.User.email, db.User.user_id, db.User.role)
                               .where(db.User.email.in_([a[0] for a in accounts]))).all()
        roles = {row.email: row.role for row in rows}
        wrong = [email for email, role, _ in accounts if roles.get(email) != role]
        if wrong:
            print(f"Refused: existing accounts have another role: {', '.join(wrong)}", file=sys.stderr)
            return 1
        fill_person_mapping(session, data_dir)
        session.flush()
        mapped = set(session.scalars(select(db.StudentPerson.student_key)))
        missing = [key for keys in person_groups(session).values() for _, _, key in keys
                   if key not in mapped]
        if missing:
            raise ValueError(f"{len(missing)} predictions or assignments lack a person mapping")
        ids = {row.email: row.user_id for row in rows}
        moved = assign_other_terms(
            session, {ids[email] for email in DEMO_ADVISORS},
            [ids[email] for email, role, _ in accounts if role == "advisor" and email not in DEMO_ADVISORS],
            current_term(), cap)
        print(f"other-term assignments to non-demo advisors: {moved} changed")
        assign_unassigned(session, current_term())
        session.flush()
        if unassigned_count(session, current_term()):
            raise ValueError("Insufficient advisor capacity for all students")
        loads = session.execute(
            select(db.User.email, func.count(func.distinct(db.StudentPerson.person_key)))
            .outerjoin(db.AdvisorAssignment, db.AdvisorAssignment.advisor_id == db.User.user_id)
            .outerjoin(db.StudentPerson, db.StudentPerson.student_key == db.AdvisorAssignment.student_key)
            .where(db.User.role == "advisor", db.User.active.is_(True))
            .group_by(db.User.email).order_by(db.User.email)
        ).all()
        if any(count > cap for _, count in loads):
            raise ValueError("Existing assignments exceed the advisor capacity")
        report = session.scalar(select(db.AuditLog.payload).where(db.AuditLog.action == MARKER).limit(1))
        if report is None:
            report = _write_demo_data(
                session, {row.email: row.user_id for row in rows}, datetime.now(UTC))
            print("demo data: written")
        else:
            print("demo data: already seeded, nothing written")

        board_totals = seed_boards(session, {row.email: row.user_id for row in rows},
                                   data_dir, BackendSettings.from_environment().demo_clock)

        def results_for(module: str, presentation: str) -> dict[str, str]:
            from learnguard_backend.services.outcomes import replayed_results
            return replayed_results(Path(data_dir), module, presentation)

        extras = seed_extras(session, {row.email: row.user_id for row in rows}, datetime.now(UTC),
                             results_for)
        print("demo extras: written" if extras["written"] else "demo extras: already seeded")
        release_file = "not requested (MONITORING_ACTIVE_RELEASE is not set)"
        release_path = os.getenv("MONITORING_ACTIVE_RELEASE", "").strip()
        if release_path:
            version = session.scalar(select(db.MLPrediction.model_version).group_by(
                db.MLPrediction.model_version).order_by(func.count().desc()).limit(1)) or "unknown"
            release_file = ensure_trained_at(release_path, version, datetime.now(UTC))

    report = {**report, "advisor_counts": dict(loads), "board_totals": board_totals,
              "extras": extras, "release_file": release_file}
    print(json.dumps(report, indent=2, ensure_ascii=False))
    for line in check_oulad(os.getenv("OULAD_DATA_DIR", ""), report["presentations"]):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
