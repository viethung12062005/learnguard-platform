#!/usr/bin/env python3
"""Create advisor accounts from a roster and record activity on each advisor's work board.

    advisor_activity.py accounts --roster CSV   before the deploy that first starts assignment
    advisor_activity.py apply                   after the deploy
    advisor_activity.py remove [--keep-accounts]

Students are assigned by the application itself (at API start and after rescoring); this script
never assigns any. `apply` records contacts, follow-ups, snoozes, a dismissal and done items
through the API, as each advisor whose password is in the roster or the accounts file, on the
students that advisor owns. The roster is a CSV with the header `email,full_name,password`; it is
personal data and stays outside the repository. Every command can be run again. `remove` deletes exactly the recorded activity and
deactivates the accounts this script created. Audit log rows are never removed. Passwords are
never printed. SQL (`psql` in the postgres container) is used only where the API has no operation.
Standard library only.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import secrets
import shlex
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from typing import Any

# (name, action, arguments). One step per student; `days` counts from the board date.
STEPS: tuple[tuple[str, str, dict[str, Any]], ...] = (
    ("email-reminder", "contact", {"channel": "email", "status": "contacted",
     "note": "Đã gửi email nhắc lịch nộp bài và hỏi thăm tình hình học tập."}),
    ("phone-guidance", "contact", {"channel": "phone", "status": "contacted",
     "support_given": "study_guidance",
     "note": "Đã gọi điện, hướng dẫn em chia lại lịch học theo tuần."}),
    ("meeting-planned", "contact", {"channel": "online_meeting", "status": "planned", "days": 3,
     "note": "Hẹn trao đổi trực tuyến về tiến độ các bài đánh giá."}),
    ("in-person-planned", "contact", {"channel": "in_person", "status": "planned", "days": 7,
     "note": "Hẹn gặp tại văn phòng cố vấn để lập kế hoạch ôn tập."}),
    ("no-answer", "contact", {"channel": "phone", "status": "no_response", "days": 2,
     "note": "Gọi hai lần chưa liên lạc được, sẽ gọi lại."}),
    ("call-today", "contact", {"channel": "email", "status": "planned", "days": 0,
     "note": "Cần kiểm tra phản hồi của em trong hôm nay."}),
    ("closed-resolved", "close", {"channel": "email", "outcome_code": "resolved",
     "note": "Trao đổi về các bài còn thiếu.",
     "outcome": "Em đã nắm lại hạn nộp và có kế hoạch hoàn thành."}),
    ("closed-referred", "close", {"channel": "in_person", "outcome_code": "referred",
     "note": "Em cần hỗ trợ thêm về phương pháp học.",
     "outcome": "Đã chuyển em sang bộ phận hỗ trợ học tập."}),
    ("snooze-short", "board", {"column": "snoozed", "days": 5}),
    ("snooze-long", "board", {"column": "snoozed", "days": 10}),
    ("dismiss", "board", {"dismiss_reason": "not_a_concern",
     "dismiss_note": "Em đã báo trước lịch bận, vẫn theo kịp môn học."}),
    ("done", "board", {"column": "done"}),
    ("pin", "board", {"pinned": True}),
)

# Runs inside the API container with the application's own user repository; input arrives on stdin.
CREATE_USERS = """
import json, os, sys
from passlib.hash import bcrypt
from learnguard_backend.db.models import UserRecord
from learnguard_backend.db.repository import SQLUserRepository
from learnguard_backend.db.session import create_session_factory
accounts = json.loads(sys.stdin.read())
repository = SQLUserRepository(create_session_factory(os.environ["DATABASE_URL"]))
result = repository.seed([UserRecord(None, a["email"], a["name"], "advisor",
                                     bcrypt.using(truncate_error=True).hash(a["password"]))
                          for a in accounts], force=False)
print(json.dumps(result))
"""


def fail(message: str) -> None:
    raise SystemExit(f"ERROR: {message}")


def quote(text: str) -> str:
    """A SQL literal that cannot be closed by its own content."""
    tag = f"$q{secrets.token_hex(4)}$"
    return f"{tag}{text}{tag}"


class Database:
    def __init__(self, command: str) -> None:
        self.command = shlex.split(command)

    def run(self, sql: str) -> str:
        done = subprocess.run([*self.command, "-v", "ON_ERROR_STOP=1", "-qtA", "-f", "-"],
                              input=sql, text=True, capture_output=True, check=False)
        if done.returncode:
            fail(f"psql failed: {done.stderr.strip()}")
        return done.stdout.strip()

    def json(self, query: str) -> Any:
        return json.loads(self.run(query) or "null")

    def item(self, item_id: int) -> dict[str, Any]:
        return self.json(f"SELECT to_jsonb(w) FROM work_item w WHERE id={int(item_id)};")

    def events(self, item_id: int) -> set[int]:
        return set(self.json("SELECT coalesce(json_agg(id), '[]') FROM work_item_event "
                             f"WHERE work_item_id={int(item_id)};"))


class Api:
    def __init__(self, base: str, email: str, password: str) -> None:
        self.base, self.token = base.rstrip("/"), ""
        self.token = self.call("POST", "/auth/login", {"email": email, "password": password})[
            "access_token"]

    def call(self, method: str, path: str, body: Any = None) -> Any:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(
            self.base + path, method=method, headers=headers,
            data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            fail(f"{method} {path.split('?')[0]} -> HTTP {error.code}")
        except urllib.error.URLError as error:
            fail(f"cannot reach the API: {error.reason}")


def write_private(path: Path, text: str) -> None:
    """Replace a file that only its owner may read."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.unlink(missing_ok=True)
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w",
                   encoding="utf-8") as handle:
        handle.write(text)
    os.replace(temporary, path)


def load(options: argparse.Namespace) -> dict[str, Any]:
    if options.manifest.exists():
        return json.loads(options.manifest.read_text("utf-8"))
    return {"created": [], "activity": {}}


def save(path: Path, manifest: dict[str, Any]) -> None:
    write_private(path, json.dumps(manifest, ensure_ascii=False, indent=1))


def passwords(path: Path) -> dict[str, str]:
    """`email:password` lines; a missing file is empty."""
    if not path.is_file():
        return {}
    pairs = (line.partition(":") for line in path.read_text("utf-8").splitlines())
    return {email: password for email, _, password in pairs if email and password}


def container_api() -> str:
    """The API container itself: after TLS setup the VM's port 80 only redirects."""
    done = subprocess.run(["docker", "inspect", "-f",
                           "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", "lg-api"],
                          text=True, capture_output=True, check=False)
    if done.returncode or not done.stdout.split():
        fail("cannot find the lg-api container; pass --api-url")
    return f"http://{done.stdout.split()[0]}:8000"


def roster(path: Path) -> list[dict[str, str]]:
    """Accounts from the roster file; errors name the line, never its content."""
    if not path.is_file():
        return []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    accounts = []
    for number, row in enumerate(rows, start=2):
        email = (row.get("email") or "").strip().lower()
        name, password = (row.get("full_name") or "").strip(), row.get("password") or ""
        if "@" not in email or not name or not password or len(password.encode()) > 72:
            fail(f"{path}: line {number} needs email, full_name and a password of 1-72 bytes")
        accounts.append({"email": email, "name": name, "password": password})
    if len({a["email"] for a in accounts}) != len(accounts):
        fail(f"{path}: an email appears twice")
    return accounts


def create_accounts(options: argparse.Namespace, database: Database) -> None:
    """Create the roster accounts that are missing. Existing accounts are not changed."""
    accounts = roster(options.roster)
    if not accounts:
        fail(f"no roster at {options.roster}")
    manifest = load(options)
    save(options.manifest, manifest)
    done = subprocess.run([*shlex.split(options.app_python), "-c", CREATE_USERS],
                          input=json.dumps(accounts), text=True, capture_output=True, check=False)
    if done.returncode:
        fail("could not create the accounts in the API container")  # output may hold secrets
    result = json.loads(done.stdout.strip().splitlines()[-1])
    created = {email for email, state in result.items() if state == "created"}
    manifest["created"] = sorted(set(manifest["created"]) | created)
    save(options.manifest, manifest)
    # Accounts that an earlier `remove` deactivated come back.
    ours = [a["email"] for a in accounts if a["email"] in manifest["created"]]
    if ours:
        emails = ",".join(quote(email) for email in ours)
        database.run(f"UPDATE users SET active=true WHERE lower(email) IN ({emails}) "
                     "AND role='advisor' AND NOT active;")
    print(f"created={len(created)} already_present={len(accounts) - len(created)}")


def plan(board: dict[str, Any], term: str) -> list[dict[str, Any]]:
    """Give each step one untouched open student of the term, in board order."""
    people = []
    for column in ("today", "week", "backlog"):
        for item in board["columns"][column]:
            module = next((m for m in item["modules"] if m["code_presentation"] == term), None)
            if module and item["source"] == "system" and not item["pinned"]:
                people.append((item["id"], module))
    return [{"step": name, "item_id": item_id, "state": "pending",
             "student": [module["code_module"], term, module["student_key"]]}
            for (name, _, _), (item_id, module) in zip(STEPS, people)]


def act(api: Api, entry: dict[str, Any], action: str, args: dict[str, Any], today: date) -> None:
    """Make the API calls of one step; `entry` keeps the intervention id it creates."""
    fields = {key: value for key, value in args.items() if key != "days"}
    until = (today + timedelta(days=args["days"])).isoformat() if "days" in args else None
    if action == "board":
        if until:
            fields["snoozed_until"] = until
        api.call("PATCH", f"/me/board/items/{entry['item_id']}", fields)
        return
    path = "/predictions/{}/{}/{}/interventions".format(*entry["student"])
    # A run that stopped after the POST left the record behind: take it over, do not add another.
    existing = next((row for row in api.call("GET", path)["items"]
                     if row.get("note") == args["note"]), None)
    body = {"channel": args["channel"], "note": args["note"],
            "status": "contacted" if action == "close" else args["status"]}
    if until:
        body["follow_up_date"] = until
    if "support_given" in args:
        body["support_given"] = args["support_given"]
    row = existing or api.call("POST", path, body)
    entry["intervention_id"] = row["intervention_id"]
    if action == "close" and row["status"] != "closed":
        api.call("PUT", f"{path}/{row['intervention_id']}", {
            "status": "closed", "outcome_code": args["outcome_code"], "outcome": args["outcome"]})


def record(options: argparse.Namespace, database: Database, manifest: dict[str, Any],
           email: str, password: str) -> int:
    """Run the steps of one advisor that are not done yet; return how many ran."""
    api = Api(options.api_url, email, password)
    board = api.call("GET", "/me/board")  # builds the board on first use
    entries = manifest["activity"].get(email)
    if not entries:
        entries = manifest["activity"][email] = plan(board, options.term)
        save(options.manifest, manifest)
    steps = {name: (action, args) for name, action, args in STEPS}
    today = date.fromisoformat(board["today"])
    ran = 0
    for entry in entries:
        if entry["state"] == "done":
            continue
        if entry["state"] == "pending":  # snapshot once, before the first call of this step
            entry["before"] = database.item(entry["item_id"])
            entry["events_before"] = sorted(database.events(entry["item_id"]))
            entry["state"] = "started"
            save(options.manifest, manifest)
        action, args = steps[entry["step"]]
        # A board change that already reached the database is not sent twice.
        if (action != "board"
                or database.item(entry["item_id"])["updated_at"] == entry["before"]["updated_at"]):
            act(api, entry, action, args, today)
        entry["events"] = sorted(database.events(entry["item_id"]) - set(entry["events_before"]))
        entry["after_updated_at"] = database.item(entry["item_id"])["updated_at"]
        entry["state"] = "done"
        save(options.manifest, manifest)
        ran += 1
    if len(entries) < len(STEPS):
        print(f"WARNING: {email}: only {len(entries)} of {len(STEPS)} students were available")
    return ran


def apply(options: argparse.Namespace, database: Database) -> None:
    options.api_url = options.api_url or container_api()
    manifest = load(options)
    save(options.manifest, manifest)
    advisors = database.json(
        "SELECT coalesce(json_agg(json_build_array(u.email, (SELECT count(*) FROM "
        "advisor_assignments a WHERE a.advisor_id=u.user_id AND a.code_presentation="
        f"{quote(options.term)})) ORDER BY u.user_id), '[]') "
        "FROM users u WHERE u.role='advisor' AND u.active;")
    known = passwords(options.accounts_file)
    known.update({a["email"]: a["password"] for a in roster(options.roster)})
    ran = 0
    for email, enrolments in advisors:
        print(f"{email}: {options.term} enrolments assigned={enrolments}")
        if not enrolments:
            print("  nothing assigned yet; the API assigns at start and after rescoring")
        elif email in known:
            ran += record(options, database, manifest, email, known[email])
        else:
            print("  no password on this machine: no activity recorded, "
                  "the board is built at first sign-in")
    print(f"steps_run={ran} manifest={options.manifest}")


def undo(database: Database, entry: dict[str, Any]) -> bool:
    """Delete what one step created and restore its board item; False if it changed since."""
    statements = ["BEGIN;"]
    if "intervention_id" in entry:
        statements.append("DELETE FROM interventions WHERE intervention_id="
                          f"{int(entry['intervention_id'])};")
    if entry["events"]:
        ids = ",".join(str(int(i)) for i in entry["events"])
        statements.append(f"DELETE FROM work_item_event WHERE id IN ({ids});")
    before = entry["before"]
    # The advisor may have changed since (the app moves open items with their student).
    columns = ",".join(f'"{name}"' for name in before if name not in ("id", "advisor_id"))
    after = quote(json.dumps({"updated_at": entry["after_updated_at"]}))
    # Restore only an item nobody changed since, and never make a second open item.
    statements.append(
        f"UPDATE work_item w SET ({columns}) = (SELECT {columns} FROM jsonb_populate_record("
        f"NULL::work_item, {quote(json.dumps(before, ensure_ascii=False))}::jsonb)) "
        f"WHERE w.id={int(entry['item_id'])} AND w.updated_at=(SELECT updated_at FROM "
        f"jsonb_populate_record(NULL::work_item, {after}::jsonb)) "
        "AND NOT EXISTS (SELECT 1 FROM work_item o WHERE o.id<>w.id AND o.done_kind IS NULL "
        "AND o.person_key=w.person_key) RETURNING 1;")
    statements.append("COMMIT;")
    return bool(database.run("\n".join(statements)))


def remove(options: argparse.Namespace, database: Database) -> None:
    path = options.manifest
    if not path.exists():
        print("nothing to remove: no manifest")
        return
    manifest = load(options)
    entries = [e for steps in manifest["activity"].values() for e in steps]
    if any(entry["state"] == "started" for entry in entries):
        fail("a previous apply stopped mid-step; run apply again, then remove")
    done = [entry for entry in reversed(entries) if entry["state"] == "done"]
    kept = [entry["item_id"] for entry in done if not undo(database, entry)]
    interventions = sum("intervention_id" in entry for entry in done)
    print(f"removed interventions={interventions} "
          f"board_events={sum(len(e['events']) for e in done)} items_restored={len(done) - len(kept)}")
    if kept:
        print(f"left as they are (changed since apply): work_item ids {sorted(kept)}")
    manifest["activity"] = {}
    if manifest["created"] and not options.keep_accounts:
        emails = ",".join(quote(email) for email in manifest["created"])
        ids = f"SELECT user_id FROM users WHERE lower(email) IN ({emails}) AND role='advisor'"
        # An inactive advisor would keep their students. Freeing them lets the application assign
        # them again; students with a contact recorded by a person stay for an admin to move.
        freed = database.run(
            f"BEGIN; UPDATE users SET active=false WHERE user_id IN ({ids}); "
            f"WITH freed AS (DELETE FROM advisor_assignments a WHERE a.advisor_id IN ({ids}) "
            "AND NOT EXISTS (SELECT 1 FROM interventions i WHERE i.student_key=a.student_key) "
            "RETURNING 1) SELECT count(*) FROM freed; COMMIT;")
        print(f"deactivated_accounts={len(manifest['created'])} freed_enrolments={freed} "
              "(the API reassigns them)")
        manifest["created"] = []
    if manifest["created"]:
        save(path, manifest)  # accounts kept: a later remove can still deactivate them
    else:
        os.replace(path, path.with_name(f"{path.name}.removed-{secrets.token_hex(3)}"))


def main(argv: list[str] | None = None) -> int:
    base = Path(os.getenv("LG_BASE", "/opt/learnguard"))
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("command", choices=("accounts", "apply", "remove"))
    parser.add_argument("--keep-accounts", action="store_true",
                        help="remove: delete the activity only")
    parser.add_argument("--api-url", help="default: the lg-api container")
    parser.add_argument("--accounts-file", type=Path,
                        default=base / "deploy/digitalocean/.app-accounts")
    # Outside deploy/: a deploy mirrors that directory and would delete the file.
    parser.add_argument("--roster", type=Path, default=base / "data/advisor-roster.csv")
    parser.add_argument("--term", default="2014B")
    parser.add_argument("--manifest", type=Path,
                        default=base / "data/advisor-activity-manifest.json")
    parser.add_argument("--psql", default="docker exec -i lg-postgres psql -U lgadmin -d learnguard")
    parser.add_argument("--app-python", default="docker exec -i lg-api python")
    options = parser.parse_args(argv)
    database = Database(options.psql)
    {"accounts": create_accounts, "apply": apply, "remove": remove}[options.command](
        options, database)
    return 0


if __name__ == "__main__":
    sys.exit(main())
