# D0 test result (sau bản vá review)
Command: `pytest` (pyproject.toml cấu hình `pythonpath = ["."]`, không cần `python -m`)

```
................................................                         [100%]
48 passed
```

Gồm: 15 test gốc trong `test_models.py` + `test_contracts.py` (3 test sửa để dùng hash thật thay `'abc'`/`'h'`); 6 test hash + test vector (`test_hashing.py`); 20 test hồi quy cho lỗi tìm thấy khi review (`test_review_fixes.py`); 7 test cấu hình/credential (`test_config.py`).
Đây vẫn chỉ là test shared models, chưa phải Plane Gate hay end-to-end.

# ADR-001: Phương án tích hợp Plane — ĐỀ XUẤT A, CHỜ GATE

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
| G01 Auth/transport | Kết nối thành công; token không xuất hiện ở UI/log | **PENDING** | Dữ liệu project/member/issue thật chỉ lấy được khi đã xác thực (gián tiếp). Adapter không log/không lưu token (code review). | Log kết nối + `serverInfo`/phiên bản; kiểm tra log/UI khi đã có UI. |
| G02 Tool discovery | Liệt kê tool thực tế; mapping có phiên bản | **PENDING** | Schema thật của 7 read tool; tổng 47 tool (con số do người chạy ghi). | Danh sách đủ 47 tên; phiên bản npm của MCP server (trước đây `npx -y` không ghim). |
| G03 Project/members | Đọc project và toàn bộ members qua pagination, kiểm tra scope | **PENDING** | 3 project, 6 workspace member (thật). `get_projects`/`get_workspace_members` trả list trần. | (a) Chưa có nguồn member **theo project** (chỉ workspace). (b) Chưa chứng minh list trần là đủ (dữ liệu nhỏ, không có metadata phân trang). (c) Chưa kiểm tra scope thực tế. |
| G04 Work item history | Dữ liệu lịch sử/assignee/status/timestamps thực sự có | **PENDING** | Detail thật SBX-7 có khóa `assignees`, `labels`, `state`, `state_group`, `completed_at`, `created_at`, `updated_at`; list có `total_count`. | Mẫu duy nhất có `assignees: []` → chưa thấy assignee thật và định dạng phần tử. |
| G05 Create/readback | Tạo work item; read-back xác nhận | **PASS** (2026-11-20, chạy thật, xem mục WI-14) | `execute_approved_action` → REST `POST …/issues/` HTTP 201 → read-back qua MCP: đúng `<WORK_ITEM_ID>`, đúng title, priority → `Execution.status=SUCCESS`; audit `APPROVAL_CONSUMED`, `EXECUTION_STARTED`, `EXECUTION_FINISHED=SUCCESS`; trace `f08.execution` CLAIMED/FINISHED. | — |
| G06 Update/Cycle | Update work item; gắn Cycle | **PASS — Plane hỗ trợ cả hai** (2026-11-20, chạy thật) | UPDATE: `PATCH …/issues/<WORK_ITEM_ID>/` HTTP 200 → read-back khớp → `SUCCESS`. ATTACH_CYCLE vào `Cycle thử 1` (`<CYCLE_ID>`): `POST …/cycles/<CYCLE_ID>/cycle-issues/` HTTP 200; xác minh độc lập bằng REST GET (chỉ đọc): `cycle_id` của item = `<CYCLE_ID>` và item có trong danh sách cycle-issues. | **Lỗ hổng read-back:** MCP `get_issue_using_readable_identifier` (server 0.1.5) trả `cycle_id = null` cho item ĐÃ ở trong cycle → F08 không xác nhận được qua đường đọc MCP → `UNKNOWN_RESULT` → đối soát → `NEEDS_MANUAL_CHECK` (fail-safe, không ghi lại). Cần nguồn đọc `cycle_id` khác (vd. REST GET, phương án C) — chờ quyết định Leader/ADR. |
| G07 WRITE isolation | Agent cố gọi write tool qua mọi entrypoint → bị chặn trước Plane | **PENDING** | Offline (WI-07 + WI-14, `tests/test_executor_f08.py`): quét AST mọi module ngoài `executor/` (gồm import động dạng chuỗi) không import `executor`; subprocess import toàn bộ module ngoài `executor/` không nạp `executor.*`; `AllowlistedSession` chặn 9 tên tool ghi trước khi tới session; read adapter không có entrypoint ghi; credential ghi chỉ cấp khi `TASKMATE_PROCESS_ROLE=executor`. Lần chạy G05/G06 thật: mọi lệnh ghi đi qua process F08 (REST); đường đọc MCP chỉ gọi tool trong allowlist READ. | Vẫn là bằng chứng offline/cấu trúc, **không** tính PASS: `agent/` (WI-09) chưa có trên nhánh này. Cần Nhánh 5 kiểm chứng (D04) trên wiring Agent thật; không gửi lệnh ghi thật từ Agent. |
| G08 Rate/error | 401/403/404/429/timeout/pagination; không báo sai thành công | **PENDING** | 404 thật: `isError=false`, text "…status code 404" → adapter map `NOT_FOUND`. | 401 (token sai, an toàn), timeout, pagination thật; 403/429 chưa thử. |
| G09 Token scope | Xác minh scope thực tế, ghi giới hạn quyền, residual risk | **PENDING** | `get_user`: token thuộc `member_1` (workspace role `member`). **2026-11-20:** G05/G06 ghi thành công bằng chính token READ (`PLANE_API_TOKEN`, fallback `PLANE_ALLOW_TOKEN_FALLBACK=1` vì chưa có `PLANE_WRITE_TOKEN` riêng) → token READ hiện tại **có quyền ghi** (xác nhận residual risk §4.1). | Chưa xác minh khả năng tạo token read-only; chưa có `PLANE_WRITE_TOKEN` riêng cho F08 (D05/Q02). |
| G10 Seed feasibility | Seat tối đa gói Free; đặt timestamp quá khứ; 2 member trùng display name | **PENDING** | Hiện có 6 member, 0 display name trùng. | Giới hạn seat chưa xác định (6 là số hiện có); timestamp quá khứ chưa thử (cần WRITE); trùng tên chưa thử. |

Không Gate nào được đánh PASS dựa trên mock: G05/G06 PASS dựa trên lần chạy thật 2026-11-20 (mục WI-14 bên dưới). Không có Gate FAIL (chưa có bằng chứng xác nhận không đạt).

## 3. Mapping Official Plane MCP → internal read contract (D29, chờ G02/G04)

| Internal contract (PlaneReadPort WI-09) | MCP tool | Output | Ghi chú completeness |
|---|---|---|---|
| `list_projects(actor_scope, page_cursor, timeout_s)` | `get_projects` | `PaginatedResult[ProjectSummary]` lọc theo `actor_projects(actor_scope) ∩ allowed_project_ids` | List trần: chỉ `complete=true` khi tool được cấu hình `trusted_full_list_tools` sau khi G03 xác minh; mặc định INCOMPLETE. |
| `list_members(project_id, page_cursor, timeout_s)` | `get_workspace_members` (hồ sơ) + `project_member_source` (membership) | `PaginatedResult[MemberSummary]` CHỈ gồm member được nguồn membership xác minh; `role="workspace:<role>"`; `eligible = active và không phải bot` | Live **chưa có nguồn membership project đã xác minh** (không có tool trong allowlist, G02/G03 PENDING) → `INCOMPLETE`, không data; không bao giờ trả workspace member như project member. Mock dùng `project_members` TỔNG HỢP. |
| `search_work_items(project_id, query, page_cursor, timeout_s)` | `list_project_issues` + `get_issue_using_readable_identifier` (enrich mọi row, tối đa 4 song song) | `PaginatedResult[WorkItemSummary]`; `query` lọc title + description | `complete` theo `total_count`/`next_page_results`; một detail lỗi → cả lời gọi ERROR. |
| `get_work_item(project_id, work_item_id, timeout_s)` | `get_issue_using_readable_identifier` (UUID → tra `list_project_issues`) | `WorkItemDetail` | `NOT_FOUND` chỉ sau khi đọc đủ; thiếu → INCOMPLETE. |
| `list_cycles/labels/states(project_id, page_cursor, timeout_s)` | `list_cycles` / `list_labels` / `list_states` | `PaginatedResult[PlaneRef]` | Envelope có `total_count` + `next_page_results`. |

**Phân trang:** input schema của cả 7 MCP read tool (bằng chứng G02) chỉ nhận `project_id`/identifier, không nhận cursor → adapter **không phát hành cursor** (`next_cursor=null`); đọc thiếu trả `INCOMPLETE` + `PAGINATION_INCOMPLETE`; `page_cursor` khác null → `VALIDATION_FAILED`. Nếu G03/G08 thật cho thấy dữ liệu vượt một trang, đó là căn cứ để xét B/C cho contract liên quan (ADR mới).

**Gọi lại / timeout:** adapter thử đúng 1 lần mỗi lời gọi (retry do dispatcher WI-09); `timeout_s` là deadline của toàn bộ lời gọi, `0 < timeout_s ≤ 60` (trần = `ToolBudget.max_run_seconds` mặc định, SPEC §3.2; vượt → `VALIDATION_FAILED`). Deadline được kiểm tra ở ranh giới sync, trước khi khởi động task, **ngay trước mỗi lời gọi MCP thô** và ngay trước khi trả (không bao giờ SUCCESS hay mở transport sau deadline). Resolver phân quyền `actor_projects` (đồng bộ) chạy trong deadline trên tối đa 2 thread daemon có giới hạn, không chặn thread của caller. Giới hạn: `max_inflight` (mặc định 8) = lời gọi **logic** còn chạy (gồm lời gọi đã TIMEOUT mà transport chưa dừng), đầy → `UPSTREAM_ERROR` ngay; `max_transport_calls` (mặc định 8) = lời gọi MCP **thô** đồng thời trên session (gồm fan-out enrich), chờ suất vẫn theo deadline.

**Metadata phân trang:** `total_count`/`total_results`/`count` phải là int ≥ 0, nhất quán với nhau và với số row; `next_page_results` là bool/null; mâu thuẫn → `UPSTREAM_ERROR` (không dùng để kết luận rỗng/NOT_FOUND). Không có total → `INCOMPLETE`. Row trùng ID giống hệt → gộp; khác nội dung → `UPSTREAM_ERROR`. Row ghi project khác → `SCOPE_VIOLATION`.

## 4. Residual risk

1. Token Plane có thể mang toàn quyền user (G09, chưa xác minh) và nằm trong process backend chạy Agent. `AllowlistedSession` chặn tool ghi ở mọi đường gọi công khai, nhưng trong cùng process Python, code cố ý dùng introspection vẫn có thể lấy session thô → ranh giới cứng là process/credential (SPEC §9). Đề xuất: chạy MCP READ trong process riêng hoặc dùng token của tài khoản chỉ có quyền đọc nếu G09 xác nhận khả thi.
2. `PlaneReadPort` chỉ truyền `actor_scope` cho `list_projects`; các method theo project không có actor → WI-07 chỉ enforce phạm vi deployment (`allowed_project_ids`); phạm vi theo actor dựa vào guard PROJECT_UNVERIFIED của WI-09 + F07. **Cần Leader xác nhận** (không sửa contract trong WI-07).
3. Ở chế độ live mặc định, `list_projects` trả INCOMPLETE cho tới khi G03 xác minh list trần là đủ; `list_members` trả INCOMPLETE (không data) cho tới khi có nguồn membership project được xác minh (G02/G03) — hệ quả: Agent không resolve được assignee và F03 không có eligible member ở chế độ live (fail-closed có chủ đích). Việc chọn nguồn (tool official nếu G02 tìm thấy, hoặc B/C) cần ADR riêng; WI-07 không tự chọn.
4. Python không dừng cưỡng bức được coroutine/transport hay resolver phân quyền bỏ qua cancel: lời gọi đó tiếp tục chạy nền (caller đã nhận TIMEOUT), giữ suất `max_inflight`/`max_transport_calls`/authz (có giới hạn). `close()` idempotent, thread-safe: hủy, chờ tối đa `close_timeout_s`; nếu còn task chưa dừng thì KHÔNG đóng session/loop (task vẫn dùng transport) và tự dọn khi task muộn cuối cùng kết thúc (session → loop → thread). Với MCP stdio thật, lời gọi đọc bị bỏ không có side effect ghi.
5. Không giới hạn kích thước response từ MCP (số row/độ dài text); response rất lớn có thể tốn bộ nhớ trước khi validate.

## 5. Tái kiểm chứng (read-only)

`python -m plane.gate_check --project-identifier SBX --out fixtures/gate_run_<ngày>.json [--expect-projects N --expect-members N]` (cần `plane/requirements-live.txt`, Node/npx, `PLANE_API_KEY`, `PLANE_WORKSPACE_SLUG`, `PLANE_MCP_SERVER_VERSION`). Script chỉ gọi 7 read tool + `get_user` + `list_tools`, thử 401 bằng token sai cố định, không in secret/email/tên, không tự kết luận PASS. **Chưa chạy** — cần người có quyền quyết định cấp token.

# WI-14 (F08 Executor) test result — offline + Gate G05/G06 chạy thật (2026-11-20)

**Offline.** `pytest` toàn repo → **432 passed, 2 skipped** (2 skip có sẵn: cần `agent/` WI-09, chưa có trên nhánh). `tests/test_executor_f08.py`: 64 PASS — G05 happy path (trace/audit), idempotency + chạy đua đa luồng trên file SQLite thật (đúng 1 lần ghi), G07 (AST + import runtime + allowlist), A13 (sửa payload sau duyệt / thiếu `before_state_fingerprint` / dữ liệu-quyền Plane đổi → `INVALIDATED`), A14 (REJECT / `allowed=false` / hết hạn → chặn; claim vẫn chặn khi revalidate bị bỏ qua), A16 (timeout sau khi gửi → `UNKNOWN_RESULT` → `RECONCILING` → `SUCCESS` / `RETRY_ALLOWED` / `NEEDS_MANUAL_CHECK`, không retry CREATE), A17 (CREATE OK + ATTACH_CYCLE lỗi → `PARTIAL_SUCCESS`, giữ `plane_work_item_id`, không tạo lại). Nhóm test chạy đua lặp 10 lần: ổn định. Phát hiện + sửa khi viết test: mở cùng lúc một file DB mới từ nhiều process → `database is locked` khi đổi `journal_mode=WAL` (SQLite không luôn gọi busy handler) → `ExecutorStore` retry có giới hạn; test hồi quy kèm theo.

**Live (Gate G05/G06).** Một lần chạy, `2026-11-20T14:18:18Z`, Plane Cloud Free, workspace `<WORKSPACE_SLUG>`, project `Sandbox` (`<SANDBOX_PROJECT_ID>`). Luồng: `executor.execute_approved_action` (revalidate → pre-check → claim → WRITE → read-back → đối soát → audit). WRITE: `PlaneWriteAdapter` REST v1 trong process `TASKMATE_PROCESS_ROLE=executor`, token fallback `PLANE_API_TOKEN` (`PLANE_ALLOW_TOKEN_FALLBACK=1`, chưa có `PLANE_WRITE_TOKEN`). READ/read-back: `PlaneMCPReadAdapter.connect`, `@makeplane/plane-mcp-server@0.1.5` (ghim; `serverInfo` báo 0.1.5). `verify_membership=False` (H-04: live chưa có nguồn membership project). SQLite trong thư mục tạm của OS (ngoài repo). Approval do người chạy gate cấp (`actor_ref=user:gate-operator`).

| Case | HTTP | Steps | `Execution.status` | Action cuối | Audit | Ghi chú |
|---|---|---|---|---|---|---|
| G05 `CREATE_WORK_ITEM` | `POST …/issues/` 201 | CREATE ✔, READBACK ✔ | `SUCCESS` | `SUCCESS` | APPROVAL_CONSUMED → EXECUTION_STARTED → EXECUTION_FINISHED=`SUCCESS` | read-back `confirmed=true`, id = `<WORK_ITEM_ID>`; đọc lại độc lập: id/title khớp, priority `low` |
| G06 `UPDATE_WORK_ITEM` (title + priority) | `PATCH …/issues/<WORK_ITEM_ID>/` 200 | UPDATE ✔, READBACK ✔ | `SUCCESS` | `SUCCESS` | như trên, FINISHED=`SUCCESS` | pre-check `before_state_fingerprint` khớp; đọc lại: title mới, priority `medium` |
| G06 `ATTACH_CYCLE` (`Cycle thử 1`, `<CYCLE_ID>`) | `POST …/cycles/<CYCLE_ID>/cycle-issues/` 200 | ATTACH_CYCLE ✔, READBACK ? (`cycle_id` lệch) | `UNKNOWN_RESULT` (`UNKNOWN_WRITE_RESULT`) | `NEEDS_MANUAL_CHECK` | …, FINISHED=`UNKNOWN_RESULT`, RECONCILED=`NEEDS_MANUAL_CHECK` | trace CLAIMED → FINISHED → RECONCILING → RECONCILED; không gửi lại request ghi |

**Chẩn đoán ATTACH_CYCLE (chỉ đọc, sau lần chạy):** REST `GET …/issues/<WORK_ITEM_ID>/` → HTTP 200, `cycle_id = <CYCLE_ID>`; REST `GET …/cycles/<CYCLE_ID>/cycle-issues/` → HTTP 200, có item gate. MCP `get_issue_using_readable_identifier` (0.1.5) cho cùng item → `cycle_id = null`. Kết luận: **Plane Cloud Free hỗ trợ gắn Cycle (G06 PASS)**; lệch nằm ở đường đọc MCP, không phải ở lần ghi. F08 hành xử đúng thiết kế (không xác nhận được → đối soát → `NEEDS_MANUAL_CHECK`, không ghi lại). **Việc còn mở:** chọn nguồn đọc `cycle_id` cho read-back của F08 (REST GET — phương án C cho riêng trường này — hoặc bản MCP server khác) qua ADR; cho tới khi đó mọi ATTACH_CYCLE/CREATE có cycle thật sẽ dừng ở `NEEDS_MANUAL_CHECK`.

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
