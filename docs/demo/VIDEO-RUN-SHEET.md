# 8-minute video run sheet (ML cases and recovery)

English run sheet built around the self-checking `demo.sh run <case>` commands. Page-by-page
UI steps and narration for the application stay in [VIDEO-RUNBOOK.md](VIDEO-RUNBOOK.md).

Status: the cases are covered by repository tests with a stand-in for Docker and Airflow.
They have **not** been run on the VM, and **no timing in this sheet has been measured there**.
Rehearse once with `time` and adjust before recording.

## Before you rely on this sheet

- The VM runs the last deployed commit. `demo.sh run` and the label-arrival DAG exist there only
  after this change is merged and deployed, and `demo.sh up` has completed (it seeds the
  simulator-trained demo champion).
- `demo.sh doctor` prints `Doctor result: PASS`.
- Only one `demo.sh` command runs at a time (`doctor` is the exception). A running case blocks
  `health`, `llm-fail`, `fault` and `recover`, so never leave a case running into the next scene.
- Every model case first restores the demo seed champion, pauses the demo schedule and restores
  the schedule setting afterwards. It exits with code 75 if another demo run is queued or running.
- All model cases use `artifacts-demo`. `service-recovery` is different: it stops the real
  `lg-api` container for a moment.

## What to start before recording

OCI Run Command takes about 3-4 minutes just to pick up a command. Nothing dispatched through
GitHub Actions (`demo-oci.yml`, `ml-oci.yml`, `ml-incident.yml`) fits inside a live scene.

| Item | When | Why |
| --- | --- | --- |
| Model cases below, over the Bastion SSH session, output saved | Well before recording | Training and replay time on the VM is unmeasured; each DAG run may wait up to 900 s (`LG_SCENARIO_TIMEOUT`). |
| One `ML incident control plane` run (scope `demo`), if you want to show it | At least 20 minutes before | Diagnose, remediate, verify and record each call the VM, so pickup alone is about 12-16 minutes. Show the finished run summary. |
| Browser tabs signed in (app, Airflow, MLflow, Grafana, Kafka UI) | Just before | No credentials on screen. |

Run the cases one after another and keep the output:

```bash
cd /opt/learnguard/repo
mkdir -p ~/video && set -o pipefail
for case in baseline late-labels bad-feed gate-rejection rollback; do
  time scripts/oci/demo.sh run "$case" | tee ~/video/"$case".txt
done
```

| Case | Shows | Passing evidence |
| --- | --- | --- |
| `baseline` | Normal end-to-end run | `NO_DRIFT`, `no_action`, champion unchanged |
| `drift-no-labels` | Drift before outcomes are known | `WARN_MONITOR`, champion kept (also the first half of `late-labels`) |
| `late-labels` | Labels arrive later and trigger one run | run `labels-<id>` succeeds, `promoted`, lineage holds the replay ID |
| `bad-feed` | Corrupted feed | cohort `quarantined`, dead letters recorded, champion kept |
| `gate-rejection` | Weak challenger | `rejected`, champion kept |
| `promotion` | Retrain and promote (also inside `rollback`) | `promoted`, new champion |
| `rollback` | Return to the previous champion | seed champion restored, `rolled_back_from` recorded, repeat changes nothing |
| `service-recovery --yes` | Outage and recovery of the API | `exited`, then `running` and HTTP 200 |

Each prints `expected=... observed=... OK|MISMATCH` and ends with `CASE <name>: PASS` or `FAIL`
(non-zero exit). Do not record a result you have not seen pass.

"Labels pending" is a flag that makes the pipeline withhold the outcomes: the simulator files
still contain them. Say so if asked.

## The 8 minutes

| Time | Scene | On screen / command | Say |
| --- | --- | --- | --- |
| 0:00-1:00 | Intro | App priority queue over HTTPS; `scripts/oci/demo.sh health` | Early-warning system for advisors; pseudonymous OULAD data; one OCI VM. |
| 1:00-3:00 | Normal end-to-end | Student detail with signals and brief; then `cat ~/video/baseline.txt` and that run's Airflow graph | A cohort flows from Kafka through the quality gate and drift check; nothing changed, so the champion stays. |
| 3:00-4:00 | AI uncertainty | `manual_review` and `insufficient_data` students; `demo.sh llm-fail on`, create a brief, `demo.sh llm-fail off` | The system abstains or falls back instead of inventing an answer. |
| 4:00-5:30 | AI failure and model safety | Saved `bad-feed`, `gate-rejection`, `late-labels` and `rollback` output with the matching Airflow runs and MLflow `learnguard-demo` | Bad data is quarantined, a weak model is refused, drift without labels only warns, a promotion can be undone. |
| 5:30-7:00 | System failure and recovery | Live: `scripts/oci/demo.sh run service-recovery --yes`, reload the app, `scripts/oci/demo.sh health` | The API goes down, is detected and brought back; the database is untouched. |
| 7:00-8:00 | Highlights and limits | Grafana or the queue | See below. |

Highlights: gated promotion, quarantine and dead-letter topic, idempotent rollback with lineage,
safe fallbacks, GitHub workflow production changes behind the `production` approval. VM shell access is an operator-controlled path. Initialize the demo database using the approved `demo-oci.yml` `init-db` action before starting the demo.

Limits to state plainly: single VM, no high availability; drift, labels and failures are injected
into simulated OULAD data; the demo champion is trained on that simulator, not on the production
data; label-triggered retraining exists only on the demo copy.

## If time runs short

1. Cut the live `llm-fail` toggle and show a prepared screenshot of the fallback brief.
2. Show only `bad-feed` and `rollback` in the model-safety scene.
3. Cut the GitHub Actions run altogether.
4. Never start a model case or a GitHub dispatch on camera to fill a gap.

## Reset between takes

```bash
scripts/oci/demo.sh llm-fail off
scripts/oci/demo.sh recover
scripts/oci/demo.sh health      # Overall: HEALTHY, no "LLM fault override: ACTIVE"
```
