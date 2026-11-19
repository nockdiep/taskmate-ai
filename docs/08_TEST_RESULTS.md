# D0 test result (sau bản vá review)
Command: `pytest` (pyproject.toml cấu hình `pythonpath = ["."]`, không cần `python -m`)

```
................................................                         [100%]
48 passed
```

Gồm: 15 test gốc trong `test_models.py` + `test_contracts.py` (3 test sửa để dùng hash thật thay `'abc'`/`'h'`); 6 test hash + test vector (`test_hashing.py`); 20 test hồi quy cho lỗi tìm thấy khi review (`test_review_fixes.py`); 7 test cấu hình/credential (`test_config.py`).
Đây vẫn chỉ là test shared models, chưa phải Plane Gate hay end-to-end.

# ADR-001: Biên bản kiểm thử API/MCP Gate & Chốt phương án tích hợp Plane

- **Ngày thực hiện:** 2026-11-19
- **Người thực hiện:** Minh (Nhánh 2 – Plane adapter & Executor, WI-07)
- **Baseline tham chiếu:** Đặc tả kỹ thuật v7.2 (§9, §12, §13), File 01/02/03 v1.2 (`schema_version = "1.2.0"`)
- **Môi trường kiểm thử:** Plane Cloud Free (`workspace_slug` ẩn, Project mẫu: `Sandbox`, `id = 9157857c-39e9-443f-ac09-e0b3d03ca9b3`, `identifier = SBX`)
- **File bằng chứng JSON:** `fixtures/gate_g01_g10_evidence.json`

---

## 1. Quyết định kiến trúc (Chốt Phương án A)

- **Phương án được chọn:** **Phương án A – Official Plane MCP (`@makeplane/plane-mcp-server`)** chạy qua `stdio` transport tại backend.
- **Lý do lựa chọn:**
  1. Official Plane MCP kết nối thành công trên Plane Cloud Free (G01 PASS) và cung cấp đầy đủ các read tools cần thiết cho 7 internal read contracts của TaskMate (G02–G04 PASS).
  2. Lớp `PlaneMcpReadAdapter` bọc bên ngoài MCP client sẽ chuẩn hóa mapping sang Read DTO (`schema_version 1.2.0`), bổ sung xử lý lỗi HTTP status trong text response của MCP, ẩn thông tin nhạy cảm (`email`, token) và chặn cứng 40 tools ghi/xóa ngoài allowlist.

---

## 2. Bảng tổng hợp kết quả kiểm thử API/MCP Gate

| Gate | Hạng mục kiểm thử | Trạng thái | Bằng chứng thực tế & Quy tắc xử lý tại Adapter |
| :--- | :--- | :--- | :--- |
| **G01** | Auth / Transport | **PASS** | Khởi tạo `ClientSession` tới `@makeplane/plane-mcp-server` qua `stdio` thành công bằng `PLANE_API_TOKEN` và `PLANE_WORKSPACE_SLUG`. Token cấu hình qua `.env` server-side, không xuất hiện ở UI/log. |
| **G02** | Tool Discovery & Mapping | **PASS** | Khám phá 47 tools từ MCP server. Chốt allowlist 7 read tools: `get_projects`, `get_workspace_members`, `list_project_issues`, `get_issue_using_readable_identifier`, `list_cycles`, `list_labels`, `list_states`. |
| **G03** | Read Project & Members | **PASS** | Đọc được 3 projects và 6 workspace members. MCP server trả toàn bộ danh sách trong 1 lần gọi (input schema không nhận `page_cursor`), adapter map sang `PaginatedResult` với `next_cursor=None`, `complete=True`, lọc bỏ `email` và tính `eligible = is_active and not is_bot`. |
| **G04** | Work Item History & Fields | **PASS** | `list_project_issues` trả về 7 items với 7 trường rút gọn (`id`, `name`, `sequence_id`, `state`, `priority`, `created_at`, `updated_at`) và không có `next_cursor`. Gọi bổ sung `get_issue_using_readable_identifier` (`project_identifier="SBX"`, `issue_identifier="7"`) trả về đầy đủ `assignees`, `labels`, `cycle_id`, `target_date` ($\rightarrow$ `due_date`), `state_group`, `completed_at`, `description_stripped`. |
| **G05** | Create & Readback | **PENDING** | Thuộc phạm vi F08 Executor (Gate D3 – Ngày 3), chưa thực hiện ghi ở bước Read Gate. |
| **G06** | Update & Attach Cycle | **PENDING** | Thuộc phạm vi F08 Executor (Gate D3 – Ngày 3). |
| **G07** | WRITE Isolation | **PASS** | Trong 47 tools của MCP server, 40 tools ngoài allowlist (bao gồm toàn bộ `create_*`, `update_*`, `delete_*`, `add_*`, `transfer_*`) bị chặn cứng tại lớp Read Adapter trước khi gọi MCP. |
| **G08** | Error & Rate Handling | **PASS (có lưu ý)** | Khi truy vấn item không tồn tại (`SBX-999999`), MCP trả về `isError=False` nhưng nội dung text là `"Request failed: Request failed with status code 404"`. Adapter bắt buộc parse chuỗi HTTP status (`401`/`403`/`404`/`429`) trong text response để map chính xác sang `ErrorCode`. |
| **G09** | Token Scope & Residual Risk | **PASS (có residual risk)** | `get_user` xác nhận token thuộc tài khoản `member_1` (đã ẩn danh; `id=9fe4ed1e-ca35-4e32-908e-47a17e6aad96`), mang toàn bộ quyền của user trên workspace (bao gồm quyền ghi). **Residual risk:** Plane Cloud Free không tách token read-only riêng; backend cô lập token ở server-side và tuyệt đối không cấp token/write tools cho Agent hoặc Streamlit UI. |
| **G10** | Seed Feasibility | **PASS (có limitation)** | Workspace Free có 6 members (`member_1`, `member_2`, `member_3`, `member_4`, `Plane` (bot), `member_5` — tên đã ẩn danh trong fixture). Hiện chưa có 2 member trùng `display_name` (cần đổi tên 1 tài khoản phụ hoặc dùng mock cho test case A03). Plane tự đóng dấu `created_at`/`completed_at` theo giờ server nên đánh giá lịch sử đúng hạn dùng snapshot JSON. |

---

## 3. Bảng ánh xạ Official Plane MCP $\rightarrow$ Internal Read Contracts (D29)

| Internal Read Contract | Official Plane MCP Tool | Input MCP | Output DTO (`schema_version 1.2.0`) |
| :--- | :--- | :--- | :--- |
| `list_projects` | `get_projects` | `{}` | `PaginatedResult[ProjectSummary]` |
| `list_members` | `get_workspace_members` | `{}` | `PaginatedResult[MemberSummary]` (ẩn `email`, lọc bot `Plane` thành `eligible=False`) |
| `search_work_items` | `list_project_issues` + `get_issue_using_readable_identifier` | `{"project_id": ...}` $\rightarrow$ `{"project_identifier": ..., "issue_identifier": ...}` | `PaginatedResult[WorkItemSummary]` |
| `get_work_item` | `get_issue_using_readable_identifier` | `{"project_identifier": ..., "issue_identifier": ...}` | `WorkItemSummary` / `WorkItemDetail` |
| `list_cycles` | `list_cycles` | `{"project_id": ...}` | `PaginatedResult[PlaneRef(kind="CYCLE")]` |
| `list_labels` | `list_labels` | `{"project_id": ...}` | `PaginatedResult[PlaneRef(kind="LABEL")]` |
| `list_states` | `list_states` | `{"project_id": ...}` | `PaginatedResult[PlaneRef(kind="STATE")]` |