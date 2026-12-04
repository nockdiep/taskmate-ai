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
| `LLM_PROVIDER` | Không | `anthropic` (mặc định khi bỏ trống) hoặc `gemini`. Một provider cho cả Agent + F03, không tự fallback |
| `LLM_MODEL` | Có | `claude-sonnet-5-5` (anthropic). Với `gemini` **bắt buộc** đặt tên model Gemini đầy đủ; sai họ model → lỗi cấu hình |
| `LLM_API_KEY` | Có (anthropic) | Key Anthropic |
| `GEMINI_API_KEY` | Có (gemini) | Key Gemini API (google-genai). Không dùng chung `LLM_API_KEY` |
| `PLANE_API_BASE_URL` | Có (live) | `https://api.plane.so` — không có dấu `/` cuối |
| `PLANE_API_TOKEN` | Có (live) | Token **đọc** từ §1 |
| `PLANE_WORKSPACE_SLUG` | Có (live) | Slug workspace của bạn |
| `PLANE_MCP_SERVER_VERSION` | **Bắt buộc ghim** | `0.1.5` — xem §2.2 |
| `USE_MOCK_PLANE` | Có | `true` (mặc định) hoặc `false` — xem §2.3 |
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

### 2.3 Chế độ Mock vs Live

| Biến | Hành vi |
|---|---|
| `USE_MOCK_PLANE=true` | *(Mặc định)* Dùng `PlaneMockAdapter` với snapshot tổng hợp `fixtures/plane_mock_snapshot_v1.json`. Không cần token hay Node.js. Thích hợp để phát triển / chạy test offline. |
| `USE_MOCK_PLANE=false` | Dùng `PlaneMCPReadAdapter` kết nối stdio thật đến `@makeplane/plane-mcp-server@0.1.5`. Cần `PLANE_API_TOKEN`, `PLANE_WORKSPACE_SLUG`, `PLANE_API_BASE_URL`, Node.js và npx. |

**Ví dụ file `.env` chế độ mock:**

```dotenv
USE_MOCK_PLANE=true
PLANE_API_TOKEN=
PLANE_API_BASE_URL=
PLANE_WORKSPACE_SLUG=
PLANE_MCP_SERVER_VERSION=0.1.5
```

**Ví dụ file `.env` chế độ live:**

```dotenv
USE_MOCK_PLANE=false
PLANE_API_TOKEN=<token-doc-cua-ban>
PLANE_API_BASE_URL=https://api.plane.so
PLANE_WORKSPACE_SLUG=<workspace-slug-cua-ban>
PLANE_MCP_SERVER_VERSION=0.1.5
```

> [!TIP]
> Chạy `pytest` không cần `USE_MOCK_PLANE=false`. Toàn bộ 576 test offline (WI-18) đều dùng mock/adapter giả. Chỉ chuyển sang live khi tái kiểm chứng Gate (`python -m plane.gate_check …`).

### 2.4 `PLANE_WRITE_TOKEN` cho process F08

`PLANE_WRITE_TOKEN` là token **ghi riêng biệt** chỉ cấp cho process F08.
Module `executor/credentials.py` là nơi duy nhất đọc key này và chặn mọi
process không phải F08.

```bash
# Chỉ khi khởi động process F08:
TASKMATE_PROCESS_ROLE=executor \
PLANE_WRITE_TOKEN=<token-ghi-cua-ban> \
python -m executor.main   # (hoặc lệnh tương đương của F08)
```

**Quy tắc:**

- Agent, UI, F03 **không được** import `executor.credentials`.
- Môi trường test/sandbox: có thể đặt `PLANE_ALLOW_TOKEN_FALLBACK=1` để F08
  dùng `PLANE_API_TOKEN` làm fallback (ghi log cảnh báo). Không bao giờ đặt
  biến này trong production.
- `PlaneWriteConfig.__repr__` không bao giờ in token; log audit chỉ ghi
  `token_source` (tên biến env).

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
| `ATTACH_CYCLE` / `CREATE` kèm cycle dừng ở `NEEDS_MANUAL_CHECK` với chẩn đoán `FIELD_MISMATCH:[cycle_id]` | **Giới hạn đã biết của MCP 0.1.5:** `get_issue_using_readable_identifier` trả `cycle_id = null` cho item đã ở trong cycle (xác nhận G06, 2026-11-20) | **Fail-safe có chủ đích** — Plane đã gắn cycle nhưng đường đọc MCP không chứng minh được. Người vận hành: (1) xác minh trực tiếp trên Plane UI hoặc qua REST GET `…/issues/<id>/`; (2) nếu đã đúng, gọi `reconcile_attempt` / `reconcile_execution` để ghi nhận (kết quả vẫn `NEEDS_MANUAL_CHECK` với MCP 0.1.5); (3) chờ ADR chọn nguồn đọc `cycle_id` (REST GET — Phương án C cho riêng trường này). |
| `PaginatedResult.complete = False` / `INCOMPLETE` khi đọc members | Live chưa có nguồn membership project đã xác minh (H-04, G02/G03 PENDING) | Đây là fail-closed có chủ đích. Agent không resolve được assignee ở chế độ live cho đến khi có nguồn membership (ADR riêng). Dùng mock (`USE_MOCK_PLANE=true`) để phát triển. |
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
| `PLANE_MCP_SERVER_VERSION` | `0.1.5` (ghim, bắt buộc) | `0.1.5` (ghim, bắt buộc) | — |
| `PLANE_API_TOKEN` | Không cần | **Bắt buộc** | — |
| `PLANE_API_BASE_URL` | Không cần | **Bắt buộc** | — |
| `PLANE_WORKSPACE_SLUG` | Không cần | **Bắt buộc** | **Bắt buộc** |
| `PLANE_WRITE_TOKEN` | ❌ Không đặt trong `.env` | ❌ Không đặt trong `.env` | **Bắt buộc** (env riêng) |
| `TASKMATE_PROCESS_ROLE` | Không cần | Không cần | `executor` |
