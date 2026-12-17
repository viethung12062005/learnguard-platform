# Deploy production lần đầu (OCI) - hướng dẫn từng bước

Chủ sở hữu: nhóm nền tảng LearnGuard. Rà soát lần cuối: 2026-12-10.

Tài liệu này dành cho người sẽ bấm deploy. Mọi thứ đã được chuẩn bị nhưng CHƯA có gì được deploy, push hay chạy. Quy trình production dùng OCI (VM Ampere ARM). Workflow DigitalOcean (`cd-digitalocean-prod.yml.disabled`) cố ý để tắt, vì image build ra là `linux/arm64`, không chạy được trên Droplet amd64.

Chi tiết vận hành sâu hơn nằm ở `runbooks/deploy-oci.md`.

## 0. Trạng thái các workflow

| File | Trigger hiện tại | Ghi chú |
| --- | --- | --- |
| `.github/workflows/release-oci.yml` | `pull_request` (chỉ build + scan, không push image), `push` vào `main` và `workflow_dispatch` | Build, scan, đẩy image `:<sha>`, rồi gọi deploy. Khi `push`, chỉ deploy nếu biến `AUTO_DEPLOY_PROD=true`. Chạy tay: input `deploy` mặc định `false`. |
| `.github/workflows/cd-oci-prod.yml` | `workflow_call` (từ release) và `workflow_dispatch` | Deploy bắt buộc qua environment `production`. Dùng để redeploy hoặc rollback một release đã ghi. |
| `.github/workflows/cd-digitalocean-prod.yml.disabled` | chỉ `workflow_dispatch` (đang tắt) | Giữ `.disabled`, xem lý do ở trên. |
| `.github/workflows/cd-dev-*.yml.disabled`, `ci-build-and-scan.yml.disabled` | tắt | Dùng runner self-hosted Windows cho Azure dev; không liên quan production. |
| `.github/workflows/bump-sources.yml` | `schedule` mỗi 15 phút + `workflow_dispatch` | Mặc định chỉ mở PR. Chỉ tự merge khi `AUTO_MERGE_BUMPS=true`. |

Tất cả action đã pin theo commit SHA. Quyền mặc định là `contents: read`; job nào cần thêm quyền thì khai báo riêng.

## 1. Việc bạn cần xác nhận trước khi bắt đầu

1. Production chạy trên OCI VM (IP và host trong `runbooks/deploy-oci.md`), không phải DigitalOcean. Đúng hay sai?
2. Bản backend được pin trong `deploy/releases/sources.yaml` có chứa migration `ef5678901234` (work board). Bản đang ghi trong `deploy/releases/prod.yaml` (`a2bae92...`) là bản cũ, chưa có. Nếu pin chưa trỏ tới commit backend đã merge migration này thì deploy sẽ KHÔNG tạo bảng work board.
3. Bạn chịu trách nhiệm duyệt (approve) môi trường `production` trên GitHub.
4. Đã có bản sao lưu DB gần nhất, hoặc chấp nhận để script tự backup trước khi migrate.
5. Dữ liệu OULAD đã nằm trên VM tại `/opt/learnguard/data/oulad` (xem bước 5).

## 2. Cái gì tự động, và công tắc bật

Mặc định (chưa đặt biến nào) không có gì được deploy tự động:

- Merge vào `main` (đụng `deploy/**`, `scripts/**` hoặc `airflow/**`; trừ `deploy/releases/prod.yaml` và file `.md` trong `deploy/`): tự chạy test, build, quét Trivy, đẩy image. Phần deploy bị bỏ qua; job "Automatic deploy is off" in thông báo cách bật.
- `bump-sources.yml` (mỗi 15 phút): chỉ mở hoặc cập nhật PR nâng pin. Người review và merge.

Hai biến ở mức REPOSITORY (Settings, Secrets and variables, Actions, tab Variables; KHÔNG đặt trong environment `production`, vì điều kiện của job không đọc được biến environment):

| Biến | Khi bằng `true` |
| --- | --- |
| `AUTO_DEPLOY_PROD` | `push` vào `main` tự gọi deploy sau khi build và scan sạch. |
| `AUTO_MERGE_BUMPS` | `bump-sources.yml` tự merge PR nâng pin khi mọi check đạt, rồi gọi `release-oci.yml` (chỉ deploy nếu `AUTO_DEPLOY_PROD=true`). |

Chỉ bật `AUTO_DEPLOY_PROD` SAU KHI đã cấu hình "Required reviewers" (bước 4), nếu không deploy chạy mà không ai duyệt:

```bash
export GH_REPO=viethung12062005/learnguard-platform
gh variable set AUTO_DEPLOY_PROD --body true --repo "$GH_REPO"
```

Việc duy nhất còn làm tay cho mỗi release: mở run trong tab Actions, bấm "Review deployments", chọn `production`, Approve (một lần bấm). Cài timer giám sát, kiểm tra và ghi `prod.yaml` (mở PR) đi kèm, không cần duyệt thêm. Run đang chờ duyệt giữ hàng đợi release: release mới hơn phải đợi cho tới khi bạn Approve hoặc Reject.

Tắt lại: `gh variable delete AUTO_DEPLOY_PROD --repo "$GH_REPO"` và `gh variable delete AUTO_MERGE_BUMPS --repo "$GH_REPO"`. Chạy tay `workflow_dispatch` không phụ thuộc hai biến này.

## 3. Secrets và variables (chỉ liệt kê TÊN)

Đặt trong GitHub: Settings, Environments, `production` (không đặt ở mức repository).

Secrets của environment `production`:

- `OCI_CI_USER_OCID`
- `OCI_CI_FINGERPRINT`
- `OCI_TENANCY_OCID`
- `OCI_CI_PRIVATE_KEY`

Variables của environment `production`:

- `OCI_REGION`
- `OCI_HOST` (địa chỉ IPv4 của VM; workflow đổi thành `a-b-c-d.sslip.io`)
- `OCI_INSTANCE_ID`

Không cần secret nào cho GHCR: workflow dùng `GITHUB_TOKEN`. Ba package `learnguard-api`, `learnguard-ml`, `learnguard-fe` phải để Public sau lần push image đầu tiên (VM kéo image không cần đăng nhập).

Lệnh đặt giá trị nằm trong `runbooks/deploy-oci.md`, mục "One-time setup". Không dán giá trị thật vào chat hoặc commit.

Kiểm tra (chỉ hiện tên):

```bash
gh secret list --env production --repo "$GH_REPO"
gh variable list --env production --repo "$GH_REPO"
```

Trên VM (không đặt qua GitHub), do script bootstrap tự sinh hoặc bạn đặt bằng `scripts/oci/set-secret.sh`:

- `JWT_SECRET` (tự sinh, tối thiểu 32 ký tự), `POSTGRES_ADMIN_PASSWORD`, `LG_API_PASSWORD`, `LG_ML_WRITER_PASSWORD`, `GRAFANA_ADMIN_PASSWORD`
- `LLM_API_KEY` (đặt tay qua phiên SSH/Bastion, không qua Run Command)
- `SEED_ADMIN_PASSWORD`, `SEED_ADVISOR_PASSWORD` (tự sinh, lưu trong `.app-accounts`)

## 4. Bật phê duyệt thủ công cho môi trường `production`

Workflow đã khai báo `environment: production`, nhưng người duyệt phải được cấu hình trên GitHub (không đặt được trong file). Vào Settings, Environments, `production`, bật "Required reviewers" và chọn ít nhất một người (khuyến nghị bật "Prevent self-review" nếu có từ 2 người), và giới hạn "Deployment branches" là `main`.

Nếu thiếu bước này, deploy sẽ chạy mà không cần ai duyệt.

## 5. Chuẩn bị dữ liệu và biến môi trường ứng dụng

- `OULAD_DATA_DIR`: compose production đã đặt `OULAD_DATA_DIR=/mnt/data/oulad` cho API, ánh xạ từ `/opt/learnguard/data/oulad` trên VM (chỉ đọc). Tải bộ CSV OULAD lên đó bằng `scripts/oci/upload-oulad.sh` (đọc script để biết tham số). Thiếu `studentInfo.csv` thì các endpoint activity trả 503 `oulad_data_not_configured` và `POST /outcomes/replay` không chạy được.
- `DEMO_CLOCK`: phải TẮT trên production. Đồng hồ demo cho phép admin tua ngày của work board. Compose production đã ghim cứng `DEMO_CLOCK: "false"` cho container API và không đọc từ `.env`. Không thêm `DEMO_CLOCK=true` vào bất kỳ đâu trên VM production.
- `AUTH_REQUIRED` phải là `true` và `JWT_SECRET` tối thiểu 32 ký tự; `deploy-do.sh` kiểm tra trước khi đụng vào container.

## 6. Thứ tự deploy

1. Hoàn tất bước 1 đến 5.
2. Đảm bảo `deploy/releases/sources.yaml` trên `main` trỏ tới commit BE/FE/ML mong muốn (BE phải chứa migration `ef5678901234`).
3. Chạy thử không cần cloud (kiểm tra build, scan, không deploy): mở PR sửa `sources.yaml`, workflow `release-oci.yml` tự chạy build và quét Trivy trên PR, không push image.
4. Merge PR vào `main`.
5. Chạy thử xác thực (không deploy thật) cho workflow CD:

```bash
gh workflow run cd-oci-prod.yml --ref main -f dry_run=true --repo "$GH_REPO"
```

   Kết quả mong đợi: log có dòng `Verified against release run <id>`. Lệnh này chỉ hợp lệ khi `prod.yaml` đã ghi một release thật; lần đầu có thể bị từ chối, bình thường.
6. Release và deploy thật (cần bạn duyệt trên GitHub):

```bash
gh workflow run release-oci.yml --ref main -f deploy=true --repo "$GH_REPO"
```

7. Vào tab Actions, mở run vừa tạo, bấm "Review deployments", chọn `production`, rồi Approve. Chỉ duyệt khi bạn đã xem digest image khớp mong đợi.
8. Sau khi deploy thành công, workflow mở một PR "chore(release): record production release ..." cập nhật `deploy/releases/prod.yaml`. Review và merge PR đó.

Khi chắc chắn, bật tự động hóa theo bước 2. Deploy vẫn luôn cần bạn duyệt environment `production`.

## 7. Migration DB cho work board (`ef5678901234`)

Migration tạo các bảng `work_item`, `work_item_event`, `work_board_state`, `demo_clock` và cấp quyền cho role ứng dụng giống `advisor_assignments`. Nó chạy tự động: `deploy-do.sh` chạy `alembic upgrade head` qua service `db-migrate`, sau khi backup DB và trước khi cập nhật container `api`. Migration lỗi thì script tự rollback image.

Chuỗi revision cần có đủ trong image API: `ab1234567890`, `bc2345678901`, `cd3456789012`, `de4567890123`, rồi `ef5678901234`.

Kiểm tra sau deploy (chạy trên VM với user `lgops`):

```bash
docker exec lg-postgres psql -U lgadmin -d learnguard -c "select version_num from alembic_version"
docker exec lg-postgres psql -U lgadmin -d learnguard -c "\dt work_*"
```

Kết quả mong đợi: `ef5678901234` hoặc revision mới hơn, và 3 bảng `work_*` (cộng bảng `demo_clock`).

## 8. Kiểm tra sau deploy

```bash
curl -fsS https://<a-b-c-d>.sslip.io/healthz
curl -s -o /dev/null -w '%{http_code}\n' https://<a-b-c-d>.sslip.io/api/predictions
```

Mong đợi: `ok` (HTTP 200) và `401` (API bắt buộc đăng nhập). Trên VM: log ở `/var/log/learnguard/deploy-<sha>.log`, trạng thái ở `/var/lib/learnguard/last-deploy.json`, và `docker ps` cho thấy `lg-api`, `lg-frontend`, `lg-postgres` đều `healthy`.

Kiểm tra `DEMO_CLOCK` đang tắt:

```bash
docker exec lg-api printenv DEMO_CLOCK
```

Mong đợi: `false`. Sau đó đăng nhập tài khoản admin và mở work board để chắc chắn không có điều khiển tua ngày.

Lấy mật khẩu tài khoản ban đầu một lần qua SSH hoặc Bastion (không dán vào chat hay issue): `sudo -u lgops cat /opt/learnguard/deploy/digitalocean/.app-accounts`.

## 9. Rollback

Rollback image tự động nếu migration, healthcheck hoặc smoke test lỗi. Rollback thủ công về release trước đó đã ghi trong `prod.yaml`:

```bash
gh workflow run cd-oci-prod.yml --ref main -f manifest_commit=<40-hex commit cũ> -f dry_run=true --repo "$GH_REPO"
```

Chạy lại không có `dry_run` rồi duyệt `production` để deploy thật.

Rollback image KHÔNG hoàn tác schema. Nếu cần bỏ work board, bạn phải quyết định riêng (mất dữ liệu bảng `work_*`):

- Khôi phục từ backup do `scripts/cd/backup-db.sh` tạo trước deploy (dùng `scripts/cd/restore-db.sh`), hoặc
- Chạy `alembic downgrade de4567890123` trong service `db-migrate`.

Không chạy hai cách này khi chưa có backup mới nhất.

Dừng khẩn cấp deploy đang chạy: hủy run trên tab Actions. Tắt deploy tự động: `gh variable delete AUTO_DEPLOY_PROD --repo "$GH_REPO"`.

## 10. Timer giám sát hằng ngày (do pipeline cài đặt)

Từ nay `cd-oci-prod.yml` tự cài và kiểm tra timer `learnguard-monitoring.timer`, không cần làm tay. Bước này chạy SAU KHI deploy, smoke test và kiểm tra `https://<host>/healthz` đã thành công, bằng cùng đường OCI Run Command (không SSH). Nó chạy `scripts/oci/verify-monitoring-timer.sh --install`, script này gọi `scripts/oci/install-monitoring-timer.sh` (idempotent) rồi kiểm tra: file `monitoring-daily.sh` và hai unit có trên VM, unit trong `/etc/systemd/system` giống bản vừa deploy, timer `enabled`, `active` và có thời điểm kích hoạt kế tiếp. Bản thân deploy đã rsync `scripts/` và `deploy/` (gồm `deploy/oci/systemd/`) vào `/opt/learnguard`, nên không cần danh sách file riêng.

Nếu bước này lỗi: run báo đỏ ở job riêng "Monitoring timer check" (không cần duyệt thêm), kèm dòng `Monitoring timer: NOT verified (...)` trong Summary của job deploy. Job deploy vẫn xanh, ứng dụng KHÔNG bị rollback, và job `record` của `release-oci.yml` vẫn mở PR ghi `prod.yaml`. Sửa nguyên nhân rồi redeploy release đó bằng `cd-oci-prod.yml`.

Input mới `install_monitoring` (boolean, mặc định `true`) có ở `workflow_dispatch` và `workflow_call` của `cd-oci-prod.yml`. Bỏ qua bước này khi chạy tay:

```bash
gh workflow run cd-oci-prod.yml --ref main -f install_monitoring=false --repo "$GH_REPO"
```

Sau lần deploy đầu tiên, kiểm tra trên VM (user `lgops`):

```bash
systemctl list-timers learnguard-monitoring.timer --no-pager
systemctl is-enabled learnguard-monitoring.timer && systemctl is-active learnguard-monitoring.timer
ls -l --time-style=full-iso /etc/systemd/system/learnguard-monitoring.* /opt/learnguard/scripts/cd/monitoring-daily.sh
journalctl -u learnguard-monitoring.service -n 30 --no-pager
```

Mong đợi: cột NEXT có giờ cụ thể, `enabled` và `active`, mtime của unit khớp thời điểm deploy. Sau lần chạy đầu tiên của timer, đăng nhập bằng tài khoản admin và mở `/monitoring/alerts` để xem cảnh báo mới nhất.

Cách tắt: dùng `install_monitoring=false` để pipeline không đụng vào timer. Để gỡ timer đã cài: `sudo systemctl disable --now learnguard-monitoring.timer` (đặt lại bằng lần deploy sau, trừ khi bỏ qua bước này).

Workflow `monitoring-health.yml` chạy mỗi tuần (thứ Hai) và chỉ đọc: gọi `<PROD_BASE_URL>/healthz` và, nếu `/monitoring/status` trả được mà không cần đăng nhập, kiểm tra báo cáo không cũ quá 36 giờ. Đặt biến repository `PROD_BASE_URL` (ví dụ `https://<a-b-c-d>.sslip.io`) để bật; chưa đặt thì workflow chỉ in thông báo và bỏ qua. Workflow chỉ có quyền `contents: read` và không dùng secret.

Nội dung script hằng ngày và cách chạy tay: mục "Giám sát hằng ngày" trong `runbooks/deploy-oci.md`. Cài tay (nếu không dùng pipeline) và chạy thử một lần trên VM:

```bash
sudo /opt/learnguard/scripts/oci/install-monitoring-timer.sh --dry-run
sudo /opt/learnguard/scripts/oci/install-monitoring-timer.sh
sudo systemctl start learnguard-monitoring.service
```

Mong đợi: sau vài phút, mtime các file trong `/opt/learnguard/data/artifacts/monitoring/` đổi sang hôm nay (bước thiếu dữ liệu được bỏ qua trong log). Tắt: `sudo systemctl disable --now learnguard-monitoring.timer`.

## 11. Danh sách bạn phải xác nhận trước khi bấm Approve

- [ ] Environment `production` có Required reviewers và giới hạn branch `main`.
- [ ] Secrets/variables ở bước 3 đã có đủ (xem bằng `gh secret list`/`gh variable list`).
- [ ] Ba package GHCR đã Public và truy cập ẩn danh được các digest.
- [ ] Pin BE trong `sources.yaml` chứa migration `ef5678901234`.
- [ ] Dữ liệu OULAD đã có tại `/opt/learnguard/data/oulad`.
- [ ] `DEMO_CLOCK` không bị đặt trên VM; sau deploy `printenv DEMO_CLOCK` trong `lg-api` ra `false`.
- [ ] Đã có backup DB gần nhất và biết nơi lưu.
- [ ] `bump-sources.yml` đang tạm dừng (bước 2) hoặc bạn chấp nhận nó tự mở release chờ duyệt.
