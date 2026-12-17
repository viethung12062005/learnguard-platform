"""Offline checks of scripts/ops/advisor_activity.py; the database flow is rehearsed by hand."""

import argparse
import importlib.util
import json
import stat
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "advisor_activity",
    Path(__file__).resolve().parents[1] / "scripts" / "ops" / "advisor_activity.py")
activity = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(activity)


def item(item_id, term="2014B", source="system", pinned=False):
    return {"id": item_id, "source": source, "pinned": pinned,
            "modules": [{"code_module": "AAA", "code_presentation": term, "student_key": "k"}]}


def test_plan_takes_only_open_untouched_items_of_the_term():
    board = {"columns": {"today": [item(1, term="2014J"), item(2, source="manual")],
                         "week": [item(3, pinned=True), item(4)], "backlog": [item(5)]}}

    assert [(e["step"], e["item_id"]) for e in activity.plan(board, "2014B")] == [
        (activity.STEPS[0][0], 4), (activity.STEPS[1][0], 5)]


class Database:
    def __init__(self):
        self.statements = []

    def run(self, sql):
        self.statements.append(sql)


def test_accounts_come_from_the_roster_and_passwords_are_not_printed(tmp_path, capsys, monkeypatch):
    path = tmp_path / "roster.csv"
    path.write_text("email,full_name,password\nA@example.test,Người A,pw-one\n"
                    "b@example.test,Người B,pw-two\n", encoding="utf-8")
    result = json.dumps({"a@example.test": "created", "b@example.test": "exists"})
    monkeypatch.setattr(activity.subprocess, "run", lambda *args, **kwargs: argparse.Namespace(
        returncode=0, stdout=result + "\n"))
    options = argparse.Namespace(roster=path, app_python="python",
                                 manifest=tmp_path / "manifest.json")

    activity.create_accounts(options, Database())

    assert "pw-" not in capsys.readouterr().out
    assert activity.load(options)["created"] == ["a@example.test"]
    assert stat.S_IMODE(options.manifest.stat().st_mode) == 0o600


def test_a_bad_roster_line_is_reported_without_its_content(tmp_path):
    path = tmp_path / "roster.csv"
    path.write_text("email,full_name,password\na@example.test,,secret-value\n", encoding="utf-8")

    with pytest.raises(SystemExit) as error:
        activity.roster(path)

    assert "line 2" in str(error.value) and "secret-value" not in str(error.value)
