"""Stub-based tests for scripts/oci/demo.sh and Prometheus outage alert rules.

No real Docker daemon or network access is used: temporary stub ``docker`` and
``curl`` binaries are placed first on ``PATH`` and record every invocation.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO_SCRIPT = REPO_ROOT / "scripts" / "oci" / "demo.sh"
ALERTS_YML = REPO_ROOT / "deploy" / "mlops" / "alerts.yml"

DOCKER_STUB = r"""#!/usr/bin/env bash
set -euo pipefail
log_file="${STUB_DOCKER_LOG:?}"
state_dir="${STUB_STATE_DIR:?}"
printf 'docker %s\n' "$*" >> "$log_file"

cmd="${1:-}"
case "$cmd" in
  stop)
    container="${2:?}"
    printf 'exited\n' > "$state_dir/${container}.status"
    printf 'false\n' > "$state_dir/${container}.running"
    printf 'unhealthy\n' > "$state_dir/${container}.health"
    exit 0
    ;;
  start)
    container="${2:?}"
    printf 'running\n' > "$state_dir/${container}.status"
    printf 'true\n' > "$state_dir/${container}.running"
    printf 'healthy\n' > "$state_dir/${container}.health"
    exit 0
    ;;
  inspect)
    fmt=""
    container=""
    shift
    while (( $# )); do
      case "$1" in
        --format|-f) fmt="$2"; shift 2 ;;
        *) container="$1"; shift ;;
      esac
    done
    if [[ ! -f "$state_dir/${container}.status" ]]; then
      exit 1
    fi
    status="$(<"$state_dir/${container}.status")"
    running="$(<"$state_dir/${container}.running")"
    health="$(<"$state_dir/${container}.health")"
    case "$fmt" in
      *Config.Env*)
        printf '%s\n' "${STUB_API_FAULT_ENV:-}"
        ;;
      *State.Pid*)
        printf '%s\n' "${STUB_PID:-12345}"
        ;;
      *State.Running*)
        printf '%s\n' "$running"
        ;;
      *'{{.State.Status}}{{if .State.Health}}'*)
        if [[ "$status" == "running" ]]; then
          printf '%s/%s\n' "$status" "$health"
        else
          printf '%s\n' "$status"
        fi
        ;;
      *'{{if .State.Health}}'*)
        printf '%s\n' "$health"
        ;;
      *)
        printf '%s\n' "$status"
        ;;
    esac
    exit 0
    ;;
  exec)
    shift
    target="${1:-}"
    shift || true
    case "$target" in
      lg-prometheus)
        if [[ "${STUB_PROM_FAIL:-false}" == "true" ]]; then
          exit 1
        fi
        default_rules='{"status":"success","data":{"groups":[{"name":"mlops"},{"name":"infra"}]}}'
        printf '%s\n' "${STUB_PROM_RULES:-$default_rules}"
        exit 0
        ;;
      lg-alertmanager)
        if [[ "${STUB_AM_FAIL:-false}" == "true" ]]; then
          exit 1
        fi
        printf 'OK\n'
        exit 0
        ;;
      lg-airflow-scheduler)
        if [[ "$*" == *"variables get demo_schedule_enabled"* ]]; then
          printf '%s\n' "${STUB_SCHED_VAR:-true}"
          exit 0
        fi
        exit 0
        ;;
      *)
        exit 0
        ;;
    esac
    ;;
  compose)
    exit "${STUB_COMPOSE_RC:-0}"
    ;;
  *)
    exit 0
    ;;
esac
"""

CURL_STUB = r"""#!/usr/bin/env bash
set -euo pipefail
log_file="${STUB_CURL_LOG:?}"
printf 'curl %s\n' "$*" >> "$log_file"

out_file=""
write_out=""
url=""
read_stdin=false

while (( $# )); do
  case "$1" in
    -o) out_file="$2"; shift 2 ;;
    -w) write_out="$2"; shift 2 ;;
    -K)
      [[ "$2" == "-" ]] && read_stdin=true
      shift 2
      ;;
    -H|--max-time) shift 2 ;;
    -s|-S|-sS|-f|-fsS|-k) shift ;;
    http://*|https://*) url="$1"; shift ;;
    *) shift ;;
  esac
done

if [[ "$read_stdin" == true ]]; then
  cat >/dev/null
fi

code="200"
body="{}"

case "$url" in
  */healthz)
    code="${STUB_HEALTHZ_CODE:-200}"
    body="ok"
    ;;
  */api/health)
    code="${STUB_API_HEALTH_CODE:-200}"
    if [[ "$code" == "200" ]]; then
      body='{"status":"ok","dependencies":{"database":"reachable","llm":"not_configured"}}'
    else
      body='{"detail":"bad_gateway"}'
    fi
    ;;
  */api/auth/login)
    code="${STUB_LOGIN_CODE:-200}"
    if [[ "$code" == "200" ]]; then
      body='{"access_token":"stub-secret-jwt-token-value"}'
    else
      body='{"detail":"unauthorized"}'
    fi
    ;;
  */api/predictions*status=scored*)
    code="${STUB_PRED_CODE:-200}"
    body='{"items":[{"code_module":"DDD","code_presentation":"2014B","student_key":"aaaa1111bbbb2222","status":"scored","risk_score":0.91,"uncertainty":0.08,"review_reason":null}],"total":100}'
    ;;
  */api/predictions*status=manual_review*)
    code="${STUB_PRED_CODE:-200}"
    body='{"items":[{"code_module":"BBB","code_presentation":"2013J","student_key":"cccc3333dddd4444","status":"manual_review","risk_score":0.52,"uncertainty":0.49,"review_reason":"high_uncertainty"}],"total":4600}'
    ;;
  */api/predictions*status=insufficient_data*)
    code="${STUB_PRED_CODE:-200}"
    body='{"items":[{"code_module":"CCC","code_presentation":"2014B","student_key":"eeee5555ffff6666","status":"insufficient_data","risk_score":null,"uncertainty":null,"review_reason":"insufficient_data"}],"total":800}'
    ;;
  */api/predictions*)
    code="${STUB_PRED_CODE:-200}"
    body='{"items":[{"code_module":"DDD","code_presentation":"2014B","student_key":"aaaa1111bbbb2222","status":"scored"}],"total":5314}'
    ;;
  */grafana/)
    code="${STUB_GRAFANA_CODE:-401}"
    ;;
  */mlflow/)
    code="${STUB_MLFLOW_CODE:-401}"
    ;;
  */airflow/)
    code="${STUB_AIRFLOW_CODE:-401}"
    ;;
  */kafka/)
    code="${STUB_KAFKA_CODE:-401}"
    ;;
esac

if [[ -n "$out_file" ]]; then
  printf '%s' "$body" > "$out_file"
fi
if [[ "$write_out" == "%{http_code}" ]]; then
  printf '%s' "$code"
fi
"""


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class DemoShStubTests(unittest.TestCase):
    """Exercise the new OPS-20 commands in scripts/oci/demo.sh using stubs."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.bin_dir = self.root / "bin"
        self.state_dir = self.root / "state"
        self.lg_base = self.root / "opt" / "learnguard"
        self.live_dir = self.lg_base / "deploy" / "digitalocean"
        self.log_dir = self.root / "logs"

        for directory in (self.bin_dir, self.state_dir, self.live_dir, self.log_dir):
            directory.mkdir(parents=True, exist_ok=True)

        _write_executable(self.bin_dir / "docker", DOCKER_STUB)
        _write_executable(self.bin_dir / "curl", CURL_STUB)
        _write_executable(
            self.bin_dir / "sudo",
            '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$STUB_SUDO_LOG"\n',
        )

        self.docker_log = self.root / "docker.log"
        self.curl_log = self.root / "curl.log"
        self.sudo_log = self.root / "sudo.log"
        self.sudo_log.write_text("", encoding="utf-8")
        self.docker_log.write_text("", encoding="utf-8")
        self.curl_log.write_text("", encoding="utf-8")

        self.env_file = self.live_dir / ".env"
        self.env_file.write_text(
            "SERVER_NAME=demo.example.invalid\n"
            "ENABLE_TLS=true\n"
            "SEED_ADVISOR_EMAIL=advisor@learnguard.vn\n"
            f"LG_DATA_ROOT={self.lg_base / 'data'}\n",
            encoding="utf-8",
        )
        self.env_file.chmod(0o600)

        self.accounts_file = self.live_dir / ".app-accounts"
        self.advisor_password = "super-secret-advisor-pw"
        self.accounts_file.write_text(
            f"advisor@learnguard.vn:{self.advisor_password}\n"
            "admin@learnguard.vn:super-secret-admin-pw\n",
            encoding="utf-8",
        )
        self.accounts_file.chmod(0o600)

        for container in ("lg-postgres", "lg-api", "lg-frontend"):
            self._set_container(
                container, status="running", running="true", health="healthy"
            )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _set_container(
        self, name: str, *, status: str, running: str, health: str
    ) -> None:
        (self.state_dir / f"{name}.status").write_text(f"{status}\n", encoding="utf-8")
        (self.state_dir / f"{name}.running").write_text(
            f"{running}\n", encoding="utf-8"
        )
        (self.state_dir / f"{name}.health").write_text(f"{health}\n", encoding="utf-8")

    def _run_demo(
        self, *args: str, extra_env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.update(
            {
                "PATH": f"{self.bin_dir}:{env.get('PATH', '')}",
                "LG_BASE": str(self.lg_base),
                "LG_LOG_DIR": str(self.log_dir),
                "LG_HEALTH_TIMEOUT": "3",
                "STUB_DOCKER_LOG": str(self.docker_log),
                "STUB_CURL_LOG": str(self.curl_log),
                "STUB_SUDO_LOG": str(self.sudo_log),
                "STUB_STATE_DIR": str(self.state_dir),
            }
        )
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(DEMO_SCRIPT), *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_database_initialization_requires_approved_workflow(self) -> None:
        workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/demo-oci.yml").read_text())
        self.assertEqual(workflow["jobs"]["demo"]["environment"], "production")
        self.assertIn("init-db", workflow[True]["workflow_dispatch"]["inputs"]["action"]["options"])
        script = DEMO_SCRIPT.read_text()
        actions = script.split('case "$action" in', 2)[2]
        init, up = actions.split("  init-db)", 1)[1].split("  up)", 1)
        up = up.split("  down)", 1)[0]
        self.assertIn('demo_db.sh', init)
        self.assertNotIn('demo_db.sh', up)
        self.assertIn('-U lg_demo_ml_writer -d learnguard_demo', up)
        self.assertIn('Demo database is not initialized', up)

    def test_help_lists_new_commands(self) -> None:
        res = self._run_demo("--help")
        self.assertEqual(res.returncode, 0)
        for token in ("journey-prep", "llm-fail", "fault", "recover", "health"):
            self.assertIn(token, res.stdout)

    def test_argument_validation(self) -> None:
        self.assertNotEqual(self._run_demo("llm-fail").returncode, 0)
        self.assertNotEqual(self._run_demo("llm-fail", "maybe").returncode, 0)
        self.assertNotEqual(self._run_demo("fault", "kafka", "--yes").returncode, 0)
        self.assertNotEqual(self._run_demo("fault", "api", "--force").returncode, 0)

    def test_fault_refuses_without_yes(self) -> None:
        res = self._run_demo("fault", "api")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("REFUSED", res.stdout)
        self.assertIn("docker stop lg-api", res.stdout)
        self.assertIn("--yes", res.stdout)
        self.assertIn("recover", res.stdout)
        self.assertEqual(self.docker_log.read_text(encoding="utf-8").strip(), "")

    def test_fault_with_yes_stops_only_named_container(self) -> None:
        for target, container in (
            ("api", "lg-api"),
            ("db", "lg-postgres"),
            ("frontend", "lg-frontend"),
        ):
            self.docker_log.write_text("", encoding="utf-8")
            res = self._run_demo("fault", target, "--yes")
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            logged = self.docker_log.read_text(encoding="utf-8").strip()
            self.assertEqual(logged, f"docker stop {container}")
            self.assertNotIn("rm", logged)
            self.assertNotIn("volume", logged)

    def test_fault_crash_kills_only_the_named_container_and_needs_yes(self) -> None:
        refused = self._run_demo("fault", "api", "--crash")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("REFUSED", refused.stdout)
        self.assertEqual(self.docker_log.read_text(encoding="utf-8"), "")
        self.assertEqual(self.sudo_log.read_text(encoding="utf-8"), "")

        for args in (("--crash", "--yes"), ("--yes", "--crash")):
            self.docker_log.write_text("", encoding="utf-8")
            self.sudo_log.write_text("", encoding="utf-8")
            res = self._run_demo("fault", "api", *args)
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            logged = self.docker_log.read_text(encoding="utf-8")
            self.assertNotIn("docker kill", logged)
            self.assertNotIn("docker stop", logged)
            self.assertEqual(
                self.sudo_log.read_text(encoding="utf-8").splitlines(),
                ["-n kill -9 12345"],
            )
            self.assertIn("restart", res.stdout)
            self.assertIn("demo.sh health", res.stdout)

    def test_crash_rejects_invalid_pid_and_stopped_container(self) -> None:
        for pid in ("invalid", "0", "1"):
            with self.subTest(pid=pid):
                res = self._run_demo(
                    "fault", "api", "--crash", "--yes", extra_env={"STUB_PID": pid}
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(self.sudo_log.read_text(encoding="utf-8"), "")
        self._set_container(
            "lg-api", status="exited", running="false", health="unhealthy"
        )
        res = self._run_demo("fault", "api", "--crash", "--yes")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self.sudo_log.read_text(encoding="utf-8"), "")

    def test_recover_starts_stopped_containers_in_order(self) -> None:
        self._set_container(
            "lg-postgres", status="exited", running="false", health="unhealthy"
        )
        self._set_container(
            "lg-api", status="exited", running="false", health="unhealthy"
        )

        res = self._run_demo("recover")
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        self.assertIn("Recovery complete", res.stdout)

        start_lines = [
            line
            for line in self.docker_log.read_text(encoding="utf-8").splitlines()
            if line.startswith("docker start ")
        ]
        self.assertEqual(
            start_lines, ["docker start lg-postgres", "docker start lg-api"]
        )

    def test_llm_fail_off_keeps_override_until_api_is_healthy(self) -> None:
        override = self.live_dir / "docker-compose.demo-llm-fail.yml"
        self.assertEqual(self._run_demo("llm-fail", "on").returncode, 0)
        self._set_container("lg-api", status="running", running="true", health="unhealthy")
        for _ in range(2):  # a retry must not report the fault as already off
            res = self._run_demo("llm-fail", "off")
            self.assertNotEqual(res.returncode, 0, res.stdout)
            self.assertNotIn("already off", res.stdout)
            self.assertTrue(override.exists())
        self._set_container("lg-api", status="running", running="true", health="healthy")
        for env in ({"STUB_COMPOSE_RC": "1"}, {"STUB_API_FAULT_ENV": "present"}):
            res = self._run_demo("llm-fail", "off", extra_env=env)
            self.assertNotEqual(res.returncode, 0, res.stdout)
            self.assertTrue(override.exists())
        res = self._run_demo("llm-fail", "off")
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        self.assertFalse(override.exists())

    def test_llm_fail_on_off_and_idempotency(self) -> None:
        override = self.live_dir / "docker-compose.demo-llm-fail.yml"

        res_on = self._run_demo("llm-fail", "on")
        self.assertEqual(res_on.returncode, 0, msg=res_on.stdout + res_on.stderr)
        self.assertTrue(override.exists())
        self.assertIn("http://127.0.0.1:9", override.read_text(encoding="utf-8"))
        self.assertIn("fallback_review", res_on.stdout)
        docker_calls_on = self.docker_log.read_text(encoding="utf-8")
        self.assertIn("up -d --no-deps --force-recreate --wait api", docker_calls_on)

        # Second `on` is idempotent and does not recreate again.
        self.docker_log.write_text("", encoding="utf-8")
        res_on_again = self._run_demo("llm-fail", "on")
        self.assertEqual(res_on_again.returncode, 0)
        self.assertIn("already on", res_on_again.stdout)
        self.assertEqual(self.docker_log.read_text(encoding="utf-8").strip(), "")

        # `off` removes the override and recreates api only.
        res_off = self._run_demo("llm-fail", "off")
        self.assertEqual(res_off.returncode, 0, msg=res_off.stdout + res_off.stderr)
        self.assertFalse(override.exists())
        self.assertIn("DISABLED", res_off.stdout)
        self.assertIn(
            "up -d --no-deps --force-recreate --wait api",
            self.docker_log.read_text(encoding="utf-8"),
        )

        # Second `off` is idempotent.
        self.docker_log.write_text("", encoding="utf-8")
        res_off_again = self._run_demo("llm-fail", "off")
        self.assertEqual(res_off_again.returncode, 0)
        self.assertIn("already off", res_off_again.stdout)
        self.assertEqual(self.docker_log.read_text(encoding="utf-8").strip(), "")

    def test_journey_prep_prints_samples_without_leaking_secrets(self) -> None:
        res = self._run_demo("journey-prep")
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        self.assertIn(
            "https://demo.example.invalid/predictions/DDD/2014B/aaaa1111bbbb2222",
            res.stdout,
        )
        self.assertIn(
            "https://demo.example.invalid/predictions/BBB/2013J/cccc3333dddd4444",
            res.stdout,
        )
        self.assertIn(
            "https://demo.example.invalid/predictions/CCC/2014B/eeee5555ffff6666",
            res.stdout,
        )

        all_logs = "\n".join(
            p.read_text(encoding="utf-8") for p in self.log_dir.glob("*.log")
        )
        combined = (
            res.stdout
            + res.stderr
            + all_logs
            + self.curl_log.read_text(encoding="utf-8")
        )
        self.assertNotIn(self.advisor_password, combined)
        self.assertNotIn("stub-secret-jwt-token-value", combined)

    def test_health_reports_healthy_and_degraded_states(self) -> None:
        res_ok = self._run_demo("health")
        self.assertEqual(res_ok.returncode, 0, msg=res_ok.stdout + res_ok.stderr)
        self.assertIn("lg-api", res_ok.stdout)
        self.assertIn("running/healthy", res_ok.stdout)
        self.assertIn("db=reachable llm=not_configured", res_ok.stdout)
        self.assertIn("total=5314", res_ok.stdout)
        self.assertIn("Overall: HEALTHY", res_ok.stdout)
        self.assertNotIn(self.advisor_password, res_ok.stdout)
        self.assertNotIn("stub-secret-jwt-token-value", res_ok.stdout)

        self._set_container(
            "lg-api", status="exited", running="false", health="unhealthy"
        )
        res_deg = self._run_demo(
            "health",
            extra_env={"STUB_API_HEALTH_CODE": "502", "STUB_LOGIN_CODE": "502"},
        )
        self.assertEqual(res_deg.returncode, 0, msg=res_deg.stdout + res_deg.stderr)
        self.assertIn("Overall: DEGRADED", res_deg.stdout)

    def test_health_skips_auth_when_accounts_unreadable(self) -> None:
        res = self._run_demo(
            "health",
            extra_env={"LG_APP_ACCOUNTS": str(self.root / "nonexistent-accounts")},
        )
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        self.assertIn("SKIP (accounts file not readable)", res.stdout)
        self.assertIn("Overall: HEALTHY", res.stdout)


class PrometheusAlertsCoverageTests(unittest.TestCase):
    """Verify deploy/mlops/alerts.yml already detects core container outages."""

    def test_container_down_alert_covers_core_services(self) -> None:
        data = yaml.safe_load(ALERTS_YML.read_text(encoding="utf-8"))
        groups = data.get("groups", [])
        recordings: dict[str, str] = {}
        alerts: dict[str, dict[str, object]] = {}

        for group in groups:
            for rule in group.get("rules", []):
                if "record" in rule:
                    recordings[rule["record"]] = str(rule["expr"])
                if "alert" in rule:
                    alerts[rule["alert"]] = rule

        self.assertIn("lg:container_up", recordings)
        for container in ("lg-frontend", "lg-api", "lg-postgres"):
            self.assertIn(container, recordings["lg:container_up"])

        self.assertIn("LGContainerDown", alerts)
        down_rule = alerts["LGContainerDown"]
        self.assertEqual(down_rule["labels"]["severity"], "critical")
        self.assertIn("lg:container_up == 0", str(down_rule["expr"]))


class DemoDoctorTests(unittest.TestCase):
    """Stub-based tests for scripts/oci/demo.sh doctor (read-only go/no-go)."""

    ALL_CONTAINERS = (
        "lg-postgres", "lg-api", "lg-frontend",
        "lg-mlflow", "lg-ml-exporter", "lg-prometheus", "lg-alertmanager",
        "lg-grafana", "lg-node-exporter", "lg-cadvisor",
        "lg-kafka", "lg-kafka-ui", "lg-stream-producer", "lg-stream-consumer",
        "lg-airflow-db", "lg-airflow-apiserver", "lg-airflow-scheduler",
        "lg-airflow-dag-processor", "lg-docker-socket-proxy",
    )

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        self.log_dir = self.root / "logs"
        self.log_dir.mkdir()
        self.docker_log = self.root / "docker.log"
        self.curl_log = self.root / "curl.log"
        self.docker_log.write_text("", encoding="utf-8")
        self.curl_log.write_text("", encoding="utf-8")

        _write_executable(self.bin_dir / "docker", DOCKER_STUB)
        _write_executable(self.bin_dir / "curl", CURL_STUB)

        self.base = self.root / "opt-learnguard"
        self.live_dir = self.base / "deploy" / "digitalocean"
        self.live_dir.mkdir(parents=True)
        self.data_dir = self.base / "data"
        self.data_dir.mkdir(parents=True)
        self.env_file = self.live_dir / ".env"

        self.secrets = {
            "POSTGRES_ADMIN_PASSWORD": "pg-admin-secret-never-print",
            "LG_API_PASSWORD": "lg-api-secret-never-print",
            "LG_ML_WRITER_PASSWORD": "lg-ml-secret-never-print",
            "JWT_SECRET": "jwt-secret-never-print",
            "GRAFANA_ADMIN_PASSWORD": "grafana-secret-never-print",
            "MLOPS_BASIC_AUTH": "'mlops:$6$salt$hash-never-print'",
            "AIRFLOW_ADMIN_PASSWORD": "af-admin-secret-never-print",
            "AIRFLOW_FERNET_KEY": "fernet-secret-never-print",
            "AIRFLOW_SECRET_KEY": "af-secret-never-print",
            "AIRFLOW_JWT_SECRET": "af-jwt-secret-never-print",
            "AIRFLOW_DB_PASSWORD": "af-db-secret-never-print",
            "LG_DEMO_ML_WRITER_PASSWORD": "demo-ml-secret-never-print",
            "LLM_API_KEY": "sk-or-v1-secret-never-print",
        }
        self._write_full_env()
        for c in self.ALL_CONTAINERS:
            self._set_container(c, status="running", running="true", health="healthy")

        self.meminfo = self.root / "meminfo"
        self.meminfo.write_text("MemTotal:       24576000 kB\nMemAvailable:   12582912 kB\n", encoding="utf-8")

        prod_champ = self.data_dir / "artifacts" / "model-releases" / "active_release.json"
        prod_champ.parent.mkdir(parents=True, exist_ok=True)
        prod_champ.write_text('{"current_release":{"release_id":"release-prod-1"}}\n', encoding="utf-8")

        demo_champ = self.data_dir / "artifacts-demo" / "model-releases" / "active_release.json"
        demo_champ.parent.mkdir(parents=True, exist_ok=True)
        demo_champ.write_text('{"current_release":{"release_id":"release-demo-1"}}\n', encoding="utf-8")

        sched_state = self.data_dir / "artifacts-demo" / "demo-schedule" / "state.json"
        sched_state.parent.mkdir(parents=True, exist_ok=True)
        sched_state.write_text(
            '{"last_run_at":"2026-12-02T00:00:00+00:00","last_scenario":"gradual_covariate_drift","last_run_id":"sched-1","total_runs":4}\n',
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _set_container(self, name: str, *, status: str, running: str, health: str) -> None:
        (self.state_dir / f"{name}.status").write_text(f"{status}\n", encoding="utf-8")
        (self.state_dir / f"{name}.running").write_text(f"{running}\n", encoding="utf-8")
        (self.state_dir / f"{name}.health").write_text(f"{health}\n", encoding="utf-8")

    def _write_full_env(self, omit: set[str] | None = None, overrides: dict[str, str] | None = None) -> None:
        omit = omit or set()
        entries = {
            "SERVER_NAME": "demo.example.invalid",
            "ENABLE_TLS": "false",
            "HTTP_PORT": "80",
            "ENABLE_MLOPS": "true",
            "ENABLE_DEMO": "true",
            "LG_DATA_ROOT": str(self.data_dir),
            **self.secrets,
        }
        if overrides:
            entries.update(overrides)
        lines = [f"{k}={v}" for k, v in entries.items() if k not in omit]
        self.env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _run_doctor(self, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        env["LG_BASE"] = str(self.base)
        env["LG_LOG_DIR"] = str(self.log_dir)
        env["STUB_DOCKER_LOG"] = str(self.docker_log)
        env["STUB_CURL_LOG"] = str(self.curl_log)
        env["STUB_STATE_DIR"] = str(self.state_dir)
        env["LG_MEMINFO_FILE"] = str(self.meminfo)
        env["LG_DOCTOR_MIN_DISK_GIB"] = "0"
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(DEMO_SCRIPT), "doctor"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def test_doctor_passes_and_never_leaks_secrets(self) -> None:
        res = self._run_doctor()
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        self.assertIn("Doctor result: PASS", res.stdout)
        self.assertIn("ENABLE_MLOPS=true ENABLE_DEMO=true", res.stdout)
        self.assertIn("2 rule group(s) loaded", res.stdout)
        self.assertIn("enabled=true", res.stdout)
        self.assertIn("gradual_covariate_drift", res.stdout)
        self.assertIn("release-prod-1", res.stdout)
        self.assertIn("LLM_API_KEY: set=yes", res.stdout)
        for secret_val in self.secrets.values():
            clean = secret_val.strip("'")
            self.assertNotIn(clean, res.stdout)
            self.assertNotIn(clean, res.stderr)

    def test_doctor_fails_when_required_secret_or_flag_missing(self) -> None:
        self._write_full_env(omit={"AIRFLOW_FERNET_KEY"}, overrides={"ENABLE_DEMO": "false", "LLM_API_KEY": ""})
        res = self._run_doctor()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("AIRFLOW_FERNET_KEY", res.stdout)
        self.assertIn("ENABLE_DEMO=false", res.stdout)
        self.assertIn("LLM_API_KEY: set=no", res.stdout)
        self.assertIn("Doctor result: FAIL", res.stdout)

    def test_doctor_fails_on_unhealthy_container_or_open_ui_or_prom_down(self) -> None:
        self._set_container("lg-kafka", status="exited", running="false", health="unhealthy")
        res = self._run_doctor(extra_env={"STUB_GRAFANA_CODE": "200", "STUB_PROM_FAIL": "true", "STUB_AM_FAIL": "true"})
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("lg-kafka=exited", res.stdout)
        self.assertIn("/grafana/=200", res.stdout)
        self.assertIn("Prometheus: failed", res.stdout)
        self.assertIn("Alertmanager: /-/ready unreachable", res.stdout)


if __name__ == "__main__":
    unittest.main()
