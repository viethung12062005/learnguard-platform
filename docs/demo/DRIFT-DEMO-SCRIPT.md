# Kịch bản quay drift và retrain (180 giây)

Dành cho người dẫn video. Thời gian dưới đây là phân bổ cảnh, không phải thời gian chạy hệ thống. Dữ liệu OULAD được phát lại theo tuần và chủ động chèn drift; phát hiện, cách ly và quyết định là cơ chế thật. Demo dùng `artifacts-demo`, cơ sở `learnguard_demo` và experiment `learnguard-demo`, tách khỏi ứng dụng và champion production. Kỳ vọng vận hành là stack chạy liên tục và lịch Airflow xoay vòng năm kịch bản; **nhánh mã này chưa chứng minh lịch đó**: DAG demo đặt `schedule=None`. Xác nhận lịch ngoài DAG trên VM trước khi nói đã có lịch.

## Chuẩn bị trước khi quay

- Đăng nhập sẵn `/airflow/`, `/mlflow/`, `/kafka/`, `/grafana/` và ứng dụng qua hostname HTTPS; không đưa thông tin đăng nhập lên hình. Chạy `scripts/oci/demo.sh status` và `scripts/oci/demo.sh health` trên VM, kiểm tra sức khỏe và ghi số `total` của `/api/predictions`. Ghi lại định danh active release production từ nguồn đã được vận hành xác nhận; `demo.sh` không có lệnh đọc riêng con trỏ production.
- Trên Airflow: **DAGs → learnguard_drift_retrain → Runs**, chọn lần hoàn tất mới nhất của từng `gradual_covariate_drift`, `corrupted_feed_quarantine`, `rejected_challenger_guard`; kiểm tra cấu hình `scenario` và ghi DAG run ID, thời gian, kết quả và champion trước/sau. Chuẩn bị sẵn tab Graph, log và scorecard. `status` chỉ báo lần demo ML cuối, không tìm được lần cuối theo từng scenario; không có lệnh đó trong `demo.sh`.
- Chuẩn bị ảnh hoặc tab đã kiểm chứng cho `LGDriftHigh`, bản ghi DLQ, ba scorecard, alias và production trước/sau. Xác nhận gate thực sự thất bại ở lần rejected; không đoán tên gate. Xác nhận số production không đổi trong khoảng quay; hệ thống production có thể tự thay đổi bởi hoạt động khác.
- Năm tên hợp lệ: `baseline_no_drift`, `gradual_covariate_drift`, `new_semester_cohort`, `corrupted_feed_quarantine`, `rejected_challenger_guard`. Mặc định phát lại 4 tuần, `--week 3`, `--magnitude 1.0`; tuần 1–4, magnitude > 0 và ≤ 10. Scenario rejected tự đặt `force_retrain`.

## Timeline

| Thời gian | Màn hình | Thao tác | Lời thoại | Bằng chứng chỉ vào | Dự phòng |
| --- | --- | --- | --- | --- | --- |
| 0:00–0:20 | Production và sơ đồ cách ly | Mở ứng dụng, xem số dự đoán; đối chiếu active release đã ghi. | “Ta phát lại OULAD có chèn drift trên bản demo riêng; production vẫn phục vụ bình thường.” | `total`, active release production trước quay; `artifacts-demo`, `learnguard_demo`, `learnguard-demo` | Dùng ảnh trước quay có giờ; nếu thiếu một giá trị, nói chưa xác minh. |
| 0:20–0:30 | Terminal | Chạy `scripts/oci/demo.sh scenario gradual_covariate_drift`; lưu ID dòng `Scheduled`. | “Tôi khởi chạy một lần gradual mới; việc phát lại là mô phỏng.” | `Scheduled gradual_covariate_drift id=...` | Nếu không nhận ID, chuyển sang run hoàn tất đã chuẩn bị. |
| 0:30–0:45 | Airflow | Mở Graph của run mới; nếu đang chạy, chuyển tab run gradual đã hoàn tất. | “Sensor đợi dữ liệu, contract kiểm tra chất lượng trước khi đo drift.” | `stream_ingest_sensor`, `data_contract_gate`, `drift_check` | Giải thích theo Graph lần hoàn tất. |
| 0:45–1:05 | Airflow và scorecard | Mở log/XCom `drift_check`, sau đó `retrain` và artifacts của run hoàn tất. | “Drift đủ mạnh cho phép huấn luyện lại; ba cổng vẫn phải đánh giá challenger.” | `DRIFT_RETRAIN_RECOMMENDED`, `max_psi`, `eval_data.json`, `eval_ml.json`, `eval_behavioral.json` | Dùng scorecard đã lưu; nếu PSI không vượt 0.20, không khẳng định vượt ngưỡng. |
| 1:05–1:20 | Airflow và MLflow | Mở `promote_or_reject`, experiment `learnguard-demo` và artifact của run; so sánh release trước/sau. | “Nếu các cổng cho phép, release mới được promote; champion demo thay đổi.” | `promoted`, `PROMOTE_CHALLENGER`, `active_release.json`, `release.manifest.json` | Chỉ nói kết quả quan sát được; alias registry demo có thể không hiển thị ở UI MLflow công khai. |
| 1:20–1:35 | Grafana | **Dashboards → ML Health → Maximum PSI / Maximum PSI over time**; mở cảnh báo nếu có. | “PSI cho thấy độ dịch chuyển; cảnh báo cần duy trì điều kiện đủ lâu.” | `Maximum PSI`, `LGDriftHigh` nếu thực sự firing | Chỉ panel hoặc ảnh alert đã xác nhận, không giả vờ alert đang firing. |
| 1:35–1:55 | Kafka và Airflow | Kafka → topic `lg.vle.events.dlq`, tìm ID run corrupted; Airflow mở Graph run tương ứng. | “Feed lỗi đi vào DLQ; cổng chất lượng cách ly dữ liệu.” | `lg.vle.events.dlq`, `data_contract_gate`, `quarantine` | Mở báo cáo chất lượng đã lưu; không nói có DLQ nếu không thấy. |
| 1:55–2:10 | Airflow | Mở kết quả `quarantine` và so sánh champion demo trước/sau run corrupted. | “Dữ liệu bị cách ly nên không đưa challenger lên phục vụ.” | `quarantined`, champion trước/sau | Dùng bằng chứng đã ghi; thiếu thì nói chưa xác minh. |
| 2:10–2:35 | Airflow và MLflow | Mở run rejected, log `retrain` và ba scorecard; chỉ gate có `fail`. | “Challenger bị từ chối tại gate được đánh dấu; champion được giữ lại.” | `REJECT_CHALLENGER_KEEP_CHAMPION`, `rejected`, gate `fail`, champion trước/sau | Nếu không thấy gate, nói chưa xác định gate và không nêu tên. |
| 2:35–2:50 | Production | Quay lại cùng màn hình và cùng nguồn active release như đầu cảnh. | “Đối chiếu trước và sau: release và số dự đoán production như đã ghi.” | active release và `total` sau quay | Nếu khác hoặc thiếu, đọc đúng số quan sát, không kết luận không đổi. |
| 2:50–3:00 | Màn hình kết quả | Giữ kết quả hoặc dùng thời gian đệm chuyển tab. | “Cơ chế quyết định thật được trình diễn trên dữ liệu phát lại có kiểm soát.” | ID run và kết quả đã xác nhận | Dùng thời gian đệm này khi chuyển màn hình chậm. |

## Theo dõi run và đọc màn hình

Trong lúc run mới còn chạy: “Hệ thống đang chờ dữ liệu và kiểm tra từng bước; tôi dùng lần hoàn tất gần nhất để giải thích kết quả, rồi quay lại lần mới.” Khi hoàn tất mở Graph, `data_contract_gate`, `drift_check`, `branch_on_drift`, `retrain`, `promote_or_reject` và `notify`, rồi đối chiếu kết quả thực tế. Các nhánh khác là `quarantine` và `no_action`; task bị bỏ qua không đồng nghĩa thất bại.

Lấy DAG run ID từ dòng `Scheduled ... id=...`; trong Airflow chọn DAG và run đó qua danh sách Runs → Graph. Đường dẫn gốc là `/airflow/`; mẫu URL chi tiết của từng run cần xác nhận trên VM, không tự dựng. ID worker ML khác DAG run ID: mở log/XCom `drift_check` hoặc `retrain` để lấy `run_id` tương ứng. Trong MLflow mở experiment `learnguard-demo`, lọc `params.run_id = '<worker-run-id>'`; chọn run để xem params, metrics và artifacts. Nếu không thấy ID, tìm theo thời gian và xác nhận trong log trước khi khẳng định trùng run. Kafka UI mở `lg.pipeline.events` và tìm `sim_run_id`; dữ liệu ở `lg.vle.events`, `lg.registrations`, lỗi ở `lg.vle.events.dlq`. Grafana chọn khoảng thời gian bao gồm lúc run hoàn tất; panel phản ánh metric theo thời gian, không bảo đảm lọc theo run ID.

- Airflow Graph biểu diễn thứ tự và nhánh; xem chú giải trạng thái của UI để phân biệt thành công, đang chạy, lỗi và skipped. `data_contract_gate` có thể đi thẳng `quarantine`; nếu qua gate, `branch_on_drift` chọn retrain, quarantine hoặc no action.
- PSI ≤ 0.10 không tự chứng minh mọi kiểm tra đều tốt; 0.10 < PSI ≤ 0.20 là vùng cảnh báo, PSI > 0.20 là tín hiệu mạnh, còn quyết định phụ thuộc chất lượng/ngữ nghĩa và các điều kiện khác. `NO_DRIFT` giữ champion; `DATA_QUALITY_OR_SEMANTIC_FAILURE` cách ly. Drift được phép retrain có thể khiến check `drift_vs_baseline` chuyển từ fail sang warn trong scorecard dữ liệu.
- MLflow run là bản ghi thí nghiệm: `mode`, `run_id`, `cutoff_day`, `snapshot_version`, `split_definition`, `thresholds`; metrics gồm `max_psi`, `scored_rows` và các metric `validation.*` khi có. Tags gồm `status`, `outcome`, và có thể có `git_sha`, `image_digest`. Tracking là best effort, có thể thiếu. Registry tên `learnguard-risk-model` dùng `champion`, `previous`, `challenger`; demo trỏ registry riêng, nên `/mlflow/` không nhất thiết cho xem alias demo. Không khẳng định alias đã đổi nếu chưa xem được registry đó.
- `ML Health` có `Drift decision`, `Maximum PSI`, `Last pipeline outcome`, `Active champion`, `Predictions in latest batch`. Các panel dùng nguồn metrics được cấu hình; phải xác nhận chúng đang chỉ demo hay production trước khi gắn panel với run demo. `LGDriftHigh` warning khi PSI > 0.10 và ≤ 0.20, critical khi > 0.20, mỗi điều kiện `for: 5m`; `LGChallengerRejected` khi outcome rejected `for: 1m`. Alert có thể chưa firing do thời gian chờ và scrape.
- Khi promote, pointer `model-releases/active_release.json` cập nhật và giữ `previous_release`; release có `release.manifest.json`. Lịch sử ghi `pipeline-runs/history.jsonl` và `pipeline-runs/last_run.json`. Đây là artifacts trong bản demo khi chạy DAG demo.

## Thời gian và giới hạn

| Thành phần | Giới hạn trong mã / thời lượng |
| --- | --- |
| Toàn bộ phần video | 180 giây, gồm 10 giây đệm; không phải cam kết hoàn thành run. |
| Sensor | Kiểm tra mỗi 10 giây, timeout 600 giây. |
| ML task | `timeout=3600` và `execution_timeout` 1 giờ; không phải thời gian chạy thực tế. |
| Retry mặc định DAG | 1 retry, cách 20 giây; ML task đặt `retries=0`. |
| Tracking MLflow | Metadata 8 giây, upload mặc định 60 giây, finalize 8 giây; upload có thể cấu hình. |
| Phát lại, chờ lịch, huấn luyện, UI, chuyển tab, scrape và hiển thị alert | đo khi tập dượt; lịch xoay vòng chưa thấy trong DAG này. |

## Sự cố trong lúc quay

| Tình huống | Cách xử lý |
| --- | --- |
| UI chậm | Chuyển sang tab hoặc ảnh đã xác nhận cùng run; ghi thời điểm. |
| Task còn chạy | Dùng lời thoại chờ và run hoàn tất; không khẳng định kết quả run mới. |
| Không tìm thấy run ID | Kiểm tra dòng `Scheduled`, danh sách Runs và log; dùng run đã lưu, không ghép ID DAG với ID worker. |
| Alert chưa firing | Nêu điều kiện `for` và độ trễ scrape; chỉ panel hoặc ảnh alert đã xác minh. |
| Registry demo không truy cập từ UI | Dùng pointer và lịch sử demo đã kiểm chứng; ghi alias là chưa xác minh. |
| Số production thay đổi | Công bố số thực tế, không nói không đổi. |

## Cần bổ sung / đo khi tập dượt

1. Lệnh trong `demo.sh` tìm lần hoàn tất mới nhất theo từng scenario chưa tồn tại; hiện phải chọn bằng Airflow UI. Xác minh lịch xoay năm scenario và URL chi tiết run trên VM.
2. Cách đọc active release production và registry alias demo qua giao diện được phép; xác nhận Grafana/exporter đang trỏ nguồn nào. Đo thời lượng thực tế và chuẩn bị bằng chứng alert, gate lỗi, DLQ và trước/sau production.
3. Có **8 nhóm khẳng định cần kiểm chứng trên VM**: lịch xoay vòng; run hoàn tất theo ba scenario; kết quả live; DLQ; gate thất bại; alias demo; nguồn Grafana/alert; active release và số prediction production trước/sau. Không xem các kỳ vọng này là kết quả đã quan sát.

## Kiểm tra tài liệu

Đã kiểm tra 16 liên kết tương đối tồn tại và đối chiếu 51 tên trọng yếu (task, scenario, topic, quyết định, artifact, alias, alert và panel) bằng so khớp chuỗi với các tệp trong bảng nguồn. Đây là kiểm tra tĩnh, không chứng minh kết quả trên VM.

## Nguồn

| Nội dung | Mã nguồn |
| --- | --- |
| DAG, nhánh, thời gian, DB và experiment | [DAG demo](../../airflow/dags/learnguard_drift_retrain.py), [định nghĩa DAG](../../airflow/dags/lg_dag.py), [hàm nhánh](../../airflow/dags/lg_common.py) |
| Lệnh, tên scenario và mặc định | [demo.sh](../../scripts/oci/demo.sh), [stream contract](../../deploy/streaming/contract.py) |
| Topics và DLQ | [topics.sh](../../deploy/streaming/topics.sh), [consumer](../../deploy/streaming/consumer.py) |
| Quyết định, ngưỡng, gate và release | [drift monitor](../../deploy/ml/drift_monitor.py), [retrain pipeline](../../deploy/ml/retrain_pipeline.py) |
| MLflow, aliases, lịch sử | [tracking](../../deploy/ml/mlflow_tracking.py), [retrain pipeline](../../deploy/ml/retrain_pipeline.py), [cấu hình registry demo](../../deploy/digitalocean/docker-compose.demo-airflow.yml) |
| Panel, alert và thời gian chờ | [ML Health](../../deploy/mlops/grafana/dashboards/ml-health.json), [alerts](../../deploy/mlops/alerts.yml) |
| Đường dẫn UI và health | [runbook video](VIDEO-RUNBOOK.md), [demo.sh](../../scripts/oci/demo.sh) |
