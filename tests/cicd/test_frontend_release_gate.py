"""The frontend release source must pass its own checks before publication."""

import subprocess
import sys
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


def test_backend_and_ml_checkouts_use_the_validated_manifest_repo_and_ref(tmp_path):
    steps = load("ci-platform.yml")["jobs"]["test-ml-and-drift-pipeline"]["steps"]
    pins = next(step for step in steps if step.get("id") == "pins")
    checkouts = {step["with"]["path"]: step["with"] for step in steps if "path" in step.get("with", {})}
    for name, path in (("ml", "Data-ML-MLOPS"), ("api", "BE-MLOPS")):
        assert checkouts[path]["repository"] == f"${{{{ steps.pins.outputs.{name}_repo }}}}"
        assert checkouts[path]["ref"] == f"${{{{ steps.pins.outputs.{name}_ref }}}}"
        assert checkouts[path]["persist-credentials"] is False

    script = pins["run"].split("<<'PY' >> \"$GITHUB_OUTPUT\"\n", 1)[1].rsplit("PY", 1)[0]
    manifest = tmp_path / "deploy" / "releases" / "sources.yaml"
    manifest.parent.mkdir(parents=True)

    def read(components):
        manifest.write_text(yaml.safe_dump({"components": components}), encoding="utf-8")
        return subprocess.run([sys.executable, "-c", script], cwd=tmp_path, capture_output=True,
                              text=True, timeout=30, check=False)

    good = {"ml": {"repo": "fork/ml", "ref": "a" * 40}, "api": {"repo": "fork/api", "ref": "b" * 40}}
    result = read(good)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "ml_repo=fork/ml", f"ml_ref={'a' * 40}", "api_repo=fork/api", f"api_ref={'b' * 40}",
    ]
    for key, value in (("repo", "fork/api\nml_repo=evil/x"), ("repo", "no-owner"), ("ref", "main")):
        bad = read({**good, "api": {**good["api"], key: value}})
        assert bad.returncode != 0, (key, value)
