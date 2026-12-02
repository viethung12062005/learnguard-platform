# Vận hành thường trực (Always-On) toàn bộ Stack MLOps + Demo trên OCI

Tài liệu này mô tả mô hình **chạy thường trực 24/7** cho toàn bộ stack MLOps (`MLflow`, `Prometheus`, `Alertmanager`, `Grafana`, `ml-exporter`, `node-exporter`, `cadvisor`) và stack Demo Data Engineering (`Kafka`, `Kafka UI`, `stream-producer`, `stream-consumer`, `Airflow 3.4.0`, `mlflow-demo-registry`, `docker-socket-proxy`) trên máy ảo OCI Ampere A1 (4 OCPU, 24 GiB RAM, tổng giới hạn block storage ≤ 190 GiB trong `infra/oci/variables.tf`).

Tài liệu liên quan: [VIDEO-RUNBOOK.md](VIDEO-RUNBOOK.md), [DEMO-GUIDE.md](DEMO-GUIDE.md), [ARCHITECTURE.md](ARCHITECTURE.md), [COVERAGE.md](COVERAGE.md), [runbook OCI](../../runbooks/deploy-oci.md).

---

## 1. Mô hình Always-On (hai cờ bền vững trong `.env`)

Thay vì bật/tắt thủ công trước mỗi buổi trình diễn (`demo.sh up` / `demo.sh down`), trạng thái thường trực được kiểm soát bằng hai cờ lưu vĩnh viễn trong `/opt/learnguard/deploy/digitalocean/.env`:

- `ENABLE_MLOPS=true`: giữ 7 dịch vụ MLOps luôn chạy và bật xác thực Basic Auth trên Nginx.
- `ENABLE_DEMO=true`: giữ toàn bộ profile `demo` (Kafka + Airflow + stream workers) luôn chạy, đồng thời kích hoạt lịch xoay vòng mô phỏng tự động mỗi 6 giờ trên **bản sao demo cô lập**.

Khi cả hai cờ đều là `true`:
- Mọi đợt phát hành qua `scripts/oci/run-deploy.sh` -> `scripts/oci/bootstrap-app.sh --phase env` -> `scripts/cd/deploy-do.sh` -> `bootstrap-app.sh --phase tls` đều **tự động giữ nguyên và kiểm tra sức khỏe (health gate)** cả core, MLOps và demo (không bao giờ xóa container demo bằng `--remove-orphans`).
- Khi `scripts/cd/rollback-do.sh` chạy để khôi phục `api`/`frontend`, các overlay MLOps và demo vẫn được giữ nguyên (khởi động lại dạng best-effort sau khi core khỏe mạnh, không làm hỏng rollback production).
- `scripts/oci/demo.sh up` đóng vai trò lệnh idempotent **"đảm bảo đang chạy"**; `scripts/oci/demo.sh down` chỉ dùng cho **bảo trì** (lần deploy kế tiếp sẽ tự bật lại nếu `ENABLE_DEMO=true`).

---

## 2. Quy trình bật lần đầu trên OCI VM

1. **Mở phiên OCI Bastion SSH** tới user `lgops` trên VM (không mở cổng 22 ra Internet công khai).
2. **Bật duy nhất hai cờ `ENABLE_MLOPS` và `ENABLE_DEMO` trong `.env`** bằng lệnh một dòng an toàn (giữ nguyên quyền `0600` và không đụng tới bất kỳ secret nào khác):
   ```bash
   bash -lc 'source /opt/learnguard/scripts/oci/bootstrap-app.sh && set_kv ENABLE_MLOPS true /opt/learnguard/deploy/digitalocean/.env && set_kv ENABLE_DEMO true /opt/learnguard/deploy/digitalocean/.env'
   ```
3. **Chạy workflow triển khai chuẩn:** trên GitHub Actions, mở **Deploy production to OCI** (`.github/workflows/cd-oci-prod.yml`) -> **Run workflow** trên nhánh `main` (để trống các ô input để dùng đúng digest trong `deploy/releases/prod.yaml` và commit mới nhất trên `main`).
4. **Những gì diễn ra tự động trong đợt deploy:**
   - `run-deploy.sh` đồng bộ `deploy/`, `scripts/` và `airflow/` vào `/opt/learnguard/`.
   - `bootstrap-app.sh --phase env` tự động sinh mọi secret còn thiếu (`GRAFANA_ADMIN_PASSWORD`, `MLOPS_BASIC_AUTH`, `AIRFLOW_FERNET_KEY`, `AIRFLOW_ADMIN_PASSWORD`, `AIRFLOW_SECRET_KEY`, `AIRFLOW_JWT_SECRET`, `AIRFLOW_DB_PASSWORD`, `LG_DEMO_ML_WRITER_PASSWORD`), lưu vào `.mlops-credentials` (`0600`) và `.env` (`0600`), không xoay secret cũ và không in ra log.
   - `deploy-do.sh` nâng cấp core app, chạy smoke test 18 bước, cập nhật `last_good_release.env`, rồi bật và chờ healthcheck của 7 container MLOps và 9 container Demo.
   - `bootstrap-app.sh --phase tls` giữ nguyên TLS cùng đầy đủ overlay MLOps + Demo.
5. **Xác minh sau deploy** (trong phiên Bastion SSH):
   ```bash
   /opt/learnguard/scripts/oci/demo.sh doctor
   ```

---

## 3. Đọc thông tin đăng nhập an toàn (không lộ lên màn hình)

Mọi mật khẩu tự sinh được lưu trong hai tệp quyền `0600` thuộc user `lgops`:
- `/opt/learnguard/deploy/digitalocean/.mlops-credentials`: chứa `MLOPS_BASIC_AUTH_PASSWORD` (user Basic Auth là `mlops`), `GRAFANA_ADMIN_PASSWORD` (user `admin`), `AIRFLOW_ADMIN_PASSWORD` (user `admin`) và các khóa nội bộ Airflow/demo.
- `/opt/learnguard/deploy/digitalocean/.app-accounts`: chứa tài khoản `advisor@learnguard.vn` và `admin@learnguard.vn`.

**Cách đọc an toàn:** mở một cửa sổ terminal **ngoài vùng quay/chia sẻ màn hình**, chỉ lấy đúng dòng cần đăng nhập rồi dán vào trình quản lý mật khẩu của trình duyệt:
```bash
grep -E '^(MLOPS_BASIC_AUTH_PASSWORD|GRAFANA_ADMIN_PASSWORD|AIRFLOW_ADMIN_PASSWORD)=' /opt/learnguard/deploy/digitalocean/.mlops-credentials
```
Tuyệt đối không `cat .env` và không chạy lệnh đọc mật khẩu trong terminal dùng để quay video.

---

## 4. Các giao diện quản trị & ý nghĩa

| Giao diện | Đường dẫn HTTPS | Xác thực | Hiển thị gì |
| --- | --- | --- | --- |
| **Grafana** | `https://<host>/grafana/` | Basic Auth (`mlops`) + Grafana (`admin`) | Dashboard drift PSI, hiệu năng mô hình, tài nguyên VM/container (cAdvisor, node-exporter) và trạng thái cảnh báo. |
| **MLflow** | `https://<host>/mlflow/` | Basic Auth (`mlops`) | Lịch sử thí nghiệm `learnguard-early-warning` (production) và `learnguard-demo` (demo), metric AUC/F1 và artifact đánh giá. |
| **Airflow 3.4.0** | `https://<host>/airflow/` | Basic Auth (`mlops`) + Airflow (`admin`) | Graph và lịch sử chạy của `learnguard_demo_scheduler`, `learnguard_drift_retrain` và `learnguard_weekly_batch` (paused). |
| **Kafka UI** | `https://<host>/kafka/` | Basic Auth (`mlops`) | Chế độ chỉ đọc (`KAFKA_CLUSTERS_0_READONLY=true`) cho 4 topic `lg.vle.events`, `lg.registrations`, `lg.pipeline.events`, `lg.vle.events.dlq`. |

---

## 5. Kiểm tra tổng thể bằng `demo.sh doctor`

Chạy `/opt/learnguard/scripts/oci/demo.sh doctor` (chỉ đọc, không sửa trạng thái hệ thống; thoát mã khác `0` nếu bất kỳ hạng mục **BẮT BUỘC** nào lỗi):

1. **BẮT BUỘC — Cờ bền vững:** `ENABLE_MLOPS=true` và `ENABLE_DEMO=true`.
2. **BẮT BUỘC — Tên khóa `.env`:** đủ 13 khóa bắt buộc hiện diện và không còn `REPLACE_WITH_*` (chỉ in tên khóa nếu thiếu, không bao giờ in giá trị).
3. **BẮT BUỘC — RAM & ổ đĩa trống:** `MemAvailable >= 2 GiB` (khi stack đã chạy) và đĩa tại `LG_DATA_ROOT` còn `>= 10 GiB`.
4. **BẮT BUỘC — Container khỏe mạnh:** toàn bộ 19 container (3 core + 7 MLOps + 9 demo) ở trạng thái `running/healthy` hoặc `running`.
5. **BẮT BUỘC — Bảo vệ Basic Auth:** cả 4 route `/grafana/`, `/mlflow/`, `/airflow/`, `/kafka/` trả HTTP `401` khi không có thông tin đăng nhập.
6. **BẮT BUỘC — Prometheus & Alertmanager:** Prometheus nạp `> 0` rule group qua `/api/v1/rules` và Alertmanager trả OK ở `/-/ready`.
7. **THÔNG TIN — Lịch demo tự động:** trạng thái Airflow Variable `demo_schedule_enabled` và thời điểm/kịch bản của lần chạy định kỳ gần nhất (`artifacts-demo/demo-schedule/state.json`).
8. **BẮT BUỘC — Active champion:** đọc được `artifacts/model-releases/active_release.json` (và kiểm tra `artifacts-demo/model-releases/active_release.json`).
9. **CẢNH BÁO — Khóa LLM:** báo `LLM_API_KEY: set=yes` hoặc `set=no` (không bao giờ in giá trị khóa).

---

## 6. Lịch chạy tự động (Unattended) & phân tách Production / Demo

### 6.1. Chu kỳ xoay vòng 6 giờ (`learnguard_demo_scheduler`)
- DAG `learnguard_demo_scheduler` (`airflow/dags/learnguard_demo_scheduler.py`, `lg_demo_schedule.py`) mặc định chạy theo cron `0 */6 * * *` (tùy chỉnh qua `LG_DEMO_SCHEDULE_CRON`).
- Mỗi lượt chạy sẽ:
  1. Kiểm tra công tắc Airflow Variable `demo_schedule_enabled` (mặc định `true`; nếu `false` sẽ dừng nhẹ nhàng bằng `ShortCircuitOperator`).
  2. Xoay vòng tuần tự qua đúng 5 kịch bản: `baseline_no_drift` -> `gradual_covariate_drift` -> `new_semester_cohort` -> `corrupted_feed_quarantine` -> `rejected_challenger_guard`, lưu con trỏ vào `artifacts-demo/demo-schedule/state.json`.
  3. Kích hoạt `learnguard_drift_retrain` với `sim_run_id` dạng `sched-<YYYYMMDDTHHMMSS>-<idx>` và `conf` tương ứng (`force_retrain=true` cho `rejected_challenger_guard`).
  4. Ghi yêu cầu phát lại vào `/mnt/data/lake/requests/<sim_run_id>.json` để `lg-stream-producer` (`deploy/streaming/watch_requests.py`) phát 4 tuần dữ liệu qua Kafka — dùng đúng `producer.py` như `demo.sh scenario`.
  5. Dọn dẹp các lượt chạy demo cũ (`LG_DEMO_KEEP_RUNS=20`) và log task Airflow quá hạn (`LG_AIRFLOW_LOG_RETENTION_DAYS=14`).
- **Cô lập tuyệt đối:** mọi dữ liệu đầu ra đi vào `artifacts-demo/`, database `learnguard_demo` (role `lg_demo_ml_writer`), MLflow experiment `learnguard-demo` và `mlflow-demo-registry`. Không bao giờ ghi vào `artifacts/`, database `learnguard` hay champion production.

### 6.2. Ai chạy phần nào & vì sao không chồng lấn

| Luồng | Bộ lập lịch | Phạm vi dữ liệu | Trạng thái mặc định |
| --- | --- | --- | --- |
| **Production ML batch** | systemd `learnguard-ml-batch.timer` (thứ Hai 06:30 UTC, `infra/oci/cloud-init.yaml`) | `oulad/`, `artifacts/`, DB `learnguard`, MLflow `learnguard-early-warning` | **Bật** |
| **Airflow production DAG** | `learnguard_weekly_batch` | `oulad/`, `artifacts/`, DB `learnguard` | **Luôn Paused** (`airflow/config/init.sh` ép pause mỗi lần init) |
| **Demo xoay vòng 6 giờ** | Airflow `learnguard_demo_scheduler` -> `learnguard_drift_retrain` | `oulad_sim/`, `artifacts-demo/`, DB `learnguard_demo`, MLflow `learnguard-demo` | **Bật** (`demo_schedule_enabled=true`) |

Cả production (`scripts/oci/run-ml.sh`) lẫn Airflow worker (`airflow/config/run_worker.py`) đều dùng chung khóa tệp `/opt/learnguard/.ml.lock` (`flock` non-blocking, trả mã 75 nếu bận), đồng thời các task `DockerOperator` trong Airflow bị giới hạn trong pool `lg_ml_worker` (1 slot). Nhờ đó **không bao giờ có 2 container ML 8 GiB chạy đồng thời**.

---

## 7. Ngân sách RAM & Ổ đĩa (Resource Safety)

### 7.1. Bảng ngân sách RAM (từ `mem_limit` trong 4 file Compose)

| Nhóm | Dịch vụ | File Compose | `mem_limit` | `restart` |
| --- | --- | --- | ---: | --- |
| **Core** | `postgres` (`lg-postgres`) | `docker-compose.prod.yml` | 1536 MiB | `unless-stopped` |
| **Core** | `api` (`lg-api`) | `docker-compose.prod.yml` | 1024 MiB | `unless-stopped` |
| **Core** | `frontend` (`lg-frontend`) | `docker-compose.prod.yml` | 256 MiB | `unless-stopped` |
| *Tổng Core* | *3 container* | | **2816 MiB (2,75 GiB)** | |
| **MLOps** | `mlflow` (`lg-mlflow`) | `docker-compose.mlops.yml` | 768 MiB | `unless-stopped` |
| **MLOps** | `prometheus` (`lg-prometheus`) | `docker-compose.mlops.yml` | 512 MiB | `unless-stopped` |
| **MLOps** | `grafana` (`lg-grafana`) | `docker-compose.mlops.yml` | 384 MiB | `unless-stopped` |
| **MLOps** | `cadvisor` (`lg-cadvisor`) | `docker-compose.prod.yml` | 256 MiB | `unless-stopped` |
| **MLOps** | `node-exporter` (`lg-node-exporter`) | `docker-compose.prod.yml` | 128 MiB | `unless-stopped` |
| **MLOps** | `ml-exporter` (`lg-ml-exporter`) | `docker-compose.mlops.yml` | 64 MiB | `unless-stopped` |
| **MLOps** | `alertmanager` (`lg-alertmanager`) | `docker-compose.mlops.yml` | 64 MiB | `unless-stopped` |
| *Tổng MLOps* | *7 container* | | **2176 MiB (2,13 GiB)** | |
| **Demo Stream** | `kafka` (`lg-kafka`, heap `-Xmx768m`) | `docker-compose.demo-stream.yml` | 1280 MiB | `unless-stopped` |
| **Demo Stream** | `kafka-ui` (`lg-kafka-ui`, heap `-Xmx256m`) | `docker-compose.demo-stream.yml` | 512 MiB | `unless-stopped` |
| **Demo Stream** | `stream-producer` (`lg-stream-producer`) | `docker-compose.demo-stream.yml` | 320 MiB | `unless-stopped` |
| **Demo Stream** | `stream-consumer` (`lg-stream-consumer`) | `docker-compose.demo-stream.yml` | 192 MiB | `unless-stopped` |
| *Tổng Demo Stream* | *4 container thường trực* | | **2304 MiB (2,25 GiB)** | |
| **Demo Airflow** | `airflow-scheduler` (`lg-airflow-scheduler`) | `docker-compose.demo-airflow.yml` | 2048 MiB | `unless-stopped` |
| **Demo Airflow** | `airflow-apiserver` (`lg-airflow-apiserver`) | `docker-compose.demo-airflow.yml` | 1024 MiB | `unless-stopped` |
| **Demo Airflow** | `airflow-dag-processor` (`lg-airflow-dag-processor`) | `docker-compose.demo-airflow.yml` | 768 MiB | `unless-stopped` |
| **Demo Airflow** | `mlflow-demo-registry` | `docker-compose.demo-airflow.yml` | 512 MiB | `unless-stopped` |
| **Demo Airflow** | `airflow-db` (`lg-airflow-db`) | `docker-compose.demo-airflow.yml` | 256 MiB | `unless-stopped` |
| **Demo Airflow** | `docker-socket-proxy` (`lg-docker-socket-proxy`) | `docker-compose.demo-airflow.yml` | 64 MiB | `unless-stopped` |
| *Tổng Demo Airflow* | *6 container thường trực* | | **4672 MiB (4,56 GiB)** | |
| **Tổng trạng thái tĩnh** | **20 container thường trực** | | **11 968 MiB (11,69 GiB)** | |
| **ML Worker nhất thời** | `ml-worker` / `DockerOperator` (tối đa 1) | `prod.yml` / `lg_dag.py` | **8192 MiB (8,00 GiB)** | `no` (tự xóa) |
| **Tổng đỉnh lý thuyết** | Tĩnh + 1 ML worker | | **20 160 MiB (19,69 GiB)** | / 24 GiB RAM (+ 2 GiB swap) |

*(Ghi chú: `ollama` 3072 MiB thuộc profile `llm-fallback`, không bật trên OCI. Các container init một lần `db-migrate`, `seed-users`, `kafka-init`, `stream-storage-init`, `airflow-init` dùng `restart: "no"`.)*

### 7.2. Giới hạn lưu trữ & dọn dẹp đĩa (không để đầy ổ 190 GiB)

| Thành phần | Cơ chế giới hạn đã cấu hình | Nguồn trong mã |
| --- | --- | --- |
| **Kafka** | Broker `24h`, tối đa `512 MiB`/partition (`KAFKA_LOG_RETENTION_BYTES=536870912`), segment `32 MiB`, roll `1h`; topic `lg.vle.events`/`lg.registrations`/`lg.vle.events.dlq` `24h`, `lg.pipeline.events` `7d`. | `deploy/digitalocean/docker-compose.demo-stream.yml`, `deploy/streaming/topics.sh` |
| **Prometheus** | `--storage.tsdb.retention.time=30d` **và** `--storage.tsdb.retention.size=5GB`. | `deploy/digitalocean/docker-compose.mlops.yml` |
| **Lượt chạy demo & log Airflow** | Task `cleanup_old_runs` sau mỗi chu kỳ 6 giờ: giữ tối đa `20` lượt gần nhất (`LG_DEMO_KEEP_RUNS`) trong `lake/`, `oulad_sim/`, `artifacts-demo/{data-quality,demo-notifications}` và xóa log `/opt/airflow/logs` cũ hơn `14` ngày (`LG_AIRFLOW_LOG_RETENTION_DAYS`). | `airflow/dags/lg_demo_schedule.py` |
| **Log container Docker** | `json-file` với `max-size: "10m"`, `max-file: "5"` (tối đa 50 MiB/container) ở cả `/etc/docker/daemon.json` và từng file Compose. | `scripts/oci/provision-vm.sh`, `infra/oci/cloud-init.yaml`, `deploy/digitalocean/docker-compose.*.yml` |
| **Log deploy & Docker image cũ** | `run-deploy.sh` xóa `deploy-*.log` > 30 ngày và `docker image prune -af --filter until=720h`. | `scripts/oci/run-deploy.sh` |

---

## 8. Bảo mật cho các UI luôn mở

- **Basic Auth & mật khẩu mạnh:** cả 4 route `/grafana/`, `/mlflow/`, `/airflow/`, `/kafka/` yêu cầu Basic Auth (`/etc/nginx/mlops.htpasswd`, SHA-512 crypt từ mật khẩu 48 ký tự hex tự sinh). Grafana và Airflow có thêm lớp đăng nhập tài khoản `admin` riêng.
- **Giới hạn tần suất (Rate Limiting):** `deploy/docker/nginx.fe.tls.conf` định nghĩa vùng `mlops_ui_limit` (`30r/s`, `burst=120`, `nodelay`, trả HTTP `429`) áp dụng cho cả 4 route UI nhằm chống brute-force và spam request.
- **Rủi ro trung thực về `docker-socket-proxy`:** `tecnativa/docker-socket-proxy:0.3.0` bật `CONTAINERS=1` và `POST=1` để Airflow khởi chạy `DockerOperator`. Proxy này chỉ lọc theo phương thức HTTP và đường dẫn URL, **không lọc nội dung request body** (nên nếu tiến trình bên trong `lg-airflow-scheduler` bị chiếm quyền, kẻ tấn công có thể gọi API tạo container đặc quyền hoặc mount thư mục host). Để giảm thiểu rủi ro:
  1. `docker-socket-proxy` chỉ nằm trên mạng nội bộ `lg_airflow_socket_net` (`internal: true`) mà duy nhất `lg-airflow-scheduler` truy cập được.
  2. Endpoint thực thi nội bộ `/airflow/execution/` bị Nginx chặn trả `404`.
  3. Toàn bộ UI đứng sau HTTPS, Basic Auth, mật khẩu Airflow riêng và Nginx `limit_req`.
- **Công tắc IP Allow-List tùy chọn (mặc định TẮT):** nếu muốn chỉ cho phép IP trường/nhà truy cập 4 UI quản trị:
  1. Thêm `MLOPS_ALLOW_CIDRS=203.0.113.10/32,198.51.100.0/24` vào `/opt/learnguard/deploy/digitalocean/.env`.
  2. Chạy `bootstrap-app.sh --phase env --host <host>` để sinh tệp `/opt/learnguard/deploy/digitalocean/.mlops-allowlist.conf`.
  3. Mount tệp đó vào `/etc/nginx/mlops-allowlist.conf:ro` trong container `frontend` (Nginx tự nạp qua `include /etc/nginx/mlops-allowlist.conf*;` kết hợp `satisfy all` với Basic Auth) rồi reload Nginx. Xóa `MLOPS_ALLOW_CIDRS` và chạy lại `--phase env` để tắt.

---

## 9. Bảo trì, Reboot & Hạ tải (Rollback)

- **Tạm dừng / bật lại lịch demo 6 giờ (không tắt container):**
  ```bash
  docker exec lg-airflow-scheduler airflow variables set demo_schedule_enabled false   # tạm dừng
  docker exec lg-airflow-scheduler airflow variables set demo_schedule_enabled true    # bật lại
  ```
- **Dừng tạm bảo trì & bật lại:**
  ```bash
  /opt/learnguard/scripts/oci/demo.sh down   # chỉ dùng khi bảo trì
  /opt/learnguard/scripts/oci/demo.sh up     # idempotent: đảm bảo mọi dịch vụ đang chạy
  ```
- **Hành vi khi VM khởi động lại (Reboot):** `docker.service` được bật cùng hệ thống (`systemctl enable --now docker` trong `scripts/oci/provision-vm.sh:52` và `infra/oci/cloud-init.yaml:160`), và toàn bộ 20 container thường trực đều cấu hình `restart: unless-stopped`. Sau khi reboot, Docker tự khởi động lại cả core, MLOps lẫn demo mà không cần thao tác tay.
- **Hạ tải nhanh nếu VM bị thiếu RAM/CPU:**
  1. Đặt `ENABLE_DEMO=false` trong `.env`:
     ```bash
     bash -lc 'source /opt/learnguard/scripts/oci/bootstrap-app.sh && set_kv ENABLE_DEMO false /opt/learnguard/deploy/digitalocean/.env'
     ```
  2. Dừng stack demo: `/opt/learnguard/scripts/oci/demo.sh down`
  3. Chạy lại workflow **Deploy production to OCI** (core + MLOps vẫn giữ nguyên; giải phóng ~6,8 GiB RAM tĩnh).

---

## 10. Diễn tập 5 kịch bản demo & bằng chứng kỳ vọng

Mọi kịch bản có thể xem lại từ lịch chạy 6 giờ hoặc kích hoạt trực tiếp bất kỳ lúc nào bằng `scripts/oci/demo.sh scenario <tên>`:

| # | Kịch bản | Lệnh kích hoạt trực tiếp | Nhánh & kết quả kỳ vọng (Airflow / Kafka / MLflow / Grafana) |
| --- | --- | --- | --- |
| 1 | `baseline_no_drift` | `demo.sh scenario baseline_no_drift` | Data contract **passed** -> `drift_check` (`NO_DRIFT`) -> nhánh `no_action` -> `notify` gửi sự kiện Kafka `lg.pipeline.events` + `LGDemoPipelineEvent`; champion giữ nguyên. |
| 2 | `gradual_covariate_drift` | `demo.sh scenario gradual_covariate_drift --week 3 --magnitude 1.0` | Data contract **passed** -> `drift_check` phát hiện drift -> nhánh `retrain` -> `promote_or_reject` (ghi run vào MLflow `learnguard-demo`, cập nhật metric PSI trên Grafana). |
| 3 | `new_semester_cohort` | `demo.sh scenario new_semester_cohort` | Mô phỏng cohort học kỳ mới -> `drift_check` đánh giá dịch chuyển phân phối -> rẽ nhánh `retrain` hoặc `no_action` tùy ngưỡng PSI -> ghi nhận đầy đủ trong MLflow và `notify`. |
| 4 | `corrupted_feed_quarantine` | `demo.sh scenario corrupted_feed_quarantine` | Bản ghi lỗi rơi vào topic `lg.vle.events.dlq` -> `data_contract_gate` chặn do vượt `DLQ_MAX_RATIO` -> nhánh `quarantine` (bỏ qua `drift_check` và `retrain`) -> `notify`; champion không bị ảnh hưởng. |
| 5 | `rejected_challenger_guard` | `demo.sh scenario rejected_challenger_guard` | `force_retrain=true` -> `retrain` huấn luyện challenger nhưng cổng chất lượng chặn -> `promote_or_reject` báo `rejected`, giữ nguyên champion hiện tại, hiển thị trong MLflow & Grafana. |

---

## 11. Trung thực về phạm vi kiểm chứng

- **Đã kiểm chứng tự động cục bộ (không đụng VM production):**
  - Cú pháp và phân giải đầy đủ 5 file Compose (`prod` + `tls` + `mlops` + `demo-stream` + `demo-airflow`) bằng `docker compose config --quiet`.
  - `nginx -t` và kiểm tra HTTP `401` không có credentials cho `/grafana/`, `/mlflow/`, `/airflow/`, `/kafka/` trong container `nginx:stable`.
  - Tự sinh và phục hồi 6 secret Airflow/demo trong container Debian (lần 1 tạo đủ, lần 2 không đổi, mô phỏng chạy gián đoạn phục hồi đúng giá trị từ `.mlops-credentials`, giá trị cũ giữ nguyên, không in secret).
  - Import đủ 3 DAG (`learnguard_drift_retrain`, `learnguard_weekly_batch`, `learnguard_demo_scheduler`) bằng Airflow 3.4.0 `DagBag`, kiểm thử logic xoay vòng 5 kịch bản, công tắc pause, dọn dẹp dữ liệu cũ và bộ đọc yêu cầu `watch_requests.py`.
  - Kiểm thử `demo.sh doctor` bằng stub (pass, thiếu secret, container lỗi, UI không trả 401, Prometheus/Alertmanager lỗi).
- **Cần kiểm chứng trực tiếp trên OCI VM sau khi merge và bật cờ:**
  - Mức tiêu thụ RAM/CPU thực tế trên phần cứng Ampere A1 qua 3–5 chu kỳ 6 giờ liên tiếp.
  - Thời gian hoàn thành thực tế của từng kịch bản trong 5 kịch bản và việc hiển thị email cảnh báo Alertmanager (nếu bật Gmail SMTP).
  - Kiểm chứng khởi động lại tự động thực tế sau một lần reboot VM.
