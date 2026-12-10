"""Exercise demo board seeding against the backend's real board service."""

import os
import sys
from pathlib import Path

import pytest

BACKEND = Path(os.environ.get("LEARNGUARD_BACKEND_DIR", Path(__file__).resolve().parents[3] / "gap-be"))
if not (BACKEND / "tests" / "test_work_board.py").is_file():
    pytest.skip("backend checkout is required for board integration", allow_module_level=True)
pytest.importorskip("learnguard_backend")
sys.path.insert(0, str(BACKEND / "tests"))

from learnguard_backend.db.entities import AuditLog, User, WorkItem, WorkItemEvent
from sqlalchemy import func, select
from test_work_board import BoardCase

from scripts.demo.seed_demo_data import ACCOUNTS, BOARD_MARKER, seed_boards


def test_board_seed_and_repeat_preserve_advisor_changes():
    case = BoardCase(methodName="runTest")
    case.setUp()
    try:
        users = {email: index + 10 for index, (email, _, _) in enumerate(ACCOUNTS[1:4])}
        with case.factory.begin() as session:
            for email, user_id in users.items():
                session.add(User(user_id=user_id, email=email, full_name=email, role="advisor",
                                 password_hash="test", active=True))
        for index, user_id in enumerate(users.values()):
            for n in range(index * 20 + 1, index * 20 + 21):
                case.person(n, risk=0.9, advisor=user_id)
        case.write_data()
        with case.factory.begin() as session:
            totals = seed_boards(session, users, case.dir.name, True)
            for counts in totals.values():
                assert counts["week"] >= 6
                assert counts["backlog"] == counts["snoozed"] == counts["done"] == 2
            item = session.scalar(select(WorkItem).where(WorkItem.advisor_id == users[ACCOUNTS[1][0]],
                                                        WorkItem.board_column == "backlog"))
            item.note = "advisor edit"
            item_id = item.id
            before = session.scalar(select(func.count()).select_from(WorkItemEvent))
        with case.factory.begin() as session:
            assert seed_boards(session, users, case.dir.name, True) == totals
            assert session.get(WorkItem, item_id).note == "advisor edit"
            assert session.scalar(select(func.count()).select_from(WorkItemEvent)) == before
            assert session.scalar(select(func.count()).select_from(AuditLog).where(
                AuditLog.action == BOARD_MARKER)) == 3
    finally:
        case.doCleanups()
