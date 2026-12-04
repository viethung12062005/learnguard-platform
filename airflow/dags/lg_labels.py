"""Label-arrival bookkeeping: one retraining DAG run for every new label batch.

A batch is a small JSON file in ``lake/labels/`` naming the replayed cohort whose
outcomes have been verified. Publish one with
``python /opt/airflow/dags/lg_labels.py <sim_run_id> [--batch-id ID]``.
"""

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from lg_common import DATA_ROOT, read_object, validate_run_id, write_json

TRIGGER_PREFIX = "labels-"


def labels_dir(data_root=DATA_ROOT):
    return Path(data_root) / "lake" / "labels"


def cohort_manifest(sim_run_id, data_root=DATA_ROOT):
    path = Path(data_root) / "lake" / "manifests" / f"{validate_run_id(sim_run_id)}.json"
    return read_object(path)


def publish_label_batch(sim_run_id, batch_id=None, *, data_root=DATA_ROOT):
    """Record that labels arrived. Publishing the same batch again changes nothing."""
    validate_run_id(sim_run_id)
    batch_id = validate_run_id(batch_id or sim_run_id)
    root = labels_dir(data_root)
    name = f"{batch_id}.json"
    for existing in (root / name, root / "done" / name):
        if existing.is_file():
            return existing
    write_json(root / name, {
        "batch_id": batch_id, "sim_run_id": sim_run_id,
        "published_at": datetime.now(UTC).isoformat(),
    })
    return root / name


def move_batch(path, state):
    target = path.parent / state / path.name
    target.parent.mkdir(parents=True, exist_ok=True)
    path.replace(target)


def reject_batch(path, reason):
    print(f"Rejected label batch {path.name}: {reason}", file=sys.stderr)
    move_batch(path, "failed")


def pending_label_batches(*, data_root=DATA_ROOT):
    """Return trigger arguments for batches whose cohort is ready; park invalid ones."""
    triggers = []
    for path in sorted(labels_dir(data_root).glob("*.json")):
        try:
            batch = read_object(path)
            batch_id = validate_run_id(batch.get("batch_id"))
            sim_run_id = validate_run_id(batch.get("sim_run_id"))
            if path.stem != batch_id:
                raise ValueError("batch file name differs from batch_id")
            manifest = cohort_manifest(sim_run_id, data_root)
        except FileNotFoundError:
            continue  # The cohort is not published yet.
        except ValueError as exc:
            reject_batch(path, exc)
            continue
        status = manifest.get("status")
        if status == "quarantined":
            reject_batch(path, "cohort is quarantined")
        elif status == "complete":
            triggers.append({
                "trigger_run_id": f"{TRIGGER_PREFIX}{batch_id}",
                "conf": {
                    "scenario": manifest["scenario"], "sim_run_id": sim_run_id,
                    "force_retrain": False, "labels": "available",
                },
            })
    return triggers


def mark_processed(triggers, *, data_root=DATA_ROOT):
    for trigger in triggers:
        batch_id = trigger["trigger_run_id"].removeprefix(TRIGGER_PREFIX)
        path = labels_dir(data_root) / f"{batch_id}.json"
        if path.is_file():
            move_batch(path, "done")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sim_run_id")
    parser.add_argument("--batch-id")
    args = parser.parse_args(argv)
    cohort_manifest(args.sim_run_id)  # Fail early for an unknown cohort.
    path = publish_label_batch(args.sim_run_id, args.batch_id)
    print(json.dumps({"label_batch": path.stem, "sim_run_id": args.sim_run_id}))


if __name__ == "__main__":
    main()
