# Hỏi đáp buổi demo LearnGuard

| Câu hỏi | Trả lời ngắn |
| --- | --- |
| Vì sao dùng Kafka? | Producer và consumer chạy độc lập. Topic giữ sự kiện để đọc theo offset trong thời hạn retention. Consumer ghi bản lỗi vào DLQ để điều tra. |
| Vì sao thêm Airflow? | Airflow quản lý thứ tự công việc, retry và quyết định nhánh theo từng run. Kafka mang sự kiện. Sensor đợi manifest rồi mới cho phép kiểm tra dữ liệu và chạy ML. |
| Ra quyết định dựa trên gì? | Data contract bắt lỗi schema, khóa, tham chiếu và bản ghi không hợp lệ. Drift monitor so cohort hiện tại với baseline của champion. |
| PSI là gì? | Population Stability Index so tỷ lệ quan sát trong các bin hoặc nhóm. Repo đặt ngưỡng cảnh báo 0,10 và mức cao 0,20. |
| KS là gì? | Kiểm định Kolmogorov–Smirnov hai mẫu tìm khoảng cách lớn nhất giữa hai hàm phân phối tích lũy của biến số. Repo dùng đồng thời thống kê KS lớn hơn 0,15 và p-value nhỏ hơn 0,01 để kích hoạt tín hiệu KS. |
| Có drift thì có chắc mô hình kém? | Drift cho thấy phân phối đầu vào đổi. Hiệu quả dự đoán cần nhãn và đánh giá. Khi chưa có nhãn, pipeline có thể tiếp tục dùng champion và theo dõi. |
| Champion và challenger là gì? | Champion là release đang hoạt động. Challenger phải qua Data, ML và Behavioral gate và so với champion. Nếu bị từ chối, con trỏ active release vẫn trỏ tới champion. |
| Theo dõi ở đâu? | Airflow có trạng thái task. Kafka có sự kiện và DLQ. MLflow ghi run, metric và artifact. Prometheus đánh giá rule, Grafana hiển thị metric, Alertmanager định tuyến alert. |
| OCI tốn bao nhiêu? | Mục tiêu là 0 USD nếu tài nguyên đáp ứng điều kiện Always Free và tổng mức dùng trong tenancy vẫn nằm trong giới hạn. Cấu hình mặc định dùng A1 4 OCPU, 24 GB RAM, boot 50 GB và data 100 GB. Hóa đơn, eligibility và capacity cần kiểm tra trên VM và OCI Console. |
| Tách quyền như thế nào? | CD dùng danh tính Run Command. Terraform dùng danh tính hạ tầng riêng và do người vận hành chạy bằng `scripts/oci/tf.sh`. UIs đi qua Nginx HTTPS và Basic Auth. Airflow dùng Docker socket proxy trên mạng riêng. |
| Đây là mô hình HA? | Demo chạy trên một VM và một broker Kafka KRaft. Mất VM tạm dừng ứng dụng và pipeline. IP và ổ dữ liệu có thể được giữ qua pause/resume. |

Nguồn trong repo gồm [drift monitor](../../deploy/ml/drift_monitor.py), [retrain pipeline](../../deploy/ml/retrain_pipeline.py), [kiến trúc](ARCHITECTURE.md) và [runbook OCI](../../runbooks/deploy-oci.md).
