# Điều phối demo Kafka và MLOps bằng Airflow

Chủ sở hữu: LearnGuard MLOps · Rà soát: 2026-11-29

Airflow 3.4.0 (Python 3.12, ARM64) dùng LocalExecutor, API server, scheduler, DAG
processor và Postgres 16 riêng cho metadata. Các dịch vụ thuộc profile `demo`.
Tổng giới hạn khi chạy thường trực là 4.06 GiB cho Airflow, Postgres và socket
proxy. Init dùng thêm tối đa 768 MiB khi khởi động. Mỗi DockerOperator có giới
hạn 8 GiB riêng và pool một slot dùng chung cho hai DAG.

## Cấu hình trên VM

Thêm các biến sau vào `/opt/learnguard/deploy/digitalocean/.env`.

| Biến | Giá trị |
| --- | --- |
| `AIRFLOW_ADMIN_PASSWORD` | Mật khẩu ngẫu nhiên cho tài khoản FAB `admin` |
| `AIRFLOW_FERNET_KEY` | Khóa Fernet theo định dạng URL-safe base64 của 32 byte |
| `AIRFLOW_SECRET_KEY` | Random API secret |
| `AIRFLOW_JWT_SECRET` | Separate random secret for execution API JWTs |
| `AIRFLOW_DB_PASSWORD` | Required metadata Postgres password, distinct from the UI admin password |
| `LG_DEMO_ML_WRITER_PASSWORD` | Required password for the demo prediction writer |
| `AIRFLOW_BASE_URL` | Tùy chọn, ví dụ `https://<public-host>/airflow`. Phần path phải là `/airflow` |
| `LG_ML_IMAGE` | Tag phiên bản hoặc digest ARM64 của ML image đang được CD sử dụng |
| `DLQ_MAX_RATIO` | Tỷ lệ tối đa cho consumer và Airflow. Mặc định `0.02` |

Airflow init preserves an existing UI admin and configures the `lg_ml_worker`
pool. Build the scheduler image once with the demo Compose files using
`docker compose build airflow-scheduler`. The build installs the pinned Kafka
wheel from [requirements.txt](requirements.txt). `demo.sh up` invokes the build
and reuses its cache. The scheduler needs no outbound network at runtime.
DockerOperator uses the image pinned by CD. The Docker daemon needs registry
access when the image is absent locally.

## Mở giao diện qua nginx

Trong TLS vhost, cấu hình chuyển hướng `location = /airflow { return 308 /airflow/; }`
và `location ^~ /airflow/execution/ { return 404; }`. Endpoint thực thi được
scheduler gọi trực tiếp qua mạng Airflow. Dùng `location /airflow/` cho UI và API
công khai, với các chỉ thị sau.

```nginx
auth_basic "LearnGuard MLOps";
auth_basic_user_file /etc/nginx/mlops.htpasswd;
resolver 127.0.0.11 valid=10s ipv6=off;
set $airflow_upstream airflow-apiserver:8080;
proxy_pass http://$airflow_upstream$request_uri;
proxy_http_version 1.1;
proxy_set_header Host $http_host;
proxy_set_header Authorization "";
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto $scheme;
proxy_set_header Upgrade $http_upgrade;
proxy_set_header Connection $mlops_connection_upgrade;
proxy_redirect off;
```

Giữ tiền tố `/airflow/` và cho phép iframe cùng origin nếu cấu hình CSP của
vhost có `frame-ancestors`. Dùng cùng nguyên tắc chuyển tiếp URI cho
`location /kafka/` tới `kafka-ui:8080`, với chuyển hướng `/kafka` sang
`/kafka/`. Both upstreams join `lg_frontend_net`. `demo.sh up` configures the
Airflow API server to trust forwarded headers from that network's subnets.

## Theo dõi buổi demo

- DAG `learnguard_drift_retrain` dùng `sim_run_id` và `scenario` của producer.
  `drift_week` và `drift_magnitude` khớp tham số producer. Airflow chờ manifest
  do consumer công bố trước khi đọc dataset.
- Mở Graph để theo dõi nhánh `quarantine`, `no_action` hoặc `retrain`. Kịch bản
  `corrupted_feed_quarantine` đi thẳng tới `quarantine` khi manifest bị từ chối.
  Kịch bản `rejected_challenger_guard` có thể yêu cầu `force_retrain=true` để
  minh họa cổng giữ champion.
- Find demo quality reports and pipeline history under `artifacts-demo` in the
  host data root. Follow Kafka topic `lg.pipeline.events` and the
  `LGDemoPipelineEvent` alert for demo outcomes.
- `learnguard_weekly_batch` is the production path on real OULAD. It starts
  paused with no schedule. For an authorized production run, unpause it,
  trigger it manually, and pause it after completion.
- `demo.sh up` needs 15 GiB of available RAM and copies the production champion
  and its baseline into `artifacts-demo`. A champion trained on real OULAD can
  detect drift in a simulated baseline scenario. Demo predictions use
  `learnguard_demo` with its own writer role. Demo runs appear in the
  `learnguard-demo` experiment with a separate internal model registry.
- Both DAGs take the same nonblocking `/opt/learnguard/.ml.lock` as
  `run-ml.sh` for each ML task. Lock contention fails the task immediately.
- DAGs are trusted repo code. Airflow runs only in the demo profile and the UI
  is behind Basic Auth. The socket proxy cannot filter Docker request bodies.
  DAG code with socket proxy access could create a privileged container and
  gain host access.

Run `python3 -I -m unittest discover -s tests/airflow -v` locally. The DAG
import test requires Airflow and its providers. Use `demo.sh down` to stop
the profile. `demo.sh reset [all|RUN_ID]` stops it, clears demo artifacts and
predictions, and deletes all lake data or the specified run's files. Airflow
history, Kafka, and MLflow tracking runs are retained. Use a fresh run ID
after reset.
