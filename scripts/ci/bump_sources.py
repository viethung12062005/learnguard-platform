#!/usr/bin/env python3
"""Poll upstream repositories and bump deploy/releases/sources.yaml pins.

Standard library + PyYAML only. No network calls on import.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
PASSING_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})
DEFAULT_SOURCES_PATH = Path("deploy/releases/sources.yaml")
DEFAULT_FROZEN_COMPONENTS = "ml"


class SourcesValidationError(ValueError):
    """Raised when sources.yaml is missing required structure or has invalid values."""


def parse_frozen_components(raw: str | None) -> set[str]:
    """Parse FROZEN_COMPONENTS env var into a set of component names.

    When raw is None, defaults to {"ml"}.
    When raw is "" or "none" (case-insensitive), returns an empty set.
    """
    if raw is None:
        raw = DEFAULT_FROZEN_COMPONENTS
    stripped = raw.strip()
    if not stripped or stripped.lower() == "none":
        return set()
    return {item.strip() for item in stripped.split(",") if item.strip()}


def load_and_validate_sources(text: str) -> dict[str, dict[str, Any]]:
    """Parse and validate sources.yaml text, returning the components mapping."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise SourcesValidationError(f"Invalid YAML: {exc}") from exc

    if not isinstance(data, dict):
        raise SourcesValidationError("sources.yaml root must be a mapping")

    components = data.get("components")
    if not isinstance(components, dict) or not components:
        raise SourcesValidationError("sources.yaml must contain a non-empty 'components' mapping")

    for name, entry in components.items():
        if not isinstance(name, str) or not name:
            raise SourcesValidationError("Component name must be a non-empty string")
        if not isinstance(entry, dict):
            raise SourcesValidationError(f"Component '{name}' must be a mapping")
        repo = entry.get("repo")
        ref = entry.get("ref")
        if not isinstance(repo, str) or not REPO_RE.fullmatch(repo):
            raise SourcesValidationError(f"Component '{name}' has invalid repo: {repo!r}")
        if not isinstance(ref, str) or not SHA_RE.fullmatch(ref):
            raise SourcesValidationError(f"Component '{name}' has invalid ref: {ref!r}")

    return components


def gh_api(endpoint: str, jq: str | None = None) -> str:
    """Invoke `gh api` and return stdout."""
    cmd = ["gh", "api", endpoint]
    if jq is not None:
        cmd.extend(["--jq", jq])
    return subprocess.check_output(cmd, text=True)


def get_upstream_head_sha(repo: str) -> str:
    """Return the default branch HEAD 40-hex commit SHA for repo."""
    metadata = json.loads(gh_api(f"repos/{repo}"))
    branch = metadata["default_branch"]
    sha = gh_api(f"repos/{repo}/commits/{branch}", jq=".sha").strip()
    if not SHA_RE.fullmatch(sha):
        raise ValueError(f"Invalid commit SHA from {repo}@{branch}: {sha!r}")
    return sha


def check_commit_ci(repo: str, sha: str) -> tuple[bool, str]:
    """Check upstream CI status via GitHub check-runs API.

    Returns (ok, reason). ok is True only when there is >= 1 check run and
    every run is completed with conclusion in {success, skipped, neutral}.
    """
    payload = json.loads(gh_api(f"repos/{repo}/commits/{sha}/check-runs"))
    runs = payload.get("check_runs")
    if not isinstance(runs, list) or len(runs) == 0:
        return False, "ci-no-check-runs"

    pending = [r.get("name", "unknown") for r in runs if r.get("status") != "completed"]
    if pending:
        return False, f"ci-pending ({', '.join(pending)})"

    failed = [
        f"{r.get('name', 'unknown')}={r.get('conclusion')}"
        for r in runs
        if r.get("conclusion") not in PASSING_CONCLUSIONS
    ]
    if failed:
        return False, f"ci-failed ({', '.join(failed)})"

    return True, "ci-passed"


def rewrite_component_ref(text: str, component: str, new_sha: str) -> str:
    """Rewrite only the target component's ref line in sources.yaml text."""
    pattern = r'(?m)^(  ' + re.escape(component) + r':\n(?:    .*\n)*?    ref: )"[0-9a-f]{40}"'
    updated, count = re.subn(
        pattern,
        lambda m: m.group(1) + '"' + new_sha + '"',
        text,
        count=1,
    )
    if count != 1:
        raise SourcesValidationError(f"Could not rewrite ref for component '{component}'")
    return updated


def format_step_summary(result: dict[str, Any], dry_run: bool) -> str:
    """Render a Markdown table summarizing changed and skipped components."""
    mode = " (dry-run)" if dry_run else ""
    lines = [
        f"### Upstream source pins bump{mode}",
        "",
        "| Component | Status | Details |",
        "| --- | --- | --- |",
    ]
    for item in result["changed"]:
        old_short = item["old"][:7]
        new_short = item["new"][:7]
        lines.append(f"| `{item['component']}` | changed | `{old_short}` -> `{new_short}` |")
    for item in result["skipped"]:
        lines.append(f"| `{item['component']}` | skipped | {item['reason']} |")
    lines.append("")
    return "\n".join(lines)


def bump_sources(
    sources_path: Path,
    frozen: set[str],
    dry_run: bool = False,
) -> dict[str, list[dict[str, str]]]:
    """Check upstream repos and update sources_path in place unless dry_run."""
    text = sources_path.read_text(encoding="utf-8")
    components = load_and_validate_sources(text)

    changed: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    updated_text = text

    for component, entry in components.items():
        if component in frozen:
            skipped.append({"component": component, "reason": "frozen"})
            continue

        repo = entry["repo"]
        current_sha = entry["ref"]

        try:
            upstream_sha = get_upstream_head_sha(repo)
        except Exception as exc:  # noqa: BLE001
            skipped.append({"component": component, "reason": f"upstream-error: {exc}"})
            continue

        if upstream_sha == current_sha:
            skipped.append({"component": component, "reason": "up-to-date"})
            continue

        try:
            ci_ok, ci_reason = check_commit_ci(repo, upstream_sha)
        except Exception as exc:  # noqa: BLE001
            skipped.append({"component": component, "reason": f"ci-check-error: {exc}"})
            continue

        if not ci_ok:
            skipped.append({"component": component, "reason": ci_reason})
            continue

        updated_text = rewrite_component_ref(updated_text, component, upstream_sha)
        changed.append({"component": component, "old": current_sha, "new": upstream_sha})

    if changed and not dry_run:
        sources_path.write_text(updated_text, encoding="utf-8")

    return {"changed": changed, "skipped": skipped}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Poll upstream repositories and bump deploy/releases/sources.yaml."
    )
    parser.add_argument(
        "--sources",
        type=Path,
        default=DEFAULT_SOURCES_PATH,
        help="Path to sources.yaml (default: deploy/releases/sources.yaml)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the plan without modifying sources.yaml",
    )
    args = parser.parse_args(argv)

    frozen = parse_frozen_components(os.environ.get("FROZEN_COMPONENTS"))

    try:
        result = bump_sources(args.sources, frozen=frozen, dry_run=args.dry_run)
    except (OSError, SourcesValidationError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2))

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(format_step_summary(result, dry_run=args.dry_run))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
