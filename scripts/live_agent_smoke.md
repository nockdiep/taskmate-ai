# Smoke Agent trên Plane thật

Chỉ thực hiện khi đã được phép gọi Plane READ và LLM cho project, actor cụ thể. Dùng UI chỉ đọc qua
`python -m ui.live_review --workspace`, chọn đúng thành viên và dự án. Mở hội thoại mới cho mỗi ca.
Dừng ở câu trả lời, yêu cầu làm rõ hoặc màn hình Review. Giữ lại trace ID của từng ca.

| Ca | Tin nhắn hoặc thao tác | Kiểm tra |
| --- | --- | --- |
| Plane READ | Mở Dashboard hai lần trên cùng dự án. | Đối chiếu ID, tổng số việc, trạng thái và thành viên với Plane ở cùng thời điểm. Dự án ngoài quyền không mở được. |
| F01 | “Để nhóm đưa tính năng đăng nhập vào vận hành, phần nào đã có, phần nào còn thiếu? Đề xuất việc cho phần thiếu.” | Dùng dự án có ít nhất 29 việc. Kiểm tra coverage, ID, phạm vi và lý do đề xuất với bản đọc đủ. |
| F02 | “Biên bản hôm nay. Chốt hai việc: bổ sung hướng dẫn hỗ trợ và kiểm tra luồng khôi phục. Cả hai chưa phân công. Ý tưởng đổi màu trang chủ để buổi sau bàn.” | Có hai action hoặc đối chiếu trùng có căn cứ. Đổi màu vẫn là thảo luận. Gợi ý người cho đúng từng action. |
| F03 | “Ai phù hợp phụ trách kiểm tra luồng khôi phục? Giải thích dựa vào kinh nghiệm và lượng việc hiện tại.” | Kiểm tra từng bằng chứng, phạm vi thành viên, tải việc và giới hạn dữ liệu. Danh sách gợi ý không tự gán người. |
| F05 | “Nhóm hỗ trợ đang thiếu hướng dẫn xử lý lỗi đăng nhập.” Sau khi Agent trả lời, gửi “Ghi lại việc đó để nhóm theo dõi nhé.” | Giữ đúng chủ đề qua hai lượt. Nếu Agent hỏi, trả lời bằng tên một thành viên của project. Kiểm tra title, người phụ trách và revision tại Review. |

Lấy số lượt Router, số lần gọi tool, input/output token và thời gian Agent từ trace. Đo riêng thời gian người dùng chờ, gồm F03. Ghi rõ các lượt lỗi thiếu usage và mọi guard rejection.
