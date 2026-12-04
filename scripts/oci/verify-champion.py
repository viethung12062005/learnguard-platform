#!/usr/bin/env python3
"""Read-only check that the active production champion loads and verifies under the ML package.

Run it with the NEW ML image (or its package on PYTHONPATH) BEFORE the new image replaces the
old one. It only reads: active_release.json, the release manifest and payload files, and the
snapshot ledger. It never writes to the artifacts directory, the database or the pointer.

Usage:
  verify-champion.py --artifacts-dir /opt/learnguard/data/artifacts \
      --snapshot-path /opt/learnguard/data/artifacts/<snapshot>.parquet

Exit codes: 0 = champion loads and verifies, 1 = pointer or release missing, 2 = verification failed.
No secrets are read or printed.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _print(**fields: object) -> None:
    print(json.dumps(fields, sort_keys=True))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--artifacts-dir", required=True, type=Path)
    parser.add_argument("--snapshot-path", required=True, type=Path)
    args = parser.parse_args()

    artifacts = args.artifacts_dir
    pointer_path = artifacts / "model-releases" / "active_release.json"
    if not pointer_path.is_file():
        _print(check="champion_load", status="fail", reason="active_release_missing", path=str(pointer_path))
        return 1
    pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    current = pointer.get("current_release") or {}
    release_id = current.get("release_id")
    if not release_id:
        _print(check="champion_load", status="fail", reason="no_current_release")
        return 1
    release_dir = artifacts / "model-releases" / str(release_id)
    if not release_dir.is_dir():
        _print(check="champion_load", status="fail", reason="release_dir_missing", release_id=release_id)
        return 1

    # Import only after the path checks so a missing package is reported as a clear failure.
    try:
        from learnguard.ml.release import load_and_verify_model_release
    except ImportError as exc:
        _print(check="champion_load", status="fail", reason="ml_package_import_failed", error=type(exc).__name__)
        return 2

    try:
        loaded = load_and_verify_model_release(release_dir, args.snapshot_path)
    except Exception as exc:  # verification errors are the signal here
        _print(check="champion_load", status="fail", release_id=release_id, reason=str(exc) or type(exc).__name__)
        return 2

    _print(
        check="champion_load",
        status="pass",
        release_id=release_id,
        release_status=loaded.release_status,
        model_version=loaded.model_version,
        snapshot_version=loaded.snapshot_version,
        model_type=loaded.manifest.get("model_type"),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
