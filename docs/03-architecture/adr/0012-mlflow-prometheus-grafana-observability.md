# ADR-0012 — Theo dõi model release và quan sát vận hành với MLflow, Prometheus và Grafana

- **Trạng thái:** Proposed → Accepted khi thay đổi được merge.
- **Ngày:** 2026-11-29
- **Phạm vi:** `OPS-09`. Cần kiểm chứng sau merge.

## 1. Bối cảnh

Đội vận hành cần đối chiếu lần chạy ML, quyết định promote/rollback, tình trạng pipeline và chỉ số hạ tầng trên cùng môi trường OCI.

## 2. Quyết định đề xuất

| Thành phần | Trách nhiệm |
| :--- | :--- |
| MLflow Tracking + Model Registry | Theo dõi lần chạy và duy trì alias `champion`, `previous`, `challenger`. |
| Lịch sử pipeline | Lưu lần chạy mới nhất ở `artifacts/pipeline-runs/last_run.json` và lịch sử ở `artifacts/pipeline-runs/history.jsonl`. |
| `ml-exporter` + Prometheus | Thu thập chỉ số ML và đánh giá alert rules. |
| Grafana | Hiển thị hai dashboard **ML Health** và **Platform**. |
| Alertmanager | Gửi **email** qua Gmail SMTP cổng 587. App password và địa chỉ nhận nằm trong `.env` trên VM, ngoài git. |

## 3. Hệ quả và điều kiện chấp nhận

- Kiểm chứng alias, lịch sử lần chạy, dữ liệu trên dashboard và email thử trước khi đóng DoD.
- MLflow trên mạng nội bộ chưa có auth. Người có quyền truy cập Docker daemon có thể xem mật khẩu SMTP/Grafana bằng `docker inspect`. Việc giảm lộ secret còn trong backlog công việc.
- Tương thích của exporter và consumer `active_release.json` với schema upstream mới thuộc `OPS-12`. Xem [báo cáo đối chiếu](../../05-plan/ALIGNMENT.md).
