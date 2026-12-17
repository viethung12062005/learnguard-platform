"""Backend auth, packaging and evaluation contracts the platform must satisfy before a pin bump."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = ROOT / "deploy" / "digitalocean"
BOOTSTRAP = ROOT / "scripts" / "oci" / "bootstrap-app.sh"
SET_SECRET = ROOT / "scripts" / "oci" / "set-secret.sh"
VALID = "unit-test-only-" + "v" * 32
SHORT = "unit-test-short"

# Runs the real env phase; the MLOps/demo steps need root-owned directories and are out of scope.
ENV_PHASE = """
source "$1"
phase_mlops_env() { :; }
phase_demo_env() { :; }
main --phase env --host app.example.test
"""


class EnvFileTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        compose = self.base / "deploy" / "digitalocean"
        compose.mkdir(parents=True)
        self.env_file = compose / ".env"

    def run_bash(self, *args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", *args], input=stdin, env={"PATH": os.environ["PATH"], "LG_BASE": str(self.base)},
            capture_output=True, text=True, timeout=60, check=False,
        )

    def values(self, key: str) -> list[str]:
        lines = self.env_file.read_text(encoding="utf-8").splitlines()
        return [line.split("=", 1)[1] for line in lines if line.startswith(f"{key}=")]


class BootstrapJwtSecretTest(EnvFileTest):
    def env_phase(self) -> subprocess.CompletedProcess[str]:
        return self.run_bash("-c", ENV_PHASE, "bash", str(BOOTSTRAP))

    def test_existing_env_without_secret_gets_a_random_one_that_is_never_printed(self) -> None:
        for initial in ("", "JWT_SECRET=\n", "JWT_SECRET=''\n", "JWT_SECRET=REPLACE_WITH_JWT_SECRET\n"):
            with self.subTest(initial=initial):
                self.env_file.write_text("OTHER=1\n" + initial, encoding="utf-8")
                result = self.env_phase()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                [secret] = self.values("JWT_SECRET")
                self.assertRegex(secret, r"\A[0-9a-f]{64}\Z")
                self.assertNotIn(secret, result.stdout + result.stderr)
                self.assertEqual(self.env_file.stat().st_mode & 0o777, 0o600)

    def test_valid_secret_is_never_rotated(self) -> None:
        for raw in (VALID, f'"{VALID}"', f"'{VALID}'"):
            with self.subTest(raw=raw[:1]):
                self.env_file.write_text(f"JWT_SECRET={raw}\n", encoding="utf-8")
                result = self.env_phase()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.values("JWT_SECRET"), [raw])

    def test_short_secret_stops_the_deploy_without_printing_it(self) -> None:
        for raw in (SHORT, f'"{SHORT}"', f"{SHORT}{' ' * 40}"):
            with self.subTest(raw=raw):
                self.env_file.write_text(f"JWT_SECRET={raw}\n", encoding="utf-8")
                result = self.env_phase()
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, output)
                self.assertIn("JWT_SECRET is shorter than 32 characters", output)
                self.assertIn("set-secret.sh JWT_SECRET", output)
                self.assertNotIn(SHORT, output)
                self.assertEqual(self.values("JWT_SECRET"), [raw])


class SetSecretTest(EnvFileTest):
    def set_secret(self, key: str, value: str) -> subprocess.CompletedProcess[str]:
        return self.run_bash(str(SET_SECRET), key, stdin=value + "\n")

    def test_rejects_values_the_backend_would_refuse(self) -> None:
        for key, value in (("JWT_SECRET", SHORT), ("JWT_SECRET", ""), ("AUTH_REQUIRED", "false")):
            with self.subTest(key=key, value=value):
                self.env_file.write_text(f"{key}=keep\n", encoding="utf-8")
                result = self.set_secret(key, value)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(self.values(key), ["keep"])
                if value:
                    self.assertNotIn(value + "\n", result.stdout + result.stderr)

    def test_accepts_a_long_secret_and_other_keys(self) -> None:
        self.env_file.write_text("JWT_SECRET=old\n", encoding="utf-8")
        for key, value in (("JWT_SECRET", VALID), ("LLM_API_KEY", "x"), ("AUTH_REQUIRED", "true")):
            with self.subTest(key=key):
                result = self.set_secret(key, value)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.values(key), [value])
                self.assertEqual(result.stdout + result.stderr, "")


class ComposeAndImageContractTest(unittest.TestCase):
    def services(self, name: str) -> dict:
        return yaml.safe_load((COMPOSE_DIR / name).read_text(encoding="utf-8"))["services"]

    def test_production_api_requires_a_secret_and_forbids_disabled_auth(self) -> None:
        env = self.services("docker-compose.prod.yml")["api"]["environment"]
        self.assertEqual(env["APP_ENV"], "production")
        self.assertTrue(env["JWT_SECRET"].startswith("${JWT_SECRET:?"))
        self.assertEqual(env["AUTH_REQUIRED"], "${AUTH_REQUIRED:-true}")

    def test_overlays_do_not_override_api_auth(self) -> None:
        for path in COMPOSE_DIR.glob("docker-compose.*.yml"):
            if path.name == "docker-compose.prod.yml":
                continue
            env = self.services(path.name).get("api", {}).get("environment") or {}
            with self.subTest(path=path.name):
                self.assertFalse([k for k in env if str(k).startswith(("JWT_", "AUTH_", "APP_ENV"))])

    def test_ui_evaluation_stays_disabled_while_the_ml_pin_lacks_evaluations_dir(self) -> None:
        # The backend passes --evaluations-dir, which `evaluate all` of the ML pin rejects. ML_REPO_DIR
        # (needed for rescore) alone enables the trigger, so the CLI must be the disabled stub.
        # Remove only together with an ML pin whose `evaluate all` accepts that option.
        stub = "/opt/learnguard-ml/evaluation-disabled"
        for path in COMPOSE_DIR.glob("docker-compose.*.yml"):
            for name, service in self.services(path.name).items():
                env = service.get("environment") or {}
                if "ML_REPO_DIR" in str(env):
                    with self.subTest(path=path.name, service=name):
                        self.assertEqual(env.get("ML_EVAL_LEARNGUARD_BIN"), stub)
                        self.assertNotIn("ML_EVAL_MODEL_DIR", env)
        self.assertIn(stub, (ROOT / "deploy" / "docker" / "Dockerfile.api").read_text(encoding="utf-8"))

    def test_api_image_ships_service_markdown_into_the_installed_package(self) -> None:
        text = (ROOT / "deploy" / "docker" / "Dockerfile.api").read_text(encoding="utf-8")
        builder = text.split("AS runtime")[0]
        self.assertIn('cp src/learnguard_backend/services/*.md "$pkg/services/"', builder)
        self.assertIn('test -s "$pkg/services/advisor_guidelines.md"', builder)
        self.assertLess(builder.index("pip install --no-cache-dir . alembic"), builder.index("cp src/"))


if __name__ == "__main__":
    unittest.main()
