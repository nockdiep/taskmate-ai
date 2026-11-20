# F07 Validator + RBAC + approval contract (WI-15)

Deterministic: không LLM, không mạng, không Plane WRITE, không import credential (`tests/test_f07_proposal.py`
quét import). Mọi lỗi là `ContractError` có `policy_rule_id` (`F07-*`), `code` theo `RULE_ERROR_CODE`,
`retryable` theo `default_retryable`, `safe_message` tiếng Việt không chứa ID.

| Module | Nội dung | Rule |
|---|---|---|
| `policy.py` | `POLICY_VERSION="f07-v0.1"`, `POLICY_RULES` (mô tả/ErrorCode/retryable/module cài), `rule_error()`, `build_result()` | — |
| `context.py` | `AuthenticatedActorContext` (frozen, chỉ từ server session), `PlaneReadSnapshot` (Protocol), `InMemoryPlaneSnapshot`, `LegacySnapshotView` | — |
| `rbac.py` | `required_role()`, `check_approver()`, `stricter()`, `build_permission_snapshot()` | F07-ROLE-001 (+ SCOPE-001) |
| `proposal.py` | `validate_proposal()` → `ProposalValidationResult` (là `ValidationResult` + `required_role`, `role_reasons`) | SCHEMA / UPDATE / SCOPE / READ-001 |
| `recommendation.py` | `verify_recommendation()` theo §5.7 | F07-F03-001 (+ SCOPE / READ-001) |
| `fingerprint.py` | `compute_work_item_fingerprint()` — before_state_fingerprint (D19), cùng công thức F08 | — |
| `revalidate.py` | `revalidate_approved_action()` — kiểm lại ngay trước F08 | APPROVAL / STALE-001 (+ SCHEMA / ROLE / SCOPE / READ) |
| `approval.py` | `process_review_decisions()` — POST /reviews/{id}/decisions: parse body, idempotency theo submission_id, quyết định từng action, EDIT → revision mới, `ResumePayload` | SCHEMA / APPROVAL / ROLE / SCOPE (+ lỗi của validate_proposal khi EDIT) |
| `validate.py`, `rules.py`, `snapshot.py` | Bản schema/ID/scope trước đây — giữ nguyên để không vỡ `tests/test_validator_f07.py`; `proposal.py` dùng lại phần parse/ID/scope của nó | — |

Chưa cài: F07-LIMIT-001 (Agent đếm qua `ToolBudget.record_validator_reject`).

## Cách dùng

```python
from validator.context import AuthenticatedActorContext
from validator.proposal import validate_proposal
from validator.rbac import check_approver, build_permission_snapshot, stricter

actor = AuthenticatedActorContext.from_server_session(          # backend, sau khi xác thực session
    actor_id=session.user_id, project_id=session.project_id, plane_member_id=session.plane_member_id,
    taskmate_role=session.taskmate_role, plane_role=session.plane_role, authenticated_at=session.at)

res = validate_proposal(raw_action, actor, snapshot, now=now, meeting_sources={source_id: text})
# res.passed / res.policy_rule_ids / res.errors / res.required_role → ReviewRequest.required_roles_by_action

# F06, khi người duyệt bấm APPROVE (approver = AuthenticatedActorContext của người duyệt):
errs = check_approver(action, res.required_role, approver, now, requester_member_id=<người đề xuất>)
snap = build_permission_snapshot(action, res.required_role, approver, now,
                                 requester_member_id=<người đề xuất>, errors=errs)
# EDIT: new_required = stricter(old_required, validate_proposal(edited...).required_role)

# Ngay trước F08 (snapshot = dữ liệu Plane vừa đọc lại; approver = session HIỆN TẠI của người duyệt):
rv = revalidate_approved_action(action, approval, approver, snapshot, now=now,
                                required_role=review.required_roles_by_action[action.action_id],
                                review_expires_at=review.expires_at, requester_member_id=<người đề xuất>)
if not rv.passed:   # action → INVALIDATED, approval.invalidated_at = now, ghi audit; KHÔNG gọi F08
    ...
```

`before_state_fingerprint` khi tạo UPDATE/ASSIGN/ATTACH_CYCLE: `compute_work_item_fingerprint(item_vừa_đọc)`.

## Giả định

Các điểm đặc tả chưa nói rõ; đã chọn phương án an toàn nhất (fail-closed). Cần nhóm xác nhận khi khóa D02/D03.

1. **Mã rule**: dùng `PolicyRuleId.ROLE_001` = `F07-ROLE-001` cho "POL-ROLE-001" (D23) — repo đã chốt hệ `F07-*`
   (docs/06), không định nghĩa mã mới.
2. **Không có `ui/services/ports.py` / `mock_f07.py`** trong repo lúc làm, nên interface theo yêu cầu WI-15 + File 02.
   Khi UI có port, chỉ cần adapter mỏng.
3. **`validate_proposal` trả `ProposalValidationResult`** (lớp con của `ValidationResult`, thêm `required_role`,
   `role_reasons`) vì `ValidationResult` có `extra=forbid`. Cần đúng schema File 01 → `.as_validation_result()`.
4. **Requester = actor_ctx của `validate_proposal`** (người đang gửi đề xuất). `check_approver` cần
   `requester_member_id` do backend lưu; thiếu → MEMBER không được duyệt (không chứng minh được "việc của chính mình").
   OWNER/AUTHORIZED_ROLE không bị ảnh hưởng.
5. **MEMBER chỉ duyệt khi**: người duyệt là người đề xuất VÀ mọi assignee mới là chính người đó (hoặc không giao).
   Member duyệt việc "tự giao" của người khác → ROLE-001.
6. **Vai trò yêu cầu không hạ được**: `check_approver` lấy `stricter(required truyền vào, required_role tính lại)`.
   OWNER và AUTHORIZED_ROLE cùng mức.
7. **Trạng thái hiện tại của work item** (UPDATE/ASSIGN/ATTACH_CYCLE, khi `validate_proposal` đọc được): đang
   high/urgent, đang trong Cycle, hoặc đang giao cho người khác → OWNER (§6.2 "không tự hạ priority/bỏ Cycle để né
   duyệt"). Hệ quả: Member sửa việc trong sprint cũng cần Owner — chặt hơn đặc tả, cần nhóm xác nhận.
8. **Vai trò Plane**: admin(20)/member(15) được ghi; guest(5) và viewer(10) bị chặn; giá trị lạ/thiếu → `unknown` →
   chặn. TaskMate OWNER mà Plane guest vẫn bị chặn (giao TaskMate ∩ Plane).
9. **Hạn quá khứ** so theo ngày Asia/Ho_Chi_Minh qua `is_due_date_in_past` (D27); hạn = hôm nay không phải quá khứ.
10. **Thiếu `before_state_fingerprint`** (UPDATE/ASSIGN/ATTACH_CYCLE) → F07-SCHEMA-001 (D19 bắt buộc lưu). So khớp
    fingerprint là STALE-001 ở bước revalidate, chưa cài.
11. **Evidence** (mọi kind): `project_id` bắt buộc và phải bằng project của actor (thiếu → SCOPE-001); `provenance`
    toàn khoảng trắng hoặc `captured_at` ở tương lai → SCHEMA-001. GOAL_REFERENCE/SKILL_PROFILE/OTHER chưa có nguồn tra
    cứu nên chỉ kiểm các điều kiện này.
12. **MEETING_SPAN**: `meeting_sources` là `{source_id: văn bản gốc}`; so `source_hash` bằng `compute_source_hash`,
    span trên `normalize_source_text`, `excerpt` phải bằng ĐÚNG đoạn `[start, end)` (không chuẩn hóa thêm). Không có
    nguồn / sai hash / sai span / sai excerpt → **F07-SCHEMA-001** (không retry được; READ-001 là lỗi retryable nên
    không dùng cho trường hợp này).
13. **READ-001 cho CREATE**: `read_complete=False` mà không có `duplicate_candidates` → READ-001. Có ứng viên trùng thì
    không coi là kết luận "không trùng" nên cho qua. `read_complete=True` và không có ứng viên → F07 tự gọi
    `snapshot.search_work_items(title)`; kết quả `complete=False` → READ-001.
14. **Trace**: `validate_proposal` phát 1 event `f07.validation` chỉ khi có TraceContext (truyền `trace_ctx` hoặc đang
    trong `use_trace`); không có thì không phát, để hàm chạy thuần trong test/UI mock.
15. **verify_recommendation**:
    - `skill_profiles` là kho phía server (nguồn sự thật về provenance), không lấy từ output F03. Hai bản ghi cùng
      `skill_id` khác nội dung → reject (không chọn bản "verified").
    - "Không nâng self_reported thành verified": candidate dựa trên hồ sơ `self_reported`/`seed_demo` phải có
      `limitations` riêng; không có → F03-001. Recommendation không có trường provenance nên đây là kiểm tra deterministic
      khả dĩ nhất. F07 không đọc nội dung `limitations`/`rationale`.
    - Khi danh sách member đầy đủ, mọi member active + eligible của project phải nằm trong `eligible_member_ids`
      (không loại người khỏi pool, đặc tả §5 "không loại người do thiếu kết quả embedding"). Danh sách member chưa đầy đủ mà `data_complete=True` → READ-001.
    - `data_complete=True` nhưng `retrieval_coverage.read_complete=False` → F03-001.
    - Candidate phải nằm trong `evaluated_member_ids`.
    - Skill profile phải cùng project với **snapshot** (server), không so với `rec.project_id`.
    - Evidence work item: "có quan hệ assignment" = `member_id ∈ work_item.assignee_ids` tại snapshot hiện tại.
    - Lỗi schema/bất biến model → F03-001 (kể cả object dựng bằng `model_construct`, được dump rồi parse lại).
16. **`AuthenticatedActorContext`**: Python không chặn tuyệt đối việc tự khởi tạo; bảo đảm bằng quy ước
    (`from_server_session`, `source` chỉ nhận `"server_session"`) và `validate_proposal` từ chối `ActorContext` cũ.
17. **Fingerprint là bản sao, không re-export**: `executor/service.py` chưa có trong repo; bản tham khảo
    (`../executor_service_tham_khao.py`) import `executor.store`/`executor.write_adapter` (chưa tồn tại, thuộc process
    F08) và `tests/test_validator_f07.py` cấm `validator/` import `executor`. Công thức chép đúng bản tham khảo: JCS +
    SHA-256 trên mọi trường DTO trừ `provenance`, **`assignee_ids` và `label_ids` được sắp xếp**, gồm `updated_at`.
    Golden vector khóa ở `tests/test_f07_fingerprint.py`; test so với `executor.service` tự chạy khi file đó xuất hiện
    (và không chạm credential). TODO: chuyển sang `shared/hashing.py` — cần Leader duyệt.
18. **Mọi fail ở revalidate → INVALIDATED**, kể cả khi chỉ có READ-001 (lỗi đọc, retryable). Bản tham khảo F08 có trạng
    thái BLOCKED cho lỗi đọc ở pre-write guard; F07 chọn fail-closed. Nếu nhóm muốn READ-001 → BLOCKED (giữ APPROVED, thử
    lại), caller có thể phân biệt bằng `all(e.retryable for e in res.errors)`.
19. **Approval phải có `expires_at`** (D20: không muộn hơn ReviewRequest). `expires_at is None` → APPROVAL-001;
    `expires_at == now` coi là đã hết hạn.
20. **`action.status` phải là `APPROVED`** (giống `default_revalidate` của F08) → nếu không, APPROVAL-001.
21. **Quyền hiện tại** = `actor_ctx` mới lấy từ session + vai trò Plane của người duyệt **đọc lại trong snapshot**
    (`MemberSummary.role`); bị hạ xuống guest/viewer/không rõ ở bất kỳ nguồn nào → ROLE-001. `permission_snapshot`
    lúc duyệt có `allowed=False` hoặc `required_approval_role` thấp hơn `required_role` → ROLE-001. Vai trò cần =
    `stricter(required_role, required_role tính lại với trạng thái work item hiện tại)`.
22. **Phạm vi đọc lại SCOPE**: chỉ các ID mà WRITE sẽ dùng (assignee, cycle, label, work item đích) + actor. Evidence và
    `duplicate_candidates` bị xóa sau khi duyệt KHÔNG chặn ghi (chúng không đi vào payload ghi).
23. **Work item đích bị xóa** trong lúc chờ → SCOPE-001 (không thuộc project nữa), không báo thêm STALE-001; đọc thiếu →
    READ-001.
24. **Trùng tiêu đề khi CREATE (STALE-001)**: quét toàn bộ `search_work_items(None)` rồi so tiêu đề chuẩn hóa (NFC,
    gộp khoảng trắng, không phân biệt hoa thường) — không dựa vào ngữ nghĩa search của adapter. Mọi item trùng tiêu đề
    không nằm trong `duplicate_candidates` đều chặn (kể cả item có từ trước nhưng không được liệt kê).
25. **`process_review_decisions` trả `ReviewProcessResponse`** (lớp con của `ReviewDecisionResponse`, thêm `errors:
    list[ContractError]` có `policy_rule_id` và `details.action_id`) vì `ReviewDecisionResponse` chỉ có
    `safe_error_code`. Body HTTP đúng File 02 → `.as_response()`.
26. **Tham số thêm (keyword)**: `requesters` (action_id → Plane member ID người đề xuất; thiếu → MEMBER không duyệt
    được, theo giả định 4), `existing_approvals` (Approval đã lưu, để vô hiệu APPROVE cũ khi EDIT), `meeting_sources`
    (để `validate_proposal` kiểm MEETING_SPAN của bản EDIT).
27. **Mọi quyết định (kể cả REJECT và EDIT) đều qua `check_approver`** theo `required_roles_by_action`: Member không
    được từ chối hay sửa đề xuất cần Owner.
28. **Trạng thái action**: APPROVE/REJECT chỉ áp dụng cho action `PENDING_REVIEW`; EDIT áp dụng cho `PENDING_REVIEW`
    hoặc `APPROVED` (chưa thực thi) — trường hợp sau làm Approval APPROVE chưa dùng bị vô hiệu (`invalidated_at=now`,
    trả kèm trong danh sách Approval). Approval đã `consumed_at` không bị đụng tới.
29. **`review` được cập nhật tại chỗ** (`payload_hashes`, `required_roles_by_action`; `status=COMPLETED` khi
    resume_ready) vì chữ ký trả về không có review; `actions` đầu vào không bị sửa.
30. **Không thuộc project / review hết hạn / review không PENDING / review_request_id lệch / actor không còn là member
    active** → cả submission `REJECTED`, không áp dụng gì; `resume_status=BLOCKED` khi review hết hạn hoặc không còn
    PENDING, ngược lại WAITING. Project của review suy ra từ `project_id` các action của review (ReviewRequest không
    có project_id). Hết hạn khi `now >= expires_at`.
31. **Trạng thái submission**: `ACCEPTED` khi ≥1 quyết định được áp dụng; tất cả đều lỗi → `REJECTED` (vẫn lưu để
    idempotent). Body không parse được → `REJECTED`, KHÔNG lưu (chưa có fingerprint); `submission_id` trong response
    lấy từ body nếu là chuỗi, ngược lại `"invalid"`.
32. **Idempotency**: khóa là `submission_id`; khớp khi cùng actor_id + project_id + fingerprint. Lần gửi lại trả đúng
    Approval/ResumePayload đã lưu (cùng approval_id) với status `ALREADY_PROCESSED`. `SubmissionStore.put` phải là
    insert UNIQUE (trả False nếu đã có) — bản SQLite nên dùng UNIQUE(submission_id).
33. **ResumePayload.decisions** gồm mọi action của review đã có quyết định cuối (APPROVED/REJECTED) cộng các EDIT của
    submission này; `approval_id=None` cho quyết định từ submission trước (caller tra Approval theo
    action_id + revision). `resume_ready` = mọi action của review đã APPROVED hoặc REJECTED (EDIT đưa action về
    PENDING_REVIEW nên chưa ready). Không áp dụng được gì → `ResumePayload=None`.
34. **EDIT**: vai trò mới = `stricter(cũ, required_role(bản sửa, người đề xuất gốc), required_role từ
    validate_proposal với người sửa)` — không bao giờ giảm. Approval EDIT có `reviewed_payload_hash` = hash TRƯỚC khi
    sửa, `revision` cũ, `expires_at=None`. Bản sửa phải khác bản cũ theo `payload_for_hash`.
