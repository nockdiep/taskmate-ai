# D0 | Trạng thái quyết định để thông báo nhóm
- **Có trong đặc tả:** Q01–Q17, model/embedding ở §0.1 (`claude-sonnet-5-5`, `intfloat/multilingual-e5-small`); model ID phải xác minh gọi API thật.
- **Leader đã chọn:** D07 member self_reported, role được phép verified; D17 tối đa 1 assignee khi tạo/giao; D18 CREATE+Cycle 2 bước; D20 TTL 24h; D27 Asia/Ho_Chi_Minh; D28 UPDATE không sửa assignee/Cycle.
- **Leader đồng ý về phương án đề xuất:** D01–D29 theo Decision Log v1.4; không đồng nghĩa các test API đã PASS.
- **D02 chưa hoàn tất:** File 01/02 v1.4 vẫn có phụ lục cần hợp nhất; WorkCandidate/ToolResult ở gói này là đề xuất bổ sung; cần review trước freeze.
- **P01–P07:** PENDING GATE cho đến khi có bằng chứng test thực tế.
- **Mã rule F07:** dùng `F07-*` theo File 02 §13 (`shared/errors.py`). D03 còn nhắc `POL-*` — cần chốt một hệ khi khóa D03.
- **Quy ước vận hành:** các nhánh dùng `shared/models.py` và `shared/contracts.py`, không tự định nghĩa enum operation khác.
