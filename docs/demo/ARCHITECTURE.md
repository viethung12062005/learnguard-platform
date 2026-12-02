# Kiến trúc demo LearnGuard trên OCI

**Phạm vi trình diễn.** LearnGuard đóng vai trò hệ thống cảnh báo sớm. Luồng demo phát lại dữ liệu OULAD mô phỏng, kiểm tra chất lượng, rồi cho thấy pipeline quyết định có cập nhật mô hình hay không.

## Hạ tầng và phát hành

```mermaid
flowchart LR
  OP["Operator duyệt môi trường infra"] --> TF["GitHub Actions chạy Terraform"]
  TF --> STATE["OCI Object Storage lưu Terraform state"]
  TF --> OCI["VCN, IP tĩnh, ổ dữ liệu, VM A1 ARM64"]
  PR["Pull request"] --> CI["CI Data Engineering và CI Platform"]
  CI --> MAIN["Merge vào main"]
  MAIN --> BUILD["Build và scan image ARM64"]
  BUILD --> GHCR["GHCR lưu image theo digest"]
  BUILD --> CD["GitHub Actions triển khai"]
  CD --> CMD["OCI Run Command"]
  DEMO["GitHub Actions demo"] --> CMD
  CMD --> VM["lgops trên VM chạy Docker Compose"]
  GHCR --> VM
  OCI --> VM
  VM --> APP["Nginx, React, API, PostgreSQL"]
```

Khi đặt `ENABLE_MLOPS=true` và `ENABLE_DEMO=true` trong `.env`, cả profile `mlops` (quan sát, MLflow, Prometheus, Alertmanager, Grafana) và profile `demo` (Kafka, Airflow 3.4.0, lịch xoay vòng 6 giờ `learnguard_demo_scheduler`) chạy **thường trực** trên VM, tự duy trì qua mọi lần deploy và tự khởi động lại sau reboot (xem [MLOPS-ENABLE.md](MLOPS-ENABLE.md)). CD dùng OCI Run Command với OCI API và agent trên VM. Terraform dùng danh tính riêng để quản lý compute, network và storage. IAM, budget và quota do operator đồng bộ.

## Streaming, kiểm tra dữ liệu và vòng lặp mô hình

```mermaid
flowchart LR
  CLI["demo.sh scenario tạo sim_run_id"] --> DAG["Airflow learnguard_drift_retrain"]
  CLI --> P["Producer phát lại bốn tuần"]
  P --> K["Kafka VLE, registrations và pipeline events"]
  K --> C["Consumer kiểm tra schema và dữ liệu tham chiếu"]
  C --> RAW["Lake lưu JSONL theo tuần"]
  C --> DLQ["Kafka DLQ lưu bản ghi lỗi"]
  C --> M["Manifest và bộ bảy CSV mô phỏng"]
  M --> S["Sensor đợi manifest"]
  DAG --> S
  S --> G{"Data contract gate"}
  G -->|Lỗi| Q["Quarantine"]
  G -->|Đạt| D["ML worker detect-only"]
  D --> B{"Quyết định drift"}
  B -->|Lỗi ngữ nghĩa| Q
  B -->|Giữ mô hình| N["No action"]
  B -->|Retrain| R["Đánh giá Data, ML, Behavioral"]
  R -->|Đạt| PROM["Cập nhật active_release.json"]
  R -->|Không đạt| REJ["Giữ champion"]
  Q --> NOTIF["Notify"]
  N --> NOTIF
  PROM --> NOTIF
  REJ --> NOTIF
  NOTIF --> K
```

The manifest is published under `/mnt/data/lake/manifests/<sim_run_id>.json` and the rebuilt CSVs under `/mnt/data/oulad_sim/<sim_run_id>/`. The production DAG `learnguard_weekly_batch` starts paused and runs on real OULAD when triggered manually. Both DAGs launch DockerOperator workers and share the OCI ML lock. The demo uses a copy of the champion and its baseline under `artifacts-demo`, its own PostgreSQL database and writer role, the `learnguard-demo` MLflow experiment, and an internal demo registry.

## Quan sát và cảnh báo

```mermaid
flowchart LR
  ML["ML worker"] --> H["pipeline-runs/last_run.json và history.jsonl"]
  ML --> TRACK["MLflow lưu run, metric và artifact"]
  H --> EX["ML exporter"]
  EX --> PROM["Prometheus scrape và đánh giá rule"]
  PROM --> GRAF["Grafana hiển thị dashboard"]
  PROM --> AM["Alertmanager"]
  AF["Airflow notify"] --> AM
  AF --> EV["lg.pipeline.events"]
  KUI["Kafka UI"] --> EV
  NGINX["Nginx HTTPS + Basic Auth"] --> GRAF
  NGINX --> TRACK
  NGINX --> AF
  NGINX --> KUI
```

Có hai đường tới Alertmanager. Prometheus đánh giá rule theo chuỗi metric. Task `notify` gửi thông báo demo trực tiếp và ghi sự kiện Kafka, vì vậy thời điểm hai tín hiệu xuất hiện có thể khác nhau. Email (Gmail SMTP) cần cấu hình riêng.

### Hợp đồng proxy cho coordinator

Trong TLS server của `deploy/docker/nginx.fe.tls.conf`, thêm hai route dưới đây, giữ nguyên prefix khi proxy. Dùng Docker DNS resolver `127.0.0.11` với upstream qua biến để Nginx vẫn khởi động khi profile demo tắt. Áp dụng `auth_basic`, file `/etc/nginx/mlops.htpasswd`, cùng các header `Host`, `X-Forwarded-Proto` và `X-Forwarded-For` như các route MLOps. Bỏ header `Authorization` của Basic Auth trước khi chuyển tiếp.

| Location HTTPS | Upstream |
| --- | --- |
| `location = /airflow` | Chuyển hướng 308 tới `/airflow/` |
| `location ^~ /airflow/` | `http://airflow-apiserver:8080` |
| `location = /kafka` | Chuyển hướng 308 tới `/kafka/` |
| `location ^~ /kafka/` | `http://kafka-ui:8080` |

Luồng end-to-end, quyền đăng nhập từng UI, alert delivery và giới hạn RAM thực tế **cần kiểm tra trên VM**. Xem hợp đồng triển khai trong [runbook OCI](../../runbooks/deploy-oci.md) và kịch bản [DEMO-GUIDE.md](DEMO-GUIDE.md).
