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
| `validate.py`, `rules.py`, `snapshot.py` | Bản schema/ID/scope trước đây — giữ nguyên để không vỡ `tests/test_validator_f07.py`; `proposal.py` dùng lại phần parse/ID/scope của nó | — |

Chưa cài: F07-APPROVAL-001 (revalidate approval), F07-STALE-001 (so fingerprint), F07-LIMIT-001.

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
```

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
