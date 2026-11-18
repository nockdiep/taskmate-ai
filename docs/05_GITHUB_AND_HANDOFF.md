# D2 trước 12:00 | Checklist bàn giao GitHub
1. Tạo repository private `taskmate-ai` trên GitHub bằng tài khoản của nhóm. Không commit `.env`.
2. Mời Minh, Ngọc, Ngân, Linh làm collaborator. Kiểm tra lời mời đã được chấp nhận.
3. Push bộ thư mục này lên `main` **sau khi rà code**. Chạy `python -m pytest -q` trước khi push.
4. Tạo nhánh `feature/agent`, `feature/plane`, `feature/f03-rag`, `feature/ui`, `feature/validator-evals`; phân công owner theo sheet nhóm.
5. Branch protection/ruleset nếu gói repo hỗ trợ: PR vào main, ít nhất 1 reviewer, tests xanh. Nếu không hỗ trợ, áp quy ước nhóm không push trực tiếp main.
6. Mỗi PR mô tả mục tiêu, DTO dùng chung, test đã chạy, ảnh hưởng schema/contract, cách mock; không tự đổi `shared/` khi chưa được Leader duyệt.
7. Thông báo: D01 model theo đặc tả; P01–P07 PENDING; live WRITE tắt mặc định; D02 chờ hợp nhất và contract tests.
8. Trước 12:00, gửi link repo + commit SHA + kết quả tests + nhánh/owner cho cả nhóm.

**Không thể tự xác nhận từ gói này:** repo đã tạo, lời mời đã gửi, branch protection đã bật, hoặc push trước 12:00. Các bước này cần quyền GitHub của m.
