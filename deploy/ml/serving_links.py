#!/usr/bin/env python3
"""Stable paths under the ML artifacts directory for the API's read-only mount.

`serving/` (a symlink, replaced atomically) names the champion model, its preprocessor, the
cohort snapshot that was scored last and the champion's training snapshot; the API passes
these to `learnguard.ml.rescore`. `monitoring/` holds copies of the latest drift report and
behavioral scorecard. Nothing here creates data: a missing source leaves the path absent.

Run as a script to publish both for a champion that existed before this layout.
Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

SERVING_DIRNAME = "serving"
MONITORING_DIRNAME = "monitoring"
VERSION_PREFIX = ".serving-version-"


def _ledger(snapshot: Path) -> Path:
    return snapshot.with_name(f"{snapshot.stem}.ledger.json")


def _display_facts(snapshot: Path) -> Path:
    """Advisor-display sidecar of a snapshot; the ML pin finds it by this name next to the snapshot."""
    return snapshot.with_name(f"{snapshot.stem}.display_facts.parquet")


def copy_canonical_snapshot(snapshot: Path | str, ledger: Path | str, directory: Path | str) -> None:
    """Copy a snapshot, its ledger and its display facts to the canonical `snapshot.*` names."""
    source, target = Path(snapshot), Path(directory) / "snapshot.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    if Path(ledger).is_file():
        shutil.copy2(ledger, _ledger(target))
    if _display_facts(source).is_file():
        shutil.copy2(_display_facts(source), _display_facts(target))
    else:
        _display_facts(target).unlink(missing_ok=True)


def remove_serving_links(artifacts_dir: Path | str) -> None:
    (Path(artifacts_dir) / SERVING_DIRNAME).unlink(missing_ok=True)


def publish_serving_links(
    artifacts_dir: Path | str,
    release_entry: dict[str, Any],
    scoring_snapshot: Path | str,
) -> Path:
    """Point `serving/` at a release and a scored snapshot.

    On any failure `serving/` is removed: the API then reports the artifacts as unavailable
    instead of scoring with a model that is no longer the champion.
    """
    artifacts = Path(artifacts_dir)
    try:
        training = Path(release_entry["baseline_snapshot_path"])
        scoring = Path(scoring_snapshot)
        sources = {
            "model": Path(release_entry["model_dir"]),
            "preprocessing": Path(release_entry["preprocessing_dir"]),
            "scoring/snapshot.parquet": scoring,
            "scoring/snapshot.ledger.json": _ledger(scoring),
            "training/snapshot.parquet": training,
            "training/snapshot.ledger.json": _ledger(training),
        }
        missing = [str(path) for path in sources.values() if not path.exists()]
        if missing:
            raise FileNotFoundError(f"serving_source_missing:{','.join(missing)}")
        # Optional: an ML pin without display facts still serves; the API then omits those fields.
        if _display_facts(scoring).is_file():
            sources["scoring/snapshot.display_facts.parquet"] = _display_facts(scoring)
        artifacts.mkdir(parents=True, exist_ok=True)
        serving = artifacts / SERVING_DIRNAME
        previous = os.readlink(serving) if serving.is_symlink() else None
        version = artifacts / f"{VERSION_PREFIX}{uuid.uuid4().hex}"
        for name, source in sources.items():
            link = version / name
            link.parent.mkdir(parents=True, exist_ok=True)
            # Relative, because the host and the containers mount the artifacts at different paths.
            link.symlink_to(os.path.relpath(source.resolve(), link.parent.resolve()))
        staging = artifacts / f".serving-link-{uuid.uuid4().hex}"
        staging.symlink_to(version.name)
        os.replace(staging, serving)
    except Exception:
        remove_serving_links(artifacts)
        raise
    # Keep the previous version for a request that is still reading it.
    for old in artifacts.glob(f"{VERSION_PREFIX}*"):
        if old.name not in (version.name, previous):
            shutil.rmtree(old, ignore_errors=True)
    return serving


def publish_monitoring_report(artifacts_dir: Path | str, source: Path | str, name: str) -> Path:
    """Atomically copy one published report to `monitoring/<name>`."""
    directory = Path(artifacts_dir) / MONITORING_DIRNAME
    directory.mkdir(parents=True, exist_ok=True)
    staging = directory / f".{name}.staging-{uuid.uuid4().hex}"
    shutil.copyfile(source, staging)
    target = directory / name
    os.replace(staging, target)
    return target


def publish_evaluation_report(artifacts_dir: Path | str, release_entry: dict) -> None:
    """Point the model card at the active release's own evaluation, or at nothing.

    The pipeline names a release `release-<run-id>` and its gates `evaluations/<run-id>/`.
    """
    artifacts = Path(artifacts_dir)
    run_id = str(release_entry.get("release_id", "")).removeprefix("release-")
    source = artifacts / "evaluations" / run_id / "model_evaluation_report.json"
    if run_id and source.is_file():
        publish_monitoring_report(artifacts, source, "evaluation_report.json")
    else:
        (artifacts / MONITORING_DIRNAME / "evaluation_report.json").unlink(missing_ok=True)


def _latest_published(root: Path, name: str | None = None) -> Path | None:
    """The newest run directory under `root` that has its success marker (and `name`, if given)."""
    markers = [
        m for m in root.glob("*/*success.json")
        if not m.parent.name.startswith(".") and (name is None or (m.parent / name).is_file())
    ]
    return max(markers, key=lambda m: m.stat().st_mtime).parent if markers else None


def backfill(artifacts_dir: Path | str) -> None:
    artifacts = Path(artifacts_dir)
    for root, name in (("drift-reports", "drift_report.json"), ("evaluations", "eval_behavioral.json")):
        # Not every run holds every report: `evaluate release` publishes no behavioral card.
        run = _latest_published(artifacts / root, name)
        if run is not None and not (artifacts / MONITORING_DIRNAME / name).exists():
            publish_monitoring_report(artifacts, run / name, name)

    pointer = artifacts / "model-releases" / "active_release.json"
    if not pointer.is_file():
        return
    entry = json.loads(pointer.read_text(encoding="utf-8")).get("current_release")
    if not entry:
        return
    publish_evaluation_report(artifacts, entry)
    serving = artifacts / SERVING_DIRNAME
    if serving.exists() and (serving / "model").resolve() == Path(entry["model_dir"]).resolve():
        return
    # The last batch names the scored cohort; a rollback batch has no snapshot of its own.
    batch = _latest_published(artifacts / "prediction-batches")
    scoring = artifacts / "snapshots" / batch.name / "snapshot.parquet" if batch else None
    if scoring is None or not scoring.is_file():
        scoring = Path(entry["baseline_snapshot_path"])
    publish_serving_links(artifacts, entry, scoring)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Publish the API's stable serving and monitoring paths.")
    parser.add_argument("--artifacts-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    backfill(args.artifacts_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
