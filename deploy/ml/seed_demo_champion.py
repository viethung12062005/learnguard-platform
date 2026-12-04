#!/usr/bin/env python3
"""Bootstrap the demo-only champion from simulator data.

The demo replays simulator cohorts, so its champion and drift baseline must come
from the same generator. This never reads production model state or a database.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

_PLATFORM_ROOT = Path(__file__).resolve().parents[2]
if str(_PLATFORM_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLATFORM_ROOT))

from learnguard.settings import CUTOFF_DAY

from deploy.ml.data_simulator import generate_oulad_dataset
from deploy.ml.retrain_pipeline import (
    load_active_release_pointer,
    run_continual_pipeline,
)
from deploy.ml.xgboost_release import (
    APPROVAL_ID_ENV,
    APPROVER_ENV,
    MODEL_TYPES,
    production_approval,
    resolve_model_type,
)

# The same cohort that deploy/streaming/producer.py replays for `baseline_no_drift`.
SEED_SCENARIO = "baseline_no_drift"
SEED = 42
STUDENTS_PER_PRESENTATION = 260


def seed_champion(
    artifacts_dir: Path, run_id: str, *, cutoff_day: int = CUTOFF_DAY,
    model_type: str | None = None,
) -> int:
    """Train, gate and publish the first demo champion. Refuses to replace one."""
    if load_active_release_pointer(artifacts_dir) is not None:
        print("[seed-demo] an active demo champion already exists", file=sys.stderr)
        return 2
    model_type = resolve_model_type(model_type)
    if model_type == "xgboost" and production_approval() is None:
        print(f"[seed-demo] an XGBoost champion needs {APPROVER_ENV} and {APPROVAL_ID_ENV}", file=sys.stderr)
        return 2
    os.environ["LG_DATA_SOURCE"] = (
        f"simulator:{SEED_SCENARIO}:seed={SEED}:students_per_presentation={STUDENTS_PER_PRESENTATION}"
    )
    with tempfile.TemporaryDirectory(prefix="lg-demo-seed-") as temporary:
        generate_oulad_dataset(
            temporary, SEED_SCENARIO,
            students_per_presentation=STUDENTS_PER_PRESENTATION, seed=SEED,
        )
        code, report = run_continual_pipeline(
            temporary, artifacts_dir, mode="auto", run_id=run_id, cutoff_day=cutoff_day,
            model_type="logistic",
        )
        # XGBoost has to pass its gates against a serving Logistic champion on the same cohort.
        if code == 0 and model_type == "xgboost":
            code, report = run_continual_pipeline(
                temporary, artifacts_dir, mode="force-retrain", run_id=f"{run_id}-xgb",
                cutoff_day=cutoff_day, model_type=model_type,
            )
    print(f"[seed-demo] outcome={report.outcome} champion={report.active_release_id}", flush=True)
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts-dir", type=Path, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument(
        "--cutoff-day", type=int,
        default=int(os.environ.get("LEARNGUARD_CUTOFF_DAY", str(CUTOFF_DAY))),
    )
    parser.add_argument("--model-type", choices=MODEL_TYPES, default=None)
    args = parser.parse_args(argv)
    return seed_champion(
        args.artifacts_dir, args.run_id, cutoff_day=args.cutoff_day, model_type=args.model_type,
    )


if __name__ == "__main__":
    raise SystemExit(main())
