"""The frontend release source must pass its own checks before publication."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"


def load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def test_frontend_pin_is_checked_and_tested():
    jobs = load("ci-platform.yml")["jobs"]
    steps = jobs["test-frontend"]["steps"]
    pins = next(step for step in steps if step.get("id") == "pins")
    assert "deploy/releases/sources.yaml" in pins["run"]
    assert "[\"fe\"]" in pins["run"]
    assert "fullmatch" in pins["run"]
    checkout = next(step for step in steps if step.get("with", {}).get("ref") == "${{ steps.pins.outputs.ref }}")
    assert checkout["with"]["repository"] == "${{ steps.pins.outputs.repo }}"
    commands = "\n".join(step.get("run", "") for step in steps)
    for command in ("npm ci", "npm test", "npm run build"):
        assert command in commands


def test_publish_and_manual_deploy_require_shared_ci():
    release = load("release-oci.yml")["jobs"]
    assert "platform-tests" in release["build"]["needs"]
    assert "if" not in release["platform-tests"]
    assert release["platform-tests"]["uses"] == "./.github/workflows/ci-platform.yml"
    manual = load("cd-oci-prod.yml")["jobs"]
    assert manual["platform-tests"]["uses"] == "./.github/workflows/ci-platform.yml"
    assert "platform-tests" in manual["deploy"]["needs"]
    assert "needs.platform-tests.result == 'success'" in manual["deploy"]["if"]
