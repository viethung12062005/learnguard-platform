"""Stream service: replay 2014B week by week and rescore it (cutoff days 34, 41, 48, 55).

`--serve` polls `stream_commands` (next_week, rescore, restore), publishes daily
statistics and a heartbeat, and scores in a child process so idle memory stays small.

For cutoff d the features come only from the train presentations and the 2014B
clicks streamed up to d. Drift is checked against the train split at that cutoff,
then the active champion scores and `ml_predictions` and `ml_risk_trajectory` are
upserted. Distribution drift is only recorded; a data quality failure quarantines
the week, so the previous scores stay. Nothing is ever retrained or promoted here.
The original week-4 `ml_predictions` rows are saved once, for `--action restore`.
"""

from __future__ import annotations

import argparse
import fcntl
import functools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

PRESENTATION = "2014B"
TRAIN_PRESENTATIONS = ("2013B", "2013J")
BASE_DAY = 27
MOVED = 0.01
LAST_DAY = 55
QUARANTINE = "DATA_QUALITY_OR_SEMANTIC_FAILURE"
_KEY = ["code_module", "student_key"]


def log(message: str) -> None:
    print(f"[score] {datetime.now(UTC):%H:%M:%S}Z {message}", flush=True)


def observed_base(vle: pd.DataFrame, seen_day: int, train_day: int) -> pd.DataFrame:
    """Clicks known before streaming: train history, and everything else up to `seen_day`."""
    train = vle["code_presentation"].isin(TRAIN_PRESENTATIONS)
    return vle[(train & (vle["date"] <= train_day)) | (~train & (vle["date"] <= seen_day))]


def append_day(seen: pd.DataFrame, path: Path, day: int) -> pd.DataFrame:
    events = pd.read_csv(path)
    if not (events["date"].eq(day).all() and events["code_presentation"].eq(PRESENTATION).all()):
        raise ValueError(f"live_events_invalid:day={day}")
    return pd.concat([seen, events[list(seen.columns)].astype(seen.dtypes)], ignore_index=True)


def movement(previous: pd.DataFrame, current: pd.DataFrame) -> dict[str, int]:
    merged = previous.merge(current, on=_KEY, suffixes=("_old", "_new"))
    delta = merged["risk_score_new"] - merged["risk_score_old"]
    was = merged["risk_score_old"] >= merged["threshold_old"]
    flagged = merged["risk_score_new"] >= merged["threshold_new"]
    return {
        "compared": int(delta.notna().sum()),
        "up": int((delta > MOVED).sum()),
        "down": int((delta < -MOVED).sum()),
        "flagged": int(flagged.sum()),
        "newly_flagged": int((flagged & ~was).sum()),
        "unflagged": int((was & ~flagged).sum()),
    }


def save_backup(path: Path, records: list[str]) -> None:
    """Write the original rows once; an existing backup is never replaced."""
    if path.exists():
        return
    if not records:
        raise ValueError("live_backup_no_rows")
    if any(json.loads(record)["cutoff_day"] != BASE_DAY for record in records):
        raise ValueError("live_backup_rows_not_week4")
    write_once(path, records)


def write_once(path: Path, records: list[str]) -> None:
    """Atomic, and an existing backup is never overwritten."""
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(".tmp")
    pending.write_text("".join(f"{record}\n" for record in records), encoding="utf-8")
    os.replace(pending, path)


def load_backup(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def split_for_drift(snapshot: Path) -> tuple[Path, Path]:
    """Split one cutoff snapshot into the train baseline and the 2014B cohort."""
    frame = pd.read_parquet(snapshot)
    # Train and 2014B never share a presentation, so compare the module mix only.
    if "module_presentation" in frame.columns:
        frame["module_presentation"] = frame["code_module"]
    ledger = snapshot.parent / f"{snapshot.stem}.ledger.json"
    paths = []
    for name, split in (("current", "validation"), ("baseline", "train")):
        path = snapshot.parent / f"drift-{name}.parquet"
        frame[frame["split"] == split].to_parquet(path, index=False)
        shutil.copyfile(ledger, path.parent / f"{path.stem}.ledger.json")
        paths.append(path)
    return paths[0], paths[1]


def wait_for(path: Path, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        error = path.parent / "error"
        if error.exists():
            raise RuntimeError(f"replay_failed:{error.read_text(encoding='utf-8')}")
        if time.monotonic() > deadline:
            raise TimeoutError(f"live_wait_timeout:{path.name}")
        time.sleep(0.2)


def next_days(current_day: int) -> tuple[int, int]:
    """The not yet streamed days of the next (or unfinished) week."""
    if current_day >= LAST_DAY:
        raise ValueError("Đã stream hết tuần 5-8. Hãy khôi phục về tuần 4 để chạy lại.")
    first = current_day + 1
    return first, first + 6 - first % 7


def day_stats(path: Path, day: int) -> dict[str, int]:
    events = pd.read_csv(path)
    return {
        "sim_day": day, "sim_week": day // 7 + 1, "events": len(events),
        "clicks": int(events["sum_click"].sum()),
        "active_students": len(events[["code_module", "id_student"]].drop_duplicates()),
    }


@functools.cache
def _engine(dsn: str):
    from learnguard.ml.predictions_store import _sqlalchemy_dsn
    from sqlalchemy import create_engine

    return create_engine(_sqlalchemy_dsn(dsn))


def read_rows(dsn: str) -> list[str]:
    from sqlalchemy import text

    with _engine(dsn).connect() as connection:
        return list(connection.execute(text(
            "SELECT row_to_json(p)::text FROM ml_predictions AS p "
            "WHERE p.code_presentation = :presentation ORDER BY p.code_module, p.student_key"
        ), {"presentation": PRESENTATION}).scalars())


def restore(dsn: str, records: list[str]) -> int:
    """Put every saved row back, column for column, in one transaction."""
    from sqlalchemy import text

    keys = ("code_module", "code_presentation", "student_key")
    columns = ", ".join(f'"{name}"' for name in json.loads(records[0]) if name not in (*keys, "id"))
    statement = text(
        f"UPDATE ml_predictions AS p SET ({columns}) = (SELECT {columns} FROM "
        "json_populate_record(NULL::ml_predictions, CAST(:row AS json))) "
        "WHERE p.code_module = :code_module AND p.code_presentation = :code_presentation "
        "AND p.student_key = :student_key"
    )
    updated = 0
    with _engine(dsn).begin() as connection:
        for record in records:
            row = json.loads(record)
            if row["code_presentation"] != PRESENTATION:
                raise ValueError("live_backup_foreign_presentation")
            updated += connection.execute(
                statement, {"row": record, **{key: row[key] for key in keys}}
            ).rowcount
    return updated


def read_trajectory(dsn: str) -> list[str]:
    return [row[0] for row in _execute(
        dsn, "SELECT row_to_json(t)::text FROM ml_risk_trajectory AS t "
             "WHERE t.code_presentation = :presentation", presentation=PRESENTATION)]


def restore_trajectory(dsn: str, records: list[str]) -> None:
    """Replace the 2014B trajectory with the saved rows, in one transaction."""
    from sqlalchemy import text

    insert = text("INSERT INTO ml_risk_trajectory SELECT * FROM "
                  "json_populate_record(NULL::ml_risk_trajectory, CAST(:row AS json))")
    if any(json.loads(record)["code_presentation"] != PRESENTATION for record in records):
        raise ValueError("live_backup_foreign_presentation")
    with _engine(dsn).begin() as connection:
        connection.execute(text(
            "DELETE FROM ml_risk_trajectory WHERE code_presentation = :presentation"
        ), {"presentation": PRESENTATION})
        for record in records:
            connection.execute(insert, {"row": record})


def _frame(records: list[str]) -> pd.DataFrame:
    return pd.DataFrame([json.loads(record) for record in records])


def _as_trajectory(predictions: pd.DataFrame) -> pd.DataFrame:
    """The champion predictions as trajectory rows."""
    from learnguard.ml.trajectory import TRAJECTORY_COLUMNS

    rows = predictions.loc[:, list(TRAJECTORY_COLUMNS)].copy()
    rows["risk_score"] = rows["risk_score"].astype("float64").where(rows["status"] == "scored")
    return rows


def score_week(processed: Path, work: Path, artifacts: Path, day: int, run_id: str,
               dsn: str, keys: pd.DataFrame, previous: pd.DataFrame) -> dict[str, object]:
    """Score cutoff `day` with the champion; returns the `stream_weekly_runs` values."""
    from drift_monitor import DriftMonitor, publish_drift_report
    from learnguard.data.features import build_feature_snapshot
    from learnguard.data.leakage import audit_snapshot
    from learnguard.ml.predictions_store import PredictionStore, PredictionStoreConfig
    from learnguard.ml.trajectory import TrajectoryStore

    week = day // 7 + 1
    score_id = f"live-{PRESENTATION}-d{day}"  # stable, so a re-run is idempotent
    started = time.monotonic()
    run_dir = work / f"score-{day}"
    run_dir.mkdir()
    snapshot = run_dir / "snapshot.parquet"
    build_feature_snapshot(processed, snapshot, day)
    if audit_snapshot(snapshot, processed, day).status != "ok":
        raise ValueError(f"live_leakage_audit_failed:day={day}")

    current, baseline = split_for_drift(snapshot)
    report = DriftMonitor().evaluate(
        current, baseline, run_id=f"{run_id}-d{day}", labels_pending=True
    )
    publish_drift_report(artifacts, report)
    log(f"week {week} drift vs train at day {day}: max PSI={report.max_psi:.3f} "
        f"decision={report.decision} (recorded only; no retrain)")
    result = {
        "cutoff_day": day, "sim_week": week, "status": "ok", "scored": 0, "risk_up": 0,
        "risk_down": 0, "drift_decision": str(report.decision), "max_psi": float(report.max_psi),
    }
    if report.decision == QUARANTINE:
        log(f"week {week} QUARANTINED: data quality failure, previous scores stay")
        shutil.rmtree(run_dir)
        return {**result, "status": "quarantined"}

    from retrain_pipeline import (
        _score_snapshot_with_champion_release,
        load_active_release_pointer,
    )

    pointer = load_active_release_pointer(artifacts)
    if not pointer or not pointer.get("current_release"):
        raise ValueError("live_champion_release_missing")
    champion = pointer["current_release"]
    batch = run_dir / "batch" / "predictions.parquet"
    _score_snapshot_with_champion_release(snapshot, champion, batch, score_id)
    scored = pd.read_parquet(batch)
    scored = scored[scored["code_presentation"] == PRESENTATION]
    rows = _as_trajectory(scored)
    # Update-only: rows that did not exist at week 4 are never created.
    scored = scored.merge(keys, on=_KEY, how="left", indicator=True)
    scored = scored[scored.pop("_merge") == "both"]
    with PredictionStore(PredictionStoreConfig(dsn=dsn, table="ml_predictions")) as store:
        written = store.write_predictions(scored, score_id)
    TrajectoryStore(dsn).write(rows)

    moved = movement(previous, scored)
    log(f"week {week} (cutoff day {day}): risk up={moved['up']} down={moved['down']} of "
        f"{moved['compared']} vs previous scores | at/above threshold={moved['flagged']} "
        f"(+{moved['newly_flagged']} new, -{moved['unflagged']}) | upserted {written} "
        f"predictions ({len(keys) - written} unchanged: left the course), "
        f"{len(rows)} trajectory rows | {time.monotonic() - started:.0f}s")
    shutil.rmtree(run_dir)
    return {**result, "scored": written, "risk_up": moved["up"], "risk_down": moved["down"]}


def score(dsn: str, day: int, run_id: str, data_dir: Path, artifacts: Path, result: Path) -> None:
    """Child process: rebuild features from the streamed days up to `day` and score."""
    from learnguard.data.ingestion import ingest_oulad
    from learnguard.ml.trajectory import TrajectoryStore, _score_cutoff

    backup = _frame(load_backup(_backup_path(artifacts)))
    with tempfile.TemporaryDirectory() as temporary:
        work = Path(temporary)
        processed = work / "processed"
        ingest_oulad(data_dir / "oulad", processed)
        vle_path = processed / "canonical" / "studentVle.parquet"
        seen = observed_base(pd.read_parquet(vle_path), BASE_DAY, LAST_DAY)

        for streamed in range(BASE_DAY + 1, day + 1):
            seen = append_day(seen, artifacts / "live-stream" / "days" / f"day-{streamed}.csv",
                              streamed)
        seen.to_parquet(vle_path, index=False)
        values = score_week(processed, work, artifacts, day, run_id, dsn, backup[_KEY],
                            _frame(read_rows(dsn)))
        if values["status"] == "ok":
            # Weeks 2 and 4 of the web chart: week 4 is exactly what the web showed.
            clicks = pd.read_parquet(vle_path)
            observed_base(clicks, BASE_DAY, 13).to_parquet(vle_path, index=False)
            (work / "early").mkdir()
            early, _ = _score_cutoff(
                processed, work / "early", f"live-{PRESENTATION}-d13", 13, ("validation",)
            )
            TrajectoryStore(dsn).write(
                pd.concat([early, _as_trajectory(backup)], ignore_index=True)
            )
    result.write_text(json.dumps(values), encoding="utf-8")


def _trajectory_backup_path(artifacts: Path) -> Path:
    return artifacts / "live-stream" / f"ml_risk_trajectory_{PRESENTATION}.jsonl"


def _backup_path(artifacts: Path) -> Path:
    return artifacts / "live-stream" / f"ml_predictions_{PRESENTATION}_week4.jsonl"


@contextmanager
def _locked(path: Path, mode: str):
    with path.open(mode) as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _execute(dsn: str, sql: str, **values: object) -> list:
    from sqlalchemy import text

    with _engine(dsn).begin() as connection:
        result = connection.execute(text(sql), values)
        return list(result) if result.returns_rows else []


def _current_day(dsn: str) -> int:
    return _execute(dsn, "SELECT current_day FROM stream_status WHERE id = 1")[0][0]


def _set_day(dsn: str, day: int) -> None:
    _execute(dsn, "UPDATE stream_status SET current_day = :day, heartbeat_at = now() "
                  "WHERE id = 1", day=day)


def _record_run(dsn: str, values: dict[str, object]) -> None:
    columns = ", ".join(values)
    params = ", ".join(f":{name}" for name in values)
    _execute(dsn, f"INSERT INTO stream_weekly_runs ({columns}, finished_at) "
                  f"VALUES ({params}, now())", **values)


class Service:
    def __init__(self, args: argparse.Namespace, dsn: str) -> None:
        self.args, self.dsn = args, dsn
        self.store = args.artifacts_dir / "live-stream"
        self.days = self.store / "days"
        self.days.mkdir(parents=True, exist_ok=True)

    def stream_week(self) -> int:
        first, last = next_days(_current_day(self.dsn))
        run_id = f"w{first}-{datetime.now(UTC):%Y%m%dT%H%M%S}"
        target = self.args.exchange / run_id
        target.mkdir(parents=True)
        pending = target / "request.tmp"
        pending.write_text(json.dumps({
            "first_day": first, "last_day": last,
            "seconds_per_day": self.args.seconds_per_day,
        }), encoding="utf-8")
        os.replace(pending, target / "request.json")
        try:
            for day in range(first, last + 1):
                wait_for(target / f"day-{day}.csv", 300 + self.args.seconds_per_day)
                # The exchange is another volume: copy aside, then rename, so the API
                # (which reads this folder) never sees a half-written day.
                pending = self.days / f"day-{day}.tmp"
                shutil.move(target / f"day-{day}.csv", pending)
                os.replace(pending, self.days / f"day-{day}.csv")
                stats = day_stats(self.days / f"day-{day}.csv", day)
                _execute(self.dsn,
                         "INSERT INTO stream_daily_stats (sim_day, sim_week, events, clicks, "
                         "active_students, updated_at) VALUES (:sim_day, :sim_week, :events, "
                         ":clicks, :active_students, now()) ON CONFLICT (sim_day) DO UPDATE SET "
                         "sim_week = EXCLUDED.sim_week, events = EXCLUDED.events, "
                         "clicks = EXCLUDED.clicks, "
                         "active_students = EXCLUDED.active_students, updated_at = now()", **stats)
                _set_day(self.dsn, day)
                log(f"day {day} stored: {stats['events']} events, {stats['clicks']} clicks")
        except BaseException:
            (target / "abort").touch()
            raise
        shutil.rmtree(target, ignore_errors=True)
        return last

    def score(self, day: int) -> str:
        if day <= BASE_DAY:
            raise ValueError("Chưa có dữ liệu stream sau tuần 4 để chấm lại.")
        week = day // 7 + 1
        run_id = f"live-{datetime.now(UTC):%Y%m%dT%H%M%S}"
        result = self.store / "result.json"
        try:
            log(f"scoring cutoff day {day}")
            with _locked(self.args.ml_lock, "r"):  # never beside another ML job
                subprocess.run(
                    [sys.executable, __file__, "--score", str(day), "--run-id", run_id,
                     "--data-dir", str(self.args.data_dir),
                     "--artifacts-dir", str(self.args.artifacts_dir), "--result", str(result)],
                    check=True, timeout=1800,
                )
            values = json.loads(result.read_text(encoding="utf-8"))
        except Exception:
            _record_run(self.dsn, {"cutoff_day": day, "sim_week": week, "status": "failed"})
            raise
        _record_run(self.dsn, values)
        if values["status"] == "quarantined":
            return f"Tuần {week}: dữ liệu bị cách ly, không ghi điểm."
        return (f"Tuần {week}: chấm {values['scored']} sinh viên, "
                f"{values['risk_up']} tăng, {values['risk_down']} giảm rủi ro.")

    def restore(self) -> str:
        records = load_backup(_backup_path(self.args.artifacts_dir))
        updated = restore(self.dsn, records)
        restore_trajectory(
            self.dsn, load_backup(_trajectory_backup_path(self.args.artifacts_dir))
        )
        _execute(self.dsn, "DELETE FROM stream_daily_stats")
        _execute(self.dsn, "DELETE FROM stream_weekly_runs")
        _set_day(self.dsn, BASE_DAY)
        for path in self.days.glob("day-*.csv"):
            path.unlink()
        log(f"restored {updated} of {len(records)} rows to week 4")
        return f"Đã khôi phục {updated} bản ghi về tuần 4."

    def run(self, action: str) -> str:
        with _locked(self.store / ".lock", "a"):
            if action == "next_week":
                return self.score(self.stream_week())
            if action == "rescore":
                return self.score(_current_day(self.dsn))
            if action == "restore":
                return self.restore()
            raise ValueError(f"stream_action_unknown:{action}")

    def serve(self) -> None:
        backup = _backup_path(self.args.artifacts_dir)
        if not backup.exists():  # before the first write of either table
            write_once(
                _trajectory_backup_path(self.args.artifacts_dir), read_trajectory(self.dsn)
            )
        save_backup(backup, read_rows(self.dsn))
        for stale in self.args.exchange.iterdir():
            shutil.rmtree(stale, ignore_errors=True)
        _execute(self.dsn, "INSERT INTO stream_status (id, current_day, heartbeat_at) "
                           "VALUES (1, :day, now()) ON CONFLICT (id) DO UPDATE SET "
                           "heartbeat_at = now()", day=BASE_DAY)
        _execute(self.dsn, "UPDATE stream_commands SET status = 'failed', finished_at = now(), "
                           "message = 'stream service restarted' WHERE status = 'running'")
        threading.Thread(target=self._heartbeat, daemon=True).start()
        log(f"ready at simulated day {_current_day(self.dsn)}; waiting for commands")
        while True:
            claimed = _execute(
                self.dsn, "UPDATE stream_commands SET status = 'running' WHERE id = "
                "(SELECT id FROM stream_commands WHERE status = 'pending' ORDER BY id LIMIT 1) "
                "AND status = 'pending' RETURNING id, action")
            if not claimed:
                time.sleep(2.0)
                continue
            command, action = claimed[0]
            log(f"command {command}: {action}")
            try:
                status, message = "done", self.run(action)
            except Exception as exc:  # noqa: BLE001 - report and keep serving
                status, message = "failed", str(exc)[:500]
            _execute(self.dsn, "UPDATE stream_commands SET status = :status, message = :message, "
                               "finished_at = now() WHERE id = :id",
                     status=status, message=message, id=command)
            log(f"command {command} {status}: {message}")

    def _heartbeat(self) -> None:
        while True:
            try:
                _execute(self.dsn, "UPDATE stream_status SET heartbeat_at = now() WHERE id = 1")
            except Exception as exc:  # noqa: BLE001 - report and keep serving
                log(f"heartbeat failed: {type(exc).__name__}")
            time.sleep(5.0)


def main() -> None:
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--serve", action="store_true")
    mode.add_argument("--restore", action="store_true")
    mode.add_argument("--score", type=int, metavar="DAY")
    parser.add_argument("--run-id", default="live-manual")
    parser.add_argument("--result", type=Path)
    parser.add_argument("--seconds-per-day", type=float,
                        default=float(os.getenv("LIVE_SECONDS_PER_DAY", "5")))
    parser.add_argument("--exchange", type=Path, default=Path("/mnt/data/live"))
    parser.add_argument("--data-dir", type=Path, default=Path("/mnt/data"))
    parser.add_argument("--artifacts-dir", type=Path, default=Path("/mnt/data/artifacts"))
    parser.add_argument("--ml-lock", type=Path, default=Path("/mnt/ml.lock"))
    args = parser.parse_args()

    dsn = os.environ["LEARNGUARD_PG_DSN"]
    if args.score is not None:
        score(dsn, args.score, args.run_id, args.data_dir, args.artifacts_dir, args.result)
    elif args.restore:
        log(Service(args, dsn).run("restore"))
    else:
        Service(args, dsn).serve()


if __name__ == "__main__":
    main()
