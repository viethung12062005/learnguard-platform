# LearnGuard Demo Coverage Audit (OPS-20)

This document audits the LearnGuard production-like OCI deployment (`https://161-118-219-146.sslip.io`) and existing demo tooling against the course 8-minute live-system video requirements. Every claim below was verified in source code across `learnguard-platform` (this repository), `BE-MLOPS`, and `FE-MLOPS`.

Related docs: [VIDEO-RUNBOOK.md](VIDEO-RUNBOOK.md) (8-minute video script), [DEMO-GUIDE.md](DEMO-GUIDE.md) (18-minute deep dive), [ARCHITECTURE.md](ARCHITECTURE.md), [CHEATSHEET.md](CHEATSHEET.md).

---

## 1. Requirement Coverage Matrix

| Course Requirement | What Exists Today (Verified in Code) | Gap Identified | Fix in This PR (OPS-20) |
| --- | --- | --- | --- |
| **1. Product Intro** (problem, real system, main features) | Production Docker Compose stack on OCI VM (`deploy/digitalocean/docker-compose.prod.yml`, `docker-compose.tls.yml`, `deploy/docker/nginx.fe.tls.conf`): `lg-frontend` (Nginx + React SPA), `lg-api` (FastAPI), `lg-postgres` (PostgreSQL 16 on internal `lg_backend_net`), optional `mlops` overlay (`mlflow`, `prometheus`, `alertmanager`, `grafana`, `ml-exporter`, `node-exporter`, `cadvisor`) and `demo` profile (Kafka KRaft + Airflow). JWT auth with `advisor` and `admin` roles (`scripts/oci/bootstrap-app.sh`, `scripts/cd/smoke-test.sh`). | Existing `docs/demo/DEMO-GUIDE.md` is an 18-minute infra/DE-heavy script starting with Terraform/CI rather than a crisp 8-minute product-first video script. | Added minute-by-minute 8-minute Vietnamese script in [VIDEO-RUNBOOK.md](VIDEO-RUNBOOK.md) and added a pointer at the top of [DEMO-GUIDE.md](DEMO-GUIDE.md). |
| **2. Normal Workflow** (one end-to-end usage flow) | Advisor logs in at `/login` (`FE-MLOPS/src/App.tsx`), views paginated priority queue at `/` sorted by `risk_score DESC` (`FE-MLOPS/src/pages/AdvisorDashboardPage.tsx`, `BE-MLOPS/src/learnguard_backend/api/app.py`), opens student profile at `/predictions/:codeModule/:codePresentation/:studentKey` (`FE-MLOPS/src/pages/StudentDetailPage.tsx`), inspects Linear SHAP `top_signals` + 4-week OULAD activity chart (`GET /api/predictions/.../activity`), generates/edits a brief (`POST /api/briefs/generate`, `PUT /api/briefs/{brief_id}`), and admin inspects `/evaluations` and `/audit` (`GET /api/audit-logs`). | No helper script to pick deterministic, ready-to-open sample student URLs from the live VM without manually hunting through the UI or exposing credentials. | Added `scripts/oci/demo.sh journey-prep`: reads advisor credentials from `$live_dir/.app-accounts` (0600), logs in over stdin (`curl -K -`, never printing password or JWT), and prints 3 stable sample students (`scored` high-risk, `manual_review`, `insufficient_data`) with composite keys and browser URLs. |
| **3. AI Uncertainty & Failure** (ML uncertain/lacking data, LLM failure, data/model gates) | **ML uncertainty / lack of data:** `ml_predictions` carries 4 statuses (`scored`, `manual_review`, `insufficient_data`, `no_prediction`), `uncertainty`, and `review_reason` (`high_uncertainty`, `insufficient_data`, `no_prediction`). Both queue and detail UI render explicit Vietnamese badges and explanations (see Section 2).<br>**LLM failure:** `AdvisorBriefService.generate()` (`BE-MLOPS/src/learnguard_backend/services/briefs.py`) never returns HTTP 500 on LLM failure; it returns HTTP 200 with `status: "unavailable"` (when unconfigured) or `status: "fallback_review"` (when configured but unreachable/erroring), and `StudentDetailPage.tsx` renders an explicit `role="alert"` banner.<br>**Data/Model gates:** `scripts/oci/demo.sh scenario` supports `baseline_no_drift`, `gradual_covariate_drift`, `new_semester_cohort`, `corrupted_feed_quarantine`, and `rejected_challenger_guard`. | No controlled toggle to make the LLM provider fail on demand (`fallback_review` with `llm_error`) and restore cleanly afterwards without editing `.env` manually. | Added `scripts/oci/demo.sh llm-fail on\|off`: writes/removes a Compose override (`docker-compose.demo-llm-fail.yml`) pointing `api` only at an unreachable local endpoint (`http://127.0.0.1:9`, `LLM_TIMEOUT_SECONDS=3`, `LLM_MAX_RETRIES=0`) with a non-empty `LLM_API_KEY` so `POST /api/briefs/generate` deterministically returns HTTP 200 `fallback_review`. Idempotent; `off` removes the override and restores exact `.env` state. |
| **4. System Failure & Recovery** (detect and handle at least one error situation) | Core services have Docker healthchecks and `restart: unless-stopped` (`deploy/digitalocean/docker-compose.prod.yml`). Prometheus + cAdvisor already monitor `lg-frontend`, `lg-api`, and `lg-postgres` via recording rule `lg:container_up` and critical alert `LGContainerDown` (`deploy/mlops/alerts.yml`). `scripts/cd/smoke-test.sh` verifies `/healthz`, `/api/health`, auth, and RBAC. Real project incident exists: deploy of `28ae90a` failed smoke check 18/18 (`/api/evaluations` 403) and exposed a rollback bug, fixed by PR #16 (`b8c8bd2`). | No safe, guarded CLI to inject a controlled container outage, inspect container + HTTP health in one compact table, and recover deterministically between takes. No automated unit test asserting `alerts.yml` covers `lg-api`, `lg-frontend`, and `lg-postgres`. | Added `scripts/oci/demo.sh fault api\|db\|frontend --yes` (guarded by `--yes`, uses `docker stop` only, never removes volumes/data), `demo.sh recover` (starts stopped core containers in dependency order and waits for health), and `demo.sh health` (compact container + HTTP `/healthz`, `/api/health`, authenticated `/api/predictions` table). Added stub-based unit tests plus an `alerts.yml` verification test in `tests/demo/test_demo_sh.py`. |
| **5. Highlights & Limits** | End-to-end architecture, security headers, non-root/no-new-privileges containers, digest-pinned ARM64 images, and rollback controls are implemented; honest limits exist (single VM non-HA, synthetic/offline OULAD cutoff day 27, unconfigured LLM key in prod by default, cAdvisor alert latency). | No concise 1-minute wrap-up script summarizing verified highlights and honest engineering limits. | Included in [VIDEO-RUNBOOK.md](VIDEO-RUNBOOK.md) (minute 07:00–08:00) and Section 4 below. |

---

## 2. Verified UI & API Behavior for AI Uncertainty and LLM Failure

### 2.1 ML Uncertainty and Insufficient Data

Verified in `FE-MLOPS/src/components/ui/Badge.tsx`, `FE-MLOPS/src/pages/AdvisorDashboardPage.tsx`, and `FE-MLOPS/src/pages/StudentDetailPage.tsx`:

- **Priority Queue (`/`):**
  - Filter dropdown (`STATUS_OPTIONS`) allows filtering directly by `scored` (*Có điểm nguy cơ*), `manual_review` (*Cần xem xét thủ công*), `insufficient_data` (*Thiếu dữ liệu*), and `no_prediction` (*Không có dự đoán*).
  - Non-scored rows display explicit Vietnamese reason labels (`NO_SCORE_REASONS`) instead of fabricating a risk bar or default score.
- **Student Detail Page (`/predictions/:codeModule/:codePresentation/:studentKey`):**
  - `StatusBadge` renders both `status` and `review_reason`:
    - `scored` -> `Có điểm nguy cơ`
    - `manual_review` + `high_uncertainty` -> `Cần xem xét thủ công · không chắc chắn`
    - `insufficient_data` + `insufficient_data` -> `Thiếu dữ liệu · thiếu dữ liệu`
  - `STATUS_EXPLANATION` renders a plain-Vietnamese explanation right next to the badge (e.g., for `manual_review`: *"Mô hình không chắc chắn về dự đoán (uncertainty cao) — cần cố vấn xem xét thủ công trước khi kết luận."*).
  - Metadata grid renders `RiskBar` (with threshold and uncertainty), explicit `Độ không chắc chắn` percentage (`formatPercent(prediction.uncertainty)`), and `Nhãn dự đoán` (`— (chưa gán nhãn)` when `predicted_label` is `null`).
  - Top signals table shows Linear SHAP contributions with observed feature values and an explicit disclaimer that signals are statistical correlations, not causation.

### 2.2 LLM Failure and Fallback Behavior

Verified in `BE-MLOPS/src/learnguard_backend/api/app.py` (lines 605–608, 1026–1032), `BE-MLOPS/src/learnguard_backend/services/briefs.py` (lines 244–254, 307–329), and `FE-MLOPS/src/pages/StudentDetailPage.tsx` (lines 134–140, 935–973):

| Condition | `GET /api/health` (`dependencies.llm`) | `POST /api/briefs/generate` HTTP & `status` | `limitations` Returned by API | Frontend UI Rendering (`StudentDetailPage.tsx`) |
| --- | --- | --- | --- | --- |
| Default production (`LLM_API_KEY=""`, `LLM_FALLBACK_MODEL=""` per `scripts/oci/bootstrap-app.sh`) | `"not_configured"` | HTTP `200`, `status: "unavailable"` | `"Không tạo được brief bằng LLM (lý do: llm_not_configured)."` + advisor self-review warning | Header `Brief không khả dụng — LLM không phản hồi` + red `role="alert"` banner: *"Brief không khả dụng — LLM không phản hồi. Không có nội dung tóm tắt; hãy tự đánh giá dựa trên tín hiệu đóng góp ở trên."* |
| `demo.sh llm-fail on` (`LLM_API_KEY` set, `LLM_API_BASE=http://127.0.0.1:9`, `LLM_TIMEOUT_SECONDS=3`, `LLM_MAX_RETRIES=0`) | `"configured"` | HTTP `200`, `status: "fallback_review"` | `"Không tạo được brief bằng LLM (lý do: llm_error (<ExceptionType>))."` + advisor self-review warning | Header `Brief dự phòng — LLM không khả dụng` + red `role="alert"` banner: *"Brief dự phòng — LLM không khả dụng. Nội dung dưới đây do hệ thống sinh theo mẫu, KHÔNG phải phân tích của mô hình ngôn ngữ; hãy kiểm chứng trực tiếp với sinh viên."* |

**Honest UI gaps noted:**
1. `POST /api/briefs/{brief_id}/decision` (`accepted` / `rejected`) exists in the backend (`BE-MLOPS/src/learnguard_backend/api/app.py`), but `StudentDetailPage.tsx` currently wires **Edit** (`Chỉnh sửa` -> `PUT /api/briefs/{brief_id}`), **Regenerate** (`Tạo lại brief (version + 1)`), and **Advisor Chat** (`AdvisorChatDrawer`) — it does **not** render Accept/Reject buttons. Plan the video around Generate -> Edit -> Audit Log rather than Accept/Reject buttons.
2. When `LLM_API_KEY` is empty in production, `POST /api/briefs/generate` returns `unavailable` rather than `fallback_review`. Use `demo.sh llm-fail on` during the video to exercise the real `llm.complete()` failure path (`fallback_review` + `llm_calls` row + `audit_logs` entry) and `demo.sh llm-fail off` right after to restore `.env` state.

---

## 3. System Failure Detection and Recovery Mechanics

### 3.1 Self-Recovery vs Manual `demo.sh recover`

Verified in `deploy/digitalocean/docker-compose.prod.yml`:

| Failure Mode | Automatic Behavior | Needs `demo.sh recover`? |
| --- | --- | --- |
| Unexpected process crash or OOM inside `lg-api`, `lg-frontend`, or `lg-postgres` | Docker restarts the container automatically (`restart: unless-stopped`); Docker healthchecks (`GET /health`, `GET /healthz`, `pg_isready`) transition `starting` -> `healthy`. | No (automatic). |
| Simulated crash via `demo.sh fault api\|db\|frontend --crash --yes` (SIGKILL sent to the container’s main host process) | Same as an unexpected crash: Docker restarts the container by itself and the healthcheck returns to `healthy` (this is the self-healing demo of the video). | No (automatic). |
| Controlled outage via `demo.sh fault api\|db\|frontend --yes` (`docker stop`) | Docker treats both `docker stop` and `docker kill` as manual stops, so `restart: unless-stopped` does **not** restart the container. Data volumes (`lg_pg_data`) are never removed or modified. | **Yes.** Run `demo.sh recover` to start stopped core containers in dependency order (`lg-postgres` -> `lg-api` -> `lg-frontend`) and wait for `healthy`. |

### 3.2 Outage Detection (Prometheus vs Immediate Checks)

- **Prometheus / Alertmanager (already implemented):** `deploy/mlops/prometheus.yml` scrapes cAdvisor (`cadvisor:8080`) and relabels `/(lg-.+)`. `deploy/mlops/alerts.yml` defines recording rule `lg:container_up` covering `lg-frontend`, `lg-api`, `lg-postgres` (plus all MLOps containers) and critical alert `LGContainerDown` (`lg:container_up == 0` for `2m`). Because `lg:container_up` uses `(time() - container_last_seen) < bool 90`, total alert firing latency after `docker stop` is **~3.5 minutes** (90s stale window + 2m `for:` duration).
- **No new exporter invented:** `lg-api` does not expose a Prometheus `/metrics` endpoint, and `LGContainerDown` already covers container outages. For sub-second detection during the 8-minute video, use `scripts/oci/demo.sh health` (container status + `/healthz` + `/api/health` + authenticated `/api/predictions`) and `scripts/cd/smoke-test.sh`.

---

## 4. Known Limits to State Honestly in the Video

- **Single-VM deployment (not HA):** All containers run on one OCI A1 ARM64 VM; VM loss pauses both the app and pipeline (though static IP and block volume persist across pause/resume).
- **Offline OULAD dataset (cutoff day 27):** Production predictions are batch-scored from OULAD data; live Kafka/Airflow streaming uses the simulated OULAD replay under the opt-in `demo` profile.
- **LLM key optional in production:** Without an OpenRouter API key, briefs degrade to `unavailable`; with `demo.sh llm-fail on` (or an upstream outage), briefs degrade to `fallback_review`.
- **Login rate limit:** Nginx enforces `5 req/min` (+ burst 5) on `/api/auth/login` (`deploy/docker/nginx.fe.tls.conf:7,112-114`), so avoid repeated logins during rehearsal/recording.
