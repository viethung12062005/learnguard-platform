# ADR-0013 — Kafka và Airflow trong Compose profile demo theo yêu cầu

- **Trạng thái:** Proposed → Accepted khi thay đổi được merge.
- **Ngày:** 2026-11-29
- **Phạm vi:** `OPS-10`. Cần kiểm chứng sau merge.

## 1. Bối cảnh

Demo cần minh họa luồng dữ liệu, cách ly bản ghi lỗi và điều phối ML trên VM A1 dùng chung với production.

## 2. Quyết định đề xuất

1. Chạy Kafka KRaft, producer/consumer, data contract, DLQ và data lake qua Compose profile `demo`. Bật theo yêu cầu bằng `demo-oci.yml` và `scripts/oci/demo.sh`.
2. Dùng Airflow DAG `learnguard_drift_retrain` và `learnguard_weekly_batch` với data-quality gate. DAG production hàng tuần mặc định pause.
3. Cách ly state demo bằng `artifacts-demo`, database PostgreSQL `learnguard_demo` và MLflow experiment `learnguard-demo`. Chia sẻ `flock` với `run-ml.sh` để tránh chạy đồng thời.
4. `demo.sh up` cần ít nhất 15 GiB RAM trống. `demo.sh reset` xóa state demo.

## 3. Hệ quả và điều kiện chấp nhận

- Kiểm chứng dữ liệu hợp lệ vào data lake, dữ liệu lỗi vào DLQ, data-quality gate chặn job và thao tác reset giữ nguyên state production.
- Docker socket proxy không lọc được request body. Rủi ro được chấp nhận trong phạm vi profile demo với DAG code tin cậy và basic auth.
- Xem [hướng dẫn demo](../../demo/DEMO-GUIDE.md) và [kiến trúc OCI](../oci-target-architecture.md).
