"""Wiring checks. Docker-based tests run only with images already present (never pulled)."""

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
MLOPS = ROOT / "deploy/mlops"
COMPOSE = ROOT / "deploy/digitalocean"
SPEC = importlib.util.spec_from_file_location("exporter", MLOPS / "exporter.py")
exporter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(exporter)

KINDS = {
    "data_drift": "LearnGuardDataDrift",
    "data_quarantine": "LearnGuardDataQuarantine",
    "gate_rejected": "LearnGuardGateRejected",
    "llm_degraded": "LearnGuardLLMDegraded",
    "uncertainty_spike": "LearnGuardUncertaintySpike",
    "service_down": "LearnGuardServiceDown",
}
DEMO_SECRETS = (
    "AIRFLOW_ADMIN_PASSWORD",
    "AIRFLOW_FERNET_KEY",
    "AIRFLOW_SECRET_KEY",
    "AIRFLOW_JWT_SECRET",
    "AIRFLOW_DB_PASSWORD",
    "LG_DEMO_ML_WRITER_PASSWORD",
)


def docker_works(*arguments):
    """False without docker, without a reachable daemon (WSL stub) or without the plugin."""
    if shutil.which("docker") is None:
        return False
    probe = subprocess.run(
        ["docker", *arguments], capture_output=True, timeout=30, check=False
    )
    return probe.returncode == 0


def local_image(*candidates):
    if not docker_works("info"):
        return None
    for image in candidates:
        probe = subprocess.run(
            ["docker", "image", "inspect", image], capture_output=True, check=False
        )
        if probe.returncode == 0:
            return image
    return None


def docker_run(image, entrypoint, *args, mounts=(ROOT,), **options):
    command = ["docker", "run", "--rm", "--pull", "never", "--network", "none"]
    for path in mounts:
        command += ["-v", f"{path}:{path}:ro"]
    command += ["-w", str(ROOT), "--entrypoint", entrypoint, image, *args]
    return subprocess.run(
        command, capture_output=True, text=True, timeout=180, check=False, **options
    )


class ConfigTests(unittest.TestCase):
    def test_every_incident_kind_has_labelled_rules_with_short_demo_delay(self):
        groups = yaml.safe_load((MLOPS / "alerts.yml").read_text(encoding="utf-8"))["groups"]
        rules = [r for g in groups for r in g["rules"] if "incident_kind" in r.get("labels", {})]
        self.assertEqual({r["labels"]["incident_kind"] for r in rules}, set(KINDS))
        for rule in rules:
            self.assertEqual(rule["alert"], KINDS[rule["labels"]["incident_kind"]])
            self.assertIn(rule["labels"]["scope"], ("prod", "demo"))
            if rule["labels"]["scope"] == "demo":
                self.assertEqual(rule["for"], "30s")

    def test_incident_route_uses_the_relay_with_and_without_email(self):
        text = (MLOPS / "alertmanager.yml").read_text(encoding="utf-8")
        for rendered in (text, text.replace("# LG_EMAIL ", "")):
            config = yaml.safe_load(rendered)
            first = config["route"]["routes"][0]
            self.assertEqual(first["receiver"], "incident-relay")
            self.assertTrue(first["continue"])
        self.assertEqual(config["route"]["routes"][1]["receiver"], "email")

    def test_control_room_dashboard(self):
        path = MLOPS / "grafana/dashboards/control-room.json"
        dashboard = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(dashboard["title"], "LearnGuard Control Room")
        ids = [panel["id"] for panel in dashboard["panels"]]
        self.assertEqual(len(ids), len(set(ids)))
        text = json.dumps(dashboard)
        for needle in (
            "lg:container_up",
            "learnguard_drift_feature_psi",
            "learnguard_gate_decision_info",
            "learnguard_release_info",
            "learnguard_uncertainty_ratio",
            "learnguard_llm_fallback_ratio",
            "ALERTS{",
            "learnguard_incident_actions_total",
            "/learnguard-platform/actions",
        ):
            self.assertIn(needle, text)

    def test_bootstrap_generates_missing_secrets_even_with_flags_off(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            compose = base / "deploy/digitalocean"
            compose.mkdir(parents=True)
            env_file = compose / ".env"
            env_file.write_text(
                f"LG_DATA_ROOT={base}/data\nENABLE_MLOPS=false\nENABLE_DEMO=false\n"
            )
            script = f"""
              source "{ROOT}/scripts/oci/bootstrap-app.sh"
              unprivileged() {{
                local args=() skip=0 a
                for a in "$@"; do
                  if (( skip )); then skip=0; continue; fi
                  case "$a" in -o|-g) skip=1 ;; *) args+=("$a") ;; esac
                done
                "${{args[@]}}"
              }}
              SUDO=(unprivileged)
              HOST=example.test
              phase_env
            """
            environment = {**os.environ, "LG_BASE": str(base)}

            def bootstrap():
                result = subprocess.run(
                    ["bash", "-c", script], env=environment, capture_output=True,
                    text=True, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                values = dict(
                    line.split("=", 1) for line in env_file.read_text().splitlines() if "=" in line
                )
                return result.stdout + result.stderr, values

            output, values = bootstrap()
            for key in (*DEMO_SECRETS, "GRAFANA_ADMIN_PASSWORD", "MLOPS_BASIC_AUTH"):
                self.assertTrue(values.get(key), key)
                self.assertNotIn(values[key], output, key)
            self.assertEqual((values["ENABLE_MLOPS"], values["ENABLE_DEMO"]), ("false", "false"))
            allowlist = compose / ".mlops-allowlist.conf"
            self.assertTrue(allowlist.read_text().startswith("#"))
            self.assertTrue((base / "data/incidents").is_dir())
            self.assertEqual(bootstrap()[1], values)

            with env_file.open("a") as stream:
                stream.write("MLOPS_ALLOW_CIDRS=203.0.113.0/24, 198.51.100.7\n")
            bootstrap()
            self.assertEqual(
                allowlist.read_text().split(";")[:3],
                ["allow 203.0.113.0/24", "\nallow 198.51.100.7", "\ndeny all"],
            )


class DockerTests(unittest.TestCase):
    def test_tls_compose_mounts_allowlist_and_isolates_relay(self):
        if not docker_works("compose", "version"):
            self.skipTest("docker compose is not available")
        command = [
            "docker", "compose", "--env-file", str(COMPOSE / ".env.prod.example"),
            "-f", str(COMPOSE / "docker-compose.prod.yml"),
            "-f", str(COMPOSE / "docker-compose.tls.yml"),
            "-f", str(COMPOSE / "docker-compose.mlops.yml"),
            "--profile", "mlops", "config", "--format", "json",
        ]
        environment = {
            **os.environ, "SERVER_NAME": "example.test",
            "GRAFANA_ADMIN_PASSWORD": "placeholder",
        }
        result = subprocess.run(
            command, env=environment, capture_output=True, text=True, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        services = json.loads(result.stdout)["services"]
        targets = {v["target"] for v in services["frontend"]["volumes"]}
        self.assertIn("/etc/nginx/mlops-allowlist.conf", targets)
        self.assertNotIn("lg_backend_net", services["alert-relay"]["networks"])
        self.assertIn("alert-relay", services["alertmanager"]["depends_on"])
        self.assertIn("db-stats", services["ml-exporter"]["depends_on"])
        for name in ("alert-relay", "db-stats"):
            self.assertLessEqual(int(services[name]["mem_limit"]), 48 * 1024 * 1024)

    def test_promtool_rules(self):
        image = local_image("prom/prometheus:v2.54.1", "quay.io/prometheus/prometheus:v3.5.0")
        if image is None:
            self.skipTest("no local Prometheus image")
        for args in (("check", "rules", "deploy/mlops/alerts.yml"),
                     ("test", "rules", "tests/observability/rules_test.yml")):
            result = docker_run(image, "promtool", *args)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_amtool_config(self):
        image = local_image("prom/alertmanager:v0.29.0", "quay.io/prometheus/alertmanager:v0.28.1")
        if image is None:
            self.skipTest("no local Alertmanager image")
        result = docker_run(image, "amtool", "check-config", "deploy/mlops/alertmanager.yml")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_db_stats_sql_against_postgres(self):
        image = local_image("postgres:16-alpine")
        if image is None:
            self.skipTest("no local postgres:16-alpine image")
        # Tables as in init-db.sh and BE-MLOPS revision 1de0e14023d0 (columns used only).
        script = r"""
set -eu
export POSTGRES_HOST_AUTH_METHOD=trust POSTGRES_USER=lgadmin POSTGRES_DB=learnguard
docker-entrypoint.sh postgres >/tmp/pg.log 2>&1 &
i=0; until pg_isready -q -h 127.0.0.1 -U lgadmin; do i=$((i+1)); [ $i -lt 90 ]; sleep 1; done
sql() { psql -X -q -v ON_ERROR_STOP=1 -h 127.0.0.1 -U lgadmin -d "$1" >&2; }
echo "CREATE ROLE lg_api LOGIN; CREATE ROLE lg_demo_ml_writer LOGIN; CREATE DATABASE learnguard_demo;" | sql learnguard
predictions="CREATE TABLE ml_predictions(status varchar, review_reason varchar, run_id varchar, scored_at timestamptz);
 INSERT INTO ml_predictions VALUES ('scored',NULL,'run-old',now()-interval '1 day'),('manual_review','high_uncertainty','run-new',now());
 GRANT SELECT ON ml_predictions TO lg_api, lg_demo_ml_writer;"
echo "$predictions" | sql learnguard_demo
echo "$predictions
 CREATE TABLE briefs(content jsonb, created_at timestamptz);
 INSERT INTO briefs VALUES ('{\"generation_status\":\"generated\"}',now()-interval '1 day'),
   ('{\"generation_status\":\"fallback_review\"}',now());
 CREATE TABLE llm_calls(status varchar, called_at timestamptz);
 INSERT INTO llm_calls VALUES ('api_error',now()),('ok',now()-interval '1 day');
 GRANT SELECT ON briefs, llm_calls TO lg_api;" | sql learnguard
mkdir /tmp/stats
PGHOST=127.0.0.1 LG_DB_STATS_DIR=/tmp/stats LG_DB_STATS_ONCE=true LG_API_PASSWORD=x \
  LG_DEMO_ML_WRITER_PASSWORD=x sh "$1" >&2
for f in /tmp/stats/prod.json /tmp/stats/demo.json; do tr -d '\n' < $f; echo; done
"""
        result = docker_run(image, "bash", "-c", script, "test", str(MLOPS / "db-stats.sh"))
        self.assertEqual(result.returncode, 0, result.stderr[-3000:])
        prod, demo = (json.loads(line) for line in result.stdout.strip().splitlines()[-2:])
        self.assertLess(abs(time.time() - prod["collected_at"]), 300)
        self.assertEqual(prod["briefs"], {"llm": 1, "fallback_review": 1})
        self.assertEqual(prod["briefs_recent"], {"fallback_review": 1})
        self.assertEqual(prod["llm_calls_recent"], {"api_error": 1})
        self.assertEqual(demo["predictions"], {"scored": 1, "manual_review": 1})
        self.assertEqual(demo["run_id"], "run-new")
        with tempfile.TemporaryDirectory() as temporary:
            for scope, data in (("prod", prod), ("demo", demo)):
                (Path(temporary) / f"{scope}.json").write_text(json.dumps(data))
            lines = exporter.ArtifactMetrics(temporary, stats_dir=temporary).render().decode()
        self.assertIn('learnguard_llm_fallback_ratio{scope="prod"} 1.0', lines)
        self.assertIn('learnguard_uncertainty_ratio{scope="demo",run_id="run-new"} 0.5', lines)


if __name__ == "__main__":
    unittest.main()
