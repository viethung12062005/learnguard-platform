# LearnGuard Control Room: phát hiện và chuyển tiếp sự cố ML

Luồng: `ml-exporter` + `db-stats` → Prometheus (`deploy/mlops/alerts.yml`) → Alertmanager → `alert-relay` → GitHub `repository_dispatch` (`ml_incident`).

- Dashboard Grafana: `https://<host>/grafana/` → thư mục LearnGuard → **LearnGuard Control Room**.
- Kết quả job xử lý: <https://github.com/viethung12062005/learnguard-platform/actions>.

## 1. Cấu hình trên VM

| Khóa `.env` | Ý nghĩa |
|---|---|
| `GITHUB_DISPATCH_TOKEN` | Token được phép gọi `repository_dispatch` trên repo đích. Để trống = tắt gửi, chỉ ghi log và đếm. |
| `GITHUB_DISPATCH_REPO` | `owner/name`. Để trống hoặc sai dạng = tắt gửi. |
| `INCIDENT_COOLDOWN_SECONDS` | Chống gửi lặp cùng fingerprint + trạng thái + run_id (mặc định 600). |

Đặt từng khóa bằng `scripts/oci/set-secret.sh KEY < tệp-đầu-vào` (không đưa token vào dòng lệnh, log hay Run Command), rồi triển khai lại để `alert-relay` được tạo lại.

`bootstrap-app.sh --phase env` sinh mọi secret MLOps/Airflow/demo còn thiếu (kể cả khi `ENABLE_MLOPS`/`ENABLE_DEMO` chưa bật), không in giá trị và không đổi giá trị đã có. Đổi `MLOPS_ALLOW_CIDRS` cần chạy lại pha `env` và tạo lại container `frontend`.

## 2. Cảnh báo sự cố

| kind | Tên cảnh báo | Điều kiện | `for` demo / prod | `run_id` |
|---|---|---|---|---|
| `data_drift` | `LearnGuardDataDrift` | Báo cáo drift mới nhất là `DRIFT_RETRAIN_RECOMMENDED` | 30s / 5m | run của báo cáo drift |
| `data_quarantine` | `LearnGuardDataQuarantine` | Data gate mới nhất `quarantined` hoặc drift `DATA_QUALITY_OR_SEMANTIC_FAILURE` | 30s / 1m | `sim_run_id` (data gate) hoặc run drift |
| `gate_rejected` | `LearnGuardGateRejected` | Quyết định retrain/reject gần nhất là `rejected` | 30s / 1m | run bị từ chối |
| `uncertainty_spike` | `LearnGuardUncertaintySpike` | Tỉ lệ `manual_review` trong `ml_predictions` > 0,30 | 30s / 10m | run chấm điểm mới nhất |
| `llm_degraded` | `LearnGuardLLMDegraded` | ≥ 50% brief hoặc lời gọi LLM trong 10 phút không thành công | chỉ prod: 30s | `none` |
| `service_down` | `LearnGuardServiceDown` | prod: `lg-frontend`, `lg-api`, `lg-postgres` dừng; demo: container Kafka/stream/Airflow từng thấy trong 30 phút rồi mất | 30s / 1m | `none` |

Giới hạn cần biết:

- Ngưỡng 0,30 và 0,5 là giá trị khởi đầu, chưa hiệu chỉnh trên dữ liệu thật.
- API chỉ chạy trên production nên `llm_degraded` luôn có `scope=prod`, kể cả khi lỗi do `demo.sh llm-fail on`. Lỗi `demo.sh fault api|db|frontend` cũng là `scope=prod`.
- Cơ sở dữ liệu không có trạng thái `needs_review`; trạng thái thực là `manual_review` và `insufficient_data`.
- Bảng `briefs` không có cột nguồn; nguồn được suy từ `content->>'generation_status'` (`generated` = `llm`, `fallback_review`, `unavailable`).
- `demo.sh down` và `demo.sh reset` dừng container demo, `db-stats` và `alert-relay`; chạy `demo.sh up` để khôi phục. `reset` có thể làm `service_down` (demo) phát cảnh báo.

Payload gửi đi chỉ gồm `kind, severity, alertname, scope, run_id, fingerprint, status`.

## 3. Kiểm tra nhanh trên VM

```bash
docker exec lg-alertmanager wget -q -O - http://127.0.0.1:9093/api/v2/alerts
docker exec lg-alert-relay python -I -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:9109/metrics').read().decode())"
docker logs --tail 50 lg-db-stats
```

Kết quả mong đợi:

- `learnguard_relay_enabled 1` khi token và repo đã cấu hình.
- `learnguard_relay_events_total{...,outcome="sent"}` tăng sau mỗi cảnh báo; `outcome="failed"` nghĩa là GitHub từ chối hoặc không liên lạc được (xem `docker logs lg-alert-relay`, log không chứa token).
- Panel *DB stats* là `ON`. Scope `demo` là `OFF` cho đến khi cơ sở dữ liệu `learnguard_demo` có bảng `ml_predictions`.

Prometheus đọc tệp luật qua bind mount từng tệp: sau khi triển khai thay đổi `alerts.yml`, `prometheus.yml`, `alertmanager.yml`, hãy chắc chắn container tương ứng đã được tạo lại hoặc khởi động lại.

## 4. Nhật ký xử lý

`scripts/oci/ml-incident-vm.sh record` ghi thêm một dòng JSON vào `${LG_DATA_ROOT}/incidents/incidents.jsonl` (đọc được cho mọi user). Exporter công bố `learnguard_incident_actions_total`, `learnguard_incident_last_timestamp_seconds`, `learnguard_incident_last_duration_seconds`.

## 5. Tắt chuyển tiếp (rollback)

Đặt `GITHUB_DISPATCH_TOKEN` thành rỗng và tạo lại `alert-relay`. Cảnh báo vẫn hiện trong Alertmanager và Grafana.
