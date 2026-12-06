"""HITL tối thiểu ngày 3: ranh giới F07 (validate_proposal) và F06 (review service) mà Agent cần.

SPEC v7.2 §6, §6.1–6.3; Contracts §5, §6, §12 (POST /reviews/{id}/decisions); Decision Log D20, D23, D25.

- ProposalValidatorPort / ReviewServicePort là Protocol do Agent khai báo. Nhánh Validator (F07) và UI/HITL (F06)
  hiện thực bản thật; Agent không import code nhánh khác.
- MockProposalValidator / InMemoryReviewService là bản **MOCK** tối thiểu trong phạm vi Agent, FAIL-CLOSED:
  thiếu dữ liệu / sai bất kỳ điều kiện nào → từ chối. Không phải F07/F06 production; không ghi Plane; in-memory
  (KHÔNG bền qua restart — durable resume thuộc ngày 4).
- Reviewer identity (ReviewerContext) do backend dựng từ server session. ReviewDecisionInput (shared) không có
  actor_id (extra=forbid) nên client không thể tự khai danh tính.
- APPROVED ≠ EXECUTED: service chỉ ghi Approval; F08 executor và F07 revalidate KHÔNG nằm ở đây.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol, runtime_checkable

from pydantic import Field

from agent.ids import new_id
from shared.errors import RULE_ERROR_CODE, PolicyRuleId
from shared.hashing import canonical_json, compute_payload_hash, sha256_hex
from shared.models import (
    REVIEW_TTL,
    ActionStatus,
    Approval,
    ApproverRole,
    ContractError,
    CreateWorkItemPayload,
    ErrorCode,
    Execution,
    InternalID,
    NonEmptyStr,
    Operation,
    OperationPayload,
    PermissionSnapshot,
    Priority,
    ProposalBatch,
    ProposedAction,
    ReviewActionResult,
    ReviewDecision,
    ReviewDecisionInput,
    ReviewDecisionResponse,
    ReviewRequest,
    Sha256Hex,
    StrictModel,
    UtcDatetime,
    ValidationResult,
    is_due_date_in_past,
)

MOCK_POLICY_VERSION = 'MOCK-agent-day3-v1'
REVIEW_INTERRUPT_SCHEMA = 'day3.pending_review.v1'


# ----------------------------------------------------------------------------- ngữ cảnh tin cậy (server session)


@dataclass(frozen=True)
class ReviewerContext:
    """Danh tính người duyệt lấy từ SERVER SESSION (không bao giờ từ body/client).

    session_user_id: ID tài khoản TaskMate; plane_member_id: Plane member ID mà server ánh xạ (F07/Plane dùng không
    gian ID này); project_id: project của phiên; taskmate_role: vai trò TaskMate; plane_can_write: quyền ghi thực tế trên
    Plane theo dữ liệu server đã đọc (§6.2: TaskMate ∩ Plane); plane_role: vai trò Plane thật server vừa đọc (vd.
    "workspace:member"), ghi vào PermissionSnapshot.plane_role để F08 so với vai trò hiện tại trước WRITE.
    None = server không có giá trị (PermissionSnapshot.plane_role=null, F08 bỏ qua so sánh này)."""
    session_user_id: str
    plane_member_id: str
    project_id: str
    taskmate_role: ApproverRole
    plane_can_write: bool
    plane_role: str | None = None

    def __post_init__(self) -> None:
        if not (self.session_user_id and self.plane_member_id and self.project_id):
            raise ValueError('ReviewerContext cần session_user_id, plane_member_id, project_id khác rỗng')


def pseudonymize(actor_id: str) -> str:
    """D24: không ghi actor/reviewer thô vào trace."""
    return 'pseud-' + sha256_hex(actor_id.encode('utf-8'))[:12]


# ----------------------------------------------------------------------------- ports


@runtime_checkable
class ProposalValidatorPort(Protocol):
    """F07 validate_proposal (Contracts §5, §12). Deterministic, không gọi LLM.

    session_user_id / session_member_id / project_id lấy từ phiên phía server (runner), không từ LLM."""

    def validate_proposal(self, action: ProposedAction, *, session_user_id: str, session_member_id: str | None,
                          project_id: str, now: datetime) -> ValidationResult: ...


class ReviewOutcomeItem(StrictModel):
    action_id: InternalID
    decision: ReviewDecision | None
    """None = action không được quyết định trước khi review hết hạn/huỷ."""
    revision: int = Field(ge=1)
    reviewed_payload_hash: Sha256Hex
    approval_id: InternalID | None = None
    reviewer_ref: str | None = None
    decided_at: UtcDatetime | None = None
    edited_payload: OperationPayload | None = None


class ReviewEditRecord(StrictModel):
    """Lịch sử EDIT trong một review (KHÔNG phải Approval; không bao giờ cho phép thực thi).

    EDIT áp dụng ngay trong review đang mở: action chuyển sang revision mới, hash mới, đã qua F07 (validation gắn đúng
    action_id + revision của bản được lưu) và vẫn chờ duyệt. Ghi người sửa (từ server session), thời điểm, revision và
    hash trước/sau; invalidated_approval_id = approval APPROVE của bản cũ bị vô hiệu khi sửa sau duyệt (§6.1, §6.3)."""
    edit_id: InternalID
    review_request_id: InternalID
    submission_id: NonEmptyStr
    action_id: InternalID
    actor_id: NonEmptyStr
    edited_at: UtcDatetime
    from_revision: int = Field(ge=1)
    to_revision: int = Field(ge=2)
    from_payload_hash: Sha256Hex
    to_payload_hash: Sha256Hex
    validation: ValidationResult
    invalidated_approval_id: InternalID | None = None


class ReviewEditRejection(StrictModel):
    """Lần EDIT gần nhất bị từ chối (F07 không đạt / lỗi): bản hợp lệ trước đó giữ nguyên; lý do để UI hiển thị."""
    action_id: InternalID
    base_revision: int = Field(ge=1)
    base_payload_hash: Sha256Hex
    rejected_at: UtcDatetime
    submission_id: NonEmptyStr
    errors: list[ContractError] = Field(min_length=1)


@dataclass(frozen=True)
class PreparedEdit:
    """Bản sửa đã dựng + kết quả F07 cho ĐÚNG bản đó (runner chuẩn bị ngoài khóa service; service kiểm lại trong
    transaction rằng bản gốc vẫn là bản hiện tại và bản sửa đúng là revise_action(bản hiện tại, payload))."""
    action: ProposedAction
    validation: ValidationResult | None
    errors: tuple[ContractError, ...] = ()


def revise_action(action: ProposedAction, edited_payload: OperationPayload) -> ProposedAction:
    """EDIT → revision+1, payload mới, hash tính lại (D03), status DRAFT (đầu vào F07). Validate lại model."""
    data = action.model_dump()
    revision = action.revision + 1
    data.update(payload=edited_payload, revision=revision, status=ActionStatus.DRAFT,
                payload_hash=compute_payload_hash(action_id=action.action_id, project_id=action.project_id,
                                                  operation=action.operation, revision=revision,
                                                  payload=edited_payload))
    return ProposedAction.model_validate(data)


class ReviewOutcome(StrictModel):
    """Kết quả CUỐI của một ReviewRequest do service (server) giữ — graph đọc từ đây, không tin payload resume.

    actions: bản HIỆN TẠI của từng action trong review (có thể đã được EDIT tại chỗ, revision mới hơn checkpoint);
    edits: lịch sử EDIT để graph kiểm chuỗi revision/hash + F07 trước khi nhận bản mới. Mặc định rỗng (tương thích
    outcome/checkpoint cũ)."""
    review_request_id: InternalID
    status: Literal['COMPLETED', 'EXPIRED', 'CANCELLED']
    items: list[ReviewOutcomeItem]
    actions: list[ProposedAction] = Field(default_factory=list)
    edits: list[ReviewEditRecord] = Field(default_factory=list)


@runtime_checkable
class ReviewServicePort(Protocol):
    """F06 Review Service (Contracts §6, §12; D20, D23, D25)."""

    def open_review(self, *, thread_id: str, batch: ProposalBatch | None, actions: list[ProposedAction],
                    requester_member_id: str | None, summary: str, now: datetime) -> ReviewRequest: ...

    def submit_decisions(self, decision: ReviewDecisionInput, *, reviewer: ReviewerContext,
                         now: datetime) -> ReviewDecisionResponse: ...

    def get_outcome(self, review_request_id: str) -> ReviewOutcome | None: ...

    def get_approval(self, approval_id: str) -> Approval | None: ...


class ExecutionClaimMismatch(RuntimeError):
    """Execution không gắn được vào đúng durable claim (action_id, revision, approval_id) đang STARTED."""


class ApprovalNotFoundError(RuntimeError):
    """Approval ID không tồn tại trong durable review store; không approval nào được thay đổi."""


class ApprovalConsumptionError(RuntimeError):
    """Approval không đủ invariant để consume; không approval nào được thay đổi."""


@runtime_checkable
class ExecutionStorePort(Protocol):
    """Durable execution claim (Contracts §7: claim unique(action_id, revision), approval_id tham chiếu approval đã dùng,
    no blind retry). Tách khỏi ReviewServicePort để F06 review-only (InMemoryReviewService, Agent ngày 3) vẫn thỏa
    ReviewServicePort; graph fail closed khi có F08 mà không có store này.

    - claim_execution: True chỉ khi claim MỚI được tạo; claim đã tồn tại → False (không bao giờ gọi lại F08).
    - save_execution: chỉ ghi vào claim STARTED khớp tuyệt đối action_id + revision + approval_id; ngược lại raise
      ExecutionClaimMismatch.
    - get_execution: Execution đã gắn claim, None nếu chưa có (claim STARTED = kết quả chưa biết).
    - is_claimed: đọc thuần (không tạo claim) — True nếu đã có claim cho (action_id, revision)."""

    def claim_execution(self, action: ProposedAction, approval: Approval, *, now: datetime) -> bool: ...

    def is_claimed(self, action_id: str, revision: int) -> bool: ...

    def get_execution(self, action_id: str, revision: int) -> Execution | None: ...

    def save_execution(self, execution: Execution) -> None: ...

    def consume_approval(self, approval_id: str, *, now: datetime) -> None: ...


@runtime_checkable
class ApprovedActionValidatorPort(Protocol):
    def revalidate_approved_action(self, action: ProposedAction, approval: Approval, *,
                                   actor: ReviewerContext, now: datetime) -> ValidationResult: ...


@runtime_checkable
class ExecutorPort(Protocol):
    def execute_approved_action(self, action: ProposedAction, approval: Approval,
                                validation: ValidationResult, *, actor: ReviewerContext,
                                now: datetime) -> Execution: ...


# ----------------------------------------------------------------------------- MOCK F07


def _error(rule: PolicyRuleId, message: str, **details) -> ContractError:
    return ContractError(code=RULE_ERROR_CODE[rule], safe_message=message, policy_rule_id=rule.value, retryable=False,
                         details=details or None)


class MockProposalValidator:
    """**MOCK** F07 tối thiểu (fail-closed) để chạy luồng HITL ngày 3. KHÔNG thay thế validator/validate.py của nhánh 5.

    Kiểm tra: hash/revision (SCHEMA-001), project của action == project phiên (SCOPE-001), trạng thái DRAFT,
    CREATE phải read_complete (READ-001), assignee/cycle/label thuộc tập ID đã biết của project nếu được cung cấp
    (SCOPE-001; không cung cấp → không xác minh được → READ-001)."""

    def __init__(self, *, known_member_ids: dict[str, set[str]] | None = None,
                 known_cycle_ids: dict[str, set[str]] | None = None, known_label_ids: dict[str, set[str]] | None = None):
        self.known_member_ids = known_member_ids
        self.known_cycle_ids = known_cycle_ids or {}
        self.known_label_ids = known_label_ids or {}
        self.calls: list[tuple[str, int]] = []

    def validate_proposal(self, action: ProposedAction, *, session_user_id: str, session_member_id: str | None,
                          project_id: str, now: datetime) -> ValidationResult:
        self.calls.append((action.action_id, action.revision))
        errors: list[ContractError] = []
        if not action.hash_is_valid():
            errors.append(_error(PolicyRuleId.SCHEMA_001, 'payload_hash không khớp', field='payload_hash'))
        if action.project_id != project_id:
            errors.append(_error(PolicyRuleId.SCOPE_001, 'action khác project của phiên', field='project_id'))
        if action.status != ActionStatus.DRAFT:
            errors.append(_error(PolicyRuleId.SCHEMA_001, 'chỉ validate action DRAFT', field='status'))
        if action.operation == Operation.CREATE_WORK_ITEM and not action.read_complete:
            errors.append(_error(PolicyRuleId.READ_001, 'CREATE khi chưa đọc đủ dữ liệu kiểm tra trùng', field='read_complete'))
        p = action.payload
        if isinstance(p, CreateWorkItemPayload):
            for mid in p.assignee_ids or []:
                if self.known_member_ids is None:
                    errors.append(_error(PolicyRuleId.READ_001, 'không có danh sách member để xác minh', field='assignee_ids'))
                elif mid not in self.known_member_ids.get(project_id, set()):
                    errors.append(_error(PolicyRuleId.SCOPE_001, 'assignee không thuộc project', field='assignee_ids'))
            if p.cycle_id and p.cycle_id not in self.known_cycle_ids.get(project_id, set()):
                errors.append(_error(PolicyRuleId.SCOPE_001, 'cycle không thuộc project', field='cycle_id'))
            for lid in p.label_ids or []:
                if lid not in self.known_label_ids.get(project_id, set()):
                    errors.append(_error(PolicyRuleId.SCOPE_001, 'label không thuộc project', field='label_ids'))
        rule_ids = list(dict.fromkeys(e.policy_rule_id for e in errors if e.policy_rule_id))
        return ValidationResult(action_id=action.action_id, revision=action.revision, passed=not errors,
                                policy_rule_ids=rule_ids, errors=errors, checked_at=now)


# ----------------------------------------------------------------------------- MOCK F06


def required_role_for(action: ProposedAction, *, assignee_is_member: str | None, now: datetime) -> ApproverRole:
    """§6.2 (MOCK policy): Member chỉ tự duyệt khi để trống hoặc tự giao cho CHÍNH mình, priority none/low/medium,
    không Cycle, deadline không ở quá khứ. Ngược lại cần OWNER/AUTHORIZED_ROLE. Không áp cho operation ngoài CREATE
    (ngày 3 Agent chỉ đề xuất CREATE) → OWNER (fail-closed)."""
    p = action.payload
    if not isinstance(p, CreateWorkItemPayload):
        return ApproverRole.OWNER
    assignees = p.assignee_ids or []
    if assignees and (assignee_is_member is None or assignees != [assignee_is_member]):
        return ApproverRole.OWNER
    if p.priority in (Priority.HIGH, Priority.URGENT):
        return ApproverRole.OWNER
    if p.cycle_id is not None:
        return ApproverRole.OWNER
    if p.due_date is not None and is_due_date_in_past(p.due_date, now=now):
        return ApproverRole.OWNER
    return ApproverRole.MEMBER


def stricter_role(a: ApproverRole, b: ApproverRole) -> ApproverRole:
    """Vai trò chặt hơn; sau EDIT vai trò yêu cầu không bao giờ giảm (§6.2). OWNER/AUTHORIZED_ROLE cùng mức: giữ a."""
    return b if a == ApproverRole.MEMBER and b != ApproverRole.MEMBER else a


def reviewer_allowed(action: ProposedAction, reviewer: ReviewerContext, now: datetime) -> tuple[bool, str]:
    if not reviewer.plane_can_write:
        return False, 'PLANE_NO_WRITE'
    if reviewer.taskmate_role in (ApproverRole.OWNER, ApproverRole.AUTHORIZED_ROLE):
        return True, 'ROLE_ELEVATED'
    # MEMBER: chỉ khi chính hành động này không cần vai trò cao hơn VỚI CHÍNH reviewer là người được giao.
    if required_role_for(action, assignee_is_member=reviewer.plane_member_id, now=now) == ApproverRole.MEMBER:
        return True, 'MEMBER_SELF_SCOPE'
    return False, 'ROLE_INSUFFICIENT'


def decision_fingerprint(decision: ReviewDecisionInput) -> str:
    body = decision.model_dump(mode='json', exclude={'submitted_at'})
    return sha256_hex(canonical_json(body))


@dataclass
class _Submission:
    reviewer_id: str
    fingerprint: str
    response: ReviewDecisionResponse


@dataclass
class _Review:
    request: ReviewRequest
    project_id: str
    actions: dict[str, ProposedAction]
    decisions: dict[str, ReviewOutcomeItem] = field(default_factory=dict)
    approvals: list[Approval] = field(default_factory=list)
    submissions: dict[str, _Submission] = field(default_factory=dict)
    edits: list[ReviewEditRecord] = field(default_factory=list)
    edit_rejections: dict[str, ReviewEditRejection] = field(default_factory=dict)
    # Plane member ID của người ĐỀ XUẤT (server session lúc open_review). Ghi một lần, không đổi; None = không xác định
    # (vd. tài liệu cũ) → F07 không chứng minh được "việc của chính mình" → MEMBER không được duyệt (fail closed).
    requester_member_id: str | None = None


def known_requester(value: object) -> str | None:
    """Người đề xuất chỉ được ghi nhận khi là chuỗi khác rỗng; mọi giá trị khác → None (không xác định, fail closed).
    Dùng chung cho lúc ghi (open_review) và lúc nạp lại document F06 → bộ nhớ và đĩa luôn cùng một giá trị."""
    return value if isinstance(value, str) and value.strip() else None


def review_due(request: ReviewRequest, now: datetime) -> bool:
    return request.status == 'PENDING' and now >= request.expires_at


class InMemoryReviewService:
    """**MOCK** F06 Review Service tối thiểu (in-memory, fail-closed). KHÔNG phải ui/demo_backend (nhánh UI),
    không phải F06 production. Không gọi Plane, không gọi F08.

    Kiểm tra trước khi nhận quyết định (theo action): review tồn tại, chưa hết hạn (D20: 24h), còn PENDING; reviewer cùng
    project (scope); reviewer đủ quyền (§6.2); action thuộc review; revision và reviewed_payload_hash khớp bản đang chờ;
    action chưa được quyết định (chống xử lý lặp / dùng lại approval). submission_id là khóa idempotency (D25):
    gửi lại cùng nội dung → ALREADY_PROCESSED (không xử lý lại), khác nội dung → CONFLICT.

    EDIT (khi _allow_edit; bản in-memory ngày 3 tắt → VALIDATION_FAILED) KHÔNG phải quyết định cuối và KHÔNG tạo
    Approval: bản sửa (đã qua F07, do runner chuẩn bị) thay action ngay trong review đang mở — revision/hash mới,
    payload_hashes cập nhật, vai trò duyệt chỉ tăng (§6.2), expires_at giữ nguyên — action vẫn chờ duyệt; ghi
    ReviewEditRecord. Sửa action ĐÃ APPROVE (review còn PENDING, approval chưa consume/invalidate, chưa claim) vô hiệu
    approval đó và đưa action về chờ duyệt (§6.1, §6.3); REJECT là cuối, không sửa được. Review chỉ COMPLETED khi
    mọi action có APPROVE/REJECT."""

    def __init__(self) -> None:
        self._reviews: dict[str, _Review] = {}
        self._open_index: dict[tuple[str, str], str] = {}
        self._lock = threading.Lock()
        self._allow_edit = False

    # -- API

    def open_review(self, *, thread_id: str, batch: ProposalBatch | None, actions: list[ProposedAction],
                    requester_member_id: str | None, summary: str, now: datetime) -> ReviewRequest:
        if not actions:
            raise ValueError('không mở review rỗng')
        project_ids = {a.project_id for a in actions}
        if len(project_ids) != 1 or (batch is not None and batch.project_id not in project_ids):
            raise ValueError('mọi action trong review phải cùng project')
        key = (thread_id, batch.batch_id if batch else ','.join(sorted(a.action_id for a in actions)))
        with self._lock:
            existing = self._open_index.get(key)
            if existing is not None:  # idempotent: chạy lại node không mở review thứ hai
                return self._reviews[existing].request
            req = ReviewRequest(
                review_request_id=new_id(), thread_id=thread_id, batch_id=batch.batch_id if batch else None,
                action_ids=[a.action_id for a in actions],
                payload_hashes={a.action_id: a.payload_hash for a in actions},
                required_roles_by_action={a.action_id: required_role_for(a, assignee_is_member=requester_member_id, now=now)
                                          for a in actions},
                review_summary=summary, status='PENDING', issued_at=now, expires_at=now + REVIEW_TTL)
            self._reviews[req.review_request_id] = _Review(req, project_ids.pop(), {a.action_id: a for a in actions},
                                                           requester_member_id=known_requester(requester_member_id))
            self._open_index[key] = req.review_request_id
            return req

    def requester_of(self, review_request_id: str) -> str | None:
        """Người đề xuất đã ghi lúc open_review (server session). Không có / không xác định → None (fail closed)."""
        with self._lock:
            r = self._reviews.get(review_request_id)
            return r.requester_member_id if r else None

    def get_request(self, review_request_id: str) -> ReviewRequest | None:
        r = self._reviews.get(review_request_id)
        return r.request if r else None

    def approvals(self, review_request_id: str) -> list[Approval]:
        r = self._reviews.get(review_request_id)
        return list(r.approvals) if r else []

    def get_approval(self, approval_id: str) -> Approval | None:
        for review in self._reviews.values():
            for approval in review.approvals:
                if approval.approval_id == approval_id:
                    return approval
        return None

    def get_outcome(self, review_request_id: str) -> ReviewOutcome | None:
        with self._lock:
            r = self._reviews.get(review_request_id)
            if r is None or r.request.status == 'PENDING':
                return None
            items = [r.decisions.get(aid) or ReviewOutcomeItem(action_id=aid, decision=None, revision=a.revision,
                                                               reviewed_payload_hash=a.payload_hash)
                     for aid, a in r.actions.items()]
            return ReviewOutcome(review_request_id=review_request_id, status=r.request.status, items=items,
                                 actions=list(r.actions.values()), edits=list(r.edits))

    def current_actions(self, review_request_id: str) -> dict[str, ProposedAction]:
        """Bản HIỆN TẠI của các action trong review (sau EDIT tại chỗ) — nguồn đúng cho UI khi review còn mở."""
        with self._lock:
            r = self._reviews.get(review_request_id)
            return dict(r.actions) if r else {}

    def edit_history(self, review_request_id: str) -> list[ReviewEditRecord]:
        with self._lock:
            r = self._reviews.get(review_request_id)
            return list(r.edits) if r else []

    def edit_rejections(self, review_request_id: str) -> dict[str, ReviewEditRejection]:
        with self._lock:
            r = self._reviews.get(review_request_id)
            return dict(r.edit_rejections) if r else {}

    def expire_if_due(self, review_request_id: str, now: datetime) -> bool:
        with self._lock:
            r = self._reviews.get(review_request_id)
            return bool(r) and self._expire_locked(r, now)

    def submit_decisions(self, decision: ReviewDecisionInput, *, reviewer: ReviewerContext, now: datetime,
                         prepared_edits: dict[str, PreparedEdit] | None = None,
                         requester_member_id: str | None = None) -> ReviewDecisionResponse:
        with self._lock:
            return self._submit_locked(decision, reviewer, now, prepared_edits or {}, requester_member_id)

    def _claimed(self, action_id: str, revision: int) -> bool:
        """Bản in-memory không có claim F08; bản SQLite đọc bảng claim (cùng transaction)."""
        return False

    # -- nội bộ

    def _set_status(self, r: _Review, status: str) -> None:
        r.request = ReviewRequest.model_validate({**r.request.model_dump(), 'status': status})

    def _expire_locked(self, r: _Review, now: datetime) -> bool:
        if review_due(r.request, now):
            self._set_status(r, 'EXPIRED')
            return True
        return r.request.status == 'EXPIRED'

    @staticmethod
    def _response(decision: ReviewDecisionInput, status: str, results: list[ReviewActionResult],
                  resume: str) -> ReviewDecisionResponse:
        return ReviewDecisionResponse(submission_id=decision.submission_id, review_request_id=decision.review_request_id,
                                      status=status, action_results=results, resume_status=resume)

    @staticmethod
    def _all(decision: ReviewDecisionInput, status: str, code: ErrorCode) -> list[ReviewActionResult]:
        return [ReviewActionResult(action_id=d.action_id, decision_status=status, safe_error_code=code)
                for d in decision.decisions]

    def _submit_locked(self, decision: ReviewDecisionInput, reviewer: ReviewerContext, now: datetime,
                       prepared_edits: dict[str, PreparedEdit] | None = None,
                       requester_member_id: str | None = None) -> ReviewDecisionResponse:
        prepared_edits = prepared_edits or {}
        r = self._reviews.get(decision.review_request_id)
        if r is None:
            return self._response(decision, 'REJECTED', self._all(decision, 'REJECTED', ErrorCode.NOT_FOUND), 'BLOCKED')
        fp = decision_fingerprint(decision)
        prev = r.submissions.get(decision.submission_id)
        if prev is not None:
            if prev.fingerprint == fp and prev.reviewer_id == reviewer.session_user_id:
                return prev.response.model_copy(update={'status': 'ALREADY_PROCESSED'})
            return self._response(decision, 'CONFLICT', self._all(decision, 'CONFLICT', ErrorCode.APPROVAL_INVALID),
                                  'WAITING' if r.request.status == 'PENDING' else 'BLOCKED')
        if reviewer.project_id != r.project_id:
            resp = self._response(decision, 'REJECTED', self._all(decision, 'REJECTED', ErrorCode.SCOPE_VIOLATION),
                                  'WAITING' if r.request.status == 'PENDING' else 'BLOCKED')
            r.submissions[decision.submission_id] = _Submission(reviewer.session_user_id, fp, resp)
            return resp
        if self._expire_locked(r, now) or r.request.status != 'PENDING':
            resp = self._response(decision, 'REJECTED', self._all(decision, 'REJECTED', ErrorCode.APPROVAL_INVALID),
                                  'BLOCKED' if r.request.status != 'COMPLETED' else 'RESUMED')
            r.submissions[decision.submission_id] = _Submission(reviewer.session_user_id, fp, resp)
            return resp

        results: list[ReviewActionResult] = []
        accepted = 0
        for item in decision.decisions:
            action = r.actions.get(item.action_id)
            code: ErrorCode | None = None
            prior = r.decisions.get(item.action_id)
            reopen: Approval | None = None   # approval APPROVE bị vô hiệu khi sửa action đã duyệt
            if action is None:
                code = ErrorCode.NOT_FOUND
            elif item.decision == ReviewDecision.EDIT and not self._allow_edit:
                code = ErrorCode.VALIDATION_FAILED
            elif prior is not None and not (item.decision == ReviewDecision.EDIT
                                            and prior.decision == ReviewDecision.APPROVE):
                code = ErrorCode.APPROVAL_INVALID  # đã quyết định → không xử lý lặp, không dùng lại; REJECT là cuối
            elif item.revision != action.revision or item.reviewed_payload_hash != action.payload_hash \
                    or r.request.payload_hashes.get(item.action_id) != action.payload_hash:
                code = ErrorCode.APPROVAL_INVALID  # revision/hash cũ (F07-APPROVAL-001)
            else:
                ok, _ = reviewer_allowed(action, reviewer, now)
                if not ok:
                    code = ErrorCode.FORBIDDEN
            if code is None and prior is not None:
                # Sửa sau duyệt: chỉ khi approval của ĐÚNG bản đang xem còn sống và F08 chưa claim (review PENDING ⇒
                # chưa thể claim; kiểm lại trong cùng transaction để fail closed).
                reopen = next((x for x in r.approvals if x.approval_id == prior.approval_id), None)
                if (reopen is None or reopen.decision != ReviewDecision.APPROVE or reopen.consumed_at is not None
                        or reopen.invalidated_at is not None or reopen.revision != action.revision
                        or reopen.reviewed_payload_hash != action.payload_hash
                        or self._claimed(action.action_id, action.revision)):
                    code = ErrorCode.APPROVAL_INVALID
            if code is None and item.decision == ReviewDecision.EDIT:
                code = self._apply_edit_locked(r, item, action, reopen, prepared_edits.get(item.action_id), reviewer,
                                               decision.submission_id, requester_member_id, now)
                if code is None:
                    accepted += 1
                    results.append(ReviewActionResult(action_id=item.action_id,
                                                      decision_status=ActionStatus.PENDING_REVIEW.value))
                    continue
            if code is not None:
                results.append(ReviewActionResult(action_id=item.action_id, decision_status='REJECTED', safe_error_code=code))
                continue
            approval_id = new_id()
            snap = PermissionSnapshot(actor_id=reviewer.session_user_id, project_id=r.project_id,
                                      taskmate_role=reviewer.taskmate_role.value,
                                      # Schema 4.5: vai trò Plane tại thời điểm duyệt (không phải cờ WRITE/READ);
                                      # F08 so giá trị này với vai trò hiện tại trước khi ghi.
                                      plane_role=reviewer.plane_role,
                                      required_approval_role=r.request.required_roles_by_action[item.action_id],
                                      permissions=['review:decide', f'plane_member:{reviewer.plane_member_id}'],
                                      allowed=True, checked_at=now,
                                      policy_version=MOCK_POLICY_VERSION)
            r.approvals.append(Approval(
                approval_id=approval_id, review_request_id=r.request.review_request_id,
                submission_id=decision.submission_id, action_id=item.action_id, project_id=r.project_id,
                operation=action.operation, actor_id=reviewer.session_user_id, decision=item.decision,
                revision=item.revision, reviewed_payload_hash=item.reviewed_payload_hash, decided_at=now,
                expires_at=r.request.expires_at if item.decision == ReviewDecision.APPROVE else None,
                permission_snapshot=snap))
            r.decisions[item.action_id] = ReviewOutcomeItem(
                action_id=item.action_id, decision=item.decision, revision=item.revision,
                reviewed_payload_hash=item.reviewed_payload_hash, approval_id=approval_id,
                reviewer_ref=pseudonymize(reviewer.session_user_id), decided_at=now,
                edited_payload=item.edited_payload)
            accepted += 1
            status = (ActionStatus.APPROVED if item.decision == ReviewDecision.APPROVE else
                      ActionStatus.REJECTED if item.decision == ReviewDecision.REJECT else ActionStatus.PENDING_REVIEW)
            results.append(ReviewActionResult(action_id=item.action_id, decision_status=status.value))
        # EDIT không bao giờ vào r.decisions → chỉ APPROVE/REJECT làm nhóm hoàn tất. (Review cũ còn PENDING có EDIT
        # ghi theo ngữ nghĩa trước đây vẫn hoàn tất như trước — dữ liệu hiện có không có trường hợp này.)
        if len(r.decisions) == len(r.actions):
            self._set_status(r, 'COMPLETED')
        resume = 'RESUMED' if r.request.status == 'COMPLETED' else 'WAITING'
        resp = self._response(decision, 'ACCEPTED' if accepted else 'REJECTED', results, resume)
        r.submissions[decision.submission_id] = _Submission(reviewer.session_user_id, fp, resp)
        return resp

    def _apply_edit_locked(self, r: _Review, item, action: ProposedAction, reopen: Approval | None,
                           prepared: PreparedEdit | None, reviewer: ReviewerContext, submission_id: str,
                           requester_member_id: str | None, now: datetime) -> ErrorCode | None:
        """Áp EDIT tại chỗ (đang giữ khóa/transaction). None = thành công; ngược lại mã lỗi, KHÔNG đổi gì ngoài việc
        ghi lý do từ chối của F07 (bản hợp lệ trước đó giữ nguyên)."""
        if item.edited_payload is None or item.edited_payload.operation != action.operation:
            return ErrorCode.VALIDATION_FAILED
        try:
            expected = revise_action(action, item.edited_payload)
        except Exception:  # noqa: BLE001 — payload không dựng được revision hợp lệ
            return ErrorCode.VALIDATION_FAILED
        if item.edited_payload.model_dump(mode='json') == action.payload.model_dump(mode='json'):
            return ErrorCode.VALIDATION_FAILED  # không thay đổi gì → không tạo revision mới
        same_base = (prepared is not None
                     and prepared.action.model_dump(mode='json') == expected.model_dump(mode='json'))
        vr = prepared.validation if prepared is not None else None
        passed = (same_base and vr is not None and vr.passed and vr.action_id == expected.action_id
                  and vr.revision == expected.revision and expected.hash_is_valid())
        if not passed:
            errors = list(prepared.errors) if same_base and prepared.errors else []
            if same_base and vr is not None and not vr.passed:
                errors = errors or list(vr.errors)
            if errors:   # F07 thực sự từ chối/lỗi trên ĐÚNG bản sửa này → lưu lý do cho UI
                r.edit_rejections[action.action_id] = ReviewEditRejection(
                    action_id=action.action_id, base_revision=action.revision, base_payload_hash=action.payload_hash,
                    rejected_at=now, submission_id=submission_id, errors=errors)
                return errors[0].code
            return ErrorCode.VALIDATION_FAILED
        revised = ProposedAction.model_validate({**expected.model_dump(), 'status': ActionStatus.PENDING_REVIEW})
        if reopen is not None:
            for i, x in enumerate(r.approvals):
                if x.approval_id == reopen.approval_id:
                    r.approvals[i] = Approval.model_validate({**x.model_dump(), 'invalidated_at': now})
            r.decisions.pop(action.action_id, None)
        computed = required_role_for(revised, assignee_is_member=requester_member_id, now=now)
        required = stricter_role(r.request.required_roles_by_action[action.action_id], computed)
        r.request = ReviewRequest.model_validate({
            **r.request.model_dump(),
            'payload_hashes': {**r.request.payload_hashes, action.action_id: revised.payload_hash},
            'required_roles_by_action': {**r.request.required_roles_by_action, action.action_id: required}})
        r.actions[action.action_id] = revised
        r.edits.append(ReviewEditRecord(
            edit_id=new_id(), review_request_id=r.request.review_request_id, submission_id=submission_id,
            action_id=action.action_id, actor_id=reviewer.session_user_id, edited_at=now,
            from_revision=action.revision, to_revision=revised.revision, from_payload_hash=action.payload_hash,
            to_payload_hash=revised.payload_hash, validation=vr,
            invalidated_approval_id=reopen.approval_id if reopen is not None else None))
        r.edit_rejections.pop(action.action_id, None)
        return None


def review_summary(actions: list[ProposedAction]) -> str:
    """Tóm tắt hiển thị (không chứa tên người)."""
    return f'{len(actions)} đề xuất CREATE_WORK_ITEM chờ duyệt theo từng action'


class ReviewResumePayload(StrictModel):
    """Payload Command(resume=...) cho node wait_review. Chỉ mang review_request_id: quyết định được đọc lại từ
    ReviewServicePort (server), KHÔNG lấy từ payload resume (client không thể chèn quyết định)."""
    review_request_id: InternalID
    submission_id: NonEmptyStr
