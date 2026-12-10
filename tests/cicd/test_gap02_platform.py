"""GAP-02 platform wiring: rescore runtime in the API image, monitoring paths, DB grants."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = ROOT / "deploy" / "digitalocean"
DOCKER_DIR = ROOT / "deploy" / "docker"
SERVING = "/mnt/data/artifacts/serving"
MONITORING = "/mnt/data/artifacts/monitoring"

sys.path.insert(0, str(ROOT / "scripts" / "local"))
import lg_local


def read(*parts: str) -> str:
    return ROOT.joinpath(*parts).read_text(encoding="utf-8")


def service(name: str, compose: str = "docker-compose.prod.yml") -> dict[str, Any]:
    return yaml.safe_load((COMPOSE_DIR / compose).read_text(encoding="utf-8"))["services"][name]


class ApiEnvironmentTest(unittest.TestCase):
    def test_rescore_and_monitoring_paths(self) -> None:
        expected = {
            "ML_REPO_DIR": "/opt/learnguard-ml",
            "ML_RESCORE_PYTHON": "/opt/ml-venv/bin/python",
            "ML_RESCORE_SNAPSHOT": f"{SERVING}/scoring/snapshot.parquet",
            "ML_RESCORE_TRAINING_SNAPSHOT": f"{SERVING}/training/snapshot.parquet",
            "ML_RESCORE_MODEL_DIR": f"{SERVING}/model",
            "ML_RESCORE_PREPROCESSING_DIR": f"{SERVING}/preprocessing",
        }
        monitoring = {
            "MONITORING_ACTIVE_RELEASE": "/mnt/data/artifacts/model-releases/active_release.json",
            "MONITORING_DRIFT_REPORT": f"{MONITORING}/drift_report.json",
            "MONITORING_BEHAVIORAL_REPORT": f"{MONITORING}/eval_behavioral.json",
            "MONITORING_EVALUATION_REPORT": f"{MONITORING}/evaluation_report.json",
            "MONITORING_FEEDBACK_REPORT": f"{MONITORING}/feedback_report.json",
        }
        example = read("deploy", "digitalocean", ".env.prod.example")
        for name, path in monitoring.items():
            expected[name] = f"${{{name}:-{path}}}"
            self.assertIn(f"# {name}={path}\n", example)
        env = service("api")["environment"]
        self.assertEqual({key: env.get(key) for key in expected}, expected)

    def test_artifacts_are_mounted_read_only(self) -> None:
        mounts = [v for v in service("api")["volumes"] if ":/mnt/data/artifacts" in v]
        self.assertTrue(mounts)
        for mount in mounts:
            self.assertTrue(mount.endswith(":ro"), mount)


class ApiImageTest(unittest.TestCase):
    def test_rescore_runtime_is_installed_exactly_like_the_training_image(self) -> None:
        def install(text: str) -> list[str]:
            return [line.strip().rstrip("\\ &") for line in text.splitlines()
                    if re.search(r"pip (install|uninstall)", line) and ("requirements.txt" in line
                                                                     or "--no-deps ." in line
                                                                     or "nccl" in line)]

        api, ml = (DOCKER_DIR / "Dockerfile.api").read_text(), (DOCKER_DIR / "Dockerfile.ml").read_text()
        self.assertEqual([line.split("pip ", 1)[1] for line in install(api)],
                         [line.split("pip ", 1)[1] for line in install(ml)])
        self.assertEqual(len(install(ml)), 3)
        bases = set(re.findall(r"^FROM (\S+)", ml, re.MULTILINE))
        self.assertEqual(set(re.findall(r"^FROM (\S+)", api, re.MULTILINE)), bases)

    def test_ml_sources_come_from_the_second_build_context(self) -> None:
        text = (DOCKER_DIR / "Dockerfile.api").read_text()
        self.assertIn("COPY --from=ml requirements.txt pyproject.toml ./", text)
        self.assertIn("COPY --from=ml src ./src", text)
        self.assertIn("python -m venv /opt/ml-venv", text)

    def test_staging_build_supplies_the_ml_context(self) -> None:
        build = service("api", "docker-compose.staging.yml")["build"]
        self.assertEqual(build["additional_contexts"], {"ml": "../../../Data-ML-MLOPS"})

    def test_local_build_supplies_the_ml_context(self) -> None:
        sources = {"api": Path("/src/be"), "ml": Path("/src/ml"), "fe": Path("/src/fe")}
        stack = mock.Mock()
        stack.env.return_value = {f"LG_{n}_IMAGE": f"img-{n}" for n in ("API", "ML", "FE", "AIRFLOW")}
        lg_local.build(stack, sources)
        commands = [[str(part) for part in call.args[0]] for call in stack.run.call_args_list]
        api, ml = commands[0], commands[1]
        self.assertEqual(api[api.index("--build-context") + 1], "ml=/src/ml")
        self.assertNotIn("--build-context", ml)

    def test_local_api_tag_changes_with_the_ml_source(self) -> None:
        with mock.patch.object(lg_local, "source_tag", lambda path: path.name):
            names = lg_local.image_names({"api": Path("b1"), "ml": Path("m1"), "fe": Path("f1")})
        self.assertEqual(names["LG_API_IMAGE"], "learnguard-local/api:b1-mlm1")


class ReleaseWorkflowTest(unittest.TestCase):
    jobs = yaml.safe_load(read(".github", "workflows", "release-oci.yml"))["jobs"]

    def matrix(self) -> dict[str, dict[str, str]]:
        run = next(s["run"] for s in self.jobs["sources"]["steps"] if s.get("id") == "read")
        script = run.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "out"
            subprocess.run(
                [sys.executable, "-c", script.replace("import re\n", "import re\nimport yaml\n", 1)],
                cwd=ROOT, check=True, timeout=30,
                env={"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(output),
                     "GITHUB_REPOSITORY_OWNER": "Owner"},
            )
            line = next(x for x in output.read_text().splitlines() if x.startswith("matrix="))
        return {entry["component"]: entry for entry in json.loads(line[7:])["include"]}

    def test_api_build_checks_out_the_ml_pin(self) -> None:
        matrix = self.matrix()
        pins = yaml.safe_load(read("deploy", "releases", "sources.yaml"))["components"]
        self.assertEqual(
            {k: matrix["api"][k] for k in ("ml_repo", "ml_ref", "ml_context_dir")},
            {"ml_repo": pins["ml"]["repo"], "ml_ref": pins["ml"]["ref"],
             "ml_context_dir": pins["ml"]["context_dir"]},
        )
        steps = self.jobs["build"]["steps"]
        checkout = next(s for s in steps if s.get("with", {}).get("ref") == "${{ matrix.ml_ref }}")
        self.assertEqual(checkout["if"], "matrix.component == 'api'")
        self.assertEqual(checkout["with"]["path"], "${{ matrix.ml_context_dir }}")
        build = next(s for s in steps if "build-push-action" in s.get("uses", ""))
        self.assertIn("format('ml={0}', matrix.ml_context_dir)", build["with"]["build-contexts"])


class DatabaseGrantTest(unittest.TestCase):
    files = (("deploy", "digitalocean", "init-db.sh"), ("deploy", "db", "roles.sql"))

    def test_advisor_capacity_grants_are_limited_to_api_operations(self) -> None:
        for parts in self.files:
            with self.subTest(file=parts[-1]):
                text = read(*parts)
                self.assertIn("to_regclass('public.advisor_capacity')", text)
                revoke = text.index("REVOKE ALL ON public.advisor_capacity FROM lg_api;")
                self.assertGreater(text.index("GRANT SELECT, INSERT ON public.advisor_capacity TO lg_api;"), revoke)
                self.assertGreater(text.index("GRANT UPDATE (capacity) ON public.advisor_capacity TO lg_api;"), revoke)

    def test_api_may_update_only_the_scoring_columns_of_predictions(self) -> None:
        for parts in self.files:
            with self.subTest(parts[-1]):
                match = re.search(r"GRANT UPDATE \(([^)]*)\)\s*ON public\.ml_predictions TO lg_api;",
                                  read(*parts))
                assert match
                self.assertEqual(
                    {column.strip() for column in match.group(1).split(",")},
                    {"risk_score", "predicted_label", "threshold", "uncertainty", "status",
                     "review_reason", "model_version", "snapshot_version", "cutoff_day",
                     "top_signals_json", "features_json", "run_id", "scored_at"},
                )

    def test_trajectory_is_written_by_ml_and_only_read_by_the_api(self) -> None:
        for parts in self.files:
            with self.subTest(parts[-1]):
                text = read(*parts)
                self.assertIn("to_regclass('public.ml_risk_trajectory')", text)
                self.assertIn("ALTER TABLE public.ml_risk_trajectory OWNER TO lg_ml_writer;", text)
                self.assertIn("REVOKE ALL ON public.ml_risk_trajectory FROM lg_api;", text)
                self.assertIn("GRANT SELECT ON public.ml_risk_trajectory TO lg_api;", text)

    def test_advisor_history_cannot_be_rewritten_by_the_api(self) -> None:
        for parts in self.files:
            text = ROOT.joinpath(*parts).read_text(encoding="utf-8")
            with self.subTest(file=parts[-1]):
                self.assertIn("REVOKE DELETE ON public.interventions FROM lg_api;", text)
                self.assertIn("REVOKE UPDATE, DELETE ON public.prediction_assessments FROM lg_api;", text)

    def test_feedback_tables_get_exactly_the_documented_privileges(self) -> None:
        """BE docs/API_GAP02.md: deferrals and flags are append-only; outcomes are upserted."""
        privileges = {
            "student_deferrals": "SELECT, INSERT",
            "manual_flags": "SELECT, INSERT",
            "student_outcomes": "SELECT, INSERT, UPDATE",
        }
        for parts in self.files:
            text = read(*parts)
            for table, granted in privileges.items():
                with self.subTest(file=parts[-1], table=table):
                    self.assertIn(f"to_regclass('public.{table}')", text)
                    revoke = text.index(f"REVOKE ALL ON public.{table} FROM lg_api;")
                    self.assertGreater(text.index(f"GRANT {granted} ON public.{table} TO lg_api;"), revoke)
            self.assertIn("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO lg_api;", text)

    def test_grants_are_applied_again_after_migrations(self) -> None:
        deploy = read("scripts", "cd", "deploy-do.sh")
        migrate = deploy.index('"${COMPOSE_CMD[@]}" run --rm db-migrate')
        after_migrate = deploy[migrate:deploy.index('"${COMPOSE_CMD[@]}" up -d api frontend')]
        self.assertIn('bash -s < "${COMPOSE_DIR}/init-db.sh"', after_migrate)
        up = read("scripts", "local", "lg_local.py").split("def up(", 1)[1]
        self.assertIn("10-init-db.sh", up.split('"db-migrate"', 1)[1].split("*APP", 1)[0])


class ServingBackfillTest(unittest.TestCase):
    def test_deploy_publishes_serving_paths_before_the_api_starts(self) -> None:
        deploy = read("scripts", "cd", "deploy-do.sh")
        before_up = deploy.split('"${COMPOSE_CMD[@]}" up -d api frontend', 1)[0]
        self.assertIn("/opt/learnguard/deploy/ml/serving_links.py", before_up)


class FeedbackReportScriptTest(unittest.TestCase):
    """Manual report step: a fake `docker` records how the script calls it."""

    def run_script(self, env_file: str) -> tuple[subprocess.CompletedProcess[str], str, str]:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / ".env").write_text(env_file, encoding="utf-8")
            docker = work / "docker"
            docker.write_text(
                "#!/usr/bin/env bash\n"
                f'printf "%s\\n" "$*" >>"{work}/argv"\n'
                'if [[ "$1" == exec ]]; then cat >/dev/null; echo EXPORT-BODY; '
                f'else cat >"{work}/received"; fi\n', encoding="utf-8")
            docker.chmod(0o755)
            result = subprocess.run(
                ["bash", str(ROOT / "scripts" / "cd" / "feedback-report.sh")],
                capture_output=True, text=True, timeout=30, check=False,
                env={"PATH": f"{work}:{os.environ['PATH']}", "LG_COMPOSE_DIR": str(work)},
            )
            argv, received = (work / "argv", work / "received")
            return (result, argv.read_text() if argv.exists() else "",
                    received.read_text() if received.exists() else "")

    def test_export_is_piped_into_the_ml_image_without_exposing_the_password(self) -> None:
        result, argv, received = self.run_script("SEED_ADMIN_PASSWORD=not-a-real-secret-1\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("not-a-real-secret-1", argv + result.stdout + result.stderr)
        self.assertIn("exec -i -e FEEDBACK_ADMIN_EMAIL -e FEEDBACK_ADMIN_PASSWORD lg-api python -", argv)
        self.assertIn("--profile batch run --rm --no-deps -T --entrypoint sh ml-worker", argv)
        self.assertIn("python -m learnguard.evaluation.feedback_report", argv)
        self.assertIn(f"{MONITORING}/feedback_report.json", argv)
        self.assertEqual(received, "EXPORT-BODY\n")

    def test_no_admin_password_stops_before_any_container_command(self) -> None:
        result, argv, _ = self.run_script("SEED_ADMIN_PASSWORD=\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(argv, "")


if __name__ == "__main__":
    unittest.main()
