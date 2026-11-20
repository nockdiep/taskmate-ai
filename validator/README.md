# F07 Validator + RBAC + approval contract (WI-15)

F07 kiểm tra **deterministic**: không gọi LLM, không mạng, không Plane WRITE, không import credential/executor
(`tests/test_f07_proposal.py` quét import mọi file `validator/*.py`). Mọi lỗi là `ContractError` có
`policy_rule_id` (`F07-*`), `code` đúng `shared.errors.RULE_ERROR_CODE`, `retryable` theo `default_retryable`,
`safe_message` tiếng Việt không chứa ID. Actor **chỉ** lấy từ `AuthenticatedActorContext` (server session) — không bao
giờ từ body client.

Luồng: Agent → `validate_proposal` → F06 tạo `ReviewRequest` → `process_review_decisions` → resume →
`revalidate_approved_action` → F08 `execute_approved_action`.

| Module | Nội dung |
|---|---|
| `policy.py` | `POLICY_VERSION="f07-v0.1"`, `POLICY_RULES`, `MESSAGES`, `rule_error()`, `build_result()` |
| `context.py` | `AuthenticatedActorContext`, `PlaneReadSnapshot` (Protocol), `InMemoryPlaneSnapshot`, `normalize_plane_role()` |
| `rbac.py` | `required_role()`, `check_approver()`, `stricter()`, `build_permission_snapshot()` |
| `proposal.py` | `validate_proposal()` → `ProposalValidationResult` |
| `recommendation.py` | `verify_recommendation()` (F03, §5.7) |
| `fingerprint.py` | `compute_work_item_fingerprint()` (D19) |
| `approval.py` | `process_review_decisions()`, `ResumePayload`, `SubmissionStore`, `InMemorySubmissionStore` |
| `revalidate.py` | `revalidate_approved_action()` |
| `validate.py`, `rules.py`, `snapshot.py` | Bản schema/ID/scope cũ, giữ để không vỡ `tests/test_validator_f07.py`; module mới dùng lại phần parse/ID/scope |

## API công khai

```python
# validator.context
AuthenticatedActorContext.from_server_session(*, actor_id: str, project_id: str, plane_member_id: str,
    taskmate_role: ApproverRole | str, plane_role: object, authenticated_at: datetime) -> AuthenticatedActorContext
class PlaneReadSnapshot(Protocol):          # project_id; list_members/list_cycles/list_labels/list_states()
    def get_work_item(self, work_item_id: str) -> WorkItemLookup: ...           # FOUND / NOT_FOUND / UNKNOWN
    def search_work_items(self, query: str | None = None) -> PaginatedResult[WorkItemSummary]: ...

# validator.proposal
validate_proposal(raw_or_action: ProposedAction | Mapping, actor_ctx: AuthenticatedActorContext,
                  snapshot: PlaneReadSnapshot, *, now: datetime, meeting_sources: Mapping[str, str] | None = None,
                  trace_ctx: TraceContext | None = None, store: TraceStore | None = None) -> ProposalValidationResult
# ProposalValidationResult = ValidationResult + required_role: ApproverRole | None + role_reasons: list[str]

# validator.rbac
required_role(action: ProposedAction, requester_member_id: str | None, now: datetime, *,
              current: WorkItemSummary | None = None) -> tuple[ApproverRole, list[str]]
check_approver(action, required: ApproverRole, actor_ctx, now, *, requester_member_id: str | None = None,
               current: WorkItemSummary | None = None) -> list[ContractError]          # [] = được duyệt
stricter(a: ApproverRole, b: ApproverRole) -> ApproverRole
build_permission_snapshot(action, required, actor_ctx, now, *, requester_member_id=None, current=None,
                          errors=None) -> PermissionSnapshot

# validator.recommendation
verify_recommendation(rec: Recommendation | Mapping, *, action_id: str, revision: int, snapshot: PlaneReadSnapshot,
                      skill_profiles: Iterable[SkillProfile] | Mapping[str, SkillProfile],
                      now: datetime) -> ValidationResult

# validator.fingerprint
compute_work_item_fingerprint(item: WorkItemSummary) -> str          # 64 hex

# validator.approval
process_review_decisions(raw_body: Mapping, actor_ctx, review: ReviewRequest, actions: Mapping[str, ProposedAction],
                         snapshot, submissions: SubmissionStore, *, now: datetime,
                         requesters: Mapping[str, str] | None = None, existing_approvals: Iterable[Approval] = (),
                         meeting_sources: Mapping[str, str] | None = None,
                         ) -> tuple[ReviewProcessResponse, list[Approval], ResumePayload | None,
                                    dict[str, ProposedAction]]
request_fingerprint(body: ReviewDecisionInput) -> str

# validator.revalidate
revalidate_approved_action(action: ProposedAction, approval: Approval, actor_ctx, snapshot, *, now: datetime,
                           required_role: ApproverRole, review_expires_at: datetime,
                           requester_member_id: str | None = None, review_request_id: str | None = None,
                           current_review: ReviewRequest | None = None,   # BẮT BUỘC về hành vi; None → APPROVAL-001
                           trace_ctx=None, store=None) -> ValidationResult
```

## policy_rule_id → ErrorCode → khi nào xảy ra

| policy_rule_id | ErrorCode | retryable | Xảy ra khi | Ở đâu |
|---|---|---|---|---|
| F07-SCHEMA-001 | VALIDATION_FAILED | không | Field lạ (approved, actor_id, user_id, role…), sai kiểu, operation ≠ payload.operation, object dựng sẵn bằng `model_construct`; `payload_hash` ≠ nội dung; UPDATE/ASSIGN/ATTACH_CYCLE thiếu `before_state_fingerprint`; evidence thiếu provenance / `captured_at` tương lai; MEETING_SPAN sai hash/span/excerpt hoặc không tra được nguồn; body quyết định duyệt sai cấu trúc; EDIT đổi operation hoặc không đổi gì | proposal, approval, revalidate |
| F07-UPDATE-001 | VALIDATION_FAILED | không | UPDATE_WORK_ITEM chứa `assignee_ids`/`cycle_id` (kiểm trên dict thô, D28) | proposal |
| F07-SCOPE-001 | SCOPE_VIOLATION | không | project_id ≠ project của session; actor không còn là member active; assignee không active/eligible; cycle/label/work item/evidence không thuộc project; review thuộc project khác | proposal, rbac, approval, revalidate |
| F07-ROLE-001 | FORBIDDEN | không | Plane guest/viewer/không rõ; MEMBER duyệt việc cần OWNER hoặc việc không phải của chính mình; quyền bị hạ sau khi duyệt; `permission_snapshot` không cho phép / yêu cầu thấp hơn | rbac, approval, revalidate |
| F07-APPROVAL-001 | APPROVAL_INVALID | không | Không phải APPROVE; lệch action_id/revision/hash/project/operation; hết hạn, không có hạn, hạn vượt review, `decided_at` tương lai; đã consume/invalidate; actor lệch session; action không APPROVED; review không PENDING/hết hạn/sai id; action ngoài review hoặc đã có quyết định; `submission_id` dùng lại với nội dung khác | approval, revalidate |
| F07-STALE-001 | STALE_STATE | không | Fingerprint work item hiện tại ≠ `before_state_fingerprint`; CREATE gặp work item trùng tiêu đề ngoài `duplicate_candidates` | revalidate |
| F07-READ-001 | PAGINATION_INCOMPLETE | **có** | Cần kết luận "không tồn tại/không trùng" khi `complete=False` hoặc lookup UNKNOWN; dữ liệu mâu thuẫn; CREATE `read_complete=False` không có ứng viên trùng | proposal, recommendation, revalidate |
| F07-F03-001 | VALIDATION_FAILED | không | Recommendation sai §5.7: eligible không thật/bị loại bớt, evaluated ≠ eligible khi data_complete, rank sai, evidence không tồn tại/không giao cho candidate, skill ref sai member/project, kỹ năng tự khai không nêu limitation | recommendation |
| F07-LIMIT-001 | VALIDATION_FAILED | không | **Chưa cài trong validator** — Agent đếm qua `ToolBudget.record_validator_reject` | — |

## F06 (Ngân) gọi process_review_decisions

```python
from validator.approval import process_review_decisions

# Trong handler POST /reviews/{review_request_id}/decisions
actor = AuthenticatedActorContext.from_server_session(...)      # từ session, KHÔNG từ request.json()
resp, approvals, resume, actions = process_review_decisions(
    request.json(), actor, review, actions_by_id, snapshot, submission_store, now=utcnow(),
    requesters={aid: a_requester_member_id for aid in review.action_ids},   # người đề xuất, backend lưu lúc tạo
    existing_approvals=approvals_of_review, meeting_sources=meeting_texts)
# Lưu trong MỘT transaction: approvals (mới + bản bị invalidated_at), actions (status/revision mới),
# review (payload_hashes / required_roles_by_action / status đã cập nhật tại chỗ).
# ALREADY_PROCESSED (replay): approvals == [], resume is None, actions == actions_by_id → KHÔNG có gì để lưu/resume.
return resp.as_response()        # đúng ReviewDecisionResponse File 02; resp.errors để trace/log
if resume is not None and resume.resume_ready:
    graph.resume(thread_id=resume.thread_id, value=resume.model_dump(mode='json'))
```

- `resp.status`: ACCEPTED (≥1 quyết định áp dụng) / ALREADY_PROCESSED (gửi lại đúng nội dung) / CONFLICT (cùng
  submission_id, nội dung hoặc actor khác) / REJECTED (body sai, review hết hạn/không PENDING/khác project, hoặc mọi
  quyết định đều lỗi).
- Mỗi `action_results[i]`: `APPROVED` / `REJECTED` / `EDITED` / `FAILED` + `safe_error_code`.
- `resume_status`: RESUMED khi mọi action đã APPROVED/REJECTED; WAITING; BLOCKED khi review hết hạn/không PENDING.
- `submission_store` bản thật: bảng SQLite UNIQUE(submission_id), `put()` trả False nếu đã có.

## F08 (Diệp) nhận kết quả revalidate

```python
from validator.revalidate import revalidate_approved_action

def f07_revalidate(action, approval):         # truyền làm revalidate_fn cho execute_approved_action
    return revalidate_approved_action(
        action, approval, approver_ctx_from_current_session, fresh_plane_snapshot, now=utcnow(),
        required_role=review.required_roles_by_action[action.action_id],
        review_expires_at=review.expires_at, requester_member_id=requester_of[action.action_id],
        review_request_id=review.review_request_id,
        current_review=review_store.load(approval.review_request_id))   # nạp LẠI từ DB backend ngay lúc này

execute_approved_action(action, approval, store=..., write_adapter=..., read_adapter=...,
                        revalidate_fn=f07_revalidate, fingerprint_fn=compute_work_item_fingerprint)
```

- `rv.passed is True` → F08 claim (đặt `approval.consumed_at` trong cùng transaction) → WRITE → read-back.
- `rv.passed is False` → action **INVALIDATED**, `approval.invalidated_at = now`, ghi audit với `rv.policy_rule_ids`;
  **không** gọi API ghi. Muốn thực thi phải có revision/approval mới qua F06.
- F08 dùng **cùng** `compute_work_item_fingerprint` (golden vector dưới đây) khi so before-state và read-back.
- Hợp đồng được khóa bằng `tests/test_f07_integration_contract.py` (spy executor); phần gọi `executor.service` thật
  tự chạy khi nhánh F08 merge (hiện skip có lý do).

## Golden vector fingerprint

`compute_work_item_fingerprint` = SHA-256(JCS(`WorkItemSummary.model_dump(mode='json')` bỏ `provenance`,
`assignee_ids`/`label_ids` đã sắp xếp)). `created_at = 2026-11-18T02:00:00Z`; `updated_at = 2026-11-19T09:30:00Z`
(trừ vector 3: `2026-11-18T02:00:00Z`); project `proj-minishop`.

| # | Work item | fingerprint |
|---|---|---|
| 1 | `wi-16` "Sửa lỗi treo giỏ hàng trống", assignee `[m-ha]`, state `s-todo`, labels `[l-mobile, l-backend]`, priority low, due 2026-11-25, không cycle | `a9e220e06f0074ebff3d7414d20aea67e7c40d8c30aeef43f2c9f16b6fd4f675` |
| 2 | `wi-17` "API thanh toán", description "Tích hợp cổng VNPay", assignee `[m-khoa]`, state `s-doing`, cycle `c-s12`, priority high, due 2026-11-30 | `a9bc98d589bb3e8c986c62ddc61f4b525c7681ff26d368c0a6672997fa0cc7f3` |
| 3 | `wi-18` "Viết tài liệu", không assignee/label/state/cycle/priority, due_date null | `543c70c83f49a23daf6d63102b9893bb98592eb7efb40d4c458081341facb99f` |

Đổi provenance hoặc thứ tự id → hash không đổi; đổi title/assignee/cycle/state/priority/due_date/description/label/
updated_at → hash đổi (`tests/test_f07_fingerprint.py`).

## Cần Leader duyệt

1. **Chuyển `compute_work_item_fingerprint` sang `shared/hashing.py`** để F07 và F08 dùng đúng một hàm (hiện là bản
   sao trong `validator/fingerprint.py`, khóa bằng golden vector; F08 phải ra cùng hash).
2. **Thêm `created_by` (Plane member ID người đề xuất) vào `ProposedAction`** (hoặc một bảng phía server). Hiện F06/F08
   phải truyền `requesters` riêng; thiếu thì Member không duyệt được việc của chính mình (fail-closed).
3. Chốt hệ mã rule `F07-*` thay cho `POL-*` trong D03/D23.
4. Chốt các giả định chặt hơn đặc tả: #7 (work item đang high/Cycle/giao người khác → Owner), #18 (READ-001 ở
   revalidate → INVALIDATED thay vì BLOCKED), #27 (REJECT/EDIT cũng cần đủ quyền).
5. `ReviewRequest` chưa có `project_id`; F07 đang suy ra từ các action (giả định #30).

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
    fingerprint là STALE-001 ở `revalidate_approved_action`.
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
    **Bổ sung sau review WI-15:** `existing_approvals` là nguồn sự thật thứ hai (status caller truyền có thể cũ). Với
    cùng action + revision và approval chưa `invalidated_at`: đã có REJECT → mọi quyết định bị chặn (REJECT terminal);
    đã có APPROVE → APPROVE/REJECT lần nữa bị chặn; EDIT bị chặn nếu APPROVE đó đã `consumed_at` (đã thực thi).
    Lỗi `F07-APPROVAL-001`, `details.field = existing_approvals`. Caller phải truyền đủ `existing_approvals`.
38. **`validate_proposal` chỉ nhận action trước duyệt**: `status ∈ {DRAFT, VALIDATED, PENDING_REVIEW}` (PENDING_REVIEW
    cho bản EDIT); trạng thái khác (APPROVED, EXECUTING, SUCCESS…) do client/LLM tự khai → `F07-SCHEMA-001`.
39. **Race cùng `submission_id`** (sửa sau Codex P2): mọi thay đổi được tính trên BẢN SAO của `review`; `review` dùng
    chung chỉ được cập nhật SAU khi `SubmissionStore.put` trả True (giành quyền commit). `put` trả False → bỏ kết quả vừa
    tính, KHÔNG đụng tới `review` (không rollback), trả kết quả bản đã lưu (ALREADY_PROCESSED / CONFLICT). Thêm khóa
    in-process theo `review_request_id` bao get → tính → put → publish.
    **Giới hạn:** chỉ an toàn trong MỘT process với object `review` dùng chung. Bản lưu bền ngày 4 cần: một transaction
    gồm insert `UNIQUE(submission_id)` + lưu approvals/actions + update `review_requests` có CAS theo version (hoặc
    `status='PENDING'` + version); thua → rollback cả transaction và đọc lại bản đã lưu. Caller KHÔNG được lưu `review`
    khi response là ALREADY_PROCESSED/CONFLICT.
40. **`revalidate_approved_action(..., review_request_id=...)`**: F08 NÊN truyền review đang thực thi; approval thuộc
    review khác → `F07-APPROVAL-001`. Tham số tùy chọn để không vỡ caller cũ; không truyền thì ràng buộc này không được
    kiểm.
41. **`revalidate_approved_action(..., current_review=...)`** (Codex PR #5 P1): ReviewRequest HIỆN TẠI do backend nạp
    từ store tin cậy ngay trước F08 (không lấy từ client, không lấy từ response replay). Kiểm: status PENDING/COMPLETED,
    `review_request_id` khớp approval (và tham số `review_request_id` nếu có), `payload_hashes[action_id]` ==
    `action.payload_hash` == `approval.reviewed_payload_hash` (hash gồm revision → chặn revision cũ sau EDIT dù caller
    giữ action/approval cũ chưa invalidated). `required_role` / `review_expires_at` lấy mức chặt hơn giữa tham số và
    review. Chữ ký tương thích (keyword mặc định None) nhưng **None hoặc review không parse được → `F07-APPROVAL-001`
    (fail-closed)**: caller F08 cũ chưa truyền sẽ bị chặn cho tới khi tích hợp.
42. **`get_work_item` với bản ghi trùng ID** (Codex PR #5 P2): ≥2 `WorkItemSummary` cùng `work_item_id` → so bằng
    `compute_work_item_fingerprint` (toàn schema, id list sắp xếp, không phụ thuộc thứ tự). Khác bất kỳ field nào
    (title, priority, assignee, cycle, project, updated_at…) → `UNKNOWN` → `F07-READ-001` ở validate/revalidate. Giống
    hệt → FOUND. Adapter thật nên áp dụng cùng quy tắc.
29. **`review` được cập nhật tại chỗ** (`payload_hashes`, `required_roles_by_action`; `status=COMPLETED` khi
    resume_ready) vì chữ ký trả về không có review; `actions` đầu vào không bị sửa.
30. **Không thuộc project / review hết hạn / review không PENDING / review_request_id lệch / actor không còn là member
    active** → cả submission `REJECTED`, không áp dụng gì; `resume_status=BLOCKED` khi review hết hạn hoặc không còn
    PENDING, ngược lại WAITING. Project của review suy ra từ `project_id` các action của review (ReviewRequest không
    có project_id). Hết hạn khi `now >= expires_at`.
31. **Trạng thái submission**: `ACCEPTED` khi ≥1 quyết định được áp dụng; tất cả đều lỗi → `REJECTED` (vẫn lưu để
    idempotent). Body không parse được → `REJECTED`, KHÔNG lưu (chưa có fingerprint); `submission_id` trong response
    lấy từ body nếu là chuỗi, ngược lại `"invalid"`.
32. **Idempotency**: khóa là `submission_id`; khớp khi cùng actor_id + project_id + fingerprint. `SubmissionStore.put`
    phải là insert UNIQUE (trả False nếu đã có) — bản SQLite nên dùng UNIQUE(submission_id).
    **Sửa sau Codex PR #5 P1:** lần gửi lại (`ALREADY_PROCESSED`, kể cả thua race) là kết quả LỊCH SỬ: response giữ
    `submission_id` / `action_results` / `resume_status` của lần gốc, nhưng trả `approvals=[]`, `resume=None` và
    `actions` = đúng bản caller truyền vào. Trước đây trả lại `prev.actions` + snapshot Approval cũ → caller upsert sẽ
    đè revision mới (sau EDIT) bằng revision cũ và xóa `invalidated_at`/`consumed_at` → hồi sinh approval.
    Approval/ResumePayload gốc chỉ đọc qua `submission_store.get(submission_id)` để audit/hiển thị, KHÔNG persist lại.
    **Giới hạn:** nếu caller chết sau `put()` nhưng trước khi lưu approvals/actions, retry không khôi phục được —
    bản lưu bền phải gộp `put` + lưu state trong MỘT transaction (#39).
33. **ResumePayload.decisions** gồm mọi action của review đã có quyết định cuối (APPROVED/REJECTED) cộng các EDIT của
    submission này; `approval_id=None` cho quyết định từ submission trước (caller tra Approval theo
    action_id + revision). `resume_ready` = mọi action của review đã APPROVED hoặc REJECTED (EDIT đưa action về
    PENDING_REVIEW nên chưa ready). Không áp dụng được gì → `ResumePayload=None`.
34. **EDIT**: vai trò mới = `stricter(cũ, required_role(bản sửa, người đề xuất gốc), required_role từ
    validate_proposal với người sửa)` — không bao giờ giảm. Approval EDIT có `reviewed_payload_hash` = hash TRƯỚC khi
    sửa, `revision` cũ, `expires_at=None`. Bản sửa phải khác bản cũ theo `payload_for_hash`.
35. **Test tích hợp** (`tests/test_f07_integration_contract.py`) dùng spy executor và đúng quy ước bên gọi (chỉ gọi F08
    khi revalidate passed). Phần gọi executor thật giả định API như bản tham khảo F08:
    `execute_approved_action(action, approval, *, store, write_adapter, read_adapter, revalidate_fn, fingerprint_fn)`,
    `executor.write_adapter.MockPlaneWriteAdapter(mode=...)` có `.read_adapter`, `executor.store.ExecutorStore(path)`.
    Thiếu file, chạm credential, hoặc API khác → `pytest.skip` kèm lý do (không giả PASS).
36. **Approval có `decided_at` sau `now`** → APPROVAL-001 ở revalidate (duyệt "từ tương lai" = giả mạo hoặc lệch đồng
    hồ; fail-closed).
37. **`process_review_decisions` không tin object action dựng sẵn**: dump rồi parse lại như `validate_proposal`
    (`model_construct`, operation lệch payload → SCHEMA-001, không tạo Approval).
