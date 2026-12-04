# Runbook: ML incidents handled by GitHub Actions

Production retraining defaults to Logistic. XGBoost is an explicit opt-in and requires production approval; its current real-data directional_clicks_monotonicity gate is 77.5% against a 95% threshold. The recurring timer and automated incident remediation paths do not support XGBoost; use the manual OCI workflow and review its result before promotion. See [XGBoost champion operations](../docs/04-devops/xgboost-champion.md).

Owner: MLOps. Last reviewed: 2026-12-04. Workflow: `.github/workflows/ml-incident.yml`. VM script: `scripts/oci/ml-incident-vm.sh`.

## Prerequisites (one-time, repository admin)

- GitHub environment `incident-ops`: no required reviewers, deployments restricted to `main`, with secrets `OCI_CI_USER_OCID`, `OCI_CI_FINGERPRINT`, `OCI_CI_PRIVATE_KEY`, `OCI_TENANCY_OCID` and variable `OCI_REGION`. `scripts/oci/setup-github.sh` creates only `production`.
- GitHub environment `production` with required reviewers. It is the approval gate.
- The release containing the VM script is deployed (the VM runs the last deployed commit).

## Alert delivery token (`alert-relay`)

Alertmanager posts incident alerts to `alert-relay` on the VM, which sends the `repository_dispatch` event. It needs two keys in the VM `.env`:

| Key | Value |
| --- | --- |
| `GITHUB_DISPATCH_TOKEN` | Token allowed to create `repository_dispatch` events on this repository only (fine-grained token, `Contents: read and write`), with an expiry date |
| `GITHUB_DISPATCH_REPO` | `owner/name` |

Set each one on the VM from your own terminal session, reading from standard input so the value never reaches shell history, a command line, git, logs or Run Command text:

```bash
bash /opt/learnguard/scripts/oci/set-secret.sh GITHUB_DISPATCH_TOKEN < token-file
bash /opt/learnguard/scripts/oci/set-secret.sh GITHUB_DISPATCH_REPO <<< 'owner/name'
```

Delete `token-file` afterwards, then redeploy so `alert-relay` is recreated. When either key is empty the relay only logs and counts events, and the 15 minute poll is the only delivery path. To rotate, set the new token, redeploy, then revoke the old one. To disable delivery, set the token to empty and redeploy.

## Triggers

| Trigger | Use |
| --- | --- |
| `repository_dispatch` `ml_incident` | Alert delivery. Payload: `kind`, `severity`, `alertname`, `scope`, `run_id`, `fingerprint`, `status` |
| Schedule, every 15 minutes | Pull fallback: asks Alertmanager for firing alerts and dispatches those without an active run or a run in the last 6 hours. Skipped when OCI secrets are absent |
| Manual run | Choose `kind` and `scope`; leave `scenario` as `none` |
| Manual run with a `scenario` | Replays a demo scenario (`demo.sh scenario`, simulated data, demo scope). No incident handling |

```bash
gh workflow run ml-incident.yml --ref main -f kind=data_drift -f scope=prod
gh workflow run ml-incident.yml --ref main -f scenario=gradual_covariate_drift
```

## Stages and decisions

triage, diagnose, remediate, verify, rollback (only when needed), record.

| Kind | prod | demo | Approval (prod) |
| --- | --- | --- | --- |
| `data_drift` with labels and retraining recommended | `retrain` (`run-ml.sh --mode auto`) | `hold` | yes |
| `data_drift` otherwise | `monitor` (`--mode detect-only --no-deps`), champion kept | `hold` | no |
| `data_quarantine`, `gate_rejected` | `hold` | `hold` | no |
| `llm_degraded` with the demo fault override present | `restore_llm` (`demo.sh llm-fail off`) | same | yes (both scopes) |
| `llm_degraded` otherwise | `hold` (diagnosis only) | `hold` | no |
| `uncertainty_spike` | `monitor` | `hold` | no |
| `service_down` | `recover` (`demo.sh recover`) | `demo_up` (`demo.sh up`) | yes |

Initialize the demo database with the `demo-oci.yml` `init-db` action, which requires `production` approval. Unattended `demo_up` requires the initialized database and valid writer credentials; it fails otherwise. VM shell access is an operator-controlled path.

`monitor` never starts or recreates a service: if `lg-postgres` is not running and healthy the remediation fails and its JSON `error` says so. Handle that as `service_down`.

`hold` changes nothing: investigate with the diagnosis artifact. There is one API container, so alerts report `llm_degraded` as `scope=prod` even for the demo fault, and `restore_llm` always needs approval. A `run_id` of `none` is replaced by `gh-<workflow run id>`. The poll fallback does not carry the alert `run_id`; diagnosis then uses the newest report. Demo retraining is done by the demo Airflow DAG; use a scenario replay.

## Expected output

Every job writes a table to the run summary and uploads its JSON result and Run Command transcript as an artifact. Each Run Command can take 3 to 4 minutes to be picked up. The VM appends one line per incident to `${LG_DATA_ROOT}/incidents/incidents.jsonl`.

Conclusions: `success`, `monitored`, `rejected` (challenger refused by the gates, champion kept), `resolved`, `failure`, `rolled_back`, `rollback_failed`. A failed or cancelled Remediate job is recorded as `failure` unless a rollback ran.

## Verification and rollback

Verify checks that remediation was recorded, the champion pointer is readable and `demo.sh health` is `HEALTHY`, plus checks specific to the kind. Rollback runs only when verification fails after a retrain changed the champion: `ml-worker --mode rollback --target-release-id <previous>`, with a second `production` approval. A retry of the same incident records its own action but keeps the champion from before the first attempt as the rollback target, even when only an earlier attempt retrained; if a retry promotes over a champion that came from elsewhere, that champion becomes the target. Rollback happens only while the champion promoted by this incident is still active, and `run-ml.sh --expected-champion` re-checks this under the ML lock. Otherwise it changes nothing and fails with `superseded` (a newer champion is active) or `unattributed` (a retrain ended without reporting what it promoted).

Each retrain gets its own pipeline run ID (`incident-<time>-<pid>`), saved in the checkpoint (`${LG_DATA_ROOT}/incidents/state/`) before the run starts. Verify reads the outcome of the latest such run from `pipeline-runs/history.jsonl`, and the gates of the run that promoted the active champion, so later detect-only runs do not affect it. If an attempt is interrupted, the next remediate, verify or rollback reads the leftover `<checkpoint>.champion` report; when the run ended before its final report, the champion is attributed only if it is `release-<run ID>`. Do not delete these files by hand.

`demo.sh llm-fail off` keeps the override file until `lg-api` is recreated, healthy and free of the fault settings; if it fails, run it again.

Manual check on the VM, as `lgops`:

```bash
bash /opt/learnguard/scripts/oci/ml-incident-vm.sh diagnose data_drift prod
bash /opt/learnguard/scripts/oci/ml-incident-vm.sh verify data_drift prod
```

## Redeploy a previous known-good release

Production deploys accept no free-form image digests. A manual run of `cd-oci-prod.yml` on `main` takes the digests from `deploy/releases/prod.yaml` as committed on `main`, runs the platform tests, and refuses manifests whose source repositories or commits differ from the tested pins in `sources.yaml`. The deployment requires `production` approval. The platform scripts and compose files come from current `main`; only the images come from the chosen manifest, and database migrations are not reverted.

```bash
git log --format='%H %ad %s' --date=short origin/main -- deploy/releases/prod.yaml
gh workflow run cd-oci-prod.yml --ref main -f manifest_commit=<40-hex commit from the list>
```

Omit `manifest_commit` to redeploy the latest recorded release. A release is only in this history once its `release/record-<sha>` pull request is merged.

If the TLS phase or the HTTPS check of a deploy fails, `run-deploy.sh` restores the previous release itself and still exits non-zero. On a first install there is nothing to restore, so it stops `lg-api` and `lg-frontend`. If the log says `CRITICAL: rollback failed`, run `scripts/cd/rollback-do.sh --compose-dir /opt/learnguard/deploy/digitalocean` on the VM.

## Failures

| Symptom | Action |
| --- | --- |
| Approval rejected or expired | Nothing changed; the run is recorded as `failure` |
| Exit 75 | A deployment or ML run holds a lock; rerun later |
| Exit 3 | The plan changed to a production change after diagnosis; start a new run |
| No JSON result from the VM | Check that the instance is running and the Run Command plugin is active; read the uploaded transcript |
| `rollback_failed` | Follow `runbooks/drift-and-retraining-runbook.md` and restore the champion by hand |

## Update the weekly drift timer on an existing OCI VM

Terraform ignores instance metadata changes. After deploying the release containing `run-ml.sh --wait-for-lock` through the approved production workflow, run these commands in an operator shell on the VM. The timer publishes drift reports for alerting when a baseline snapshot is available. It requires healthy PostgreSQL. On a fresh VM without a baseline, use the approval-gated `ml-oci.yml` workflow to bootstrap a champion. Production incident retraining and promotion require approval in the GitHub `production` environment.

```bash
sudo sed -i \
  -e 's|^Description=.*|Description=LearnGuard Weekly Drift Detection|' \
  -e 's|^ExecStart=.*|ExecStart=/opt/learnguard/scripts/oci/run-ml.sh --mode detect-only --no-deps --wait-for-lock|' \
  /etc/systemd/system/learnguard-ml-batch.service
sudo sed -i \
  's|^Description=.*|Description=Run LearnGuard Drift Detection every Monday at 06:30 UTC|' \
  /etc/systemd/system/learnguard-ml-batch.timer
sudo systemctl daemon-reload
systemctl show --property=ExecStart learnguard-ml-batch.service
systemctl list-timers --all learnguard-ml-batch.timer
```

Verify that the effective command runs `run-ml.sh --mode detect-only --no-deps --wait-for-lock` and that the timer has a next activation. If a batch was already running before the update, check its journal because the new unit takes effect at the next activation.
