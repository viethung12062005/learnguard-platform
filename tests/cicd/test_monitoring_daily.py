"""MON-01: the daily monitoring script, its systemd units and the installer.

The script runs with a fake `docker` (it executes the in-container body locally) and a fake
`python` (it stands in for the ML code), against temporary directories. Nothing touches a real
server, container or systemd.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "cd" / "monitoring-daily.sh"
INSTALLER = ROOT / "scripts" / "oci" / "install-monitoring-timer.sh"
SERVICE = ROOT / "deploy" / "oci" / "systemd" / "learnguard-monitoring.service"
TIMER = ROOT / "deploy" / "oci" / "systemd" / "learnguard-monitoring.timer"

FAKE_DOCKER = """#!/bin/sh
if [ "$1" = inspect ]; then echo "docker inspect" >> "$FAKE_LOG"; echo "${FAKE_API_STATE:-running}"; exit 0; fi
while [ $# -gt 0 ] && [ "$1" != ml-worker ]; do shift; done
shift
[ "$1" = -c ] || exit 99
body=$2
shift 2
echo "docker run step=$2" >> "$FAKE_LOG"
exec sh -c "$body" "$@"
"""

# Stands in for the ML code that the container runs.
FAKE_PYTHON = """#!/bin/sh
if [ "$1" = -c ]; then echo "preflight" >> "$FAKE_LOG"; exit "${FAKE_PREFLIGHT_RC:-0}"; fi
if [ "$1" = -m ]; then
  shift 2
  case "$*" in
    --help) exit 0 ;;
    "evaluate release --help") [ -z "$FAKE_NO_RELEASE" ] || exit 2; exit 0 ;;
  esac
  echo "python evaluate-release $* dsn=${LEARNGUARD_PG_DSN:+set}" >> "$FAKE_LOG"
  while [ $# -gt 1 ]; do
    [ "$1" = --evaluations-dir ] && out=$2
    [ "$1" = --run-id ] && run=$2
    shift
  done
  [ -f "$FAKE_ART/model-releases/active_release.json" ] || { echo "evaluation_run_dir: none (nothing to publish)"; exit 0; }
  mkdir -p "$out/$run"
  echo '{"subjects":["data","ml"]}' > "$out/$run/manifest.json"
  [ "${FAKE_RELEASE_RC:-0}" = 0 ] || echo "ERROR llm: cannot reach $LEARNGUARD_PG_DSN"
  echo "evaluation_run_dir: $out/$run"
  exit "${FAKE_RELEASE_RC:-0}"
fi
script=$(basename "$1"); shift
echo "python $script $*" >> "$FAKE_LOG"
arg() { while [ $# -gt 1 ]; do [ "$1" = "$NAME" ] && { echo "$2"; return; }; shift; done; }
case "$script" in
behavioral_gate.py)
  out=$(NAME=--artifacts-dir arg "$@"); run=$(NAME=--run-id arg "$@")
  [ "${FAKE_GATE_CRASH:-}" ] && exit 2
  mkdir -p "$out/evaluations/$run"
  echo '{"subject":"behavioral","new":true}' > "$out/evaluations/$run/eval_behavioral.json"
  echo '{"subjects":["behavioral"]}' > "$out/evaluations/$run/manifest.json"
  exit "${FAKE_GATE_RC:-0}" ;;
retrain_pipeline.py)
  [ "${FAKE_DRIFT_FAIL:-}" ] && { echo "boom"; exit 1; }
  echo '{"new":true}' > "$FAKE_ART/monitoring/drift_report.json.tmp"
  mv "$FAKE_ART/monitoring/drift_report.json.tmp" "$FAKE_ART/monitoring/drift_report.json" ;;
serving_links.py)
  out=$(NAME=--artifacts-dir arg "$@")
  mkdir -p "$out/monitoring"; echo '{"card":true}' > "$out/monitoring/evaluation_report.json" ;;
esac
"""

FAKE_FEEDBACK = """#!/bin/sh
echo "feedback-report" >> "$FAKE_LOG"
[ "${FAKE_FEEDBACK_FAIL:-}" ] && { echo "export failed" >&2; exit 1; }
mkdir -p "$FAKE_ART/monitoring"
echo '{"feedback":true}' > "$FAKE_ART/monitoring/feedback_report.json"
"""

FAKE_DSN = "postgresql://lg_ml_writer:fake-dsn-password@postgres:5432/learnguard"
OULAD = ("assessments", "courses", "studentAssessment", "studentInfo", "studentRegistration",
         "studentVle", "vle")


class Env:
    def __init__(self, tmp: Path) -> None:
        self.base = tmp / "base"
        self.data = tmp / "data"
        self.art = self.data / "artifacts"
        self.mon = self.art / "monitoring"
        self.log = tmp / "fake.log"
        self.bins = tmp / "bin"
        self.bins.mkdir()
        for name, body in (("docker", FAKE_DOCKER), ("python", FAKE_PYTHON), ("feedback.sh", FAKE_FEEDBACK)):
            (self.bins / name).write_text(body)
            (self.bins / name).chmod(0o755)
        compose = self.base / "deploy" / "digitalocean"
        compose.mkdir(parents=True)
        (compose / ".env").write_text(f"LG_DATA_ROOT={self.data}\nSEED_ADMIN_PASSWORD=not-a-real-secret\n")
        self.log.write_text("")
        self.mon.mkdir(parents=True)

    def champion(self) -> None:
        """An active release, serving artifacts and the OULAD files."""
        (self.art / "model-releases").mkdir(parents=True, exist_ok=True)
        (self.art / "model-releases" / "active_release.json").write_text('{"current_release":{"release_id":"r1"}}')
        for sub in ("serving/model", "serving/preprocessing", "serving/training"):
            (self.art / sub).mkdir(parents=True, exist_ok=True)
        (self.art / "serving/training/snapshot.parquet").write_text("parquet")
        (self.data / "oulad").mkdir(parents=True, exist_ok=True)
        for name in OULAD:
            (self.data / "oulad" / f"{name}.csv").write_text("a,b\n1,2\n")

    def run(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        env = os.environ | {
            "PATH": f"{self.bins}:{os.environ['PATH']}",
            "LG_BASE": str(self.base),
            "LG_MON_C_ART": str(self.art),
            "LG_MON_C_DATA": str(self.data / "oulad"),
            "LG_MON_FEEDBACK_SCRIPT": str(self.bins / "feedback.sh"),
            "LG_LOG_DIR": str(self.base / "varlog"),
            "FAKE_LOG": str(self.log),
            "FAKE_ART": str(self.art),
            "LEARNGUARD_PG_DSN": FAKE_DSN,
        } | extra
        return subprocess.run([str(SCRIPT), *args], env=env, capture_output=True, text=True, check=False)

    def calls(self) -> str:
        return self.log.read_text()

    def pycalls(self) -> list[str]:
        return [line for line in self.calls().splitlines() if line.startswith("python ")]

    def logs(self) -> str:
        return "".join(p.read_text() for p in (self.mon / "logs").glob("monitoring-*.log"))


@pytest.fixture()
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def test_scripts_are_valid_bash_and_pass_shellcheck() -> None:
    for path in (SCRIPT, INSTALLER):
        assert os.access(path, os.X_OK), f"{path} must be executable"
        subprocess.run(["bash", "-n", str(path)], check=True)
    if shutil.which("shellcheck"):
        subprocess.run(["shellcheck", str(SCRIPT), str(INSTALLER)], check=True)


def test_dry_run_prints_the_backend_paths_and_changes_nothing(env: Env) -> None:
    result = env.run("--dry-run")
    assert result.returncode == 0, result.stderr
    for name in ("MONITORING_ACTIVE_RELEASE", "MONITORING_EVALUATION_REPORT", "MONITORING_DRIFT_REPORT",
                 "MONITORING_BEHAVIORAL_REPORT", "MONITORING_FEEDBACK_REPORT", "EVALUATIONS_DIR"):
        assert name in result.stderr
    assert env.calls() == ""
    assert not (env.mon / "logs").exists()


def test_paths_match_the_compose_file() -> None:
    compose = (ROOT / "deploy/digitalocean/docker-compose.prod.yml").read_text()
    text = SCRIPT.read_text()
    for key, tail in (("MONITORING_ACTIVE_RELEASE", "model-releases/active_release.json"),
                      ("MONITORING_DRIFT_REPORT", "monitoring/drift_report.json"),
                      ("MONITORING_BEHAVIORAL_REPORT", "monitoring/eval_behavioral.json"),
                      ("MONITORING_EVALUATION_REPORT", "monitoring/evaluation_report.json"),
                      ("MONITORING_FEEDBACK_REPORT", "monitoring/feedback_report.json")):
        assert f"/mnt/data/artifacts/{tail}}}" in compose, key
        assert f'env_or {key} "${{C_ART}}/{tail}"' in text, key
    assert "EVALUATIONS_DIR: /mnt/data/artifacts/evaluations" in compose
    assert 'EVALUATIONS_C="${C_ART}/evaluations"' in text


def test_full_run_publishes_every_file_and_logs(env: Env) -> None:
    env.champion()
    result = env.run()
    assert result.returncode == 0, result.stderr
    assert (env.mon / "eval_behavioral.json").read_text() == '{"subject":"behavioral","new":true}\n'
    assert (env.mon / "drift_report.json").exists()
    assert (env.mon / "evaluation_report.json").exists()
    assert (env.mon / "feedback_report.json").exists()
    run_dirs = list((env.art / "evaluations").glob("monitoring-*"))
    assert len(run_dirs) == 2 and all((run / "manifest.json").exists() for run in run_dirs)
    release_call = env.pycalls()[1]
    assert f"--artifacts-dir {env.art} --evaluations-dir {env.art}/evaluations" in release_call
    assert release_call.endswith("-release dsn=set") and "--judge-sample" not in release_call
    assert not list(env.mon.glob(".staging-*")) and not list(env.mon.glob("*.staging.*"))
    assert "summary: ok=[scorecards release-cards drift feedback model-card] skipped=[] failed=[]" in env.logs()
    assert "not-a-real-secret" not in env.logs() + result.stderr
    order = [line.split()[1] for line in env.pycalls()]
    assert order == ["behavioral_gate.py", "evaluate-release", "retrain_pipeline.py", "serving_links.py"]
    assert "--mode detect-only" in env.calls()


def test_second_run_without_new_data_skips_and_says_so(env: Env) -> None:
    env.champion()
    assert env.run().returncode == 0
    before = len(env.pycalls())
    result = env.run()
    assert result.returncode == 0, result.stderr
    assert "no new scoring data or release since the last scorecard" in env.logs()
    assert "no new OULAD data or release since the last drift run" in env.logs()
    assert "skipped=[scorecards drift]" in env.logs()
    # only the release scorecards (the LLM store may have changed) and the model card ran again
    assert len(env.pycalls()) == before + 2


def test_missing_prerequisites_are_skipped_not_failed(env: Env) -> None:
    result = env.run()
    assert result.returncode == 0, result.stderr
    logs = env.logs()
    assert "no champion artifacts yet" in logs
    assert "no active release yet" in logs
    assert "no scorecard has its inputs yet" in logs
    assert "skipped=[scorecards release-cards drift model-card]" in logs
    assert [line.split()[1] for line in env.pycalls()] == ["evaluate-release"]


def test_feedback_skipped_when_api_is_not_running(env: Env) -> None:
    env.champion()
    result = env.run(FAKE_API_STATE="exited")
    assert result.returncode == 0, result.stderr
    assert "lg-api is exited" in env.logs()
    assert "feedback-report" not in env.calls()


def test_failing_step_keeps_old_files_and_later_steps_still_run(env: Env) -> None:
    env.champion()
    (env.mon / "drift_report.json").write_text("OLD DRIFT")
    (env.mon / "feedback_report.json").write_text("OLD FEEDBACK")
    result = env.run(FAKE_DRIFT_FAIL="1", FAKE_FEEDBACK_FAIL="1")
    assert result.returncode == 1
    assert (env.mon / "drift_report.json").read_text() == "OLD DRIFT"
    assert (env.mon / "feedback_report.json").read_text() == "OLD FEEDBACK"
    # the scorecard before and the model card after the failures were still produced
    assert (env.mon / "eval_behavioral.json").exists()
    assert (env.mon / "evaluation_report.json").exists()
    assert "failed=[drift feedback]" in env.logs()
    assert not (env.mon / ".state" / "drift.key").exists(), "a failed drift run must be retried next time"


def test_crashing_gate_keeps_old_scorecard_and_publishes_no_run(env: Env) -> None:
    env.champion()
    (env.mon / "eval_behavioral.json").write_text("OLD CARD")
    result = env.run(FAKE_GATE_CRASH="1")
    assert result.returncode == 1
    assert (env.mon / "eval_behavioral.json").read_text() == "OLD CARD"
    # no behavioral run; the independent release scorecards still publish their own
    assert [run.name[-8:] for run in (env.art / "evaluations").glob("monitoring-*")] == ["-release"]
    assert not list(env.mon.glob(".staging-*"))


def test_failing_checks_are_published_with_a_warning(env: Env) -> None:
    env.champion()
    result = env.run(FAKE_GATE_RC="1")
    assert result.returncode == 0, result.stderr
    assert "WARN: behavioral scorecard has failing checks" in env.logs()
    assert (env.mon / "eval_behavioral.json").exists()


def test_image_without_evaluate_release_is_skipped(env: Env) -> None:
    env.champion()
    result = env.run(FAKE_NO_RELEASE="1")
    assert result.returncode == 0, result.stderr
    assert 'this ML image has no "learnguard evaluate release"' in env.logs()
    assert "skipped=[release-cards]" in env.logs()
    assert not any("evaluate-release" in line for line in env.pycalls())


def test_partial_release_cards_fail_the_step_without_printing_the_dsn(env: Env) -> None:
    env.champion()
    result = env.run(FAKE_RELEASE_RC="1")
    assert result.returncode == 1
    assert "failed=[release-cards]" in env.logs()
    assert "[dsn redacted]" in env.logs()
    assert "fake-dsn-password" not in env.logs() + result.stderr
    assert (env.mon / "drift_report.json").exists(), "later steps still run"


def test_llm_card_is_skipped_when_the_worker_role_cannot_read_the_store(env: Env) -> None:
    env.champion()
    result = env.run(FAKE_PREFLIGHT_RC="3")
    assert result.returncode == 0, result.stderr
    assert "SKIP llm card" in env.logs()
    call = next(line for line in env.pycalls() if "evaluate-release" in line)
    assert call.endswith("dsn="), "the command runs without a DSN, so it skips only the LLM card"


@pytest.mark.parametrize(
    ("cause", "code"),
    [("llm_store_tables_missing:llm_calls", 3), ("permission denied for table briefs", 3),
     ("connection refused", 0), ("", 0)],
)
def test_llm_preflight_only_flags_a_role_that_cannot_read(tmp_path: Path, cause: str, code: int) -> None:
    body = SCRIPT.read_text().split('python -c "\n', 1)[1].split('\n" >/dev/null', 1)[0]
    package = tmp_path / "learnguard" / "evaluation"
    package.mkdir(parents=True)
    # Regular packages, so an installed learnguard cannot shadow the fake one.
    (package.parent / "__init__.py").touch()
    (package / "__init__.py").touch()
    # Same shape as the real reader: the database error is the cause of a generic ValueError.
    (package / "llm_gate.py").write_text(f"""
class LlmStoreReader:
    def __init__(self, dsn): pass
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def fetch(self, limit):
        if {cause!r}:
            raise ValueError("llm_store_read_failed") from ValueError({cause!r})
def resolve_pg_dsn(flag): return "postgresql://fake"
""")
    result = subprocess.run(
        [sys.executable, "-c", body.replace('\\"', '"')],
        env={"PYTHONPATH": str(tmp_path), "PATH": os.environ["PATH"]}, check=False,
    )
    assert result.returncode == code


def test_a_second_run_never_overlaps(env: Env) -> None:
    env.champion()
    holder = subprocess.Popen(["flock", "-n", str(env.base / ".monitoring.lock"), "sleep", "30"])
    try:
        time.sleep(0.5)
        result = env.run()
    finally:
        holder.terminate()
        holder.wait()
    assert result.returncode == 75
    assert "another monitoring run is in progress" in result.stderr
    assert env.calls() == ""


def test_ml_lock_held_by_another_run_skips_the_ml_steps(env: Env) -> None:
    env.champion()
    holder = subprocess.Popen(["flock", "-n", str(env.base / ".ml.lock"), "sleep", "30"])
    try:
        time.sleep(0.5)
        result = env.run()
    finally:
        holder.terminate()
        holder.wait()
    assert result.returncode == 0, result.stderr
    assert "skipped=[scorecards release-cards drift model-card]" in env.logs()
    assert env.pycalls() == []
    assert "feedback-report" in env.calls()


def test_systemd_units_have_no_secrets_and_the_agreed_schedule() -> None:
    service, timer = SERVICE.read_text(), TIMER.read_text()
    assert "User=lgops" in service and "Type=oneshot" in service
    assert "ExecStart=/opt/learnguard/scripts/cd/monitoring-daily.sh" in service
    assert "SuccessExitStatus=75" in service
    for forbidden in ("PASSWORD", "SECRET", "TOKEN", "KEY=", "EnvironmentFile"):
        assert forbidden not in service
    assert "OnCalendar=*-*-* 03:30:00" in timer
    assert "Persistent=true" in timer and "RandomizedDelaySec=" in timer
    assert "WantedBy=timers.target" in timer
    if shutil.which("systemd-analyze"):
        out = subprocess.run(["systemd-analyze", "calendar", "*-*-* 03:30:00"], capture_output=True, text=True, check=False)
        assert out.returncode == 0


def test_installer_dry_run_prints_actions_and_changes_nothing(tmp_path: Path) -> None:
    unit_dir = tmp_path / "units"
    unit_dir.mkdir()
    base = tmp_path / "lg"
    (base / "deploy/oci/systemd").mkdir(parents=True)
    for unit in (SERVICE, TIMER):
        shutil.copy(unit, base / "deploy/oci/systemd" / unit.name)
    (base / "scripts/cd").mkdir(parents=True)
    shutil.copy(SCRIPT, base / "scripts/cd/monitoring-daily.sh")
    env = os.environ | {"LG_BASE": str(base), "LG_UNIT_DIR": str(unit_dir)}
    result = subprocess.run([str(INSTALLER), "--dry-run"], env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert "[dry-run] systemctl enable --now learnguard-monitoring.timer" in result.stdout
    assert "[dry-run] install -m 0644" in result.stdout
    assert list(unit_dir.iterdir()) == []
    assert not (base / "data").exists()
    refused = subprocess.run([str(INSTALLER), "--bogus"], env=env, capture_output=True, text=True, check=False)
    assert refused.returncode == 2


GRANT_FILES = (ROOT / "deploy" / "digitalocean" / "init-db.sh", ROOT / "deploy" / "db" / "roles.sql")
# Mirrors the SELECT lists of learnguard.evaluation.db_reader.LlmStoreReader (ML repository).
LLM_READ_COLUMNS = {
    "llm_calls": {"call_id", "brief_id", "model", "status", "latency_ms", "cost_usd"},
    "briefs": {"brief_id", "code_module", "code_presentation", "student_key", "version", "content",
               "citations", "created_at"},
    "decisions": {"decision_id", "brief_id", "action"},
}
# Live data stream tables (BE 0a1b2c3d4e5f): the only backend tables the stream service writes.
STREAM_GRANTS = {
    "GRANT SELECT, INSERT, UPDATE, DELETE ON public.%I TO lg_ml_writer",
    "GRANT USAGE, SELECT ON SEQUENCE public.stream_weekly_runs_id_seq TO lg_ml_writer",
    "GRANT SELECT, UPDATE ON public.stream_commands TO lg_ml_writer",
}


@pytest.mark.parametrize("path", GRANT_FILES, ids=lambda path: path.name)
def test_ml_writer_reads_only_the_llm_scorecard_columns(path: Path) -> None:
    sql = "\n".join(line for line in path.read_text().splitlines() if not line.lstrip().startswith(("--", "#")))
    grants = [" ".join(g.split()) for g in re.findall(r"GRANT\s[^;]*?TO lg_ml_writer", sql)]
    assert STREAM_GRANTS <= set(grants)
    assert "ARRAY['stream_daily_stats', 'stream_weekly_runs', 'stream_status']" in sql
    backend = [g for g in grants
               if "SCHEMA" not in g and "ml_predictions" not in g and g not in STREAM_GRANTS]
    found = {}
    for grant in backend:
        match = re.fullmatch(r"GRANT SELECT \(([a-z_, ]+)\) ON public\.(\w+) TO lg_ml_writer", grant)
        assert match, f"only column-level SELECT is allowed: {grant}"
        found[match[2]] = {column.strip() for column in match[1].split(",")}
        assert f"IF to_regclass('public.{match[2]}') IS NOT NULL" in sql, "must be safe before migration"
    assert found == LLM_READ_COLUMNS


def test_deploy_applies_the_synced_grant_script_not_the_mounted_copy() -> None:
    deploy = (ROOT / "scripts" / "cd" / "deploy-do.sh").read_text()
    assert deploy.count('exec -T postgres bash -s < "${COMPOSE_DIR}/init-db.sh"') == 2
    assert "docker-entrypoint-initdb.d" not in deploy
