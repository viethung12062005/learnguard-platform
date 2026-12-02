# Trình diễn LearnGuard trong 18 phút

> **Cần kịch bản quay video 8 phút của hệ thống chạy thật?** Xem [VIDEO-RUNBOOK.md](VIDEO-RUNBOOK.md) (kèm hướng dẫn vận hành thường trực [MLOPS-ENABLE.md](MLOPS-ENABLE.md) và ma trận kiểm chứng [COVERAGE.md](COVERAGE.md)). Tài liệu bên dưới là phiên bản trình diễn dài 18 phút chuyên sâu về hạ tầng, Kafka và Airflow.

## Chuẩn bị trước giờ

- Mở sẵn PR có CI xanh, run của workflow Release/CD, một bản tóm tắt Infrastructure `plan`, và ứng dụng tại `https://<host>/`. Kiểm tra `/healthz` trả HTTP 200.
- Stack MLOps + demo chạy **thường trực** (`ENABLE_MLOPS=true`, `ENABLE_DEMO=true` trong `.env`, xem [MLOPS-ENABLE.md](MLOPS-ENABLE.md)). Chạy `scripts/oci/demo.sh doctor` để kiểm tra go/no-go và dùng `status` để xem container cùng lần chạy ML gần nhất. Đăng nhập trước vào `/grafana/`, `/mlflow/`, `/airflow/` và `/kafka/`.
- Prepare the production champion before enabling `ENABLE_DEMO=true`. `demo.sh up` (được gọi tự động khi deploy và idempotent) copies its release and drift baseline into `artifacts-demo`. Demo predictions go to `learnguard_demo`. Find demo runs in the `learnguard-demo` MLflow experiment (bao gồm cả các lượt xoay vòng định kỳ 6 giờ `sched-*`).
- Chạy thử ba scenario, lưu run ID và chụp Graph, Kafka, Grafana và MLflow. Xác nhận thứ tự outcome và thời gian trên VM. Nếu dùng lại ảnh, nói rõ đó là bằng chứng từ lần chạy thử.

## Kịch bản

| Thời lượng | Thao tác và lời dẫn |
| --- | --- |
| 00:00–03:00 | Mở **Infrastructure on OCI**. Chạy `plan` hoặc mở bản tóm tắt đã chuẩn bị để chỉ ra địa chỉ resource và hành động. Mở danh sách `pause` / `resume` và giải thích pause giải phóng A1 bằng cách xoá VM và boot volume, giữ IP và ổ dữ liệu. Dùng run đã ghi sẵn để minh họa thao tác pause/resume. |
| 03:00–05:00 | Mở PR, tab Checks, CI DE, rồi Release/CD. Chỉ image ARM64 theo digest và bước OCI Run Command. Mở app và trình bày một màn hình cảnh báo sớm có dữ liệu. |
| 05:00–10:00 | Dispatch `gradual_covariate_drift` with the default week 3 and magnitude 1.0. Follow `demo-gh-<run-id>-<attempt>` in Kafka UI, Airflow **Graph**, and the `learnguard-demo` MLflow experiment. Show the drift report and the demo champion if the challenger passes the gates. Use a rehearsal run if training is still in progress. |
| 10:00–13:00 | Dispatch `corrupted_feed_quarantine`. Xem bản ghi lỗi trong `lg.vle.events.dlq`, manifest và nhánh `quarantine`. Chỉ sự kiện pipeline và thông báo `LGDemoPipelineEvent` mà task `notify` gửi tới Alertmanager. Đối chiếu champion trước và sau. |
| 13:00–16:00 | Dispatch `rejected_challenger_guard`. Use the evaluation and MLflow run to show which gate rejected the challenger and whether the demo champion stayed in place. |
| 16:00–18:00 | Tóm tắt hành trình của một run ID từ Kafka tới Airflow, artifact và dashboard. Dùng `status` để đối chiếu lần chạy ML mới nhất. Trả lời câu hỏi bằng [CHEATSHEET.md](CHEATSHEET.md). |

Ba outcome ở trên là mục tiêu của kịch bản. Kết quả thực tế phụ thuộc champion, tập dữ liệu tái dựng, cổng chất lượng và trạng thái VM. Việc đạt được các outcome **cần kiểm tra trên VM**.

## Reset giữa các lượt

1. Chờ run đang hoạt động kết thúc trong Airflow. Dùng **scenario** mới để có ID mới. Khi chạy CLI trực tiếp, bỏ `--run-id` hoặc dùng một ID chưa dùng.
2. Use `scripts/oci/demo.sh reset RUN_ID` on the VM to stop the profile, clear
   demo artifacts and predictions, and remove that run's lake files. Use
   `reset all` to clear every lake run. Kafka and Airflow history remain.
3. Run `up` to seed the current production champion again. Choose a fresh
   run ID for the next scenario.

## Nếu buổi demo gặp lỗi

| Dấu hiệu | Kiểm tra nhanh | Cách tiếp tục trình bày |
| --- | --- | --- |
| Resume thiếu A1 capacity hoặc Run Command không nhận lệnh | Xem instance OCID, trạng thái agent, IAM và workflow summary. | Dùng plan và lịch sử CD đã lưu. |
| `up` báo thiếu RAM hoặc lỗi container | Xem `free -h`, `status` và file `/var/log/learnguard/demo-*.log` mà workflow báo. | Mở ảnh các UI từ run thử. |
| `/airflow/` hoặc `/kafka/` trả 401, 404 hay 502 | Xem cấu hình Basic Auth, prefix và trạng thái upstream. | Trình bày Graph hoặc topic đã lưu, rồi đối chiếu CLI status. |
| Sensor chờ lâu | Xem producer/consumer, topic init và manifest có đúng run ID. | Dùng manifest và Graph của run thử để kể đường đi của dữ liệu. |
| Retrain còn chạy hoặc outcome khác kỳ vọng | Xem từng task, drift decision, evaluation và champion pointer. | Giải thích quyết định thực tế, rồi mở bằng chứng của run thử. |
| Chưa thấy cảnh báo | Xem task `notify`, topic pipeline, rule timing và Alertmanager receiver. | Hiển thị sự kiện Kafka và trace alert đã lưu. |

Xem chi tiết vận hành trong [runbook OCI](../../runbooks/deploy-oci.md).
