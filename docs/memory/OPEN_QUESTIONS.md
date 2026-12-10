# OPEN_QUESTIONS — Câu hỏi Mở & Ràng buộc Vận hành (Dual-Cloud)

> **Cập nhật:** 2026-12-08 (live track: OCI) | **Phạm vi:** Dual-Cloud Portable (**Option A: Azure PaaS** & **Option B: DigitalOcean VM**) + Baseline App Hardening.
> **Quy tắc:** Không tự ý đoán IP/giá/secret; tuyệt đối không ghi giá trị secret thật vào file này.

---

## 1. Đã Đóng / Giải quyết (Closed & Verified)

| ID | Câu hỏi | Kết quả |
|---|---|---|
| **Q-REGISTER** | Đăng ký `Microsoft.App` trên Azure | ✅ Đã chạy (2026-11-04), state `Registered` (Option A Azure). |
| **Q-NETWORK** | Public hay Private networking cho Data Plane | ✅ **Private Data Plane** ở cả hai cloud: VNet `snet-pg`/`snet-pe` trên Option A; VPC + `lg_backend_net` (`internal: true`) trên Option B. |
| **Q-FW** | PG firewall theo dải egress IP | ✅ Đóng trên cả hai cloud: PG dùng delegated subnet private trên Option A và `lg_backend_net` internal trên Option B (không mở port `5432` ra ngoài). |
| **Q-CICD-GHCR** | Push `learnguard-platform` và xác minh live GitHub Actions CI/CD + GHCR `@sha256` (`CICD-05`) | ✅ **Đã đóng (commit `e9f9c81`):** 4/4 workflows xanh, Trivy 0 CRITICAL/HIGH CVEs, GHCR digests đã ghim trong `deploy/releases/{dev,prod}.yaml`. |
| **Q-ARCH-DUAL** | Chuẩn hóa mô hình Dual-Cloud (Azure vs DigitalOcean) (`ARC-05`) | ✅ **Đã đóng (`D-018`, `D-022`):** Chốt chiến lược **Cloud-Portable Dual-Option (Deploy-Where-Available)** — duy trì cả Option A và Option B sẵn sàng, chỉ deploy lên **1 cloud có credit/account tại mỗi thời điểm** (không chạy/trả phí đồng thời). |

---

## 2. Ràng buộc Đã Xác minh Theo Cloud (Cloud-Specific Constraints)

| ID | Ràng buộc / Câu hỏi | Option A (Azure PaaS) | Option B (DigitalOcean VM) |
|---|---|---|---|
| **Q-CI-IDENTITY** | Identity cho CD tự động | Dùng **self-hosted runner (`az login`)** (`cd-dev-infra.yml`). Để dùng GitHub-hosted OIDC+UAMI cần ticket Admin (`runbooks/admin-requests.md`). | **Không bị chặn:** Dùng GitHub-hosted runner + dedicated `ed25519` deploy key (`DO_SSH_KEY`). |
| **Q-RBAC / Q-POLICY** | Quyền Tenant & Policy `FSO-SZ` | `FSO-SandboxOps` chặn `roleAssignments` & `aadiam`; `FSO-SZ` chặn public Storage/KV và đòi NSG mọi subnet (`AZURE_CONSTRAINTS.md`). | **Không áp dụng:** Chủ dự án toàn quyền VPC/Droplet/Firewall trên DigitalOcean. |
| **Q-ACR-PE** | Private Endpoint cho Registry | ACR giữ public + token/admin user (vì PE cần Premium SKU). | Dùng GHCR (`ghcr.io`) với token `read:packages` & `@sha256` immutable digest. |

---

## 3. Đang Mở — Cần Hành động / Quyết định (Open Action Items)

### 3.1. App Critical Path (Áp dụng cho Cả Option A & Option B)

| ID | Vấn đề Cần Chốt / Thực thi | Hiện trạng Đã Kiểm chứng | Owner |
|---|---|---|---|
| **Q-AUTH** 🟡 | Chốt cách đặt RBAC của `BE-09`: middleware hiện có hay dependency `require_advisor`/`require_admin` như DoneWhen? | Đã có `POST /auth/login`, `GET /auth/me` (`BE-MLOPS` `api/app.py:611,618` tại `e8e8cdd`), RBAC middleware (`api/auth.py:33,338`) và principal thật (`app.py:623`). Test chưa chạy lại. | `SWE1` |
| **Q-OVERSIGHT** 🟡 | Phần còn lại của Human Oversight `FR-07` | `feedback` (`app.py:244`), `GET .../brief` (`app.py:1014`) và nút Accept/Reject (`StudentDetailPage.tsx:489-498`) đã có. Chưa kiểm chứng guardrail deterministic của one-shot Brief (`BE-14`) và triage badge (`FE-13`). | `SWE1` + `SWE2` |
| **Q-OBS** 🟠 | Hoàn thiện JSON log (`BE-11`) và UI telemetry (`FE-10`) | `/metrics` đã có (`app.py:739`); `StructuredLogger.log_event` và `write_run_summary` còn `NotImplementedError` (`observability.py:31-33,160-162` tại `e8e8cdd`). | `SWE1` + `SWE2` |
| **Q-APP-PARITY** 🟡 | Gap chất lượng dữ liệu/AI | `ml_gate.py:368` mới có 5 cột fairness (thiếu `age_band`, `imd_band`; chưa có ECE); `llm_judge.py` chưa hiệu chỉnh với người chấm (`AI-06`), chưa có nghiên cứu giá trị với cố vấn thật (`AI-07`). Bản AI mô phỏng không thay thế hai mục này. | `AIE` |

### 3.2. Triển khai & Vận hành Cloud (Chọn theo Cloud Đang Có Credit)

| ID | Vấn đề Cần Chốt / Thực thi | Gợi ý Hiện tại | Owner |
|---|---|---|---|
| **Q-CLOUD-ACTIVE** | Đã trả lời: cloud live là **OCI** | `OPS-06` chuyển sang OCI; `OPS-08` đóng. Biên bản smoke test cho `OPS-06` chưa kiểm chứng. | `MLOPS` |
| **Q-PRICE** | Cấu hình SKU cuối cùng khi bật cloud tương ứng | **Option B (DO):** `s-4vcpu-8gb` + 50 GB Volume (~`$63/mo`, mặc định `prod.yaml`) hoặc tối thiểu `s-2vcpu-4gb` (~`$34/mo`, tắt `ollama` container).<br>**Option A (Azure):** dev SKU ~`$30–39/mo` (`infra/README.md`). | Người dùng |
| **Q-OCI-DRILL** | Đối chiếu `OPS-07` (GameDay) với các lần diễn tập lỗi/khôi phục trên OCI | Chưa kiểm chứng; ghi biên bản vào `docs/06-testing/`. | `MLOPS` |
| **Q-RESCORE-DEPLOY** | Xác minh rescore trên production sau release có `GAP-P1` | Chạy ML pipeline một lần để công bố `artifacts/serving`, rồi thử xem trước và xác nhận rescore. | `MLOPS` |
| **Q-AZURE-PARITY** | Nếu triển khai Option A lên prod/demo đầy đủ: mount Azure Files `lgdata` vào `ca-lg-dev-api` | Cập nhật `infra/env/dev/apps.tf` để container API đọc được `EVALUATIONS_DIR` và `OULAD_DATA_DIR`, và xác nhận ticket Admin (`admin-requests.md`) nếu cần OIDC. | `MLOPS` |
