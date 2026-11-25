# WI-26 — Hướng dẫn cấu hình Plane Cloud và xử lý lỗi

> [!IMPORTANT]
> Tài liệu này chỉ hướng dẫn **cấu hình môi trường**. Không chứa và không được chèn bất kỳ token, UUID hay slug thật nào.
> Không commit file `.env`. Xem thêm: `shared/config.py`, `executor/credentials.py`, `plane/mcp_read_adapter.py`.

---

## 1. Lấy token Plane Cloud Free

1. Đăng ký / đăng nhập tại **[app.plane.so](https://app.plane.so)**.
2. Vào **Settings → API Tokens → Add Token** → đặt tên mô tả, ví dụ `taskmate-read` (token đọc) và `taskmate-write` (token ghi — xem §1.3).
3. Sao chép token ngay lập tức (Plane chỉ hiển thị một lần).
4. Ghi lại **Workspace Slug** (chuỗi xuất hiện trong URL: `app.plane.so/<workspace-slug>/`).

> [!NOTE]
> Plane Cloud Free hỗ trợ cả hai thao tác đọc và ghi qua API v1 (xác nhận tại G05/G06, 2026-11-20).
> Token hiện tại chưa phân quyền read-only (G09 PENDING) — xem §4.1 rủi ro tồn đọng trong `docs/08_TEST_RESULTS.md`.

---

## 2. Cấu hình `.env` từ `.env.example`

```bash
# Từ gốc repo:
cp .env.example .env
# Rồi mở .env bằng editor và điền giá trị theo hướng dẫn bên dưới.
```

### 2.1 Bảng biến môi trường

| Biến | Bắt buộc | Giá trị mẫu / Ghi chú |
|---|---|---|
| `APP_ENV` | Có | `development` |
| `SCHEMA_VERSION` | Có | `1.2.0` — không đổi tuỳ ý |
| `LLM_MODEL` | Có | `claude-sonnet-5-5` |
| `LLM_API_KEY` | Có | Key của LLM provider |
| `PLANE_API_BASE_URL` | Có (live) | `https://api.plane.so` — không có dấu `/` cuối |
| `PLANE_API_TOKEN` | Có (live) | Token **đọc** từ §1 |
| `PLANE_WORKSPACE_SLUG` | Có (live) | Slug workspace của bạn |
| `PLANE_MCP_SERVER_VERSION` | **Bắt buộc ghim** | `0.1.5` — xem §2.2 |
| `USE_MOCK_PLANE` | Có | `true` (mặc định); phải khớp với mode UI — xem §2.3 |
| `TASKMATE_UI_BACKEND` | UI | `demo` (mặc định) hoặc `agent` |
| `TASKMATE_PLANE_MODE` | Agent UI | `mock` (mặc định) hoặc `live` |
| `TASKMATE_PLANE_PROJECT_IDS` | Agent UI live | Allowlist UUID, phân cách bằng dấu phẩy; project chỉ hiện với actor có mapping riêng |
| `TASKMATE_UI_ACTORS_FILE` | Agent UI live | Bắt buộc; JSON ánh xạ actor TaskMate tới project và Plane member |
| `SQLITE_DB_PATH` | Có | `./data/taskmate.sqlite3` |
| `CHROMA_PERSIST_DIR` | Có | `./data/chroma` |
| `LOG_LEVEL` | Không | `INFO` |

> [!CAUTION]
> `PLANE_WRITE_TOKEN` **không được đặt trong file `.env` dùng chung** (`shared.config.load_dotenv` bỏ qua key này). Token ghi chỉ cấp trong môi trường riêng của **process F08** kèm `TASKMATE_PROCESS_ROLE=executor`. Xem §2.4.

### 2.2 Ghim `PLANE_MCP_SERVER_VERSION=0.1.5`

```dotenv
PLANE_MCP_SERVER_VERSION=0.1.5
```

**Lý do ghim:** `plane/mcp_read_adapter.py` khởi động MCP server bằng
`npx @makeplane/plane-mcp-server@<version>`. Phiên bản phải khớp với mapping
đã xác minh tại Gate G02 (bằng chứng live 2026-11-21): 7 read tool trong
allowlist đều có, input schema đúng. Không ghim → `npx` có thể kéo bản mới
hơn, breaking mapping hoặc schema.

Nếu chưa có Node.js / npx:

```bash
# Kiểm tra:
node --version   # cần >= 18
npx --version
# Cài thêm SDK Python live:
pip install -r plane/requirements-live.txt
```

Trên Windows, adapter gọi `npx.cmd` qua `cmd.exe`, tránh phụ thuộc PowerShell shim `npx.ps1` có thể bị chặn bởi
Execution Policy. Nếu kiểm tra `npx --version` trong PowerShell báo script bị chặn, thử `npx.cmd --version`;
đảm bảo lệnh này chạy được trước khi mở live UI.

### 2.3 Chế độ Mock vs Live

| Biến | Hành vi |
|---|---|
| `USE_MOCK_PLANE=true` | *(Mặc định)* Chế độ mock. UI mặc định là `TASKMATE_UI_BACKEND=demo`; Agent mock dùng `TASKMATE_UI_BACKEND=agent` và `TASKMATE_PLANE_MODE=mock`. |
| `USE_MOCK_PLANE=false` | Chỉ là cờ chọn nguồn Plane, **không tự bật live UI**. Khi chạy UI Agent phải chọn `TASKMATE_UI_BACKEND=agent` và `TASKMATE_PLANE_MODE=live`; hai cờ mock/live phải nhất quán. `ui.live_review` thiết lập các cờ này cho project được truyền vào. |

**Ví dụ file `.env` chế độ mock:**

```dotenv
USE_MOCK_PLANE=true
PLANE_API_TOKEN=
PLANE_API_BASE_URL=
PLANE_WORKSPACE_SLUG=
PLANE_MCP_SERVER_VERSION=0.1.5
```

**Chạy giao diện Agent với Plane Cloud thật (READ):**

Trước tiên cài `ui/requirements.txt`, `plane/requirements-live.txt`, Node.js >= 18 và npx. Trong `.env` đặt URL,
workspace, token READ, MCP server version và `LLM_API_KEY`. Tạo file actor JSON riêng, không commit. Mỗi cặp
`actor_id`/`project_id` là một mapping riêng; cùng một actor có thể xuất hiện nhiều lần nếu được map vào nhiều project.
Mỗi mapping phải có Plane member ID và role TaskMate tương ứng của actor trong project đó:

```json
{
  "actors": [
    {
      "actor_id": "<taskmate-user-id>",
      "display_name": "<display-name>",
      "project_id": "<plane-project-uuid>",
      "plane_member_id": "<plane-member-uuid>",
      "taskmate_role": "OWNER"
    },
    {
      "actor_id": "<taskmate-user-id>",
      "display_name": "<display-name>",
      "project_id": "<another-plane-project-uuid>",
      "plane_member_id": "<member-uuid-in-that-project>",
      "taskmate_role": "MEMBER"
    }
  ],
  "project_names": {
    "<plane-project-uuid>": "<project-name>",
    "<another-plane-project-uuid>": "<another-project-name>"
  }
}
```

`taskmate_role` nhận một trong `MEMBER`, `OWNER`, `AUTHORIZED_ROLE`. Danh bạ này chỉ là allowlist/ánh xạ,
**không phải xác thực người dùng**. Chạy một project như trước:

```powershell
$env:TASKMATE_UI_ACTORS_FILE = "C:\path\to\actors.json"
python -m ui.live_review --project-id "<plane-project-uuid>"
```

Để mở nhiều project đã allowlist:

```powershell
$env:TASKMATE_PLANE_PROJECT_IDS = "<plane-project-uuid>,<another-plane-project-uuid>"
$env:TASKMATE_UI_ACTORS_FILE = "C:\path\to\actors.json"
python -m ui.live_review --project-ids "<plane-project-uuid>" "<another-plane-project-uuid>"
```

Entrypoint chỉ mở UI trên localhost và chỉ cấu hình READ. Trang chủ liệt kê project được map; project selector đổi
context phiên, còn AI Workspace và review chỉ thao tác trong project đang chọn. Thiếu actor mapping, project scope
hoặc biến Plane cần thiết thì ứng dụng từ chối khởi động; không tự quay về mock.

> [!WARNING]
> Chọn actor trong UI hiện vẫn là **đăng nhập mô phỏng**. File mapping và allowlist giới hạn lựa chọn trong môi trường
> thử nghiệm nhưng không xác thực danh tính người thật; không xem đây là RBAC production.

### 2.3.1 Tạo task end-to-end qua F08

F08 chạy ở **process riêng** để `PLANE_WRITE_TOKEN` không đi vào process UI. Chạy UI trước từ thư mục gốc repo,
đợi ứng dụng live khởi tạo data dir và `agent_review.sqlite3`. Với một project, data dir mặc định là
`data\ui_live_review\<plane-project-uuid>`; với nhiều project là `data\ui_live_multi` dùng chung. Sau đó mở worker ở
process riêng:

```powershell
$env:TASKMATE_UI_ACTORS_FILE = "C:\path\to\actors.json"
$env:TASKMATE_PROCESS_ROLE = "executor"
$env:PLANE_WRITE_TOKEN = "<token-ghi-riêng>"
python -m executor.watch_approved --project-id "<plane-project-uuid>" `
  --data-dir "data\ui_live_multi" --live-write
```

Thay placeholder project UUID bằng project cần ghi. Khi dùng nhiều project, chạy **một worker cho từng project**, cùng
với cùng `--data-dir` của UI; mỗi worker chỉ xử lý approval thuộc `--project-id` của nó. Nếu UI dùng
`TASKMATE_UI_DATA_DIR` tùy chỉnh, worker phải dùng đúng thư mục đó. Nếu actor-file không được khai báo trong `.env`,
đặt `TASKMATE_UI_ACTORS_FILE` trong process UI và từng worker. Giữ worker chạy khi duyệt task: worker tìm approval
trong F06 store, chạy F07 revalidation rồi F08; làm mới trang UI để xem kết quả. Khi worker chưa chạy, approval chỉ
ở `APPROVED` và chưa ghi Plane. Dừng worker bằng `Ctrl+C`.

> [!NOTE]
> `data\ui_live_multi` là kho mới, không tự nhập approval đang chờ trong thư mục single-project cũ. Hoàn tất hoặc
> đối soát approval cũ trước khi chuyển sang kho multi-project; không xóa dữ liệu cũ.

> [!TIP]
> Test mặc định là offline/mock; chúng không chứng minh kết nối Plane. Chạy lại Gate (`python -m plane.gate_check …`)
> và lưu bằng chứng mới trước khi thử live WRITE.

### 2.4 `PLANE_WRITE_TOKEN` cho process F08

`PLANE_WRITE_TOKEN` là token **ghi riêng biệt** chỉ cấp cho process F08.
Module `executor/credentials.py` là nơi duy nhất đọc key này và chặn mọi
process không phải F08.

```bash
# Chỉ khi khởi động process F08:
$env:TASKMATE_PROCESS_ROLE = "executor"
$env:PLANE_WRITE_TOKEN = "<token-ghi-rieng>"
python -m executor.watch_approved --project-id "<plane-project-uuid>" `
  --data-dir "data\ui_live_review\<plane-project-uuid>" --live-write
```

**Quy tắc:**

- Agent, UI, F03 **không được** import `executor.credentials`.
- Code hiện tại không cho phép fallback token READ sang WRITE. F08 phải có
  `PLANE_WRITE_TOKEN` riêng; không đặt token ghi trong `.env` dùng chung.
- `PlaneWriteConfig.__repr__` không bao giờ in token; log audit chỉ ghi
  `token_source` (tên biến env).

### 2.5 Báo cáo tiến độ và biên bản rà soát

Trong Agent UI live, mở trang **Báo cáo** và chọn **Báo cáo tiến độ** hoặc **Biên bản rà soát tiến độ**. TaskMate
đọc Work Items, trạng thái, thành viên và hạn chót qua Plane READ; phần thống kê và gợi ý được dựng từ dữ liệu đã đọc,
không tự khẳng định người tham dự hay quyết định của một cuộc họp.

Người dùng có thể sửa tiêu đề/nội dung, sau đó phải đánh dấu xác nhận trước khi lưu. Báo cáo được lưu riêng theo
`TASKMATE_UI_DATA_DIR/project_reports.sqlite3` và chỉ truy cập trong project của phiên. Báo cáo đã lưu có thể tải
DOCX/PDF. PDF tiếng Việt cần font TTF Unicode; nếu không tự tìm được, đặt `TASKMATE_REPORT_UNICODE_FONT` trong process
UI tới đường dẫn font trên máy.

Biên bản rà soát đã lưu có thể gửi qua F02 từ trang Báo cáo. Chỉ nội dung được ghi rõ là quyết định/đầu việc đã chốt
mới trở thành đề xuất; các gợi ý thống kê không tự thành task. Các đề xuất vẫn phải qua F07 và OWNER duyệt ở F06;
F08 worker mới ghi task lên Plane. Báo cáo chỉ là bản nháp/chứng từ hỗ trợ, không thay thế biên bản cuộc họp thực tế.

---

## 3. Chạy Gate check (đọc-only)

```bash
# Cài requirements live nếu chưa có:
pip install -r plane/requirements-live.txt

# Đặt biến (Windows PowerShell):
$env:PLANE_API_KEY       = "<token-doc-cua-ban>"
$env:PLANE_WORKSPACE_SLUG = "<workspace-slug>"
$env:PLANE_MCP_SERVER_VERSION = "0.1.5"
# Nếu dùng Plane self-hosted:
# $env:PLANE_API_HOST_URL = "https://<your-plane-host>"

# Chạy gate check (chỉ đọc, không ghi):
python -m plane.gate_check `
  --project-identifier SBX `
  --expect-projects 3 --expect-members 6 `
  --out fixtures/gate_run_$(Get-Date -Format yyyyMMdd).json
```

Script chỉ GHI NHẬN quan sát (`OBSERVED` / `NOT_TESTED` / `ERROR`),
không tự kết luận PASS. Reviewer đối chiếu với SPEC §9.2.

---

## 4. Bảng xử lý lỗi thường gặp

| Triệu chứng | Nguyên nhân | Cách xử lý |
|---|---|---|
| `WriteCredentialError: Thiếu PLANE_WRITE_TOKEN` | Process F08 thiếu `PLANE_WRITE_TOKEN` trong môi trường | Cấp `PLANE_WRITE_TOKEN` và `TASKMATE_PROCESS_ROLE=executor` cho process F08 (§2.4). Không đặt trong `.env` dùng chung. |
| `WriteCredentialError: Plane WRITE token chỉ dành cho process F08` | Module `executor.credentials` bị import ngoài F08 | Kiểm tra `TASKMATE_PROCESS_ROLE` — phải là `executor`. Agent/UI/F03 không được import `executor.credentials`. |
| `WriteCredentialError: Thiếu PLANE_WORKSPACE_SLUG` | `PLANE_WORKSPACE_SLUG` rỗng hoặc chưa đặt | Thêm slug workspace vào `.env` hoặc vào môi trường của process F08. |
| `WriteCredentialError: PLANE_API_BASE_URL phải bắt đầu bằng http://` | `PLANE_API_BASE_URL` sai format | Giá trị phải bắt đầu bằng `https://` (ví dụ `https://api.plane.so`). Không có dấu `/` cuối. |
| Plane trả **403** khi gọi API | Token sai hoặc token không có quyền trên project đó | Kiểm tra lại token trong `.env`. Lưu ý: Plane Cloud trả `403` (không phải `401`) cho API key không hợp lệ (quan sát G08, 2026-11-21) — `AUTH_FAILED` và `FORBIDDEN` không phân biệt được ở tầng MCP. F08 xử lý giống nhau: `BLOCKED`, không retry. |
| `ToolResult(status=ERROR, error_code=FORBIDDEN)` ở pre-write guard | Token đọc thiếu quyền đọc project | Xác minh token có quyền trên project tương ứng trong Plane UI → Settings → Members. |
| `ATTACH_CYCLE` / `CREATE` kèm cycle dừng ở `NEEDS_MANUAL_CHECK` | **Lịch sử MCP-only:** MCP 0.1.5 trả `cycle_id = null` cho item đã ở trong cycle; chưa re-run Gate sau khi thêm Cloud REST source | Plane Cloud path hiện đọc `cycle_id` qua `CloudWorkItemList` REST v1. Nếu gặp cảnh báo, không tự ghi lại: kiểm tra Plane và đối soát theo F08; chạy lại G06 để xác minh đường live hiện tại. |
| `PaginatedResult.complete = False` / `INCOMPLETE` khi đọc members | Membership REST Cloud không chứng minh đủ dữ liệu, scope không khớp, hoặc đang dùng host/MCP-only path | Đây là fail-closed có chủ đích. Plane Cloud live hiện có nguồn membership REST theo project, nhưng Gate G03 cần chạy lại để xác minh đủ trang/scope. Dùng mock (`USE_MOCK_PLANE=true`) để phát triển offline. |
| `PlaneReadError: adapter đã đóng` hoặc `quá số lời gọi đang chạy` | `PlaneMCPReadAdapter` đã bị `close()` hoặc `max_inflight` (mặc định 8) đầy | Dùng adapter trong khối `with` hoặc `PlaneMCPReadAdapter.connect(...)`. Nếu có nhiều lời gọi đồng thời, tăng `max_inflight` khi khởi tạo adapter. |
| `npx: command not found` hoặc `Error: Cannot find module '@makeplane/plane-mcp-server'` | Node.js / npx chưa cài, hoặc thiếu `PLANE_MCP_SERVER_VERSION` | Cài Node.js >= 18, kiểm tra `npx --version`. Đặt `PLANE_MCP_SERVER_VERSION=0.1.5`. Chạy `pip install -r plane/requirements-live.txt`. |
| Plane API gián đoạn (timeout, 5xx, connection reset) | Upstream không khả dụng | Chuyển tạm về mock: đặt `USE_MOCK_PLANE=true` trong `.env`. F08 write adapter: lỗi kiểu này → `UNKNOWN_RESULT` → đối soát (`reconcile_attempt`) → thường là `RETRY_ALLOWED` (nếu chứng minh chưa ghi) hoặc `NEEDS_MANUAL_CHECK` (nếu không chứng minh được). Không tự retry ghi — cần approval mới. |
| `ValueError: allowed_project_ids phải là tập project_id không rỗng` | `PlaneMCPReadAdapter` khởi tạo thiếu `allowed_project_ids` | Truyền danh sách UUID project đã xác minh khi tạo adapter. Lấy UUID từ Gate G03 (`get_projects`). |
| Test fail sau khi cài `mcp >= 2.x` | `mcp >= 2` đổi tên thuộc tính `Tool.inputSchema` → `Tool.input_schema` | File `plane/requirements-live.txt` ghim `mcp>=1.9,<2`. Chạy `pip install -r plane/requirements-live.txt` để đảm bảo đúng phiên bản. |

> [!WARNING]
> **Không bao giờ retry ghi sau `UNKNOWN_RESULT`.** F08 thiết kế fail-closed: sau khi đã claim, lỗi write bất kỳ → `UNKNOWN_RESULT` → đối soát. Retry ghi phải qua revision + approval mới (F07/F06). Xem `executor/service.py` §6.

---

## 5. Chuyển về mock khi Plane API gián đoạn

Khi Plane API không khả dụng và bạn cần tiếp tục phát triển / chạy test:

```dotenv
# Trong .env:
USE_MOCK_PLANE=true
```

```bash
# Restart ứng dụng (hoặc re-import settings nếu dùng hot-reload).
# Chạy test để xác nhận mock hoạt động:
pytest
```

Mock dùng snapshot tổng hợp `fixtures/plane_mock_snapshot_v1.json` — dữ liệu
không phải bằng chứng Gate. Khi Plane API phục hồi, đặt lại
`USE_MOCK_PLANE=false` và chạy Gate check (§3) để xác nhận kết nối.

> [!TIP]
> Trong CI/CD, luôn giữ `USE_MOCK_PLANE=true` và không truyền token thật vào pipeline. Test offline (576 passed, WI-18) không cần kết nối Plane.

---

## 6. Tóm tắt biến bắt buộc theo chế độ

| Biến | Mock (`USE_MOCK_PLANE=true`) | Live (`USE_MOCK_PLANE=false`) | F08 process thêm |
|---|---|---|---|
| `USE_MOCK_PLANE` | `true` | `false` | — |
| `PLANE_MCP_SERVER_VERSION` | Không cần | `0.1.5` (ghim, bắt buộc) | — |
| `PLANE_API_TOKEN` | Không cần | **Bắt buộc** | — |
| `PLANE_API_BASE_URL` | Không cần | **Bắt buộc** | — |
| `PLANE_WORKSPACE_SLUG` | Không cần | **Bắt buộc** | **Bắt buộc** |
| `PLANE_WRITE_TOKEN` | ❌ Không đặt trong `.env` | ❌ Không đặt trong `.env` | **Bắt buộc** (env riêng) |
| `TASKMATE_PROCESS_ROLE` | Không cần | Không cần | `executor` |
