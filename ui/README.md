# UI demo — Streamlit skeleton + phiên đăng nhập giả lập (Nhánh 4)

> ⚠️ **Mô phỏng cho demo.** Chọn actor/project = "đăng nhập" giả lập trong sandbox phía server.
> KHÔNG phải xác thực/RBAC production. Không có thao tác ghi Plane, không gọi LLM, không có LangGraph.

## Chạy

Mọi thay đổi của nhánh này nằm trong `ui/` (không sửa file ngoài thư mục). Chạy từ thư mục gốc repo:

```bash
pip install -r ui/requirements.txt              # = requirements.txt gốc + streamlit
streamlit run ui/app.py --browser.gatherUsageStats false
pytest ui/tests                                 # backend sandbox + app/views (AppTest, không cần trình duyệt)
```

Khi merge, đề nghị Leader thêm `streamlit>=1.40,<2` vào `requirements.txt` gốc và `ui/tests` vào
`testpaths` trong `pyproject.toml` (nhánh UI không tự sửa hai file này).

Mở http://localhost:8501 → chọn project + actor → **Vào sandbox**.

## Kịch bản demo (khoảng 3 phút)

1. Đăng nhập **Trần Thị Bình — MEMBER** (project TaskMate Demo Sandbox).
2. **Chat**: hỏi "tình hình?" → agent mock báo có 1 đề xuất đang chờ duyệt.
3. **Review**: thấy proposal `act-demo-0001` (CREATE, priority high, giao cho Chi), trạng thái
   **PENDING_REVIEW**, thời hạn 24h, revision + payload_hash. Nút duyệt bị khóa: action cần **OWNER**.
4. Mở *🛡️ Thử giả mạo* → gửi body có `actor_id` của Owner → backend từ chối `VALIDATION_FAILED`.
5. Sidebar **Đổi actor** → đăng nhập **Nguyễn Văn An — OWNER** → Review → Duyệt.
6. **Result**: action `APPROVED`, Approval ghi `actor_id` lấy từ server session, "chưa thực thi (F08 chưa nối)",
   nhật ký AuditEvent.
7. **Reset dữ liệu demo** để chạy lại. Đăng nhập Bình ở *Marketing Demo Sandbox* để thấy project khác không có review.

## Cấu trúc

```
ui/
├── app.py                  # entry: st.navigation (Chọn actor | Chat / Review / Result)
├── views/                  # chỉ hiển thị; gọi backend bằng session token
│   ├── common.py           # get_backend (cache_resource), sidebar phiên, thẻ proposal, định dạng giờ GMT+7
│   ├── login.py            # chọn actor/project (giả lập)
│   ├── chat.py · review.py · result.py
├── demo_backend/           # KHÔNG import streamlit → test bằng pytest
│   ├── session.py          # SandboxSessionStore: token opaque, lưu SHA-256, TTL 8h, revoke
│   ├── service.py          # DemoBackend: login/logout, chat mock, review view, submit (mock F06), result
│   └── fixtures.py         # nạp + kiểm tra mock JSON bằng shared.models
├── mock/demo_sandbox.json  # ProjectSummary, MemberSummary, ProposalBatch, ProposedAction, ReviewRequest
├── tests/test_ui_sandbox.py   # backend sandbox (không cần Streamlit)
├── tests/test_ui_app.py       # app + views bằng streamlit.testing.AppTest (skip nếu chưa cài streamlit)
└── requirements.txt        # -r ../requirements.txt + streamlit
```

## Ranh giới tin cậy đã cài đặt

| Quy tắc (File 01/02) | Cách làm trong skeleton |
|---|---|
| actor_id lấy từ server session, không đọc từ client | UI chỉ giữ `tm_session_token`; mọi hàm backend nhận token và tự tra `ActorContext` |
| Body quyết định không có actor_id | Dùng `ReviewDecisionInput` (`extra=forbid`); backend validate lại cả khi UI đưa model; có test |
| Quyết định gắn revision + payload_hash đã xem | Form gửi đúng `revision`/`reviewed_payload_hash`; lệch → `APPROVAL_INVALID` |
| Idempotency theo `submission_id` (D25) | Lưu fingerprint nội dung (`request_fingerprint`: review_request_id + decisions, bỏ `submitted_at`). Cùng ID + cùng actor/project + cùng nội dung → `ALREADY_PROCESSED`; cùng ID nhưng khác nội dung/actor/project → `CONFLICT`, không áp dụng |
| ReviewRequest hết hạn sau 24h (D20) | Sandbox phát hành lại review lúc khởi tạo; quá hạn → `EXPIRED` |
| Phạm vi project | Session gắn 1 project; review của project khác → `NOT_FOUND` |
| UTC ở backend, giờ địa phương ở UI (D08) | `fmt_dt` hiển thị Asia/Ho_Chi_Minh |

## Trạng thái sandbox dùng chung & phạm vi reset

Trạng thái proposal/review/approval được **dùng chung theo `project_id`** — đây là thiết kế chủ đích cho demo
nhiều vai trò: Member và Owner (hai phiên/tab) cùng thấy một proposal, giống server thật nơi proposal thuộc
project chứ không thuộc phiên. Chat là dữ liệu theo phiên.

`reset_project()`:

| | Phạm vi |
|---|---|
| Quyền | Chỉ OWNER/AUTHORIZED_ROLE; MEMBER → `FORBIDDEN`. UI bắt tick xác nhận và hiện số phiên khác bị ảnh hưởng |
| Có reset (mọi phiên của project) | actions, batches, reviews, approvals; review phát hành lại với ID mới (`…-e{n}`) |
| Không reset | phiên đăng nhập + chat từng phiên, project khác, audit log (append-only, thêm `demo.reset`), sổ `submission_id` |
| Form cũ ở phiên khác | Gửi vào review cũ (đã retired) → `STALE_STATE` (`F07-STALE-001`) |
| Gửi lại request trước reset | `ALREADY_PROCESSED` với kết quả cũ, không áp dụng vào review mới |

## Chưa làm (nhiệm vụ sau)

- Xác thực thật (thay `DemoBackend.login_sandbox`); RBAC thật = F07 `F07-ROLE-001` + quyền Plane thật.
  `role_satisfies()` hiện chỉ là policy demo để hiển thị.
- EDIT (tăng revision, vô hiệu approval cũ), "Duyệt tất cả" cho lô nhiều action.
- LangGraph `Command(resume)` (hiện luôn trả `resume_status=WAITING`), F07 revalidate, F08 execute/readback.
- Lưu SQLite: state sandbox đang ở bộ nhớ, mất khi restart Streamlit.
- Trang Trace.

## Đổi mock

Sửa `ui/mock/demo_sandbox.json` rồi chạy `pytest ui/tests`. Nếu sửa payload, test sẽ báo
`payload_hash` mới cần điền (đồng thời cập nhật `review_requests[].payload_hashes`).
