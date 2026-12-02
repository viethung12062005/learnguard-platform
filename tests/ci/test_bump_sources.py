"""Unit tests for scripts/ci/bump_sources.py (offline, gh calls patched)."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "ci"))

import bump_sources  # noqa: E402

OLD_API_SHA = "1111111111111111111111111111111111111111"
OLD_ML_SHA = "2222222222222222222222222222222222222222"
OLD_FE_SHA = "3333333333333333333333333333333333333333"

NEW_API_SHA = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
NEW_ML_SHA = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
NEW_FE_SHA = "cccccccccccccccccccccccccccccccccccccccc"

SAMPLE_SOURCES_YAML = f"""# Header comment preserved
schema: release-sources.v1

components:
  api:
    image_name: learnguard-api
    repo: ntk223/BE-MLOPS
    ref: "{OLD_API_SHA}"
    dockerfile: deploy/docker/Dockerfile.api
    context_dir: BE-MLOPS
  ml:
    image_name: learnguard-ml
    repo: ntk223/Data-ML-MLOPS
    ref: "{OLD_ML_SHA}"
    dockerfile: deploy/docker/Dockerfile.ml
    context_dir: Data-ML-MLOPS
  fe:
    image_name: learnguard-fe
    repo: ntk223/FE-MLOPS
    ref: "{OLD_FE_SHA}"
    dockerfile: deploy/docker/Dockerfile.fe
    context_dir: FE-MLOPS
"""


def make_fake_gh(
    heads: dict[str, tuple[str, str]],
    check_runs: dict[tuple[str, str], list[dict[str, str | None]]],
):
    """Build a fake gh_api(endpoint, jq=None) function."""

    def fake_gh_api(endpoint: str, jq: str | None = None) -> str:
        for repo, (branch, sha) in heads.items():
            if endpoint == f"repos/{repo}":
                return json.dumps({"default_branch": branch})
            if endpoint == f"repos/{repo}/commits/{branch}":
                assert jq == ".sha"
                return sha + "\n"
            if endpoint == f"repos/{repo}/commits/{sha}/check-runs":
                runs = check_runs.get((repo, sha), [])
                return json.dumps({"total_count": len(runs), "check_runs": runs})
        raise AssertionError(f"Unexpected gh api endpoint: {endpoint}")

    return fake_gh_api


class BumpSourcesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.sources_path = Path(self._tmpdir.name) / "sources.yaml"
        self.sources_path.write_text(SAMPLE_SOURCES_YAML, encoding="utf-8")

    def test_bumps_api_and_fe_when_green_and_keeps_ml_frozen(self) -> None:
        heads = {
            "ntk223/BE-MLOPS": ("main", NEW_API_SHA),
            "ntk223/Data-ML-MLOPS": ("main", NEW_ML_SHA),
            "ntk223/FE-MLOPS": ("main", NEW_FE_SHA),
        }
        checks = {
            ("ntk223/BE-MLOPS", NEW_API_SHA): [
                {"name": "pytest", "status": "completed", "conclusion": "success"},
                {"name": "optional", "status": "completed", "conclusion": "skipped"},
            ],
            ("ntk223/FE-MLOPS", NEW_FE_SHA): [
                {"name": "build", "status": "completed", "conclusion": "neutral"},
                {"name": "lint", "status": "completed", "conclusion": "success"},
            ],
            ("ntk223/Data-ML-MLOPS", NEW_ML_SHA): [
                {"name": "ml-ci", "status": "completed", "conclusion": "success"},
            ],
        }
        with mock.patch.object(bump_sources, "gh_api", side_effect=make_fake_gh(heads, checks)):
            result = bump_sources.bump_sources(self.sources_path, frozen={"ml"}, dry_run=False)

        self.assertEqual(
            result["changed"],
            [
                {"component": "api", "old": OLD_API_SHA, "new": NEW_API_SHA},
                {"component": "fe", "old": OLD_FE_SHA, "new": NEW_FE_SHA},
            ],
        )
        self.assertEqual(result["skipped"], [{"component": "ml", "reason": "frozen"}])

        updated = self.sources_path.read_text(encoding="utf-8")
        self.assertIn(f'ref: "{NEW_API_SHA}"', updated)
        self.assertIn(f'ref: "{NEW_FE_SHA}"', updated)
        self.assertIn(f'ref: "{OLD_ML_SHA}"', updated)
        self.assertNotIn(NEW_ML_SHA, updated)

    def test_skips_pending_ci(self) -> None:
        heads = {
            "ntk223/BE-MLOPS": ("main", NEW_API_SHA),
            "ntk223/FE-MLOPS": ("main", OLD_FE_SHA),
        }
        checks = {
            ("ntk223/BE-MLOPS", NEW_API_SHA): [
                {"name": "pytest", "status": "in_progress", "conclusion": None},
            ],
        }
        with mock.patch.object(bump_sources, "gh_api", side_effect=make_fake_gh(heads, checks)):
            result = bump_sources.bump_sources(self.sources_path, frozen={"ml"}, dry_run=False)

        self.assertEqual(result["changed"], [])
        reasons = {item["component"]: item["reason"] for item in result["skipped"]}
        self.assertTrue(reasons["api"].startswith("ci-pending"))
        self.assertEqual(reasons["ml"], "frozen")
        self.assertEqual(reasons["fe"], "up-to-date")
        self.assertEqual(self.sources_path.read_text(encoding="utf-8"), SAMPLE_SOURCES_YAML)

    def test_skips_failing_ci_and_no_check_runs(self) -> None:
        heads = {
            "ntk223/BE-MLOPS": ("main", NEW_API_SHA),
            "ntk223/FE-MLOPS": ("main", NEW_FE_SHA),
        }
        checks = {
            ("ntk223/BE-MLOPS", NEW_API_SHA): [
                {"name": "pytest", "status": "completed", "conclusion": "failure"},
            ],
            ("ntk223/FE-MLOPS", NEW_FE_SHA): [],
        }
        with mock.patch.object(bump_sources, "gh_api", side_effect=make_fake_gh(heads, checks)):
            result = bump_sources.bump_sources(self.sources_path, frozen={"ml"}, dry_run=False)

        self.assertEqual(result["changed"], [])
        reasons = {item["component"]: item["reason"] for item in result["skipped"]}
        self.assertTrue(reasons["api"].startswith("ci-failed"))
        self.assertEqual(reasons["fe"], "ci-no-check-runs")
        self.assertEqual(self.sources_path.read_text(encoding="utf-8"), SAMPLE_SOURCES_YAML)

    def test_noop_when_equal(self) -> None:
        heads = {
            "ntk223/BE-MLOPS": ("main", OLD_API_SHA),
            "ntk223/FE-MLOPS": ("main", OLD_FE_SHA),
        }
        with mock.patch.object(bump_sources, "gh_api", side_effect=make_fake_gh(heads, {})):
            result = bump_sources.bump_sources(self.sources_path, frozen={"ml"}, dry_run=False)

        self.assertEqual(result["changed"], [])
        self.assertEqual(
            result["skipped"],
            [
                {"component": "api", "reason": "up-to-date"},
                {"component": "ml", "reason": "frozen"},
                {"component": "fe", "reason": "up-to-date"},
            ],
        )
        self.assertEqual(self.sources_path.read_text(encoding="utf-8"), SAMPLE_SOURCES_YAML)

    def test_only_target_ref_line_changes(self) -> None:
        heads = {
            "ntk223/BE-MLOPS": ("main", NEW_API_SHA),
            "ntk223/FE-MLOPS": ("main", OLD_FE_SHA),
        }
        checks = {
            ("ntk223/BE-MLOPS", NEW_API_SHA): [
                {"name": "ci", "status": "completed", "conclusion": "success"},
            ],
        }
        with mock.patch.object(bump_sources, "gh_api", side_effect=make_fake_gh(heads, checks)):
            bump_sources.bump_sources(self.sources_path, frozen={"ml"}, dry_run=False)

        before_lines = SAMPLE_SOURCES_YAML.splitlines()
        after_lines = self.sources_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(before_lines), len(after_lines))
        diffs = [
            (i, a, b)
            for i, (a, b) in enumerate(zip(before_lines, after_lines), start=1)
            if a != b
        ]
        self.assertEqual(len(diffs), 1)
        _, old_line, new_line = diffs[0]
        self.assertEqual(old_line, f'    ref: "{OLD_API_SHA}"')
        self.assertEqual(new_line, f'    ref: "{NEW_API_SHA}"')

    def test_dry_run_writes_nothing_and_writes_step_summary(self) -> None:
        heads = {
            "ntk223/BE-MLOPS": ("main", NEW_API_SHA),
            "ntk223/FE-MLOPS": ("main", OLD_FE_SHA),
        }
        checks = {
            ("ntk223/BE-MLOPS", NEW_API_SHA): [
                {"name": "ci", "status": "completed", "conclusion": "success"},
            ],
        }
        summary_file = Path(self._tmpdir.name) / "summary.md"
        stdout = io.StringIO()
        env = {"GITHUB_STEP_SUMMARY": str(summary_file)}
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch.object(bump_sources, "gh_api", side_effect=make_fake_gh(heads, checks)),
            redirect_stdout(stdout),
        ):
            rc = bump_sources.main(["--sources", str(self.sources_path), "--dry-run"])

        self.assertEqual(rc, 0)
        parsed = json.loads(stdout.getvalue())
        self.assertEqual(len(parsed["changed"]), 1)
        self.assertEqual(parsed["changed"][0]["component"], "api")
        self.assertEqual(self.sources_path.read_text(encoding="utf-8"), SAMPLE_SOURCES_YAML)
        summary_text = summary_file.read_text(encoding="utf-8")
        self.assertIn("dry-run", summary_text)
        self.assertIn("| `api` | changed |", summary_text)
        self.assertIn("| `ml` | skipped | frozen |", summary_text)

    def test_invalid_yaml_fails_nonzero(self) -> None:
        bad_path = Path(self._tmpdir.name) / "bad.yaml"
        bad_path.write_text("components:\n  api: [\n", encoding="utf-8")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            rc = bump_sources.main(["--sources", str(bad_path)])
        self.assertNotEqual(rc, 0)
        self.assertIn("Invalid YAML", stderr.getvalue())

    def test_missing_components_fails_nonzero(self) -> None:
        bad_path = Path(self._tmpdir.name) / "empty.yaml"
        bad_path.write_text("schema: release-sources.v1\n", encoding="utf-8")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            rc = bump_sources.main(["--sources", str(bad_path)])
        self.assertNotEqual(rc, 0)

    def test_parse_frozen_components(self) -> None:
        self.assertEqual(bump_sources.parse_frozen_components(None), {"ml"})
        self.assertEqual(bump_sources.parse_frozen_components(""), set())
        self.assertEqual(bump_sources.parse_frozen_components("none"), set())
        self.assertEqual(bump_sources.parse_frozen_components("NONE"), set())
        self.assertEqual(bump_sources.parse_frozen_components("ml, fe"), {"ml", "fe"})


if __name__ == "__main__":
    unittest.main()
