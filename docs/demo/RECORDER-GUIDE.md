# Hướng dẫn cho người quay video

Người quay dùng file Word [recorder/LearnGuard-huong-dan-quay.docx](recorder/LearnGuard-huong-dan-quay.docx):
chỉ bấm trên trình duyệt, không gõ lệnh.

File được dựng từ [VIDEO-RUNBOOK.md](VIDEO-RUNBOOK.md). Sửa runbook rồi dựng lại bằng
`python docs/demo/recorder/build_recorder_assets.py` (cần `python-docx` và `Pillow`).

Hình có dấu "HÌNH MINH HỌA" là hình vẽ. Sau khi phát hành, chủ repo chụp ảnh thật để thay:

- [ ] Form **Run workflow** của `Data Engineering demo on OCI` và `ML incident control plane`.
- [ ] Hộp duyệt `production`.
- [ ] Summary `PREPARE PASS`, `LLM FAULT WINDOW PASS (reverted)`, `API OUTAGE DRILL PASS (recovered)`.
- [ ] Summary của run sự cố ML (`monitored`).
