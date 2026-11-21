# UI demo — Chat / Review / Result / Trace Viewer nối service mock (Nhánh 4)

> ⚠️ **Mô phỏng cho demo — MOCK.** Đăng nhập = chọn actor/project trong sandbox phía server (KHÔNG phải
> xác thực/RBAC production). Agent F05, F03, F07, Executor F08 và Plane đều là **mock trong `ui/services/`**:
> không gọi LLM, không có LangGraph, Executor chỉ ghi vào **Plane MOCK in-memory** — không ghi Plane thật,
> không chứng minh API Gate (P01–P07 vẫn PENDING GATE).

## Chạy

Mọi thay đổi của nhánh này nằm trong `ui/` (không sửa file ngoài thư mục). Chạy từ thư mục gốc repo:

```bash
pip install -r ui/requirements.txt              # = requirements.txt gốc + streamlit
streamlit run ui/app.py --browser.gatherUsageStats false
pytest ui/tests                                 # backend + luồng mock + app/views (AppTest, không cần trình duyệt)
```

Khi merge, đề nghị Leader thêm `streamlit>=1.40,<2` vào `requirements.txt` gốc và `ui/tests` vào
`testpaths` trong `pyproject.toml` (nhánh UI không tự sửa hai file này).

## Luồng đã nối (demo P0 (1))

```
Chat (UI) ──► Agent F05 mock ──READ──► Plane MOCK (members, cycles, work items)
                 │  └─► recommend_assignees ──► F03 mock (top 3, §5.5)
                 ▼
          ProposedAction DRAFT (payload_hash = shared.hashing)
                 ▼
          F07 mock validate ──fail──► dừng BLOCKED, KHÔNG có review (lỗi có policy_rule_id)
                 ▼ pass (+ F07 verify Recommendation §5.7)
          ReviewRequest PENDING_REVIEW (24h)  ◄── Review (UI): duyệt / từ chối / sửa TỪNG action, "Duyệt tất cả"
                 ▼ APPROVE (actor từ server session, check vai trò §6.2, hash + revision)
          Approval ──► F07 revalidate (đọc lại member/cycle/trùng, approval hợp lệ) ──fail──► INVALIDATED, không ghi
                 ▼ pass
          Executor F08 mock: claim (action_id, revision) → CREATE → [ATTACH_CYCLE] → READBACK
                 ▼
          SUCCESS / PARTIAL_SUCCESS / UNKNOWN_RESULT / FAILED  ──► Result (UI) + trace §10.2 + audit
```

- **UI không gọi Plane WRITE**: view chỉ gọi `DemoBackend` bằng session token. Chỉ `MockExecutor` giữ writer;
  Agent/F03/F07 chỉ nhận reader (có test kiểm tra).
- **Duyệt theo lô (§6.3)**: "Duyệt tất cả" gửi một submission gồm nhiều quyết định APPROVE; backend xử lý từng
  action độc lập, mỗi action một `Approval` với `payload_hash` riêng; action không đủ quyền vẫn chờ.
- **EDIT**: revision + 1, hash mới, F07 validate lại, ghi `Approval(EDIT)` với hash TRƯỚC khi sửa, vô hiệu approval
  cũ; vai trò duyệt **không giảm** sau khi sửa (§6.2 — không hạ priority/bỏ Cycle để né duyệt).
- **F03 top 3** hiện ở Review (nhãn `fit_level` theo §5.5, lý do, evidence, workload, gaps, limitations — không điểm
  số); chọn ứng viên bằng ✏️ Sửa → `assignment_resolution = RECOMMENDED`.

## Dữ liệu demo: MiniShop (WI-03)

Project mặc định khi đăng nhập là **MiniShop — bán hàng online (MS)**, nạp từ bộ dữ liệu giả lập WI-03: 6 nhân sự
MEM-01..06 (Hưng = PM/Admin → OWNER), 40 Work Item MS-1..MS-40, Sprint 10–13, labels, kỹ năng, lịch nghỉ của Tùng
(19–20/11). UI bổ sung (ghi rõ provenance `ui-demo`): chị Lan (đại diện khách) là **guest** trên Plane; biên bản họp
20/11 + lô F02 3 việc và 1 đề xuất F05 chờ duyệt. Project "TaskMate Demo Sandbox" / "Marketing" vẫn giữ cho test.

Sinh lại từ file Excel (chỉ cần `openpyxl` lúc sinh): `python ui/mock/build_minishop.py <WI-03.xlsx>` rồi `pytest ui/tests`.

## Kịch bản demo MiniShop (5–7 phút)

1. Đăng nhập **Nguyễn Thu Hà — MEMBER** (project MiniShop).
2. **Chat**:
   - `Tạo task sửa lỗi màn hình theo dõi đơn hàng khi mất mạng, ưu tiên cao` → chưa giao → **F03 top 3** (evidence MS-…).
   - `Tạo task Xuất báo cáo doanh thu ra file Excel` → trùng **MS-22** → Agent hỏi lại.
   - `Giao cho Lan kiểm tra nội dung trang khuyến mãi` → Lan là guest → **F07 chặn** (`F07-SCOPE-001`), không có review.
3. **Review**: lô F02 (biên bản 20/11) — Hà chỉ duyệt được việc chưa giao/ưu tiên thấp; 2 việc cần Owner vẫn chờ.
4. **Đổi actor → Trần Quốc Hưng (OWNER)**: sửa (EDIT) chọn người F03, duyệt; duyệt `act-ms-0001` (gắn Sprint 13).
5. **Result**: trạng thái từng action, Execution + read-back, **Work Item đã ghi lên Plane MOCK**.
6. **Trace Viewer**: chọn trace (hoặc nhập `act-ms-0001` / trace_id) → 5 phần: quyết định tool (kèm lý do) →
   F03 (ứng viên, Work Item bằng chứng) → F07 (PASS/BLOCK + policy_rule_id) → HITL (chờ duyệt, EDIT/APPROVE/REJECT,
   người duyệt đã ẩn danh) → F08 (CREATE → ATTACH_CYCLE → READBACK, Plane ID).

## Trace Viewer & bảng `trace_events`

- Backend ghi mọi `EventEnvelope` (§10.2) vào bảng SQLite **`trace_events`** (`ui/services/trace_store.py`):
  `event_id` UNIQUE, index theo `trace_id` / `action_id` / `project_id`, `purge_older_than()` giữ 30 ngày (D24).
  Mặc định in-memory; đặt `TASKMATE_UI_TRACE_DB=<file.db>` để lưu ra file.
- **Một trace xuyên suốt một yêu cầu**: chat → câu hỏi lại → đề xuất → F07 → chờ duyệt → EDIT/APPROVE → F07 revalidate
  → F08. Đề xuất mẫu (seed) và lô F02 có trace riêng; quyết định sau này nối vào đúng trace của action.
- `DemoBackend.list_traces(token)`, `get_trace_view(token, trace_id)`, `trace_for_action(token, action_id)` — chỉ đọc
  trace của project trong phiên (trace project khác → `NOT_FOUND`).
- Payload chỉ chứa ID, nhãn, số đếm và safe_message của F07; reviewer được ẩn danh (`pseud-…`); không lưu token,
  chain-of-thought hay toàn văn biên bản. Tiêu đề (dữ liệu người dùng) được escape khi hiển thị.

## Cấu trúc

```
ui/
├── app.py                     # entry: st.navigation (Chọn actor | Chat / Review / Result)
├── views/                     # chỉ hiển thị; gọi backend bằng session token, escape mọi text không tin cậy
│   ├── common.py              # backend, sidebar, thẻ proposal, panel F03, execution, định dạng giờ GMT+7
│   ├── login.py · chat.py (nút trả lời câu hỏi lại) · review.py (lô, quyết định, sửa) · result.py
│   └── trace.py               # Trace Viewer: đọc trace_events theo trace_id / action_id
├── demo_backend/              # KHÔNG import streamlit → test bằng pytest
│   ├── session.py             # token opaque (SHA-256), TTL 8h, câu hỏi lại đang chờ, thread_id
│   ├── service.py             # DemoBackend = F06 backend + điều phối luồng với các service
│   ├── fixtures.py            # nạp + kiểm tra chéo mock JSON (hash, span biên bản, evidence F03, lịch nghỉ)
│   └── trace_view.py          # dựng các phần của Trace Viewer từ EventEnvelope
├── services/                  # MOCK thay nhánh khác — thay bằng module thật qua ports.py
│   ├── ports.py               # Protocol: PlaneReader, PlaneWriter, Recommender, Validator, Executor
│   ├── mock_plane.py          # Plane in-memory: Reader (READ) / Writer (chỉ Executor); giả lập lỗi để test
│   ├── mock_agent.py          # Agent F05 theo luật: trích trường, hỏi lại, kiểm tra trùng, gọi F03, ToolBudget
│   ├── mock_f03.py            # F03 luật cố định, đúng schema Recommendation
│   ├── mock_f07.py            # F07: SCHEMA/UPDATE/SCOPE/READ/ROLE/APPROVAL/STALE/F03 (policy_rule_id)
│   ├── mock_executor.py       # F08: claim, chặn khi approval sai, 2 bước CREATE+Cycle, đối soát timeout, read-back
│   └── trace_store.py         # SQLite trace_events (append/đọc theo trace_id/purge 30 ngày)
├── mock/demo_sandbox.json     # MiniShop (WI-03) + TaskMate sandbox: member, Plane seed, skill, lịch nghỉ, lô F02, F05
├── mock/build_minishop.py     # sinh phần MiniShop từ file Excel WI-03
└── tests/
    ├── test_ui_sandbox.py     # phiên, idempotency, reset (không cần Streamlit)
    ├── test_ui_pipeline.py    # luồng Chat → Agent → F07 → Review → F07 → Executor, F03, lô, EDIT, các ca chặn
    ├── test_ui_trace.py       # trace_events, trace xuyên suốt, Trace Viewer, dữ liệu MiniShop
    └── test_ui_app.py         # app + views bằng AppTest (skip nếu chưa cài streamlit)
```

## Ranh giới tin cậy đã cài đặt

| Quy tắc (File 01/02, đặc tả) | Cách làm |
|---|---|
| actor_id lấy từ server session | UI chỉ giữ `tm_session_token`; backend tra `ActorContext` |
| Body quyết định không có actor_id | `ReviewDecisionInput` (`extra=forbid`), validate lại ở backend |
| Quyết định gắn revision + payload_hash đã xem | lệch → `APPROVAL_INVALID`; sau EDIT hash cũ bị từ chối |
| Idempotency `submission_id` (D25) | fingerprint nội dung; trùng → `ALREADY_PROCESSED`, khác nội dung → `CONFLICT` |
| Quyền duyệt §6.2 | F07 mock `check_approver`: Member chỉ duyệt việc tự giao/không giao, priority ≤ medium, không Cycle, hạn không ở quá khứ |
| Chỉ ghi sau revalidate (§8) | APPROVE → F07 revalidate → Executor; lỗi → `INVALIDATED`, approval bị vô hiệu, không ghi |
| Không blind retry CREATE | timeout → đối soát theo `client_ref`; không xác định → `UNKNOWN_RESULT`/`NEEDS_MANUAL_CHECK` |
| CREATE + Cycle = 2 bước (D18) | bước 2 lỗi → `PARTIAL_SUCCESS`, giữ Plane ID |
| Không kết luận "không trùng" khi đọc thiếu | Agent dừng `READ_FAILED`; F07 `READ-001` là chốt cuối |
| Nội dung không tin cậy (chat, F02, tên) | escape Markdown trước khi hiển thị (`common.md*`) |

## Sandbox dùng chung & reset

Trạng thái proposal/review/approval/Plane MOCK **dùng chung theo `project_id`** (chủ đích cho demo nhiều vai trò).
Chat và câu hỏi lại là dữ liệu theo phiên. `reset_project()` chỉ cho OWNER/AUTHORIZED_ROLE: xóa đề xuất từ chat,
approval, kết quả Executor, Work Item do Executor MOCK tạo; phát hành lại review mẫu với ID mới (form cũ → `STALE_STATE`).
Không reset: phiên, chat, project khác, audit, trace, sổ `submission_id`.

## Chưa làm / giới hạn

- Agent thật (LangGraph + LLM, checkpointer SQLite, `Command(resume)`): hiện `resume_status=RESUMED` chỉ nghĩa là
  mọi action của review đã có quyết định và backend đã chạy tiếp F07 → Executor MOCK.
- F03 thật (LLM + RAG), F07 chính thức (nhánh Validator), Executor/Plane thật (sau API Gate G05–G09).
- Xác thực thật; lưu SQLite cho state proposal/approval (đang ở bộ nhớ, mất khi restart); trace đã ở SQLite `trace_events` (in-memory mặc định) — khi nhóm có thư viện trace chung, thay `SqliteTraceStore` bằng thư viện đó.
- Executor mock chỉ hỗ trợ `CREATE_WORK_ITEM` (F05); UPDATE/ASSIGN/ATTACH_CYCLE chờ F01/F02 thật.

## Thay mock bằng module thật

Cung cấp object thỏa `ui/services/ports.py` rồi sửa `build_services()` trong `ui/demo_backend/service.py`.
View và F06 backend không phải đổi. Agent/F03/F07 **chỉ được nhận reader**; chỉ Executor nhận writer/credential.

## Đổi mock data

Sửa `ui/mock/demo_sandbox.json` rồi chạy `pytest ui/tests`. Fixture được kiểm tra chéo: `payload_hash`, `source_hash`
và span biên bản (MEETING_SPAN), evidence của skill profile phải là Work Item của đúng member. Test báo hash đúng nếu lệch.
