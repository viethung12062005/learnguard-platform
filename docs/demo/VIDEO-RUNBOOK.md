# Kịch bản quay video LearnGuard 8 phút (Hệ thống chạy thật trên OCI)

Tài liệu này hướng dẫn quay video trình diễn **tối đa 8 phút** trên hệ thống LearnGuard đang chạy thật tại `https://161-118-219-146.sslip.io` (không dùng slide). Kịch bản đáp ứng đủ 5 yêu cầu môn học: **Giới thiệu sản phẩm**, **Luồng sử dụng bình thường**, **AI bất định / lỗi**, **Lỗi hệ thống / phục hồi**, và **Điểm nổi bật & giới hạn**.

English run sheet for the self-checking `demo.sh run <case>` cases and what to pre-start: [VIDEO-RUN-SHEET.md](VIDEO-RUN-SHEET.md).

Tài liệu liên quan: [MLOPS-ENABLE.md](MLOPS-ENABLE.md) (vận hành thường trực always-on), [COVERAGE.md](COVERAGE.md) (ma trận kiểm chứng), [ARCHITECTURE.md](ARCHITECTURE.md) (sơ đồ kiến trúc), [CHEATSHEET.md](CHEATSHEET.md) (hỏi đáp), [DEMO-GUIDE.md](DEMO-GUIDE.md) (phiên bản dài 18 phút chuyên sâu Data Engineering/MLOps), [runbook OCI](../../runbooks/deploy-oci.md).

---

## 1. Checklist chuẩn bị trước giờ quay (Prerequisites)

- [ ] **VM OCI đang chạy thường trực (Always-On)** (`161-118-219-146.sslip.io`), TLS hợp lệ, cả `ENABLE_MLOPS=true` và `ENABLE_DEMO=true` đều đã bật sẵn trong `.env` (xem [MLOPS-ENABLE.md](MLOPS-ENABLE.md); **không** cần chạy `demo.sh up` trước khi quay).
- [ ] **Phiên OCI Bastion SSH** đang mở sẵn tới user `lgops` (không mở cổng SSH công khai).
- [ ] **Lấy mật khẩu trước ở cửa sổ ẩn (KHÔNG mở trên màn hình quay):**
  - Tài khoản ứng dụng (`advisor@learnguard.vn`, `admin@learnguard.vn`): đọc từ `/opt/learnguard/deploy/digitalocean/.app-accounts` (quyền `0600`) **trước khi bắt đầu quay**.
  - Mật khẩu Basic Auth MLOps (`/grafana/`, `/mlflow/`, `/airflow/`, `/kafka/`): đọc từ `/opt/learnguard/deploy/digitalocean/.mlops-credentials` (quyền `0600`) **trước khi quay**.
- [ ] **Quyết định về khóa LLM cho Bước 2.2 (làm trước khi quay, ngoài màn hình):** nếu `LLM_API_KEY` còn trống, nút tạo brief chỉ trả `unavailable` (không có nội dung tóm tắt), nên luồng bình thường sẽ kém thuyết phục. Muốn brief có nội dung thật, đặt khóa nhà cung cấp qua kênh an toàn trên VM bằng `scripts/oci/set-secret.sh LLM_API_KEY` (xem [runbook OCI](../../runbooks/deploy-oci.md), mục 4 phần One-time setup), rồi tạo lại container `api`. Khi đó Bước 3.2 (`llm-fail on|off`) vẫn cho thấy `fallback_review` và `off` khôi phục đúng khóa thật.
- [ ] **Chạy kiểm tra tổng thể Go/No-Go và chuẩn bị sinh viên mẫu:**
  ```bash
  /opt/learnguard/repo/scripts/oci/demo.sh doctor
  /opt/learnguard/repo/scripts/oci/demo.sh health
  /opt/learnguard/repo/scripts/oci/demo.sh journey-prep
  ```
  Xác nhận `demo.sh doctor` trả `Doctor result: PASS` (mã thoát `0`) và lưu lại 3 URL sinh viên mẫu (`high_risk_scored`, `manual_review`, `insufficient_data`) vào thanh bookmark hoặc tab trình duyệt.
- [ ] **Các tab trình duyệt mở sẵn (cỡ chữ 110–125%, ẩn thanh bookmark cá nhân):**
  1. Tab 1: `https://161-118-219-146.sslip.io/login` (hoặc đã đăng nhập `advisor@learnguard.vn` nếu muốn tiết kiệm thời gian; nhớ giới hạn 5 lần đăng nhập/phút của Nginx).
  2. Tab 2: URL sinh viên `manual_review` từ `journey-prep`.
  3. Tab 3: URL sinh viên `insufficient_data` từ `journey-prep`.
  4. Tab 4 (cửa sổ ẩn danh): đăng nhập sẵn `admin@learnguard.vn` tại `/evaluations` và `/audit`.
  5. Tab 5: Airflow (`https://161-118-219-146.sslip.io/airflow/`), Grafana (`https://161-118-219-146.sslip.io/grafana/`) và MLflow (`https://161-118-219-146.sslip.io/mlflow/`) đã đăng nhập sẵn (Basic Auth + tài khoản quản trị).
- [ ] **Cửa sổ Terminal quay hình (chỉ 1 cửa sổ gọn, font lớn 16–18pt):** đã SSH vào `lgops@vm`, đứng sẵn tại `/opt/learnguard/repo`, màn hình sạch (`clear`), không còn lịch sử lệnh nhạy cảm.

---

## 2. Kịch bản chi tiết theo từng phút (00:00 – 08:00)

### Phần 1 — Giới thiệu sản phẩm (00:00 – 01:00)

#### Bước 1.1 (00:00 – 00:35) · Mở ứng dụng thật & bài toán cảnh báo sớm
- **Lời thoại 1 câu:** *"LearnGuard là hệ thống cảnh báo sớm nguy cơ bỏ học/trượt môn cho cố vấn học tập, chạy production-like trên OCI với Nginx HTTPS, FastAPI, PostgreSQL nội bộ và stack MLOps quan sát."*
- **Thao tác / Lệnh:** Mở Tab 1 (`https://161-118-219-146.sslip.io/`) sau khi đăng nhập bằng tài khoản `advisor@learnguard.vn` (hoặc gõ email/password trên `/login` rồi bấm **Đăng nhập**).
- **Kết quả kỳ vọng trên màn hình:** Trang **Danh sách ưu tiên** (`/`) hiện danh sách sinh viên OULAD giả danh (`student_key` 16 ký tự hex), sắp xếp giảm dần theo `risk_score`, kèm các bộ lọc học phần, học kỳ và trạng thái.
- **Bằng chứng cần chỉ rõ:** Thanh địa chỉ HTTPS (`161-118-219-146.sslip.io`), mã giả danh không lộ PII (`student_key`), và 4 trạng thái dự đoán trong bộ lọc.
- **Phương án dự phòng:** Nếu dính HTTP 429 do đăng nhập lại quá 5 lần/phút, dùng phiên đã đăng nhập sẵn ở Tab 1 hoặc chờ 60 giây rồi tiếp tục.

#### Bước 1.2 (00:35 – 01:00) · Tổng quan sức khỏe hệ thống
- **Lời thoại 1 câu:** *"Toàn bộ container lõi và API đều có healthcheck và xác thực JWT theo vai trò."*
- **Thao tác / Lệnh:** Chuyển sang Terminal chạy:
  ```bash
  scripts/oci/demo.sh health
  ```
- **Kết quả kỳ vọng trên màn hình:** Bảng gọn hiện `lg-postgres`, `lg-api`, `lg-frontend` đều `running/healthy`; `/healthz` HTTP 200; `/api/health` HTTP 200 (`db=reachable`); `/api/predictions` HTTP 200 (`total=...`); `Overall: HEALTHY`.
- **Bằng chứng cần chỉ rõ:** Trạng thái `running/healthy` của 3 container lõi và dòng `Overall: HEALTHY` (không hề in token hay mật khẩu).
- **Phương án dự phòng:** Nếu 1 container đang `starting`, chờ 10 giây rồi chạy lại `demo.sh health`.

---

### Phần 2 — Luồng sử dụng bình thường / NORMAL WORKFLOW (01:00 – 03:00)

#### Bước 2.1 (01:00 – 01:45) · Chọn sinh viên nguy cơ cao & đọc tín hiệu SHAP + hành vi 4 tuần
- **Lời thoại 1 câu:** *"Cố vấn chọn sinh viên đứng đầu hàng đợi nguy cơ cao để xem bằng chứng trước ngày cắt day 27."*
- **Thao tác / Lệnh:** Từ Danh sách ưu tiên (`/`), lọc **Có điểm nguy cơ** (`scored`) hoặc mở trực tiếp URL `high_risk_scored` từ `journey-prep`. Cuộn qua các thẻ **Điểm nguy cơ**, **Thống kê học tập**, **Tín hiệu đóng góp chính** và **Hành vi 4 tuần trước ngày cắt**.
- **Kết quả kỳ vọng trên màn hình:** Hiện badge `Có điểm nguy cơ`, thanh `RiskBar` cao, bảng Linear SHAP kèm giá trị quan sát được của sinh viên + khuyến cáo *"tương quan thống kê, không phải quan hệ nhân quả"*, và biểu đồ cột clicks 4 tuần + timeline bài nộp.
- **Bằng chứng cần chỉ rõ:** Mã giả danh `student_key`, mức đóng góp SHAP từng đặc trưng, và ghi chú cảnh báo không suy diễn nhân quả.
- **Phương án dự phòng:** Nếu thẻ hành vi 4 tuần báo `Không tải được dữ liệu hành vi` (lỗi cục bộ), chỉ rõ trang vẫn hoạt động bình thường nhờ cơ chế lỗi cô lập theo thiết kế.

#### Bước 2.2 (01:45 – 02:30) · Tạo brief tư vấn & chỉnh sửa trực tiếp bởi cố vấn
- **Lời thoại 1 câu:** *"Cố vấn tạo bản tóm tắt tư vấn, sau đó có thể chỉnh sửa nội dung trực tiếp mà vẫn giữ nguyên nguồn trích dẫn."*
- **Thao tác / Lệnh:** Cuộn xuống thẻ **Bản tóm tắt tư vấn (brief)** -> bấm **Tạo bản tóm tắt nhanh** -> sau khi brief xuất hiện, bấm **Chỉnh sửa**, thêm 1 ghi chú ngắn vào phần tóm tắt rồi bấm **Lưu chỉnh sửa**.
- **Kết quả kỳ vọng trên màn hình:** Brief được lưu và hiển thị nhãn `Đã chỉnh sửa bởi cố vấn · <thời điểm>` trong khi `version` giữ nguyên (chỉ tăng khi bấm tạo lại).
- **Bằng chứng cần chỉ rõ:** Badge `Đã chỉnh sửa bởi cố vấn` và dữ liệu lưu thật vào PostgreSQL (không phải mock mode).
- **Phương án dự phòng:** Nếu production chưa cấu hình `LLM_API_KEY`, brief trả về trạng thái `unavailable` (HTTP 200) — vẫn bấm **Chỉnh sửa** và **Lưu chỉnh sửa** bình thường để chứng minh luồng human-in-the-loop.

#### Bước 2.3 (02:30 – 03:00) · Kiểm chứng phân quyền Quản trị & Nhật ký hệ thống
- **Lời thoại 1 câu:** *"Mọi thao tác xem dự đoán, tạo và sửa brief đều được ghi vào nhật ký kiểm toán dành riêng cho vai trò Quản trị."*
- **Thao tác / Lệnh:** Mở Tab 4 (đã đăng nhập `admin@learnguard.vn`) -> mở `/audit` (và lướt qua `/evaluations`).
- **Kết quả kỳ vọng trên màn hình:** Bảng **Nhật ký hệ thống** hiện các bản ghi mới nhất (`prediction_detail`, `brief_generate`, `brief_edit`) kèm thời gian và payload; trang `/evaluations` hiện các scorecard đánh giá tự động.
- **Bằng chứng cần chỉ rõ:** Bản ghi `brief_edit` vừa tạo ở Bước 2.2 và việc tài khoản cố vấn không vào được `/audit` (HTTP 403 / trang *Không có quyền truy cập*).
- **Phương án dự phòng:** Nếu Tab 4 hết phiên, đăng nhập lại `admin@learnguard.vn` hoặc dùng kết quả kiểm tra RBAC từ `scripts/cd/smoke-test.sh`.

---

### Phần 3 — AI bất định & lỗi / AI UNCERTAINTY & FAILURE (03:00 – 05:15)

#### Bước 3.1 (03:00 – 03:50) · Mô hình ML không chắc chắn (`manual_review`) & thiếu dữ liệu (`insufficient_data`)
- **Lời thoại 1 câu:** *"Thay vì ép gán nhãn khi mô hình không tự tin hoặc thiếu dữ liệu, LearnGuard tách rõ hai trạng thái `manual_review` và `insufficient_data`."*
- **Thao tác / Lệnh:**
  1. Mở Tab 2 (URL `manual_review` từ `journey-prep`).
  2. Mở Tab 3 (URL `insufficient_data` từ `journey-prep`).
- **Kết quả kỳ vọng trên màn hình:**
  - Tab 2: Badge `Cần xem xét thủ công · không chắc chắn`, câu giải thích *"Mô hình không chắc chắn về dự đoán (uncertainty cao) — cần cố vấn xem xét thủ công trước khi kết luận"*, mục **Độ không chắc chắn** hiện tỷ lệ `%` cao.
  - Tab 3: Badge `Thiếu dữ liệu · thiếu dữ liệu`, mục **Nhãn dự đoán** hiện `— (chưa gán nhãn)`, câu giải thích *"Chưa đủ dữ liệu điểm/bài tập tại thời điểm cắt nên mô hình không gán nhãn được"*.
- **Bằng chứng cần chỉ rõ:** `StatusBadge` hiển thị cả `status` và `review_reason`, giá trị `Độ không chắc chắn`, và `— (chưa gán nhãn)`.
- **Phương án dự phòng:** Nếu bookmark lỗi, quay về Tab 1 (`/`), chọn bộ lọc trạng thái **Cần xem xét thủ công** hoặc **Thiếu dữ liệu** rồi bấm vào dòng đầu tiên.

#### Bước 3.2 (03:50 – 04:50) · Lỗi nhà cung cấp LLM -> thoái lui an toàn (`fallback_review`)
- **Lời thoại 1 câu:** *"Khi nhà cung cấp LLM gặp sự cố kết nối, backend tuyệt đối không trả lỗi 500 hay bịa phân tích mà chuyển sang chế độ `fallback_review` minh bạch."*
- **Thao tác / Lệnh:**
  1. Trong Terminal chạy:
     ```bash
     scripts/oci/demo.sh llm-fail on
     ```
  2. Quay lại Tab 2 (hoặc Tab 1 -> hồ sơ sinh viên) -> bấm **Tạo bản tóm tắt nhanh** (hoặc **Tạo lại brief (version + 1)**).
  3. Ngay sau khi quay xong cảnh báo đỏ, chạy lệnh khôi phục trong Terminal:
     ```bash
     scripts/oci/demo.sh llm-fail off
     ```
- **Kết quả kỳ vọng trên màn hình:**
  - Terminal in `llm-fail ENABLED` (chỉ recreate container `api`, `LLM_API_BASE=http://127.0.0.1:9`, timeout 3s).
  - Trên UI (sau ~1–3 giây): API trả HTTP 200 (không 500), tiêu đề brief ghi `Brief dự phòng — LLM không khả dụng`, hiện khung cảnh báo đỏ (`role="alert"`): *"Brief dự phòng — LLM không khả dụng. Nội dung dưới đây do hệ thống sinh theo mẫu, KHÔNG phải phân tích của mô hình ngôn ngữ..."*, mục **Hạn chế** ghi rõ lý do `llm_error (...)`.
- **Bằng chứng cần chỉ rõ:** Khung cảnh báo đỏ `Brief dự phòng — LLM không khả dụng` và mục **Hạn chế** nêu đúng `llm_error`.
- **Phương án dự phòng:** Nếu UI đang cache trạng thái cũ, bấm **Tạo lại brief (version + 1)** một lần nữa để thấy `version` tăng và khung cảnh báo đỏ xuất hiện; nhớ luôn chạy `llm-fail off` sau đó.

#### Bước 3.3 (04:50 – 05:15) · Cổng kiểm soát dữ liệu & mô hình (Data/Model Gates) trên stack Always-On
- **Lời thoại 1 câu:** *"Ở tầng pipeline ML luôn chạy, lịch xoay vòng 6 giờ liên tục cập nhật dữ liệu mới trên Airflow/MLflow/Grafana, và tôi kích hoạt trực tiếp một lượt dữ liệu lỗi để chứng minh cổng cách ly hoạt động theo thời gian thực."*
- **Thao tác / Lệnh:**
  1. Mở Tab 5 (Airflow `learnguard_drift_retrain` / `learnguard_demo_scheduler` -> chuyển nhanh sang MLflow `learnguard-demo` và Grafana) để chỉ các lượt chạy định kỳ mới nhất (`sched-*`, bao gồm nhánh `quarantine` và `rejected`).
  2. Chuyển sang Terminal và kích hoạt 1 lượt mới trực tiếp (chạy nhanh nhất vì dừng ở `data_contract_gate` -> `quarantine`):
     ```bash
     scripts/oci/demo.sh scenario corrupted_feed_quarantine
     ```
- **Kết quả kỳ vọng trên màn hình:** Terminal in `Scheduled corrupted_feed_quarantine id=...` và `Stream replay sent`; trên Tab 5 Airflow xuất hiện ngay run mới đang đi qua `stream_ingest_sensor` -> `data_contract_gate` -> `quarantine`, đồng thời champion đang phục vụ giữ nguyên.
- **Bằng chứng cần chỉ rõ:** Lịch sử các lượt chạy định kỳ `sched-*` mới nhất trên Airflow/Grafana/MLflow cộng với run ID mới vừa kích hoạt trực tiếp.
- **Phương án dự phòng:** Nếu run vừa kích hoạt còn ở bước `stream_ingest_sensor` khi chạm mốc 05:15, chỉ rõ run ID đang chạy trong Airflow Grid rồi chuyển sang Phần 4 đúng giờ.

---

### Phần 4 — Lỗi hệ thống & phục hồi / SYSTEM FAILURE & RECOVERY (05:15 – 07:00)

#### Bước 4.1 (05:15 – 06:00) · Gây lỗi có kiểm soát `lg-api`, phát hiện sự cố và phục hồi
- **Lời thoại 1 câu:** *"Bây giờ tôi mô phỏng sự cố dừng container API bằng lệnh có chốt bảo vệ `--yes`, quan sát cách hệ thống phát hiện và khôi phục mà không mất dữ liệu."*
- **Thao tác / Lệnh:**
  1. Chạy nhanh không có `--yes` (5 giây) để chứng minh chốt an toàn từ chối:
     ```bash
     scripts/oci/demo.sh fault api
     ```
  2. **Luồng chính, mô phỏng sự cố thật (tự lành):** gửi SIGKILL tới tiến trình chính của API trên host, hệ thống tự khởi động lại nhờ `restart: unless-stopped`:
     ```bash
     scripts/oci/demo.sh fault api --crash --yes
     scripts/oci/demo.sh health      # chạy lại sau 2-3 giây: DEGRADED rồi tự về HEALTHY, không cần can thiệp
     ```
  3. Chuyển sang Tab 1 và tải lại trang (`F5`) ngay sau khi gây lỗi để thấy lỗi thoáng qua từ Nginx/UI (HTTP 502 / `ErrorState`), tải lại lần nữa khi `health` đã `HEALTHY` để thấy ứng dụng trở lại.
  4. **Phương án thứ hai, dừng có chủ đích (cần phục hồi thủ công):** chỉ dùng khi cần cho thấy trạng thái lỗi kéo dài lâu hơn:
     ```bash
     scripts/oci/demo.sh fault api --yes
     scripts/oci/demo.sh health      # lg-api exited, /api/health 502, DEGRADED
     scripts/oci/demo.sh recover
     scripts/oci/demo.sh health
     ```
  5. Tải lại Tab 1 (`F5`) để thấy ứng dụng hoạt động bình thường trở lại.
- **Kết quả kỳ vọng trên màn hình:**
  - `fault api` không có `--yes` bị từ chối (`REFUSED`).
  - Sau `fault api --yes`: `demo.sh health` báo `lg-api exited`, `/api/health HTTP 502`, `Overall: DEGRADED`, trong khi `/healthz` của Nginx vẫn HTTP 200 và `lg-postgres` vẫn `running/healthy`.
  - Sau `recover`: `lg-api` khởi động lại, chờ tới `healthy`, `demo.sh health` quay lại `Overall: HEALTHY` và UI tải lại bình thường.
- **Bằng chứng cần chỉ rõ:** Sự chuyển đổi `HEALTHY` -> `DEGRADED` -> `HEALTHY`, dữ liệu trong PostgreSQL còn nguyên, và giải thích rõ: crash bất ngờ sẽ tự khởi động lại nhờ `restart: unless-stopped`, còn `docker stop` và `docker kill` được Docker coi là dừng thủ công và cần `demo.sh recover`; trên tầng giám sát, Prometheus đã có rule `LGContainerDown` (`deploy/mlops/alerts.yml`, độ trễ ~3,5 phút qua cAdvisor).
- **Phương án dự phòng:** Nếu `lg-api` mất hơn 15 giây để `healthy`, tiếp tục thuyết minh phần sự cố thực tế ở Bước 4.2 trong lúc `recover` đang chờ.

#### Bước 4.2 (06:00 – 07:00) · Bài học từ sự cố triển khai thật của dự án (`28ae90a` -> PR `#16`)
- **Lời thoại 1 câu:** *"Trong quá trình vận hành thật, chúng tôi cũng gặp một sự cố deploy ở commit `28ae90a` giúp củng cố cơ chế smoke test và auto-rollback."*
- **Thao tác / Lệnh:** Mở ngắn gọn `scripts/cd/smoke-test.sh` hoặc nói trực tiếp trên nền màn hình `demo.sh health` xanh:
  - **Chuyện đã xảy ra:** Đợt deploy commit `28ae90a` kéo thành công image ARM64, chạy migration, seed tài khoản và qua 17/18 bài kiểm tra smoke, nhưng **thất bại ở bài 18/18** (`/api/evaluations` trả HTTP 403) vì smoke test khi đó dùng token `advisor` thay vì `admin`.
  - **Lỗi thứ hai lộ ra khi rollback:** `deploy-do.sh` lúc đó sao chép `.env` vào `last_good_release.env` **trước khi** kéo image và chạy smoke test, khiến rollback tự động trỏ nhầm vào digest chưa từng chạy thành công.
  - **Cách khắc phục (PR `#16`, commit `b8c8bd2`):** Tách kiểm tra `/api/evaluations` dùng token `admin` (200) và kiểm chứng `advisor` bị chặn (403); chỉ cập nhật `last_good_release.env` **sau khi smoke test pass hoàn toàn**; đồng thời tăng thời gian chờ OCI Run Command agent lên 600s.
- **Kết quả kỳ vọng trên màn hình:** Người xem thấy sự gắn kết giữa bài diễn tập fault/recover và kinh nghiệm vận hành thực tế.
- **Bằng chứng cần chỉ rõ:** Trích đúng commit `28ae90a` và PR `#16` (`b8c8bd2`).
- **Phương án dự phòng:** Đọc gọn trong 45 giây nếu đồng hồ đã chạm 06:15.

---

### Phần 5 — Điểm nổi bật & giới hạn trung thực (07:00 – 08:00)

#### Bước 5.1 (07:00 – 08:00) · Tổng kết kiến trúc & giới hạn hiện tại
- **Lời thoại 1 câu:** *"LearnGuard ưu tiên an toàn vận hành và minh bạch AI: dữ liệu giả danh, RBAC JWT, thoái lui an toàn khi ML bất định hay LLM lỗi, và phát hành ARM64 theo digest có auto-rollback."*
- **Thao tác / Lệnh:** Giữ màn hình ở Tab 1 (hồ sơ sinh viên hoặc hàng đợi) / Tab 5 (Grafana) trong khi tóm tắt:
  - **Điểm nổi bật:**
    - Không lưu/gửi PII trực tiếp (`student_key` băm một chiều), PostgreSQL nằm trong mạng nội bộ `lg_backend_net` không mở cổng ra ngoài.
    - 4 trạng thái dự đoán rõ ràng (`scored`, `manual_review`, `insufficient_data`, `no_prediction`) + SHAP có khuyến cáo không nhân quả + LLM `fallback_review` không bao giờ trả 500.
    - CI/CD ARM64 gắn digest, smoke test 18 bước, auto-rollback chỉ ghi nhận bản tốt sau khi smoke pass.
  - **Giới hạn trung thực:**
    - Triển khai trên **1 VM đơn** (không phải cụm HA); mất VM sẽ gián đoạn dịch vụ dù IP tĩnh và ổ dữ liệu vẫn giữ được.
    - Dữ liệu production là bộ OULAD ngoại tuyến tại **cutoff day 27**; luồng Kafka/Airflow thời gian thực chạy trên trình mô phỏng OULAD ở profile `demo`.
    - `LLM_API_KEY` mặc định để trống trên production (`unavailable`) trừ khi cấu hình key hoặc bật `llm-fail on` để trình diễn `fallback_review`.
    - Nút Accept/Reject cho brief mới có ở REST API, UI hiện hỗ trợ tạo, chỉnh sửa và chat trợ lý; alert `LGContainerDown` qua cAdvisor có độ trễ ~3,5 phút nên cần kết hợp `demo.sh health` / `smoke-test.sh`.
- **Kết quả kỳ vọng trên màn hình:** Kết thúc gọn đúng hoặc dưới mốc 08:00.
- **Bằng chứng cần chỉ rõ:** Không phóng đại tính năng; mọi giới hạn khớp với [COVERAGE.md](COVERAGE.md).
- **Phương án dự phòng:** Rút gọn phần liệt kê giới hạn thành 3 ý chính nếu còn dưới 30 giây.

---

## 3. Quy trình diễn tập & Go/No-Go trước khi bấm quay

Chạy 1 lượt nháp trọn vẹn (đo thời gian bằng đồng hồ bấm giờ) trước khi quay thật:

| Hạng mục kiểm tra | Tiêu chí GO | Nếu NO-GO |
| --- | --- | --- |
| `scripts/oci/demo.sh doctor` | Thoát mã `0`, `Doctor result: PASS` (đủ cờ `ENABLE_MLOPS=true`/`ENABLE_DEMO=true`, 13 khóa `.env`, RAM/disk đủ, toàn bộ 19 container khỏe, 4 route UI trả `401`, Prometheus rule & Alertmanager OK, active champion đọc được) | Xem dòng `[FAIL]` trong đầu ra `doctor` và xử lý theo [MLOPS-ENABLE.md](MLOPS-ENABLE.md) trước khi quay. |
| `scripts/oci/demo.sh health` | 3 container lõi `running/healthy`, `/healthz` 200, `/api/health` 200 (`db=reachable`), `/api/predictions` 200, `Overall: HEALTHY`, **không** có dòng `LLM fault override: ACTIVE` | Chạy `demo.sh llm-fail off` và `demo.sh recover`, kiểm tra lại. |
| `scripts/oci/demo.sh journey-prep` | In đủ 3 URL (`high_risk_scored`, `manual_review`, `insufficient_data`) và không in mật khẩu/JWT | Kiểm tra `.app-accounts` và dữ liệu DB trước khi quay. |
| Lượt thử `llm-fail on` -> UI -> `llm-fail off` | Brief trả về khung đỏ `Brief dự phòng — LLM không khả dụng` trong < 5 giây, sau `off` trở lại bình thường | Không quay phần LLM lỗi cho tới khi kiểm tra log `lg-api`. |
| Lượt thử `fault api --crash --yes` -> `health` | `health` báo `DEGRADED` rồi tự về `HEALTHY` trong < 30 giây nhờ `restart: unless-stopped` | Kiểm tra RAM/disk trên VM (`free -h`, `df -h`). |
| Tổng thời lượng nháp | **7 phút 00 giây – 7 phút 45 giây** (dư ≥ 15 giây dự phòng) | Cắt bớt thời gian cuộn trang hoặc rút gọn phần liệt kê giới hạn ở Bước 5.1. |

---

## 4. Reset sạch giữa các lượt quay (Between Takes)

Sau mỗi lượt quay hỏng hoặc trước khi quay lại từ đầu, chạy đúng thứ tự (stack MLOps + demo vẫn luôn chạy, không cần `down`/`up`):

```bash
scripts/oci/demo.sh llm-fail off
scripts/oci/demo.sh recover
scripts/oci/demo.sh doctor
scripts/oci/demo.sh health
```

Chỉ khi muốn xóa sạch toàn bộ dữ liệu demo cũ giữa các buổi lớn mới chạy bảo trì `demo.sh reset all` rồi `demo.sh up` (xem [MLOPS-ENABLE.md](MLOPS-ENABLE.md)).

Xác nhận `demo.sh doctor` trả `Doctor result: PASS`, `demo.sh health` trả `Overall: HEALTHY` và **không** còn `LLM fault override: ACTIVE` rồi mới quay take tiếp theo.

---

## 5. Rủi ro khi quay & cách phòng tránh

| Rủi ro | Cách phòng tránh |
| --- | --- |
| **Lộ mật khẩu, `.env`, `.app-accounts` hoặc JWT trên video** | Không bao giờ `cat` file bí mật trong cửa sổ quay. `demo.sh doctor`, `journey-prep` và `health` được thiết kế không bao giờ in mật khẩu hay token. |
| **Dừng nhầm cơ sở dữ liệu (`fault db`) khi chưa diễn tập** | **Không dùng `fault db` trong lúc quay chính thức** trừ khi đã diễn tập kỹ — dừng PostgreSQL làm đứt kết nối toàn bộ API và mất thời gian khởi động lại lâu hơn. Luôn ưu tiên `fault api --crash --yes`. |
| **Quên tắt `llm-fail on` sau lượt quay** | Luôn chạy `demo.sh llm-fail off` ngay cuối Bước 3.2 và kiểm tra `demo.sh health` (cảnh báo `LLM fault override: ACTIVE` sẽ hiện nếu quên tắt). |
| **Dính giới hạn đăng nhập Nginx (`429 Too Many Requests`)** | Nginx giới hạn `5 req/phút` (+ burst 5) tại `/api/auth/login` và `10 req/giây` (+ burst 120) trên 4 UI MLOps/demo. Đăng nhập sẵn trước khi bấm quay và hạn chế đăng xuất/đăng nhập liên tục giữa các take. |
| **Lượt chạy định kỳ 6 giờ trùng đúng lúc bấm quay** | Chạy `demo.sh doctor` để xem thời điểm lượt định kỳ gần nhất; nếu sắp tới giờ chạy hoặc muốn giữ tải CPU yên tĩnh trong 8 phút quay, tạm dừng lịch bằng `docker exec lg-airflow-scheduler airflow variables set demo_schedule_enabled false` rồi bật lại `true` sau khi quay xong. |
