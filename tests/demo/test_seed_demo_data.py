"""Demo data seed: which predictions play which role, and the back-dated case values."""

from __future__ import annotations

import importlib.util
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "demo" / "seed_demo_data.py"
spec = importlib.util.spec_from_file_location("seed_demo_data", SCRIPT)
assert spec and spec.loader
seed = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = seed
spec.loader.exec_module(seed)

# (status, score) against threshold 0.5: high, medium, low, and the two unscored kinds.
KINDS = [("scored", 0.9)] * 6 + [("scored", 0.4), ("scored", 0.1),
                                 ("insufficient_data", None), ("manual_review", 0.6)]


def _profiles() -> list:
    profiles = []
    for module, count in (("AAA", 120), ("BBB", 90), ("CCC", 60), ("DDD", 30)):
        for index in range(count):
            status, score = KINDS[index % len(KINDS)]
            zero = index % 20 == 0
            profiles.append(seed.Profile(
                module, "2014J", f"{module}{index:013d}", status, score, 0.5,
                has_14d=zero or index % 20 == 1, clicks_14d=0 if zero else 7,
                weeks=frozenset({13, 27}) if zero else frozenset(),
            ))
    return profiles


def test_groups_match_the_sample_data_plan() -> None:
    chosen = seed.choose(_profiles())

    assert chosen.warnings == []
    aliases = chosen.aliases
    assert sorted(aliases) == [f"SV{n:02d}" for n in range(1, 13)]
    assert (aliases["SV01"].clicks_14d, aliases["SV01"].weeks) == (0, {13, 27})
    assert not aliases["SV02"].has_14d
    bands = {name: seed.band(p) for name, p in aliases.items()}
    assert {n for n, b in bands.items() if b == "high"} == {"SV01", "SV02", "SV03", "SV04",
                                                           "SV09", "SV10", "SV11"}
    assert (bands["SV05"], bands["SV06"], bands["SV07"], bands["SV08"], bands["SV12"]) == (
        "insufficient_data", "medium", "low", "medium", "manual_review")
    advisor_a = [*aliases.values(), *chosen.filler_a]
    assert (len(advisor_a), len(chosen.advisor_b), len(chosen.small)) == (40, 19, 6)
    assert {p.code_module for p in chosen.small} == {"DDD"}
    assert "DDD" not in {p.code_module for p in advisor_a}
    assert len({p.code_module for p in chosen.filler_a}) >= 2
    assert sum(p.code_module == "AAA" for p in chosen.filler_a) >= 10
    assert len(chosen.advisor_c) >= 10
    assigned = [p.key for p in (*advisor_a, *chosen.advisor_b, *chosen.small, *chosen.advisor_c)]
    assert len(assigned) == len(set(assigned)) == 75


def test_board_sample_preserves_today_and_leaves_week_items() -> None:
    from types import SimpleNamespace

    items = [SimpleNamespace(id=i, board_column="week", touched=False) for i in range(12)]
    items += [SimpleNamespace(id=20, board_column="today", touched=False)]
    items += [SimpleNamespace(id=21, board_column="week", touched=True)]

    selected = seed.board_sample(items)

    assert [item.id for item in selected["backlog"]] == [0, 1]
    assert [item.id for item in selected["snoozed"]] == [2, 3]
    assert [item.id for item in selected["done"]] == [4, 5]
    assert seed.board_sample(items[:1]) == {"backlog": [], "snoozed": [], "done": []}


def test_board_sample_prioritizes_snoozed_and_done_when_space_is_limited():
    from types import SimpleNamespace

    items = [SimpleNamespace(id=i, board_column="week", touched=False) for i in range(8)]
    sample = seed.board_sample(items)
    assert len(sample["snoozed"]) == len(sample["done"]) == 1
    assert not sample["backlog"]


def test_demo_includes_multiple_closed_outcomes_and_manual_case() -> None:
    cases = list(seed.CASES.values())
    assert len({case.get("outcome_code") for case in cases if case.get("status") == "closed"}) >= 3
    assert any(case.get("source") == "manual" for case in cases)


def test_missing_conditions_are_reported_not_invented() -> None:
    profiles = [p for p in _profiles() if p.status != "manual_review"]
    profiles = [replace(p, has_14d=True, clicks_14d=3, weeks=frozenset()) for p in profiles]

    chosen = seed.choose(profiles)

    assert "SV12" not in chosen.aliases
    assert {w.split(":")[0] for w in chosen.warnings} == {"SV01", "SV02", "SV12"}


@pytest.mark.parametrize(
    ("alias", "status", "follow_up", "contacted_days_ago"),
    [("SV02", "no_response", None, None), ("SV03", "contacted", 0, 3), ("SV04", "planned", -1, None),
     ("SV10", "planned", -8, None), ("SV11", "closed", None, 12)],
)
def test_cases_are_back_dated_from_the_seeding_day(alias, status, follow_up, contacted_days_ago) -> None:
    # 20:00 UTC is already the next day in the system's UTC+7 calendar.
    now = datetime(2026, 5, 1, 20, 0, tzinfo=UTC)

    values = seed.intervention_values(seed.CASES[alias], now)

    assert values["status"] == status
    expected = None if follow_up is None else date(2026, 5, 2) + timedelta(days=follow_up)
    assert values["follow_up_date"] == expected
    contacted = values["contacted_at"]
    assert (None if contacted is None else (now - contacted).days) == contacted_days_ago
    assert values["created_at"] <= values["status_changed_at"] == values["updated_at"] <= now


def test_refuses_to_write_without_the_confirmation_and_a_password(monkeypatch, capsys) -> None:
    monkeypatch.delenv("DEMO_SEED_CONFIRM", raising=False)
    assert seed.main() == 2
    monkeypatch.setenv("DEMO_SEED_CONFIRM", seed.CONFIRM)
    monkeypatch.setenv("DEMO_ACCOUNT_PASSWORD", "tooQz7")
    assert seed.main() == 2
    assert "tooQz7" not in capsys.readouterr().err
