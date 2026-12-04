# LearnGuard demo coverage audit

Soát lần cuối: 2026-12-04 (OPS-25), trên nhánh OPS-25 và các pin trong
`deploy/releases/sources.yaml` (API `1c59e04`, ML `14c3679`, frontend `2f60e21`).
Đối chiếu mã không phải bằng chứng trên VM: tại ngày này chỉ `/healthz` (HTTP 200) được quan sát trên
production, và bản phát hành đang ghi nhận trong `prod.yaml` còn dùng mã nguồn cũ hơn.

Bảng tính năng theo cảnh và trạng thái kiểm chứng: [VIDEO-RUNBOOK.md](VIDEO-RUNBOOK.md) mục 5.

## 1. Yêu cầu môn học

| Yêu cầu | Cảnh trong runbook | Bằng chứng trong mã | Còn thiếu |
| --- | --- | --- | --- |
| Giới thiệu sản phẩm | 1 | Compose production (`deploy/digitalocean/docker-compose.prod.yml`, `.tls.yml`), vai trò `advisor` và `admin` | Diễn tập trên VM |
| Luồng sử dụng bình thường | 2, 3, 4 | Hàng đợi, hồ sơ, brief tạo/sửa/chấp nhận/từ chối, `/audit` | DeepSeek thật và VM chưa kiểm chứng |
| AI bất định hoặc lỗi | 5, 6, 6b, 7 | Bốn trạng thái dự đoán; `demo-oci.yml` `llm-fault`; các case trong `demo.sh run` | 6b và giao diện lỗi AI chưa kiểm chứng trên VM |
| Lỗi hệ thống và phục hồi | 9 | `demo-oci.yml` `api-outage` và `reset` | Nút chưa chạy trên VM |
| Điểm nổi bật và giới hạn | 7, 8, 10, 11 | MLflow, Grafana, `ml-incident.yml`, `release-oci.yml`, `infra/oci` | `incident-ops` chưa tạo; XGBoost bị cổng hành vi từ chối trên dữ liệu thật |

## 2. Hành vi UI và API với AI bất định và LLM lỗi (pin hiện tại)

### 2.1. Bất định và thiếu dữ liệu

- Bộ lọc hàng đợi: `scored`, `insufficient_data`, `manual_review`, `no_prediction`.
- `StatusBadge` hiện trạng thái, kèm lý do khi lý do bổ sung thông tin, ví dụ
  `Cần xem xét thủ công · không chắc chắn`; trạng thái thiếu dữ liệu chỉ hiện `Thiếu dữ liệu`.
- Hồ sơ hiện độ không chắc chắn khi có điểm, `— (chưa gán nhãn)` khi có điểm nhưng không có nhãn, và ghi chú SHAP không phải
  quan hệ nhân quả.
- Frontend `2f60e21` ẩn điểm và độ không chắc chắn khi `insufficient_data` hoặc `no_prediction`;
  `manual_review` hiện `Điểm tham khảo` và nhãn tạm thời.

### 2.2. LLM

| Điều kiện | `POST /api/briefs/generate` | Giao diện |
| --- | --- | --- |
| Chưa cấu hình LLM | HTTP 200, `fallback_review`, lý do `llm_not_configured` | `Brief dự phòng — cần cố vấn xem xét` và khung cảnh báo màu cam |
| Lời gọi lỗi (`llm-fail on`, `llm-fault`) | HTTP 200, `fallback_review`, lý do `llm_error (...)` | Như trên; khung ghi mô hình AI không khả dụng hoặc quá thời gian chờ |
| Phản hồi không đọc được | HTTP 200, `fallback_review`, `llm_response_not_parseable` | Như trên |

- Mặc định nhà cung cấp là DeepSeek (`deploy/digitalocean/.env.prod.example`, `bootstrap-app.sh`);
  `.env` còn trỏ OpenRouter được chuyển sang DeepSeek và khóa cũ bị xóa. Tên model
  `deepseek/deepseek-flash` chưa được kiểm chứng bằng lời gọi thật.
- Giao diện có **Chấp nhận**, **Từ chối**, ô **Phản hồi của cố vấn**, **Chỉnh sửa**,
  **Tạo lại brief (version + 1)** và Copilot. `POST /briefs/{id}/decision` lưu phản hồi.
- Với `manual_review`, brief được đánh dấu tạm thời; với `insufficient_data`, backend không gọi LLM.
- Chặn prompt injection (HTTP 400 `PROMPT_INJECTION_REFUSED`, ghi nhật ký, không lưu nội dung) có
  trong backend `1c59e04` và giao diện `2f60e21`; chưa kiểm chứng trên VM.

## 3. Phát hiện và phục hồi lỗi hệ thống

| Kiểu lỗi | Hành vi | Cần khởi động lại bằng script? |
| --- | --- | --- |
| Tiến trình chính crash hoặc OOM | Docker tự khởi động lại (`restart: unless-stopped`) | Không |
| Dừng có chủ đích (`docker stop`, nút `api-outage`) | Container nằm yên | Có; `api-outage` tự chạy `recover` |

- `api-outage` kiểm tra health trước, trong và sau; từ chối chạy nếu ban đầu không `HEALTHY`; giữ lỗi
  90 giây.
- Prometheus: `LGContainerDown` (`for: 2m`, cộng cửa sổ 90 giây của `lg:container_up`) và
  `LearnGuardServiceDown` (`for: 1m`). Kiểm tra cục bộ gửi cảnh báo dừng API sau 92–111 giây; trên VM
  chưa đo.
- Backend `1c59e04` có `/metrics` nội bộ (từ chối yêu cầu đi qua proxy) cho cấu hình scrape `api:8000`.

## 4. Giới hạn phải nói

- Một VM, không HA.
- OULAD ngoại tuyến tại ngày cắt 27; Kafka/Airflow phát dữ liệu mô phỏng.
- Ngưỡng cảnh báo chưa hiệu chỉnh.
- Nginx giới hạn đăng nhập 5 lần/phút (burst 5); các UI quản trị 30 yêu cầu/giây (burst 120).
- XGBoost là tùy chọn cần phê duyệt; trên OULAD thật (chạy cục bộ) bị cổng hành vi từ chối, production giữ Logistic ([xgboost-champion.md](../04-devops/xgboost-champion.md)).
