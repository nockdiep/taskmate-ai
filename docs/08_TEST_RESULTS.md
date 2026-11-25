# D0 test result (sau bản vá review)
Command: `pytest` (pyproject.toml cấu hình `pythonpath = ["."]`, không cần `python -m`)

```
................................................                         [100%]
48 passed
```

Gồm: 15 test gốc trong `test_models.py` + `test_contracts.py` (3 test sửa để dùng hash thật thay `'abc'`/`'h'`); 6 test hash + test vector (`test_hashing.py`); 20 test hồi quy cho lỗi tìm thấy khi review (`test_review_fixes.py`); 7 test cấu hình/credential (`test_config.py`).
Đây vẫn chỉ là test shared models, chưa phải Plane Gate hay end-to-end.

# ADR-001: Phương án tích hợp Plane — ĐỀ XUẤT A, CHỜ GATE

> **Cập nhật code 2026-11-23 (chưa phải Gate PASS):** Plane Cloud READ hiện tự nối `CloudProjectMembership`
> (REST v2) và `CloudWorkItemList` (REST v1) trong `PlaneMCPReadAdapter.connect()`. Nhờ đó danh sách member theo
> project và `cycle_id` không còn phụ thuộc vào các MCP tool thiếu trường/phân trang. `tests/test_plane_project_membership.py`
> và `tests/test_plane_work_item_rest.py` kiểm tra adapter bằng transport giả; `plane/work_item_list.py` ghi nhận
> đối chiếu live 16 item. Bảng Gate và phần mapping lịch sử bên dưới phản ánh lần chạy 2026-11-21, trước thay đổi này.
> Cần chạy lại live Gate trên sandbox và lưu bằng chứng mới trước khi đổi trạng thái bất kỳ Gate nào.

> **Quan sát live READ 2026-11-24 (không phải Gate PASS):** Plane Cloud MCP khởi động với server `0.1.5`,
> discovery trả 47 tool; adapter live đọc project states `SUCCESS` (5, complete), project members `SUCCESS`
> (7, complete) và Work Items `SUCCESS` (0, complete) cho project cấu hình trong actor file; actor `OWNER` trong file
> khớp một thành viên của project. Không có payload, ID, tên thành viên hay token được lưu. `plane.gate_check`
> chưa tạo được evidence: sau probe timeout 1 ms,
> MCP SDK phát `BrokenResourceError` khi đóng stdio session. Chưa thực hiện WRITE; G01–G10 giữ trạng thái cũ.

- **Trạng thái:** **ĐỀ XUẤT (PROPOSED) — chưa khóa.** SPEC v7.2 §9.2: *"Phương án A chỉ được khóa sau G01–G04, G07 và G09"*; các Gate này hiện chưa đủ bằng chứng PASS (bảng §2).
- **Lịch sử:** 2026-11-19 — bản đầu (Minh, Nhánh 2) ghi "Chốt A" và G01–G04, G07–G10 PASS. 2026-11-20 — review WI-07 hạ về ĐỀ XUẤT vì bằng chứng chưa đủ theo §9.2; **không** đổi sang B/C (không có bằng chứng A thất bại).
- **Baseline:** Đặc tả v7.2 (§9, §9.1, §9.2, §12, §13); Contracts/Decision Log/Schema v1.4 (thư mục `docs/`); `schema_version = "1.2.0"`.
- **Môi trường Gate gốc:** Plane Cloud Free, workspace `<WORKSPACE_SLUG>`, project thử `Sandbox` (`<SANDBOX_PROJECT_ID>`, identifier `SBX`).
- **Bằng chứng:** `fixtures/gate_g01_g10_evidence.json` — dữ liệu thật đã **ẩn danh** (email/tên được thay), không phải bản ghi thô; không có log kết nối, không ghi phiên bản MCP server. Mock dùng snapshot TỔNG HỢP riêng `fixtures/plane_mock_snapshot_v1.json` (không phải bằng chứng Gate).

## 1. Phương án (SPEC §9) và lý do

| Phương án | Định nghĩa (SPEC §9) | Đánh giá hiện tại |
|---|---|---|
| **A — Official Plane MCP** | Ưu tiên nếu Cloud Free thực sự hỗ trợ và read tools đáp ứng P0; Agent chỉ bind allowlist READ; credential/transport server-side | **Đề xuất.** Đã kết nối và đọc được dữ liệu thật (bằng chứng gián tiếp G01/G03/G04). Còn chờ G02, G03, G04, G07, G09. |
| B — FastMCP adapter mỏng | Khi official MCP thiếu read contract, khó kiểm soát hoặc không khả dụng | Không chọn: chưa có bằng chứng A thiếu contract. **Ứng viên cho riêng `list_members`** nếu G02 xác nhận MCP không có tool đọc member theo project. |
| C — REST adapter | Khi MCP không đạt gate, hoặc F08 cần REST write ổn định | Không chọn cho READ nói chung. **F08 WRITE đang dùng REST v1** (`executor/write_adapter.py`; G05/G06 chạy thật 2026-11-20). Ứng viên cho read-back `cycle_id` của F08 (xem G06). |

## 2. Bảng Gate (PASS = có bằng chứng thật cho MỌI tiêu chí §9.2; FAIL = có bằng chứng xác nhận không đạt; PENDING = chưa đủ bằng chứng)

| Gate | Tiêu chí §9.2 | Trạng thái | Bằng chứng thật | Còn thiếu (không suy ra là Plane không hỗ trợ) |
|---|---|---|---|---|
| G01 Auth/transport | Kết nối thành công; token không xuất hiện ở UI/log | **PENDING** | **Live 2026-11-21** (`fixtures/gate_run_20261121.json`): kết nối stdio thành công, `serverInfo` = `plane-mcp-server` **0.1.5** (`@makeplane/plane-mcp-server@0.1.5` ghim). File đầu ra không chứa token/email/URL/slug (đã quét). Adapter không log/không lưu token (code review). | Kiểm tra token không xuất hiện ở UI/log khi đã có UI. |
| G02 Tool discovery | Liệt kê tool thực tế; mapping có phiên bản | **PENDING** (đủ dữ liệu để reviewer xét PASS) | **Live 2026-11-21, lần chạy lại** (`fixtures/gate_run_20261121.json`): đủ **47 tên tool** trên server 0.1.5 ghim; 7 read tool trong allowlist đều có (`allowlist_missing=[]`); **input schema thật của cả 7 read tool** (JSON Schema draft-07): `get_projects`, `get_workspace_members` không nhận tham số; `list_project_issues`, `list_states`, `list_labels`, `list_cycles` chỉ nhận `project_id` (bắt buộc); `get_issue_using_readable_identifier` nhận `project_identifier` + `issue_identifier` (bắt buộc). Khớp mapping §3. Không có tool member theo project. | Reviewer xác nhận mapping §3 ứng với 0.1.5. |
| G03 Project/members | Đọc project và toàn bộ members qua pagination, kiểm tra scope | **PENDING** | **Live 2026-11-21, lần chạy lại**: `get_projects` = 3, `get_workspace_members` = 6; số lượng khớp Plane UI ở quy mô lúc đó. **Code mới 2026-11-23** tự nối `CloudProjectMembership` REST v2 và có kiểm tra phân trang. | Bằng chứng live 2026-11-21 không kiểm tra nguồn REST mới, mọi trang, project scope hoặc toàn bộ roster hiện tại. Chạy lại Gate G03 trên sandbox; không đánh PASS dựa trên code/test transport giả. |
| G04 Work item history | Dữ liệu lịch sử/assignee/status/timestamps thực sự có | **PENDING** | **Live 2026-11-21**: 7 item qua MCP detail; **code mới 2026-11-23** thêm `CloudWorkItemList` REST v1, có full fields và phân trang; module ghi nhận đối chiếu live trên 16 item. | Lưu bằng chứng redacted mới qua adapter/runtime thực tế, bao gồm assignee và pagination; unit test với `MockTransport` không phải Gate. |
| G05 Create/readback | Tạo work item; read-back xác nhận | **PASS** (2026-11-20, chạy thật, xem mục WI-14) | `execute_approved_action` → REST `POST …/issues/` HTTP 201 → read-back qua MCP: đúng `<WORK_ITEM_ID>`, đúng title, priority → `Execution.status=SUCCESS`; audit `APPROVAL_CONSUMED`, `EXECUTION_STARTED`, `EXECUTION_FINISHED=SUCCESS`; trace `f08.execution` CLAIMED/FINISHED. | — |
| G06 Update/Cycle | Update work item; gắn Cycle | **Plane operation PASS ngày 2026-11-20; tích hợp hiện tại cần re-test** | WRITE UPDATE/ATTACH_CYCLE từng thành công live. Code mới 2026-11-23 cho Plane Cloud dùng cùng nguồn REST Work Item cho pre-check/read-back, nguồn này có `cycle_id`; test offline kiểm tra fingerprint nhất quán. | Kết quả cũ đọc qua MCP bị `cycle_id=null` đã được xử lý trong code Cloud path, nhưng chưa có bằng chứng live mới qua luồng UI/F08 hiện tại. Re-run G06 trước khi kết luận end-to-end pass. |
| G07 WRITE isolation | Agent cố gọi write tool qua mọi entrypoint → bị chặn trước Plane | **PENDING** | **Live 2026-11-21** (mức dispatcher, không gửi ghi): 40/40 tool ngoài allowlist trên danh sách thật 47 tool bị `AllowlistedSession` chặn, 0 tới transport. Offline (WI-07 + WI-14, `tests/test_executor_f08.py`): quét AST/import runtime không module ngoài `executor/` nạp `executor`; credential ghi chỉ cấp khi `TASKMATE_PROCESS_ROLE=executor`. Lần chạy G05/G06 thật: mọi lệnh ghi qua process F08 (REST). | Vẫn là bằng chứng dispatcher/cấu trúc, **không** tính PASS: `agent/` (WI-09) chưa có trên nhánh này. Cần Nhánh 5 kiểm chứng (D04) trên wiring Agent thật. |
| G08 Rate/error | 401/403/404/429/timeout/pagination; không báo sai thành công | **PENDING** | **Live 2026-11-21**: 404/403/timeout và MCP pagination schema đã quan sát. Code mới có pagination REST cho Cloud Work Items và project members, được kiểm thử offline. | Chưa có live nhiều trang qua REST mới, 403 theo project, ngưỡng 429, và WRITE error/timeout matrix live. MCP-only refs vẫn có completeness giới hạn. |
| G09 Token scope | Xác minh scope thực tế, ghi giới hạn quyền, residual risk | **PENDING** | `get_user` (live 2026-11-19 và **2026-11-21**): chủ token có workspace role `member`. **2026-11-20:** G05/G06 ghi thành công bằng chính token READ (`PLANE_API_TOKEN`, fallback `PLANE_ALLOW_TOKEN_FALLBACK=1`) → token READ hiện tại **có quyền ghi** (residual risk §4.1). | Chưa xác minh khả năng tạo token read-only; chưa có `PLANE_WRITE_TOKEN` riêng cho F08 (D05/Q02). |
| G10 Seed feasibility | Seat tối đa gói Free; đặt timestamp quá khứ; 2 member trùng display name | **PENDING** | Live 2026-11-21: 6 member, 0 nhóm trùng display name. | Giới hạn seat chưa xác định (6 là số hiện có); timestamp quá khứ chưa thử (cần WRITE); trùng tên chưa thử. |

Không Gate nào được đánh PASS dựa trên mock: G05/G06 PASS dựa trên lần chạy thật 2026-11-20 (mục WI-14 bên dưới). Không có Gate FAIL (chưa có bằng chứng xác nhận không đạt).

**Gate run live 2026-11-21** (`fixtures/gate_run_20261121.json`, read-only, `plane.gate_check` với `--rate-limit-probe 20`; **chạy lại** cùng ngày sau khi sửa đọc `input_schema` của mcp 2.x, thêm `--expect-projects 3 --expect-members 6` — file hiện tại là kết quả lần chạy lại): không Gate nào đổi trạng thái — script không tự kết luận PASS và các tiêu chí còn thiếu ghi ở cột cuối. Đã redact trước khi đưa vào repo: 9 UUID thật (project Sandbox, chủ token, 7 work item) → `<SANDBOX_PROJECT_ID>`, `<TOKEN_OWNER_ID>`, `<WORK_ITEM_1..7>`; không phát hiện token/email/URL/workspace slug. Hai vấn đề phát hiện khi đọc kết quả:

1. **`allowlist_input_schemas` toàn `null` là lỗi của `gate_check`, không phải của Plane.** Lần chạy dùng `mcp` **2.3.0** (ngoài dải ghim `mcp>=1.9,<2` của `plane/requirements-live.txt`); ở 2.x, `mcp.types.Tool` đổi thuộc tính `inputSchema` → `input_schema` (alias JSON vẫn là `inputSchema`), nên `getattr(t, 'inputSchema')` trả `None`. Hệ quả: `pagination_continuation` bị suy ra từ schema rỗng. **Đã sửa (2026-11-21):** `gate_check` đọc cả `input_schema` (mcp ≥ 2) lẫn `inputSchema` (mcp < 2, JSON thô) (test: `tests/test_plane_gate_check.py`). `pagination_continuation` giữ format chung của nhóm (`NOT_SUPPORTED_BY_TOOL_SCHEMA` / `SCHEMA_HAS_PAGING`) — reviewer chỉ tin giá trị này khi `G02.allowlist_input_schemas` không có `null`. **Lần chạy lại đã có đủ schema thật** của 7 read tool → kết quả pagination ở G08 nay có giá trị bằng chứng.
2. **Plane trả 403 cho API key sai** → `AUTH_FAILED` chưa từng quan sát live.

**Rủi ro dữ liệu còn mở (cần Leader quyết định):** cùng các UUID thật đó đã có sẵn trong các file đang được git track — `fixtures/gate_g01_g10_evidence.json`, `fixtures/plane_mock_snapshot_v1.json` (ghi là "tổng hợp") và một số test (`tests/test_plane_*.py` có project ID). Redact file run mới không gỡ được chúng khỏi repo/lịch sử git; đổi các file kia sẽ cần cập nhật test.


## 3. Mapping Official Plane MCP → internal read contract (D29, chờ G02/G04)

| Internal contract (PlaneReadPort WI-09) | MCP tool | Output | Ghi chú completeness |
|---|---|---|---|
| `list_projects(actor_scope, page_cursor, timeout_s)` | `get_projects` | `PaginatedResult[ProjectSummary]` lọc theo `actor_projects(actor_scope) ∩ allowed_project_ids` | List trần: chỉ `complete=true` khi tool được cấu hình `trusted_full_list_tools` sau khi G03 xác minh; mặc định INCOMPLETE. |
| `list_members(project_id, page_cursor, timeout_s)` | `get_workspace_members` (hồ sơ) + `CloudProjectMembership` (Plane Cloud REST v2 membership) | `PaginatedResult[MemberSummary]` CHỈ gồm member được nguồn membership xác minh; `role="workspace:<role>"`; `eligible = active và không phải bot` | Cloud source được tự nối khi live; lỗi/thiếu profile/phân trang không chứng minh đủ → `INCOMPLETE`. Gate G03 mới vẫn cần xác minh live và scope. |
| `search_work_items(project_id, query, page_cursor, timeout_s)` | Plane Cloud `CloudWorkItemList` REST v1; host khác dùng MCP list + detail | `PaginatedResult[WorkItemSummary]`; `query` lọc title + description | REST Cloud đi hết cursor, kiểm tra tổng số và ownership từng row; không hoàn tất/không nhất quán → fail-closed `INCOMPLETE`. |
| `get_work_item(project_id, work_item_id, timeout_s)` | Plane Cloud `CloudWorkItemList` REST v1; host khác dùng MCP detail | `WorkItemDetail` | Dùng cùng nguồn với search để fingerprint F07/F08 nhất quán; `NOT_FOUND` chỉ sau khi danh sách được chứng minh đầy đủ. |
| `list_cycles/labels/states(project_id, page_cursor, timeout_s)` | `list_cycles` / `list_labels` / `list_states` | `PaginatedResult[PlaneRef]` | Envelope có `total_count` + `next_page_results`. |

**Phân trang:** MCP tool vẫn không nhận cursor; trên Plane Cloud danh sách member/work item đi qua REST source có cursor riêng và chỉ trả complete sau khi đọc hết trang, kiểm tra consistency và ownership. MCP-only refs/projects vẫn tuân thủ quy tắc `INCOMPLETE` nếu không chứng minh được đủ. Cần xác minh hành vi này với Gate live mới; unit tests dùng transport giả không thay thế Gate.

**Gọi lại / timeout:** adapter thử đúng 1 lần mỗi lời gọi (retry do dispatcher WI-09); `timeout_s` là deadline của toàn bộ lời gọi, `0 < timeout_s ≤ 60` (trần = `ToolBudget.max_run_seconds` mặc định, SPEC §3.2; vượt → `VALIDATION_FAILED`). Deadline được kiểm tra ở ranh giới sync, trước khi khởi động task, **ngay trước mỗi lời gọi MCP thô** và ngay trước khi trả (không bao giờ SUCCESS hay mở transport sau deadline). Resolver phân quyền `actor_projects` (đồng bộ) chạy trong deadline trên tối đa 2 thread daemon có giới hạn, không chặn thread của caller. Giới hạn: `max_inflight` (mặc định 8) = lời gọi **logic** còn chạy (gồm lời gọi đã TIMEOUT mà transport chưa dừng), đầy → `UPSTREAM_ERROR` ngay; `max_transport_calls` (mặc định 8) = lời gọi MCP **thô** đồng thời trên session (gồm fan-out enrich), chờ suất vẫn theo deadline.

**Metadata phân trang:** `total_count`/`total_results`/`count` phải là int ≥ 0, nhất quán với nhau và với số row; `next_page_results` là bool/null; mâu thuẫn → `UPSTREAM_ERROR` (không dùng để kết luận rỗng/NOT_FOUND). Không có total → `INCOMPLETE`. Row trùng ID giống hệt → gộp; khác nội dung → `UPSTREAM_ERROR`. Row ghi project khác → `SCOPE_VIOLATION`.

## 4. Residual risk

1. Token Plane có thể mang toàn quyền user (G09, chưa xác minh) và nằm trong process backend chạy Agent. `AllowlistedSession` chặn tool ghi ở mọi đường gọi công khai, nhưng trong cùng process Python, code cố ý dùng introspection vẫn có thể lấy session thô → ranh giới cứng là process/credential (SPEC §9). Đề xuất: chạy MCP READ trong process riêng hoặc dùng token của tài khoản chỉ có quyền đọc nếu G09 xác nhận khả thi.
2. `PlaneReadPort` chỉ truyền `actor_scope` cho `list_projects`; các method theo project không có actor → WI-07 chỉ enforce phạm vi deployment (`allowed_project_ids`); phạm vi theo actor dựa vào guard PROJECT_UNVERIFIED của WI-09 + F07. **Cần Leader xác nhận** (không sửa contract trong WI-07).
3. Với Plane Cloud, code hiện có nguồn REST membership theo project và Work Item list; chúng vẫn phải được xác minh live theo Gate G03/G04. MCP list trần cho project/refs vẫn có thể trả INCOMPLETE nếu không có bằng chứng completeness.
4. Python không dừng cưỡng bức được coroutine/transport hay resolver phân quyền bỏ qua cancel: lời gọi đó tiếp tục chạy nền (caller đã nhận TIMEOUT), giữ suất `max_inflight`/`max_transport_calls`/authz (có giới hạn). `close()` idempotent, thread-safe: hủy, chờ tối đa `close_timeout_s`; nếu còn task chưa dừng thì KHÔNG đóng session/loop (task vẫn dùng transport) và tự dọn khi task muộn cuối cùng kết thúc (session → loop → thread). Với MCP stdio thật, lời gọi đọc bị bỏ không có side effect ghi.
5. Không giới hạn kích thước response từ MCP (số row/độ dài text); response rất lớn có thể tốn bộ nhớ trước khi validate.

## 5. Tái kiểm chứng (read-only)

`python -m plane.gate_check --project-identifier SBX --out fixtures/gate_run_<ngày>.json [--expect-projects N --expect-members N] [--forbidden-project-id ID] [--rate-limit-probe N]` (cần `plane/requirements-live.txt`, Node/npx, `PLANE_API_KEY`, `PLANE_WORKSPACE_SLUG`, `PLANE_MCP_SERVER_VERSION`). Script chỉ gọi 7 read tool + `get_user` + `list_tools`, thử 401 bằng token sai cố định, không in secret/email/tên, không tự kết luận PASS. **Chưa chạy** — cần người có quyền quyết định cấp token.

# WI-18 (Reconciliation + lỗi Plane + G08 + A16/A17) test result — offline (2026-11-21)

**Kết quả.** `python -m pytest -o addopts="" -q` → **576 passed, 2 skipped** (3 lần liên tiếp giống nhau; 2 skip có sẵn: cần `agent/` WI-09). Trước WI-18: 508 passed, 2 skipped. `python -m compileall -q plane shared executor tests` → exit 0. Python 3.11.9. Mới: `tests/test_executor_g08_reconcile.py` (56 test) + 12 test probe trong `tests/test_plane_gate_check.py`. Test cũ không sửa. Mutation thủ công (bản sửa tạm, đã khôi phục): tắt cho phép đối soát lại PARTIAL → 2 test fail; bỏ chẩn đoán ở `reconcile_attempt` → 22 test fail. **Offline/mock — không phải bằng chứng Gate; G08 vẫn PENDING.**

**Thay đổi code (không đổi `shared/`, không migration DB — `DB_SCHEMA_VERSION` vẫn 2):**

| File | Thay đổi |
|---|---|
| `executor/service.py` | Lõi đối soát trả thêm **chẩn đoán** an toàn, ghi vào trace `f08.execution` RECONCILED (`payload.diagnostic`): `MATCHED`, `UNCHANGED_SINCE_APPROVAL`, `NO_CANDIDATE`, `AMBIGUOUS_CANDIDATES`, `IDENTITY_MISMATCH`, `IDENTITY_UNPROVEN`, `READ_ERROR:<ErrorCode>`, `READ_INCOMPLETE`, `FIELD_MISMATCH:[<trường>]`, `RECONCILE_EXCEPTION:<Type>`. Chữ ký `reconcile_unknown`/`read_back` giữ nguyên. Mới: `reconcile_execution(store, action_id=, revision=, request_fingerprint=, read_adapter=)` theo Contracts §7 — fingerprint lệch claim/attempt → `StoreError(VALIDATION_FAILED)`, không đọc Plane, không đổi trạng thái. |
| `executor/store.py` | Quyết định A: `_begin_reconciliation` nhận thêm attempt `PARTIAL_SUCCESS` khi action ∈ {`NEEDS_MANUAL_CHECK`, `RECONCILING`}; action `PARTIAL_SUCCESS` đã xác nhận vẫn bị từ chối. `record_reconciliation`/`_record_reconciliation` nhận `diagnostic` (chỉ ghi trace; AuditEvent giữ nguyên trường). |
| `executor/write_adapter.py` | `_fetch_description_html` dùng chung `plane.mcp_read_adapter.error_code_for_status` (cùng kết quả, bỏ bảng trùng). Mock thêm `unknown_step='ATTACH_CYCLE'` (CREATE OK, ATTACH_CYCLE timeout sau khi gửi); vẫn đúng 4 mode của Contracts §10. |
| `plane/gate_check.py` | Quyết định C: probe opt-in, mặc định tắt (đầu ra mặc định không đổi). `--forbidden-project-id P`: một lời gọi `list_states` (đọc) → ghi mã lỗi. `--rate-limit-probe N`: tối đa N ≤ `RATE_LIMIT_PROBE_MAX` (60) lời gọi `get_user` **tuần tự**, dừng ngay ở 429 đầu tiên (hoặc lỗi khác đầu tiên), chạy sau G03/G04/G09/G10. Không có 429 trong giới hạn ≠ Plane không giới hạn. |

**Ma trận G08 offline (F08):**

| Đường | Ca | Kết quả kiểm chứng |
|---|---|---|
| WRITE (REST thật + transport kịch bản) | 401 / 403 / 404 / 409 / 422 / 429 | `FAILED` với mã tương ứng (`AUTH_FAILED`/`FORBIDDEN`/`NOT_FOUND`/`VALIDATION_FAILED`/`RATE_LIMITED`), không đối soát (trace CLAIMED → FINISHED), 1 request, `retryable=false`; cùng approval chạy lại → `DUPLICATE` |
| WRITE | 408 / 500 / 502 / 503 / 504 / timeout / connection reset / 2xx thiếu id / 2xx không phải JSON | `UNKNOWN_RESULT` → RECONCILING → CREATE: `NEEDS_MANUAL_CHECK` (`NO_CANDIDATE`); UPDATE item chưa đổi: `RETRY_ALLOWED` (`UNCHANGED_SINCE_APPROVAL`); luôn 1 request |
| WRITE | Chắc chắn chưa gửi (`RequestNotSentError`) | `FAILED` / `UPSTREAM_ERROR` |
| READ pre-check | 401 / 403 / 429 / timeout / upstream / INCOMPLETE (kể cả qua `PlaneMCPReadAdapter` thật với text "status code NNN") | `BLOCKED`, giữ mã gốc, `retryable` theo `default_retryable`; không claim, không consume approval, không ghi |
| READ pre-check | 404 | `INVALIDATED` |
| READ read-back / đối soát | 401 / 403 / 404 / 429 / timeout / INCOMPLETE / exception | Không bao giờ `SUCCESS`: `UNKNOWN_RESULT` → `NEEDS_MANUAL_CHECK`, giữ `plane_work_item_id`, chẩn đoán `READ_ERROR:<mã>` / `READ_INCOMPLETE` / `RECONCILE_EXCEPTION:*` |

**A16 / A17 mở rộng:**

- A16 — CREATE OK + ATTACH_CYCLE timeout sau khi gửi: Plane đã gắn → `SUCCESS` (`MATCHED`); chưa gắn → `NEEDS_MANUAL_CHECK` (`FIELD_MISMATCH:[cycle_id]`, `confirmed=false`). Đúng 1 CREATE, 1 ATTACH_CYCLE.
- A17 — ATTACH_CYCLE lỗi `AUTH_FAILED`/`FORBIDDEN`/`NOT_FOUND`/`RATE_LIMITED`/`TIMEOUT`(trước khi gửi)/`VALIDATION_FAILED` → `PARTIAL_SUCCESS`, `error_code` = mã của bước 2, giữ Plane ID, item chưa có cycle; REST 201 + 403 → 2 POST (issues, cycle-issues), không CREATE lại.
- Quyết định A (D18): PARTIAL có read-back lệch → `NEEDS_MANUAL_CHECK`; người vận hành sửa xong → `reconcile_attempt` → `SUCCESS` (attempt vẫn `PARTIAL_SUCCESS` — lịch sử thật), chưa gắn cycle → vẫn `NEEDS_MANUAL_CHECK` (`FIELD_MISMATCH:[cycle_id]`); đối soát chỉ đọc. Action `PARTIAL_SUCCESS` đã xác nhận → từ chối đối soát. **Bước thiếu** đi qua `ProposedAction(operation=ATTACH_CYCLE)` MỚI (action_id + approval riêng qua F07/F06) trên `plane_work_item_id` đã lưu → `SUCCESS`; CREATE gốc chạy lại → `DUPLICATE`. F08 không tự sinh proposal.
- Quyết định B: mô phỏng MCP trả `cycle_id = null` cho item đã ở trong cycle → ATTACH_CYCLE ghi thành công nhưng `NEEDS_MANUAL_CHECK` với `FIELD_MISMATCH:[cycle_id]`, không gửi lại.

**Giới hạn lịch sử (MCP-only, trước code 2026-11-23):** read-back MCP 0.1.5 trả `cycle_id = null` cho item đã nằm trong Cycle. Plane Cloud path hiện dùng `CloudWorkItemList` REST v1 thay cho MCP detail khi đọc Work Item, nên code có nguồn `cycle_id` để đối soát. Chỉ bỏ cảnh báo giới hạn này sau khi re-run live G06 qua F08 và ghi bằng chứng.

**Còn mở cho G08 (live):** chạy `python -m plane.gate_check --project-identifier SBX --forbidden-project-id <id> --rate-limit-probe <N> --out fixtures/gate_run_<ngày>.json` (cần người có quyền cấp token quyết định); WRITE 401/403/429 trên Plane thật chưa thử.

# WI-14 (F08 Executor) test result — offline + Gate G05/G06 chạy thật (2026-11-20)

**Offline.** `pytest` toàn repo → **432 passed, 2 skipped** (2 skip có sẵn: cần `agent/` WI-09, chưa có trên nhánh). `tests/test_executor_f08.py`: 64 PASS — G05 happy path (trace/audit), idempotency + chạy đua đa luồng trên file SQLite thật (đúng 1 lần ghi), G07 (AST + import runtime + allowlist), A13 (sửa payload sau duyệt / thiếu `before_state_fingerprint` / dữ liệu-quyền Plane đổi → `INVALIDATED`), A14 (REJECT / `allowed=false` / hết hạn → chặn; claim vẫn chặn khi revalidate bị bỏ qua), A16 (timeout sau khi gửi → `UNKNOWN_RESULT` → `RECONCILING` → `SUCCESS` / `RETRY_ALLOWED` / `NEEDS_MANUAL_CHECK`, không retry CREATE), A17 (CREATE OK + ATTACH_CYCLE lỗi → `PARTIAL_SUCCESS`, giữ `plane_work_item_id`, không tạo lại). Nhóm test chạy đua lặp 10 lần: ổn định. Phát hiện + sửa khi viết test: mở cùng lúc một file DB mới từ nhiều process → `database is locked` khi đổi `journal_mode=WAL` (SQLite không luôn gọi busy handler) → `ExecutorStore` retry có giới hạn; test hồi quy kèm theo.

**Live (Gate G05/G06).** Một lần chạy, `2026-11-20T14:18:18Z`, Plane Cloud Free, workspace `<WORKSPACE_SLUG>`, project `Sandbox` (`<SANDBOX_PROJECT_ID>`). Luồng: `executor.execute_approved_action` (revalidate → pre-check → claim → WRITE → read-back → đối soát → audit). WRITE: `PlaneWriteAdapter` REST v1 trong process `TASKMATE_PROCESS_ROLE=executor`, token fallback `PLANE_API_TOKEN` (`PLANE_ALLOW_TOKEN_FALLBACK=1`, chưa có `PLANE_WRITE_TOKEN`). READ/read-back: `PlaneMCPReadAdapter.connect`, `@makeplane/plane-mcp-server@0.1.5` (ghim; `serverInfo` báo 0.1.5). `verify_membership=False` (H-04: live chưa có nguồn membership project). SQLite trong thư mục tạm của OS (ngoài repo). Approval do người chạy gate cấp (`actor_ref=user:gate-operator`).

| Case | HTTP | Steps | `Execution.status` | Action cuối | Audit | Ghi chú |
|---|---|---|---|---|---|---|
| G05 `CREATE_WORK_ITEM` | `POST …/issues/` 201 | CREATE ✔, READBACK ✔ | `SUCCESS` | `SUCCESS` | APPROVAL_CONSUMED → EXECUTION_STARTED → EXECUTION_FINISHED=`SUCCESS` | read-back `confirmed=true`, id = `<WORK_ITEM_ID>`; đọc lại độc lập: id/title khớp, priority `low` |
| G06 `UPDATE_WORK_ITEM` (title + priority) | `PATCH …/issues/<WORK_ITEM_ID>/` 200 | UPDATE ✔, READBACK ✔ | `SUCCESS` | `SUCCESS` | như trên, FINISHED=`SUCCESS` | pre-check `before_state_fingerprint` khớp; đọc lại: title mới, priority `medium` |
| G06 `ATTACH_CYCLE` (`Cycle thử 1`, `<CYCLE_ID>`) | `POST …/cycles/<CYCLE_ID>/cycle-issues/` 200 | ATTACH_CYCLE ✔, READBACK ? (`cycle_id` lệch) | `UNKNOWN_RESULT` (`UNKNOWN_WRITE_RESULT`) | `NEEDS_MANUAL_CHECK` | …, FINISHED=`UNKNOWN_RESULT`, RECONCILED=`NEEDS_MANUAL_CHECK` | trace CLAIMED → FINISHED → RECONCILING → RECONCILED; không gửi lại request ghi |

**Chẩn đoán ATTACH_CYCLE (chỉ đọc, lần chạy 2026-11-20):** REST `GET …/issues/<WORK_ITEM_ID>/` → HTTP 200, `cycle_id = <CYCLE_ID>`; REST `GET …/cycles/<CYCLE_ID>/cycle-issues/` → HTTP 200, có item gate. MCP `get_issue_using_readable_identifier` (0.1.5) cho cùng item → `cycle_id = null`. Kết luận **tại thời điểm đó:** Plane Cloud Free hỗ trợ gắn Cycle; lệch nằm ở đường đọc MCP, không phải ở lần ghi. F08 hành xử fail-safe (`NEEDS_MANUAL_CHECK`, không ghi lại). Từ code 2026-11-23, Plane Cloud path dùng `CloudWorkItemList` REST v1 cho pre-check/read-back và có thể đọc `cycle_id`; cần chạy lại live G06 trước khi xác nhận tích hợp hiện tại đã khắc phục.

**Dữ liệu để lại trên Sandbox:** 1 work item thử, tiêu đề tiền tố `[TaskMate F08 gate] G06 updated …`, đang ở `Cycle thử 1` — có thể xóa thủ công (F08 không có thao tác xóa). Bằng chứng thô đã ẩn danh nằm ngoài repo; bảng trên không chứa UUID, slug, URL hay token thật.

# WI-07 test result — R3-B01 (nghiệm thu Codex vòng 3: danh tính work item, offline)

`get_work_item`/`search_work_items` xác minh detail trả về là ĐÚNG item đã hỏi: project ownership (H-01) VÀ `sequence_id` (int dương, bằng số đã yêu cầu); UUID còn đối chiếu `id`. Thiếu/sai kiểu/khác → `UPSTREAM_ERROR`. Readable ID chỉ nhận dạng chuẩn `<IDENT>-<số ASCII không 0 đầu>` (fullmatch). Regression `tests/test_plane_r3b01_identity.py`: trước sửa 19 FAIL / 16 PASS / 1 SKIP; sau sửa 35 PASS / 1 SKIP (test SKIP chạy với dispatcher WI-09 thật: PASS). Toàn repo: **368 passed, 2 skipped** (3 lần). `compileall` exit 0. Mutation `--only R3-B01`: 2/2 KILLED (bỏ kiểm tra sequence_id: 10 test fail; parse readable ID lỏng: 4 test fail); `--only H-01`: 1/1 KILLED. Offline — không phải bằng chứng Gate.

# WI-07 test result — vòng 3 (nghiệm thu Codex vòng 2: H-05/H-06/M-03/L-02, offline)

Regression `tests/test_plane_round3_regressions.py`: trước sửa 19 FAIL / 2 PASS; sau sửa 22 PASS. Toàn repo: `python -m pytest -o addopts="" -q` → **333 passed, 1 skipped** (3 lần chạy liên tiếp giống nhau); `python -m compileall -q plane shared executor tests` → exit 0. Tương thích WI-09 với code Agent thật (`origin/feature/agent` @ d560490, export read-only): PASS.

Mutation (`python tests/wi07_mutation_runner.py --out <file>`; mỗi mutant chạy trên bản sao tạm ngoài repo, 6 file test WI-07), chạy 2026-11-19T22:51:40Z, Python 3.11.9 — **22/22 KILLED**:

```
KILLED   | H-02 deadline: wait without deadline | 9 failed, 276 passed, 1 skipped
KILLED   | H-02 deadline: drop post-result checks | 1 failed, 284 passed, 1 skipped
KILLED   | H-02 deadline: no abandon/cancel on timeout | 2 failed, 283 passed, 1 skipped
KILLED   | H-02 inflight: no cap | 1 failed, 284 passed, 1 skipped
KILLED   | H-05 no deadline check before transport | 1 failed, 284 passed, 1 skipped
KILLED   | H-05 authorization back on caller thread (sync, before deadline) | 2 failed, 283 passed, 1 skipped
KILLED   | H-05 no deadline check when starting task | 1 failed, 284 passed, 1 skipped
KILLED   | H-06 no deferred cleanup after late task | 3 failed, 282 passed, 1 skipped
KILLED   | M-03 no transport-level limit | 3 failed, 282 passed, 1 skipped
KILLED   | L-02 no application timeout ceiling | 6 failed, 279 passed, 1 skipped
KILLED   | H-01 scope: skip row ownership | 38 failed, 247 passed, 1 skipped
KILLED   | scope: skip deployment project check | 6 failed, 279 passed, 1 skipped
KILLED   | H-03 pagination: no consistency check | 5 failed, 280 passed, 1 skipped
KILLED   | H-03 pagination: accept bad numeric types | 1 failed, 284 passed, 1 skipped
KILLED   | H-03 pagination: ignore count | 3 failed, 282 passed, 1 skipped
KILLED   | H-03 pagination: missing total = complete | 1 failed, 284 passed, 1 skipped
KILLED   | H-04 membership: no source -> workspace | 2 failed, 283 passed, 1 skipped
KILLED   | H-04 membership: return all workspace members | 4 failed, 281 passed, 1 skipped
KILLED   | H-04 membership: ignore missing members | 1 failed, 284 passed, 1 skipped
KILLED   | G07 allowlist: disabled | 37 failed, 248 passed, 1 skipped
KILLED   | M-01 dedupe: merge conflicting duplicates | 3 failed, 282 passed, 1 skipped
KILLED   | L-01 validation: accept non-str query | 2 failed, 283 passed, 1 skipped
```

Lần chạy đầu (trước khi củng cố test) chỉ 20/22: mutant "H-06 no deferred cleanup" sống vì task muộn kết thúc trong cửa sổ drain của `close()` (test chưa thật sự tạo kịch bản "xong sau close"); mutant "H-05 no deadline check when starting task" sống vì guard đó chỉ khác biệt khi caller bị trễ lịch. Đã sửa test (close_timeout_s ngắn hơn thời gian task muộn; kiểm tra trực tiếp `_start` với deadline đã qua), không sửa code để qua mutant. Đây là test offline — **không phải bằng chứng Gate**; G01–G10 vẫn PENDING.

# WI-07 test result — vòng 2 (Deep Adversarial Review: H-02/H-03/H-04/M-01/M-02/L-01, offline)

Regression `tests/test_plane_round2_regressions.py`: trước sửa 44 FAIL / 6 PASS; sau sửa 53 PASS. `tests/test_plane_h01_scope_rows.py` (H-01): 46 PASS, 1 SKIP (test dispatcher WI-09 thật bị skip khi không có `agent/`; PASS khi chạy với bản export `origin/feature/agent`). Mutation test (bản sao tạm ngoài repo): 16/16 mutant bị phát hiện. Đây là test offline — **không phải bằng chứng Gate**; G01–G10 vẫn PENDING.

# WI-07 test result (2026-11-20, offline)

Command: `python -m pytest -o addopts="" -q` → **212 passed**. `python -m compileall -q plane shared executor tests` → exit 0.
Gồm `tests/test_plane_wi07_regressions.py` (63 regression C1/H1–H7/Medium: trước sửa 63 FAIL, sau sửa 63 PASS), `tests/test_plane_read_adapter.py`, `tests/test_plane_gate_check.py`. Đây là test offline với session giả/mock — **không phải bằng chứng Gate**.
