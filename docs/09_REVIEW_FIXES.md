# Bản vá sau review gói D0/D2

Tên trường và cấu trúc repo giữ nguyên. Thay đổi duy nhất về tên: `ReviewDecisionItem.payload_hash` → `reviewed_payload_hash` (Phụ lục D25).

## Lỗi chặn (đã sửa)

| # | Lỗi | Hậu quả nếu giữ | Sửa |
|---|---|---|---|
| 1 | `model_dump()` của UPDATE ghi mọi trường bỏ trống thành `null` | Lưu SQLite rồi đọc lại: báo lỗi (`label_ids: null`) hoặc patch biến thành "xóa description/due_date/priority" → F08 xóa dữ liệu thật trên Plane | UPDATE chỉ xuất các trường được gửi; test lưu ↔ đọc lại + hash vẫn khớp |
| 2 | Không có hàm `payload_hash`, trường nhận cả `"abc"` | Mỗi nhánh tự hash một kiểu → approval không bao giờ khớp | `shared/hashing.py` (JCS + SHA-256), test vector cố định, `ProposedAction.hash_is_valid()`, mọi trường hash phải là 64 ký tự hex |
| 3 | `PLANE_WRITE_TOKEN` nằm trong `Settings` dùng chung, đọc env lúc import | Agent/UI cũng đọc được token ghi (trái Q02); `.env` và test không có tác dụng | `load_settings()` đọc lúc gọi, không có token ghi; `load_dotenv()` bỏ qua `PLANE_WRITE_TOKEN`; token chỉ đọc ở `executor/credentials.py` khi `TASKMATE_PROCESS_ROLE=executor`; test quét repo chặn module khác đọc token |
| 4 | `pytest` trần lỗi collection | Ai chạy `pytest` cũng thấy đỏ | `pyproject.toml` cấu hình `pythonpath` |

## Ràng buộc đã thêm

- ID không được rỗng; datetime có múi giờ được quy về UTC (xuất `Z`), không múi giờ thì từ chối — áp cho MỌI model (trước đây `ReviewDecisionInput.submitted_at` lọt).
- Chuỗi được chuẩn hóa Unicode NFC khi parse (tiếng Việt NFC/NFD cho cùng hash).
- `MeetingExtract.is_finalized` là bool thật (không nhận `"yes"`); `source_span` phải là MEETING_SPAN và trỏ đúng `source_id`/`source_hash`. `is_action_candidate` = đã chốt và là ACTION/DECISION. `F02Result` có `batch_id` thì phải có ít nhất một extract như vậy.
- `F01Result`: `read_complete=false` không được có mục CREATE (đặc tả §4.1). `GoalCoverageItem.proposed_action_id` chỉ khi CREATE.
- `Recommendation`: `data_complete=false` phải có limitations; không trùng eligible/evidence. `RetrievalCoverage`: `members_with_evidence ≤ members_attempted`.
- `Approval`: chỉ APPROVE được consume; snapshot phải cùng actor và project; `expires_at` sau `decided_at`.
- `Execution`: PARTIAL_SUCCESS cần bước SUCCESS và bước FAILED; EXECUTING chưa có `finished_at`.
- `ValidationResult`: `passed` phải khớp với `errors`.
- `ReviewDecisionInput`: ít nhất một quyết định, mỗi action một quyết định.
- `ToolBudget` có `run_id` + `for_run()`, `record_validator_reject()` (đạt 3 → BLOCKED, không đếm sang run khác). `AgentState.tool_budget` bắt buộc; `intent` cho phép null lúc mới bắt đầu run.
- `EventEnvelope`: `trace_id`, `run_id` bắt buộc; `event_type` là enum 10 loại của §10.2; `agent.run.finished` có đúng một trong `stop_reason` / `wait_state`.
- `PaginatedResult`: `complete=true` thì không có `next_cursor`. `ToolResult`: bọc `PaginatedResult` thì `read_complete` phải bằng `data.complete`; ERROR không mang data.
- `shared/errors.py`: `PolicyRuleId` (`F07-*` theo File 02 §13), `RULE_ERROR_CODE`, `default_retryable()` (WRITE không bao giờ retry mù).

## Các nhánh cần làm gì

- **F06/UI:** đổi `payload_hash` → `reviewed_payload_hash` trong body POST decisions.
- **Mọi nhánh tạo ProposedAction / Approval:** tính hash bằng `shared.hashing.compute_payload_hash`, không tự viết.
- **Agent:** tạo `ToolBudget.for_run(run_id)` mỗi run; `AgentState` phải truyền `tool_budget`.
- **Ghi DB:** dùng `model_dump(mode="json")` / `model_dump_json()` bình thường — UPDATE đã an toàn khi lưu và đọc lại.
- **F08:** đọc token bằng `executor.credentials.get_plane_write_token()`; chạy process với `TASKMATE_PROCESS_ROLE=executor`.

## Còn mở (không sửa trong bản vá)

- `ToolResult` (contracts.py) và `ToolObservation` (models.py) vẫn chồng chéo — nhóm nên giữ một khi khóa D02.
- Mã rule `F07-*` hay `POL-*` (D03), và các mục D02 khác vẫn chờ nhóm xác nhận.
