"""Docker-free tests for the local full-stack tooling in scripts/local."""

import base64
import json
import subprocess
import sys
import unittest
from pathlib import Path
from typing import ClassVar

import yaml

ROOT = Path(__file__).resolve().parents[2]
LOCAL = ROOT / "scripts/local"
sys.path[:0] = [str(LOCAL), str(LOCAL / "services")]

import check
import container_metrics
import github_stub  # noqa: F401
import lg_local
import llm_stub
import ml_cases

DEMO_OVERLAYS = ("docker-compose.demo-stream.yml", "docker-compose.demo-airflow.yml")


def text(relative):
    return (ROOT / relative).read_text(encoding="utf-8")


class StagedScripts(unittest.TestCase):
    def test_demo_sh_targets_only_the_local_project(self):
        patched = lg_local.patch_demo_sh(text("scripts/oci/demo.sh"))
        self.assertNotIn("--project-name learnguard-prod", patched)
        self.assertNotIn("sudo -n", patched)
        for name in ("local.prod.yml", "local.overlay.yml", "local.nosocket.yml"):
            self.assertIn(name, patched)

    def test_seed_script_needs_no_root(self):
        self.assertNotIn("-o 10001", lg_local.patch_seed_sh(text("airflow/config/seed_demo.sh")))

    def test_a_changed_upstream_script_stops_the_patch(self):
        with self.assertRaises(SystemExit):
            lg_local.patch_demo_sh("#!/usr/bin/env bash\n")


class Environment(unittest.TestCase):
    def setUp(self):
        self.values = lg_local.generate_env(lg_local.Stack("/nonexistent/lg"), lg_local.PORTS)

    def test_throwaway_secrets(self):
        self.assertGreaterEqual(len(self.values["JWT_SECRET"]), 32)
        self.assertEqual(len(base64.urlsafe_b64decode(self.values["AIRFLOW_FERNET_KEY"])), 32)
        other = lg_local.generate_env(lg_local.Stack("/nonexistent/lg"), lg_local.PORTS)
        self.assertNotEqual(self.values["JWT_SECRET"], other["JWT_SECRET"])
        self.assertLessEqual(len(self.values["SEED_ADMIN_PASSWORD"].encode()), 72)

    def test_state_lives_outside_the_repository(self):
        self.assertNotIn(ROOT, lg_local.Stack().home.parents)


class ComposeOverrides(unittest.TestCase):
    def test_every_arm64_service_is_overridden_to_amd64(self):
        local = text("scripts/local/compose/local.overlay.yml")
        found = []
        for name in DEMO_OVERLAYS:
            section = service = None
            for line in text(f"deploy/digitalocean/{name}").splitlines():
                if line and not line[0].isspace():
                    section = line.split(":")[0]
                elif section == "services" and line[:2] == "  " and line[2:3].isalpha():
                    service = line.strip(" :")
                if section == "services" and line.strip() in (
                        "platform: linux/arm64", "<<: *stream-python", "<<: *airflow-common"):
                    found.append(service)
        self.assertGreater(len(found), 5)
        for service in found:
            self.assertIn(f"  {service}:\n    platform: linux/amd64", local, service)

    def test_sql_alchemy_conn_cmd_has_no_trailing_newline(self):
        # Airflow 3.4.0 does not strip *_CMD output, so a newline would become part of the database name.
        compose = yaml.safe_load(text("deploy/digitalocean/docker-compose.demo-airflow.yml"))
        cmd = compose["x-airflow-env"]["AIRFLOW__DATABASE__SQL_ALCHEMY_CONN_CMD"]
        cmd = cmd.replace("python ", sys.executable + " ", 1)
        res = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, check=True,
                             env={"LG_AIRFLOW_DB_PASSWORD": "p@ss"})
        self.assertEqual(res.stdout, "postgresql+psycopg://airflow:p%40ss@airflow-db:5432/airflow")

    def test_every_named_volume_is_renamed(self):
        local = text("scripts/local/compose/local.prod.yml") + text("scripts/local/compose/local.overlay.yml")
        for path in (ROOT / "deploy/digitalocean").glob("docker-compose*.yml"):
            if path.name == "docker-compose.staging.yml":
                continue
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.startswith("    name: lg_") and line.endswith(("_data", "_models", "_logs")):
                    self.assertIn("lg_local_" + line.split("lg_", 1)[1], local)

    def test_relay_and_alertmanager_have_no_github_egress(self):
        local = text("scripts/local/compose/local.overlay.yml")
        self.assertIn("networks: !override [lg_incident_net]", local)
        self.assertIn("networks: !override [lg_backend_net, lg_incident_net]\n", local)


class Safety(unittest.TestCase):
    CONFIG: ClassVar = {"services": {
        "docker-socket-proxy": {"volumes": [{"type": "bind", "source": "/var/run/docker.sock"}]},
        "node-exporter": {"volumes": [{"type": "bind", "source": "/"}]},
        "frontend": {"ports": [{"published": "18188", "host_ip": "0.0.0.0"}]},
    }}

    def test_socket_host_root_and_public_ports_are_refused(self):
        self.assertEqual(len(lg_local.unsafe_settings(self.CONFIG, socket_mode=False)), 3)
        self.assertEqual(len(lg_local.unsafe_settings(self.CONFIG, socket_mode=True)), 1)

    def test_names_owned_by_another_project_block_startup(self):
        rows = [("container", "lg-api", "learnguard-prod"), ("network", "lg_backend_net", "lg-local"),
                ("container", "shp-local-control-plane", "")]
        self.assertEqual(lg_local.foreign_resources(rows), ["container lg-api (project learnguard-prod)"])


class Helpers(unittest.TestCase):
    def test_llm_stub_cites_a_supplied_feature(self):
        prompt = json.dumps({"top_signals": [{"feature_name": "clicks__total"}]})
        reply = json.loads(llm_stub.reply_content([{"role": "user", "content": prompt}]))
        self.assertEqual(reply["reasons"][0]["evidence_features"], ["clicks__total"])

    def test_relay_wrapper_refuses_real_github(self):
        self.assertIn('"github.com" in url', text("scripts/local/services/relay_stubbed.py"))

    def test_container_metrics_format(self):
        self.assertIn('container_last_seen{name="lg-api"} 10', container_metrics.render(["lg-api"], 10.9))

    def test_run_token_matches_demo_sh(self):
        self.assertIn("sha256sum | cut -c1-20", text("scripts/oci/demo.sh"))
        self.assertEqual(len(ml_cases.run_token("x")), 20)

    def test_every_ml_case_is_checked(self):
        names = [name for name, _ in check.CHECKS]
        for case in ml_cases.CASES:
            self.assertIn(f"ml-{case}", names)

    def test_dashboard_queries_include_nested_panels(self):
        board = {"panels": [{"title": "row", "panels": [
            {"title": "p", "targets": [{"expr": "rate(x[$__rate_interval])"}]}]}]}
        self.assertEqual(check.dashboard_queries(board), [("p", "rate(x[5m])")])


if __name__ == "__main__":
    unittest.main()
