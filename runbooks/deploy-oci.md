# OCI production deployment and recovery

For XGBoost training and its required production approval, see [How to train, promote and roll back an XGBoost champion](../docs/04-devops/xgboost-champion.md). Logistic is the default. XGBoost remains opt-in and has a known real-data gate failure (`directional_clicks_monotonicity`: 77.5%, below 95%). When selected, the normal timer path and automated incident remediation do not support XGBoost; run it manually and review the champion before promotion.

Owner: LearnGuard platform team. Last reviewed: 2026-12-04. Review every 90 days.

Use this runbook to set up and operate the OCI production deployment. A failed deployment can interrupt the service; inspect the release and backup before recovery. Do not use this procedure to recreate infrastructure or rotate database credentials.

## Prerequisites

The existing Ampere VM runs Ubuntu 24.04, Docker Compose, and Oracle Cloud Agent with Compute Instance Run Command enabled. The operator needs OCI IAM administrator access for initial configuration, access to the production GitHub environment and package settings, and local `gh`, OCI CLI, `jq`, and Terraform. Consult the OCI console for instance status and billing. Set these local variables to actual values (do not commit them):

```bash
export GH_REPO=viethung12062005/learnguard-platform
export OCI_INSTANCE_ID=ocid1.instance.oc1.ap-singapore-1.anzwsljrhxe6hcycccrv4vcav6q7rwb7xql4ejrifdavcucoz2pc7remn42a
export OCI_HOST=161.118.219.146 OCI_REGION=ap-singapore-1
```

Expected: no output. Confirm the plugin shows `RUNNING` under the instance's Oracle Cloud Agent tab, and TCP 80/443 are open in the OCI security list and host firewall. CI does not need SSH; keep port 22 closed to CI.

## Operator access through Bastion

An operator with OCI IAM permission to create Bastion sessions can connect without public SSH ingress or a client IP allow-list. Confirm the VM is running and its Bastion Oracle Cloud Agent plugin is enabled and running. Obtain `bastion_id` and `instance_id` from Terraform outputs, and use an existing local SSH key pair; never commit keys or secrets.

Create a managed SSH session for `lgops` with a three-hour lifetime:

```bash
oci bastion session create-managed-ssh --bastion-id '<bastion-id>' --target-resource-id '<instance-id>' --target-os-username lgops --ssh-public-key-file '<path-to-public-key>' --session-ttl-in-seconds 10800
```

Wait until the returned session reaches `ACTIVE`, then retrieve its connection command:

```bash
oci bastion session get --session-id '<session-id>' --query 'data."ssh-metadata".command' --raw-output
```

Run the returned SSH command locally, replacing its private-key placeholder with the matching local private key path. The session expires after three hours; create another session when needed.

## One-time setup

1. An OCI administrator creates a dedicated CI user and API signing key, limits its IAM policy to the required instance and Run Command operations, and records the user OCID, tenancy OCID and fingerprint. Keep the private key in a protected local file. Review the Terraform IAM policy before granting it; test least privilege against the actual compartment.
2. Create the GitHub `production` environment, then set its configuration locally with `gh` (replace the placeholders; the commands change GitHub):

```bash
gh variable set OCI_REGION --env production --body "$OCI_REGION" --repo "$GH_REPO"
gh variable set OCI_INSTANCE_ID --env production --body "$OCI_INSTANCE_ID" --repo "$GH_REPO"
gh variable set OCI_HOST --env production --body "$OCI_HOST" --repo "$GH_REPO"
gh secret set OCI_CI_USER_OCID --env production --repo "$GH_REPO" --body '<ci-user-ocid>'
gh secret set OCI_CI_FINGERPRINT --env production --repo "$GH_REPO" --body '<api-key-fingerprint>'
gh secret set OCI_TENANCY_OCID --env production --repo "$GH_REPO" --body '<tenancy-ocid>'
gh secret set OCI_CI_PRIVATE_KEY --env production --repo "$GH_REPO" < '<path-to-private-key>'
```

Expected: each command exits zero. Verify names without revealing values: `gh variable list --env production --repo "$GH_REPO"` and `gh secret list --env production --repo "$GH_REPO"`.
3. After the first image push, make each package `learnguard-api`, `learnguard-ml`, and `learnguard-fe` public in GitHub package settings. Verify anonymous access to all three digests before deployment. No registry credentials are needed on the VM.
4. The first deployment creates `.env` and generates DB/JWT secrets. Preserve it with the database backup. Set `LLM_API_KEY` separately through an operator-controlled secure channel on the VM: `read -rs LG_KEY; printf '\n'; printf '%s\n' "$LG_KEY" | /opt/learnguard/scripts/oci/set-secret.sh LLM_API_KEY; unset LG_KEY`. Then recreate the API container to load the change. Do **not** embed this key in an OCI Run Command: OCI stores command text. A secure interactive VM channel is required; there is no safe stdin transport in the specified Run Command interface. No LLM key is required for bootstrap.

## Deploy and verify

CI builds ARM64 images and publishes immutable digests to GHCR. The deployment workflow uses OCI Run Command to run the pinned platform revision as `lgops`. The VM fetches the public repository, initializes environment only if absent, invokes the existing backup/migration/deploy/smoke scripts, configures TLS and checks HTTPS. Logs are in `/var/log/learnguard/deploy-<sha>.log`; status is `/var/lib/learnguard/last-deploy.json`.

```bash
curl -fsS https://161-118-219-146.sslip.io/healthz
```

Expected: `ok`, HTTP 200, with a trusted certificate. First issuance briefly stops frontend while certbot binds port 80. TLS renewals use the mounted webroot. Staging certificates are untrusted and are for issuance tests only.

## Rollback and pause

`deploy-do.sh` invokes rollback for its guarded migration, health and smoke failures. Check its log and previous image digests before invoking `scripts/cd/rollback-do.sh --compose-dir /opt/learnguard/deploy/digitalocean` as `lgops` through a secret-free Run Command. Expected: rollback exits zero and HTTPS health returns 200. Database migrations may require a separate restore; do not assume image rollback reverses schema changes. Escalate failed recovery to the platform owner and OCI support.

### Redeploy a recorded release

```bash
git log --format='%H %ad %s' --date=short origin/main -- deploy/releases/prod.yaml
gh workflow run cd-oci-prod.yml --ref main -f manifest_commit=<40-hex commit> -f dry_run=true --repo "$GH_REPO"
```

Expected: the log says `Verified against release run <id>`. The run is the `release-oci.yml` run on main named in the manifest commit message. One of its attempts must have a successful production deploy job whose log lists exactly the manifest's three digests, with successful build/scan and in-run platform-test jobs. Registry tags are not consulted. A hand-written manifest is refused. So is a release whose run record or job log GitHub no longer retains (see the repository's Actions log retention): release a new build instead.

A release recorded before the recorder fix has no in-run platform tests; it needs a successful `ci-platform.yml` push run on main for the same commit. That legacy CI pinned its own upstream commits, so it may not have tested the backend that was built. A `stale manifest label` warning on such a release means its `api`/`ml_batch` source labels are wrong; the warning shows what was built.

Rerun without `dry_run` and approve the `production` environment to deploy.

### Weekly ML timer service

Every deploy writes `learnguard-ml-batch.service` as detect-only and verifies the effective `ExecStart` before changing containers. On `Could not install the detect-only learnguard-ml-batch.service` the previous unit is restored and the deploy fails: inspect `systemctl cat learnguard-ml-batch.service` on the VM, remove any drop-in override, and rerun. A later deploy or rollback failure keeps the detect-only unit. Expected on the VM: `systemctl show --property=ExecStart learnguard-ml-batch.service` shows `--mode detect-only --no-deps --wait-for-lock`.

Pause or resume the VM only via a reviewed Terraform plan changing `infra/oci` variable `vm_enabled`; the operator applies through the infrastructure workflow. Check whether the implementation stops or destroys the instance before approving any plan, and confirm reserved IP and data volume retention. Recheck HTTPS after resume.

## Cost and troubleshooting

Monitor OCI billing and Always Free eligibility, including Ampere OCPU/memory and block-volume totals across the tenancy. Configure an OCI budget alert and appropriate service quotas; a budget alert does not enforce a spending cap. Review limits and current usage in OCI before adding resources.

- **Out of host capacity:** retry later or request OCI support; do not create extra paid resources without review.
- **Certificate errors:** verify public DNS, port 80 and `certbot` logs; use staging while testing and respect Let's Encrypt issuance limits. Verify the timer and deploy hook before relying on automatic renewal.
- **Run Command unavailable:** verify the plugin is RUNNING, agent connectivity, instance IAM and compartment permissions. Read the command execution state; a local polling timeout does not prove the remote command stopped. A command stuck in `ACCEPTED` with `poll ... 404 NotAuthorizedOrNotFound` in `/var/log/oracle-cloud-agent/plugins/runcommand/runcommand.log` means the VM does not match the Run Command dynamic group (it must match the instance OCID); after fixing IAM run `sudo snap restart oracle-cloud-agent`, because the agent's circuit breaker waits hours before retrying.
- **SSH closed:** Run Command uses the OCI API and agent, so CI has no need for SSH ingress. Restore access only under the operator's separate access policy.

## Pre-auth Basic Auth (removed)

The temporary nginx Basic Auth realm that protected the site before the backend had JWT auth is gone: the backend now authenticates every request (`/api/auth/login`, bearer tokens, role checks) and the smoke test asserts that an unauthenticated `/api/predictions` returns 401. `/healthz` stays public. After the first deploy without it you can delete the unused files on the VM: `sudo rm -rf /opt/learnguard/preauth`.

## Application accounts (advisor and admin)

Nothing is set by hand. On every deploy `bootstrap-app.sh --phase env` generates `JWT_SECRET` if it is missing (see below) and a random password for `advisor@learnguard.vn` and `admin@learnguard.vn` (override the emails with `SEED_ADVISOR_EMAIL` / `SEED_ADMIN_EMAIL` in `.env`). It keeps the passwords in `.env` and in `/opt/learnguard/deploy/digitalocean/.app-accounts` (0600, one `email:password` per line), and `run-deploy.sh` then runs the idempotent `seed-users` job; accounts that already exist are skipped. Values are never printed to the deploy log, which OCI Run Command stores.

Read them once over SSH as `lgops`, keep them in a password manager, and do not paste them into chat, issues or CI logs:

```bash
sudo -u lgops cat /opt/learnguard/deploy/digitalocean/.app-accounts
```

To rotate a password, set the new value with `scripts/oci/set-secret.sh SEED_ADMIN_PASSWORD` (same for advisor), set `SEED_FORCE=true`, run `docker compose --profile ops run --rm seed-users`, set `SEED_FORCE=false`, and update the matching line in `.app-accounts`. The deploy fails if `seed-users` fails, so merge the backend pin that contains `learnguard_backend.seed_users` before this change reaches a release.

## Advisor workflow: pins, rescore, demo data and feedback report

All commands run on the VM as `lgops`. These steps need the backend, ML and frontend changes of GAP-02 to be merged and released first.

### Pins and one rescore

1. After the BE, ML and FE changes are merged, let `bump-sources.yml` (or a manual edit of `deploy/releases/sources.yaml`) pin the merge commits, then release and deploy.
2. Run one batch so that the new ML code scores the cohort again. This writes the 14-day activity facts and the risk trajectory; until then the UI shows them as not available.

```bash
cd /opt/learnguard/deploy/digitalocean
docker compose --project-name learnguard-prod --env-file .env -f docker-compose.prod.yml --profile batch run --rm ml-worker
```

Expected: exit zero, and `ls /opt/learnguard/data/artifacts/serving/scoring/` lists `snapshot.display_facts.parquet`. The default mode may retrain when drift is detected. To undo a bad release, use the rollback steps above.

### Production: advisor accounts and board activity

Do not run the demo seed on production. The API assigns the `CURRENT_PRESENTATION` (2014B) students itself, at start and after a rescore: least loaded active advisor first, at most `max_students_per_advisor` each (default 300, admin setting), existing owners kept. Create the accounts **before** the first deploy that has this assignment; an account added after every student has an owner gets none.

`scripts/ops/advisor_activity.py` runs on the VM as `lgops`. The deploy copies `scripts/` only while it runs, so before that deploy take the file from the VM's clone (`<sha>` is the commit to be deployed):

```bash
git -C /opt/learnguard/repo fetch origin
git -C /opt/learnguard/repo show <sha>:scripts/ops/advisor_activity.py > /tmp/advisor_activity.py
q() { docker exec lg-postgres psql -U lgadmin -d learnguard -tAc "$1"; }
q "select email,role,active from users order by user_id"
q "select count(*) from ml_predictions where code_presentation='2014B'"
/opt/learnguard/scripts/cd/backup-db.sh
python3 /tmp/advisor_activity.py accounts --create N
```

Choose `N` so that all advisors together can hold the count above (300 each), and deactivate or keep every other active advisor on purpose: each one gets a share. The accounts are `covan01@learnguard.vn` onwards. Their passwords are only in `/opt/learnguard/data/advisor-accounts` (mode 600); read it over SSH and give each person one line. `.app-accounts` and existing passwords are not touched, so later deploys and the smoke test are unaffected (`seed-users` skips existing accounts).

Then deploy. After the API has started, record the activity (contacts, follow-ups, snoozes, a dismissal, done items on 13 students of each advisor):

```bash
python3 /opt/learnguard/scripts/ops/advisor_activity.py apply
```

Expected: one line per advisor with a non-zero assigned count, then `steps_run=` 13 times the number of advisors. Running it again prints `steps_run=0`. These records look real and are counted in reports; the list of what was created is in `/opt/learnguard/data/advisor-activity-manifest.json`. Keep that file.

To remove them:

```bash
python3 /opt/learnguard/scripts/ops/advisor_activity.py remove --keep-accounts  # activity only
python3 /opt/learnguard/scripts/ops/advisor_activity.py remove                  # and deactivate the covan accounts
```

Items that somebody changed afterwards are left as they are and listed. Audit log rows stay. A full removal frees the students of the deactivated accounts for the API to assign again, up to the capacity of the remaining advisors; students with a contact recorded by a person stay where they are until an administrator moves them.

### Restore a backup

`restore-db.sh` on top of the newer schema fails part way. Restore into an empty database, with the API and ML jobs stopped:

```bash
docker stop lg-api
docker exec lg-postgres dropdb -U lgadmin --force learnguard
docker exec lg-postgres createdb -U lgadmin learnguard
/opt/learnguard/scripts/cd/restore-db.sh --file /opt/learnguard/data/backups/<file>.sql.gz
```

Everything written after the backup is lost. Then run `scripts/cd/rollback-do.sh` to start the previous release.

### Demo data (simulated records, demo stack only)

`scripts/demo/seed_demo_data.py` creates `@example.invalid` accounts (an admin, a manager and at least 30 advisors), assigns current-term students across the active advisors, and adds back-dated contacts, deferrals and assessments. It writes straight to the database, because the API cannot back-date a record. It deletes nothing, does not touch students that already have advisor records, and a second run writes nothing. The records cannot be removed with the API role, so back up the database first (`scripts/cd/backup-db.sh`).

The advisor term is `CURRENT_PRESENTATION` (2014B, the only term with advisor data; compose defaults to it). The seed creates assignments, board items and follow-ups for that term only, and skips the earlier-term results because no earlier term exists. On a demo stack, to give the students to the demo advisors and not to advisor accounts that already exist, set `AUTO_ASSIGNMENT_ENABLED=false` in `.env` before the deploy.

The accounts include an administrator that can sign in on the public site: use a long random password and keep it in a password manager.

```bash
read -rsp 'Demo account password: ' DEMO_ACCOUNT_PASSWORD && export DEMO_ACCOUNT_PASSWORD
# The artifacts volume is read-only in lg-api: leave the release file to the ML pipeline.
DEMO_SEED_CONFIRM=simulated-demo-data docker exec -i -e DEMO_SEED_CONFIRM -e DEMO_ACCOUNT_PASSWORD \
  -e MONITORING_ACTIVE_RELEASE= lg-api python - < /opt/learnguard/scripts/demo/seed_demo_data.py
unset DEMO_ACCOUNT_PASSWORD
```

Expected: `demo data: written`, the student keys chosen for SV01 to SV12 (keep them with the demo notes), the warning `2014B is not earlier than the current term; skipped`, and one `OULAD:` line with a non-zero count per presentation. A warning names a demo condition that the loaded predictions do not meet. An `OULAD: WARNING` line means `POST /outcomes/replay` cannot work: `studentInfo.csv` in `/opt/learnguard/data/oulad` is missing or does not match the predictions. Dates are relative to the seeding day, so seed on or just before the demo day.

### Feedback report (by hand)

There is no scheduler. Run it when the report should be refreshed:

```bash
/opt/learnguard/scripts/cd/feedback-report.sh
```

It signs in with `SEED_ADMIN_EMAIL` / `SEED_ADMIN_PASSWORD` from `.env` (override with `FEEDBACK_ADMIN_EMAIL` / `FEEDBACK_ADMIN_PASSWORD`), and replaces `/opt/learnguard/data/artifacts/monitoring/feedback_report.json`. A failed run keeps the previous report. The API shows the report only with a backend release that reads `MONITORING_FEEDBACK_REPORT`; the script itself needs an ML image that contains `learnguard.evaluation.feedback_report`.

## Giám sát hằng ngày

Mỗi ngày lúc 03:30 (giờ của VM, trễ ngẫu nhiên tối đa 10 phút) timer `learnguard-monitoring.timer` chạy `scripts/cd/monitoring-daily.sh` bằng user `lgops`. Script làm lần lượt năm bước và ghi đúng các file mà backend đọc (trong container `lg-api`: `/mnt/data/artifacts/...`, trên VM: `/opt/learnguard/data/artifacts/...`):

| Bước | Việc làm | File backend đọc |
| --- | --- | --- |
| `scorecards` | scorecard behavioral của champion (`behavioral_gate.py`) | `EVALUATIONS_DIR/monitoring-<ts>/` và `MONITORING_BEHAVIORAL_REPORT` (`monitoring/eval_behavioral.json`) |
| `release-cards` | `learnguard evaluate release`: scorecard data, ML và LLM của release đang chạy (không gọi LLM bên ngoài, `--judge-sample` giữ mặc định 0) | `EVALUATIONS_DIR/monitoring-<ts>-release/` |
| `drift` | `retrain_pipeline.py --mode detect-only` so với release đang chạy | `MONITORING_DRIFT_REPORT` (`monitoring/drift_report.json`) |
| `feedback` | `scripts/cd/feedback-report.sh` | `MONITORING_FEEDBACK_REPORT` (`monitoring/feedback_report.json`) |
| `model-card` | `serving_links.py` làm mới model card và serving links | `MONITORING_EVALUATION_REPORT` (`monitoring/evaluation_report.json`), `MONITORING_ACTIVE_RELEASE` (`model-releases/active_release.json`, chỉ pipeline ML ghi, script chỉ kiểm tra) |

Điều kiện của bước `release-cards`:

- Pin của package ML (`ml` trong `deploy/releases/sources.yaml`) phải là commit có lệnh `learnguard evaluate release`. `ml` đang bị đóng băng qua `FROZEN_COMPONENTS`, nên phải mở đóng băng, bump pin và build lại ảnh ML thì lệnh mới có. Trước đó log ghi `this ML image has no "learnguard evaluate release"` và bước được bỏ qua.
- Scorecard LLM đọc `llm_calls`, `briefs`, `decisions` bằng `LEARNGUARD_PG_DSN` của container `ml-worker` (role `lg_ml_writer`), dựa trên quyền đọc theo cột ở mục dưới. Nếu quyền chưa được áp dụng hoặc bảng chưa được migrate, log ghi `SKIP llm card` và chỉ có scorecard data và ML.
- Một scorecard có check `fail` vẫn được xuất bản và bước vẫn `ok`. Bước chỉ `FAILED` khi lệnh không tính được ít nhất một card (mã 1, các card còn lại vẫn được giữ) hoặc lỗi hẳn (mã 2).
- Mỗi ngày bước này tạo thêm một thư mục trong `EVALUATIONS_DIR`; chưa có cơ chế tự dọn.

Bước nào thiếu điều kiện (chưa có champion, không có dữ liệu OULAD mới, `lg-api` không chạy, một lượt ML đang giữ `/opt/learnguard/.ml.lock`) thì được bỏ qua và ghi `skipped` trong log, không tính là lỗi. Một bước lỗi không dừng các bước sau, file cũ được giữ nguyên, và script thoát với mã 1. Hai lượt chạy không bao giờ chồng nhau (mã 75 nếu lượt trước chưa xong).

### Quyền đọc của role ML cho scorecard LLM

| Bảng | Cột được `SELECT` |
| --- | --- |
| `llm_calls` | `call_id`, `brief_id`, `model`, `status`, `latency_ms`, `cost_usd` |
| `briefs` | `brief_id`, `code_module`, `code_presentation`, `student_key`, `version`, `content`, `citations`, `created_at` |
| `decisions` | `decision_id`, `brief_id`, `action` |

Không cấp ghi, không cấp bảng nào khác; ghi chú tự do của advisor (`decisions.feedback`), `user_id` và số token không đọc được. Quyền nằm trong `deploy/digitalocean/init-db.sh` (và `deploy/db/roles.sql` cho cách cài tay). Mỗi lần deploy, `deploy-do.sh` chạy bản `init-db.sh` vừa đồng bộ trước và sau `db-migrate`, nên database đã khởi tạo từ trước cũng nhận quyền mà không cần tạo lại container; chạy lại nhiều lần là an toàn. Không dùng `exec postgres bash /docker-entrypoint-initdb.d/10-init-db.sh` để áp dụng thay đổi: container đang chạy vẫn thấy file cũ cho đến khi được tạo lại.

Kiểm tra sau deploy (chỉ đọc):

```bash
sudo docker exec lg-postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT table_name, privilege_type, string_agg(column_name, $$,$$ ORDER BY column_name) FROM information_schema.column_privileges WHERE grantee = $$lg_ml_writer$$ AND table_name IN ($$llm_calls$$, $$briefs$$, $$decisions$$) GROUP BY 1, 2"'
```

Mong đợi: đúng ba dòng, `privilege_type` là `SELECT`, cột như bảng trên.

Thu hồi (có hiệu lực ngay, script giám sát sẽ ghi `SKIP llm card`):

```bash
sudo docker exec lg-postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "REVOKE SELECT ON public.llm_calls, public.briefs, public.decisions FROM lg_ml_writer"'
```

Lần deploy kế tiếp sẽ cấp lại. Muốn thu hồi lâu dài phải xóa khối `llm_read` khỏi `init-db.sh` và `roles.sql` qua PR, deploy, rồi chạy lệnh `REVOKE` trên (xóa khối không tự thu hồi quyền đã cấp).

### Cài đặt timer

Cài đặt (chạy một lần trên VM, bằng người có sudo; các file đã nằm trên VM sau lần deploy có chứa tính năng này):

```bash
sudo /opt/learnguard/scripts/oci/install-monitoring-timer.sh --dry-run
sudo /opt/learnguard/scripts/oci/install-monitoring-timer.sh
```

Mong đợi: lệnh đầu chỉ in các hành động; lệnh thứ hai tạo thư mục log `/opt/learnguard/data/artifacts/monitoring/logs` cho `lgops`, chép hai unit vào `/etc/systemd/system` và bật timer. Chạy lại lệnh là an toàn.

Kiểm tra:

```bash
systemctl list-timers learnguard-monitoring.timer
sudo -u lgops ls -l --time-style=full-iso /opt/learnguard/data/artifacts/monitoring/
sudo -u lgops ls -t /opt/learnguard/data/artifacts/monitoring/logs | head -3
journalctl -u learnguard-monitoring.service -n 40 --no-pager
```

Mong đợi: cột `NEXT` của timer là 03:30 ngày kế tiếp; sau lần chạy đầu, mtime của `drift_report.json`, `eval_behavioral.json`, `feedback_report.json` và `evaluation_report.json` là hôm nay (file nào bị bỏ qua vì chưa có dữ liệu thì giữ mtime cũ hoặc chưa tồn tại, API báo "not available"); dòng cuối của log là `summary: ok=[...] skipped=[...] failed=[...]`. Script giữ 30 log mới nhất.

Chạy tay một lần (không đợi timer; xem trước bằng `--dry-run`):

```bash
sudo -u lgops /opt/learnguard/scripts/cd/monitoring-daily.sh --dry-run
sudo systemctl start learnguard-monitoring.service
journalctl -u learnguard-monitoring.service -f
```

Lỗi thường gặp: `another monitoring run is in progress` nghĩa là lượt trước còn chạy (không phải lỗi). `step feedback: FAILED` thường do ảnh ML chưa có `learnguard.evaluation.feedback_report` hoặc mật khẩu admin trong `.env` sai; xem [Feedback report](#feedback-report-by-hand). `failed=[drift]` với `QUARANTINE_AND_SAFE_MODE` là phát hiện lỗi chất lượng dữ liệu thật, đọc `drift_report.json` trước khi làm gì khác.

Tắt hoặc rollback (không đụng tới deploy hay dữ liệu; file giám sát và log được giữ):

```bash
sudo systemctl disable --now learnguard-monitoring.timer
# gỡ hẳn unit:
sudo /opt/learnguard/scripts/oci/install-monitoring-timer.sh --uninstall
```

Mong đợi: `systemctl list-timers learnguard-monitoring.timer` không còn dòng nào. Các file `monitoring/*.json` cũ vẫn được API đọc như trước; xóa `monitoring/.state/` nếu muốn lần chạy sau tính lại từ đầu.

## Backend authentication settings

The API container runs with `APP_ENV=production` and refuses to start when `JWT_SECRET` is shorter than 32 characters or `AUTH_REQUIRED=false`. `/health` and `/metrics` need no token in backend revisions that expose both; nginx does not publish `/metrics`.

- A missing or placeholder `JWT_SECRET` is generated on the VM by `bootstrap-app.sh --phase env`. An existing value is never rotated.
- A value shorter than 32 characters stops the deploy in the `env` phase. `deploy-do.sh` repeats the check, and also rejects `AUTH_REQUIRED` other than `true`, before the backup or any container change.

To replace a short secret or rotate it, run on the VM as `lgops` (the value is generated there, so the command is safe to appear in OCI Run Command text):

```bash
openssl rand -hex 32 | /opt/learnguard/scripts/oci/set-secret.sh JWT_SECRET
```

Expected: no output, exit zero. Then rerun the deployment so the API container is recreated. All users must sign in again. If the deploy reports `AUTH_REQUIRED`, run `echo true | /opt/learnguard/scripts/oci/set-secret.sh AUTH_REQUIRED`. Verify with `curl -s -o /dev/null -w '%{http_code}\n' https://161-118-219-146.sslip.io/api/predictions`; expected: `401`. To undo a rotation, restore `JWT_SECRET` from the `.env` backup kept with the database backup through an interactive VM session, never through Run Command text.

Token lifetime is `JWT_EXPIRE_MINUTES` (platform default 480; set it in `.env` to change it).

### UI-triggered evaluation runs

`POST /evaluations/run` stays disabled. `ML_REPO_DIR` is set only for rescore, and `ML_EVAL_LEARNGUARD_BIN` points to a path that does not exist, so an evaluation run cannot start. Enable it only together with an ML pin that accepts the options of the backend, and a writable evaluations mount.

## Automatic CI/CD from upstream pushes

Upstream repositories (`ntk223/BE-MLOPS`, `ntk223/FE-MLOPS`, `ntk223/Data-ML-MLOPS`) do not grant admin access for webhooks or dispatch secrets, so `learnguard-platform` polls upstream on a 15-minute schedule via `.github/workflows/bump-sources.yml` and `scripts/ci/bump_sources.py`.

### End-to-end flow

1. **Push to BE/FE** — a commit lands on the default branch of `BE-MLOPS` or `FE-MLOPS`.
2. **Upstream CI** — upstream GitHub Actions check-runs must all complete with `success`, `skipped`, or `neutral` (at least one check run required). Pending runs are retried on the next poll; failed runs are skipped and reported.
3. **Poll (<=15 min)** — `.github/workflows/bump-sources.yml` runs every 15 minutes (or on `workflow_dispatch` / `repository_dispatch` `upstream-updated`) and updates `deploy/releases/sources.yaml` for unfrozen components whose upstream HEAD moved.
4. **Bump PR** — changes are force-pushed to the single rolling branch `release/bump-sources-auto`, creating or updating the PR titled `chore(release): bump upstream sources (auto)`.
5. **Platform CI** — PR workflows (including ARM64 image build and Trivy scan in `release-oci.yml`) run on the bump PR. If no checks appear within 5 minutes, auto-merge is skipped. If any check fails, the PR stays open with a comment listing the failing checks.
6. **Auto-merge & release trigger** — only when `AUTO_MERGE_BUMPS` is `true` (default: off, merge the PR by hand) and all PR checks pass, the workflow squash-merges the PR, deletes the rolling branch, and dispatches `release-oci.yml --ref main` with `deploy` set from `AUTO_DEPLOY_PROD` (required because merges made with `GITHUB_TOKEN` do not trigger `push` workflows). A merge by a person triggers the `push` run of `release-oci.yml`, which deploys only when `AUTO_DEPLOY_PROD` is `true`.
7. **Release build, scan & ARM64 check** — `release-oci.yml` builds and scans `linux/arm64` images, pushes immutable digests to GHCR, and queues the `deploy` job.
8. **Manual `production` approval** — deploying to OCI requires human approval of the GitHub `production` environment. **This remains the only manual gate.**
9. **Deploy, smoke & rollback** — after approval, the OCI Run Command deploys the new digests and runs smoke tests; failed migrations, health checks, or smoke checks trigger automatic rollback via `deploy-do.sh` / `rollback-do.sh`.

### Repository variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `AUTO_MERGE_BUMPS` | unset (off) | Set to `true` to auto-merge a green bump PR and dispatch `release-oci.yml`. Otherwise the workflow only opens or updates the PR. |
| `AUTO_DEPLOY_PROD` | unset (off) | Set to `true`, after configuring required reviewers on `production`, to deploy from unattended releases (push to `main`, bump dispatch). Each deploy still waits for the `production` approval. |
| `FROZEN_COMPONENTS` | `ml` | Comma-separated list of component keys in `deploy/releases/sources.yaml` excluded from automatic bumps (`ml` is frozen at `72c96cd` while OPS-12 is open). Use `none` to unfreeze all components. |

### Unfreezing `ml`

Once upstream `Data-ML-MLOPS` passes `test_drift_and_retraining` (OPS-12 resolved), unfreeze `ml` by setting `FROZEN_COMPONENTS` to `none`:

```bash
gh variable set FROZEN_COMPONENTS --body none --repo "$GH_REPO"
```

### Stopping the automation

- **Pause auto-merge only (keep bump PRs for manual review):**
  ```bash
  gh variable delete AUTO_MERGE_BUMPS --repo "$GH_REPO"
  ```
- **Stop unattended deploys (images are still built and scanned):**
  ```bash
  gh variable delete AUTO_DEPLOY_PROD --repo "$GH_REPO"
  ```
- **Freeze all components (no bump PRs opened):**
  ```bash
  gh variable set FROZEN_COMPONENTS --body api,ml,fe --repo "$GH_REPO"
  ```
- **Disable the scheduled workflow completely:**
  ```bash
  gh workflow disable bump-sources.yml --repo "$GH_REPO"
  ```
