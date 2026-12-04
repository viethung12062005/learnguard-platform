# How to train, promote and roll back an XGBoost champion

Owner: MLOps. Last reviewed: 2026-12-04.

## What the setting does

`LG_MODEL_TYPE` (`xgboost` or `logistic`) selects the model that **new challengers** are trained with.
It never replaces the serving champion by itself.

| Caller | Value used |
| --- | --- |
| `scripts/oci/run-ml.sh` (workflows, weekly timer, incidents) | `--model-type`, else `LG_MODEL_TYPE` in the VM `.env`, else `xgboost` |
| `retrain_pipeline.py` run directly, Airflow DAGs, demo seeding | `--model-type` or `LG_MODEL_TYPE`, else `logistic` |

An XGBoost challenger is promoted only when all of the following hold:

1. The data, ML and behavioral gates pass, including no ROC-AUC regression (tolerance 0.01) against the serving champion.
2. One scalar threshold realises the validation Top-20% alert budget (`alert_budget_scalar`).
3. A Logistic fallback trained on the same snapshot passes its gates, and XGBoost does not regress against it.
4. A production approval is present (`LG_PROMOTION_APPROVED_BY` and `LG_PROMOTION_APPROVAL_ID`).

Otherwise the run ends `REJECT_CHALLENGER_KEEP_CHAMPION` and the serving champion is unchanged.
Runs without an approval (weekly timer, `ml-incident.yml`) therefore never promote while the
setting is `xgboost`; to promote, use the approved run below, or select `logistic`.
A first champion (no pointer yet) is always Logistic.

## First XGBoost training on the VM

Prerequisites: a deploy that contains this code, a serving Logistic champion, OULAD files on the VM.

1. Actions, "ML pipeline on OCI (drift / retrain)", branch `main`: `mode=force-retrain`,
   `model_type=xgboost`, `approve_xgboost_promotion=false`. Approve the `production` environment.
2. Read the three gate scorecards under `artifacts/evaluations/<run-id>/` (also in the app).
   If the details say "passed all gates but has no production approval", continue.
   If they name a failed gate, stop: Logistic keeps serving. Do not lower thresholds.
3. Run again with `approve_xgboost_promotion=true`. Ticking it states that the evidence is
   validation-only and that holdout 2014J was already consumed. The approval records
   `github-production:<dispatcher>` and `github-run:<run id>/<attempt>`; the environment review of that
   run names the reviewer.
4. Expected: `[run-ml] OK mode=force-retrain ... active_release=release-<run-id>`. A rejected run exits non-zero
   with `FAILED ... ml-worker exit code 1`; the log on the VM has the reason.

The second run trains again; training is deterministic for the same data and image.

## Roll back to Logistic

- Right after the first promotion: Actions rollback as in `runbooks/incident-and-rollback.md`, or on the VM
  `run-ml.sh --mode rollback --approved` (restores the previous champion, the Logistic one).
- After later XGBoost promotions, "previous" is XGBoost. Name the target:
  `run-ml.sh --mode rollback --approved --target-release-id release-<run-id>-logistic`
  (the fallback recorded with that XGBoost release), or any earlier Logistic release ID.
- To stop training XGBoost: set `LG_MODEL_TYPE=logistic` in the VM `.env`. A Logistic challenger can then
  replace an XGBoost champion through the normal gates.

Verify: `artifacts/model-releases/active_release.json` shows a `logreg-v2:` model version, and the run
ends `[run-ml] OK mode=rollback`.

## Artifacts of an XGBoost release

| Path under `artifacts/` | Content |
| --- | --- |
| `model-releases/release-<run-id>/` | XGBoost production release with the decision, ML gate and embedded rollback release |
| `model-releases/release-<run-id>-logistic/` | Logistic fallback of the same snapshot |
| `governance/<run-id>/` | ML gate against the fallback and `promotion_decision.json` |
| `benchmark-runs/<run-id>/`, `evaluation-runs/<run-id>/` | Validation benchmark (all candidates) and evaluation |

An XGBoost champion is scored only after its release verifies in full, which needs its training
snapshot under `artifacts/snapshots/<run-id>/`. Do not prune that directory while the release can serve.
