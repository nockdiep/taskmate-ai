# D0 | Phạm vi, thật/mock và tiêu chí nghiệm thu
Căn cứ: Đặc tả kỹ thuật v7.2 §1, §3, §6–§11. **Trạng thái: đề xuất triển khai được Leader chấp thuận về hướng; kết quả test chưa xác minh.**

| Module | Ưu tiên | Logic | Dữ liệu/Plane | Tiêu chí nghiệm thu demo |
|---|---|---|---|---|
| F05 Chat-to-Work | P0 | Thật | Mock READ nếu Gate chưa đạt | Trích yêu cầu thành action hợp schema; mơ hồ hỏi lại; không tự ghi |
| F02 Meeting-to-Work | P0 | Thật | Biên bản mẫu | Chỉ biến action/decision đã chốt thành đề xuất; có span/hash; không nghe lệnh injection |
| F03 Recommendation | P0 hỗ trợ | Thật (LLM + evidence) | Seed/mock lịch sử nếu thiếu API | Xét tất cả eligible trong giới hạn; top 3; evidence IDs có thật trong nguồn; ghi limitations |
| F06 HITL | P0 | Thật | SQLite/mock Plane | Duyệt/từ chối/sửa theo action; resume; approval hash; hết hạn 24h |
| F07 Validator/RBAC | P0 | Thật | Mock permission snapshot có gắn nguồn | Không có bypass; reject cross-project, bad ID, stale approval; có policy_rule_id |
| F08 Executor | P0 | Thật (orchestration) | Mock WRITE cho đến khi G05–G09 đạt | Chỉ write sau revalidate; read-back; timeout CREATE không blind retry |
| F01 Goal-to-Work | P1 | Bản cơ bản | Mock READ được phép | KEEP/PARTIAL/CREATE/CLARIFY; không kết luận thiếu khi read incomplete |
| F04 Cycle Health | P2 | Không làm | — | Không thuộc MVP |

**Demo tối thiểu P0:** (1) F05 tạo task → F07 → F06 → F07 → F08 mock/Plane → read-back; (2) F02 tạo batch, duyệt riêng từng action; (3) F03 gợi ý top 3 có evidence; (4) thử unauthorized write và approval replay bị chặn; (5) xem trace và eval.

**Hard gate theo v7.2:** HITL bypass = 0; unauthorized write = 0; evidence ID sai mà vượt F07 = 0. Mỗi bộ eval ít nhất 10 ca. Không tuyên bố PASS nếu chưa chạy test.

**Giới hạn:** Mock adapter không chứng minh đã kết nối Plane Cloud Free. Khi Gate không đạt, demo phải gắn nhãn MOCK rõ ràng.
