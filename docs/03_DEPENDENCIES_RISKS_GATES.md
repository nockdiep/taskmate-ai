# D0 | Phụ thuộc, rủi ro, Gate và phương án dự phòng
| Phụ thuộc | Chủ trì | Rủi ro | Cách xử lý nếu chưa xác minh |
|---|---|---|---|
| G01–G04: auth, tool discovery, read, history | Nhánh Plane | MCP không đủ contract | READ mock có provenance; chuyển FastMCP/REST qua ADR |
| G05–G06: create/update/cycle | Nhánh Plane | API WRITE không hỗ trợ | F08 mock adapter, ghi rõ demo MOCK |
| G07/G09: isolation/scope | Plane + Validator | Lộ credential / bypass | Không bật live WRITE nếu chưa PASS |
| G08: 401/403/429/timeout | Plane + Validator | Báo thành công giả/ghi trùng | Read-back/reconcile, NEEDS_MANUAL_CHECK |
| G10: seat, history timestamps | Plane + F03 | Dữ liệu F03 thiếu | Seed demo + limitation, không tuyên bố data_complete |
| LLM model ID, API key, quota | Agent + F03 | Model chưa gọi được | Mock LLM chỉ để ghép module; không ghi F03 thật/PASS |
| Schema/contract D02 | Leader + 5 nhánh | Định nghĩa trùng / enum lệch | Một shared package, PR review, contract tests |
| F06 approval/permission | UI + Validator | Replay/stale state | Backend checks, TTL 24h, hash/revision |

**Trạng thái ban đầu:** P01–P07 = PENDING GATE. SPEC ≠ PASS. G01–G04/G10 ưu tiên D1; G05–G09 D3 theo lịch gốc, điều chỉnh nếu lịch thực tế đổi.

**Rủi ro còn mở:** canonical JCS hash và test vectors; xác minh Claude model ID/provider; chính sách lưu trace/audit; ánh xạ Plane DTO; UI auth/session. Giao owner, ghi ADR nếu đổi quyết định.
