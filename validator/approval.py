"""F06 ↔ F07 approval contract — xử lý POST /reviews/{id}/decisions (đặc tả §6.1–6.3, D20, D23, D25).

process_review_decisions(raw_body, actor_ctx, review, actions, snapshot, submissions, *, now)
    → (ReviewProcessResponse, list[Approval], ResumePayload | None, dict[action_id, ProposedAction])

DETERMINISTIC: không gọi Plane, không gọi executor, không LLM; không phụ thuộc Streamlit/LangGraph.

1. Body parse bằng ReviewDecisionInput (extra=forbid). actor_id / approved / user_id / role … → F07-SCHEMA-001
   (VALIDATION_FAILED), details.fields liệt kê field. Người duyệt CHỈ lấy từ actor_ctx (server session).
2. Idempotency (D25): request_fingerprint = SHA-256(JCS{review_request_id, decisions sắp theo action_id}) — bỏ
   submission_id, submitted_at. Cùng submission_id + cùng actor/project + cùng fingerprint → trả kết quả cũ với
   status ALREADY_PROCESSED. Khác → CONFLICT, không áp dụng gì.
3. Review phải PENDING, chưa hết hạn (now < expires_at), mọi action của review thuộc project của actor_ctx, actor là
   member active; mỗi action được quyết định phải thuộc review. Sai → cả submission REJECTED.
4. Mỗi decision xử lý ĐỘC LẬP (§6.3): revision + reviewed_payload_hash khớp action VÀ review.payload_hashes;
   check_approver theo review.required_roles_by_action. Lỗi một action không chặn action khác.
5. APPROVE → Approval (expires_at = review.expires_at), action APPROVED. REJECT → Approval REJECT (expires_at None),
   action REJECTED. EDIT → edited_payload cùng operation và khác bản cũ; revision+1; payload_hash mới; chạy
   validate_proposal; hợp lệ → Approval EDIT (hash TRƯỚC khi sửa), invalidate APPROVE cũ chưa dùng, action mới
   PENDING_REVIEW, review.payload_hashes / required_roles_by_action cập nhật (vai trò = stricter(cũ, mới)).
   Không hợp lệ → giữ nguyên bản cũ.
6. ResumePayload: resume_ready=True khi mọi action của review đã APPROVED/REJECTED → resume_status RESUMED
   (review.status = COMPLETED), ngược lại WAITING.

`review` được cập nhật TẠI CHỖ (payload_hashes, required_roles_by_action, status) — caller lưu lại. `actions` đầu vào
không bị sửa; bản cập nhật nằm ở phần tử thứ 4.

Thứ tự SAU resume (không làm ở đây):
    APPROVE → validator.revalidate.revalidate_approved_action(...) (ngay trước khi ghi, với dữ liệu Plane đọc lại)
            → F08 execute_approved_action(...) — F08 claim và đặt approval.consumed_at trong cùng transaction.
    revalidate fail → action INVALIDATED + approval.invalidated_at, KHÔNG gọi F08.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping, Protocol, runtime_checkable

from pydantic import ValidationError

from shared.errors import PolicyRuleId
from shared.hashing import canonical_json, compute_payload_hash, sha256_hex
from shared.models import (
    ActionStatus,
    Approval,
    ApproverRole,
    ContractError,
    InternalID,
    ProposedAction,
    ReviewActionResult,
    ReviewDecision,
    ReviewDecisionInput,
    ReviewDecisionItem,
    ReviewDecisionResponse,
    ReviewRequest,
    Sha256Hex,
    StrictModel,
    payload_for_hash,
)
from validator.context import AuthenticatedActorContext, LegacySnapshotView, PlaneReadSnapshot
from validator.policy import dedupe_errors, rule_error
from validator.proposal import validate_proposal
from validator.rbac import build_permission_snapshot, check_approver, required_role, stricter
from validator.validate import ActorContext as _ScopeActor
from validator.validate import _check_actor_access, _Collector, _parse, _to_raw

A, S, SC = PolicyRuleId.APPROVAL_001, PolicyRuleId.SCHEMA_001, PolicyRuleId.SCOPE_001
FINAL_STATUSES = frozenset({ActionStatus.APPROVED, ActionStatus.REJECTED})
_RESULT_STATUS = {ReviewDecision.APPROVE: 'APPROVED', ReviewDecision.REJECT: 'REJECTED',
                  ReviewDecision.EDIT: 'EDITED'}


# ---------------------------------------------------------------------- DTO

class ResumeDecision(StrictModel):
    action_id: InternalID
    decision: ReviewDecision
    revision: int
    payload_hash: Sha256Hex
    approval_id: InternalID | None = None  # None: quyết định từ submission trước (tra Approval theo action+revision)


class ResumePayload(StrictModel):
    """Dữ liệu để Agent resume sau interrupt PENDING_REVIEW. Không chứa actor do client gửi."""
    review_request_id: InternalID
    thread_id: InternalID
    decisions: list[ResumeDecision]
    resume_ready: bool


class ReviewProcessResponse(ReviewDecisionResponse):
    """ReviewDecisionResponse + ContractError đầy đủ (policy_rule_id, details có action_id) để trace/UI.
    Body HTTP theo File 02 → .as_response()."""
    errors: list[ContractError] = []

    def as_response(self) -> ReviewDecisionResponse:
        return ReviewDecisionResponse.model_validate(self.model_dump(exclude={'errors'}))


# ---------------------------------------------------------------------- idempotency store

@dataclass(frozen=True)
class SubmissionRecord:
    submission_id: str
    actor_id: str
    project_id: str
    request_fingerprint: str
    response: ReviewProcessResponse
    approvals: tuple[Approval, ...]
    resume: ResumePayload | None
    actions: Mapping[str, ProposedAction] = field(default_factory=dict)


@runtime_checkable
class SubmissionStore(Protocol):
    def get(self, submission_id: str) -> SubmissionRecord | None: ...

    def put(self, record: SubmissionRecord) -> bool:
        """Ghi nếu submission_id chưa có (UNIQUE). Trả False nếu đã có (gửi trùng đồng thời)."""
        ...


class InMemorySubmissionStore:
    def __init__(self) -> None:
        self._data: dict[str, SubmissionRecord] = {}

    def get(self, submission_id: str) -> SubmissionRecord | None:
        return self._data.get(submission_id)

    def put(self, record: SubmissionRecord) -> bool:
        if record.submission_id in self._data:
            return False
        self._data[record.submission_id] = record
        return True


def request_fingerprint(body: ReviewDecisionInput) -> str:
    """SHA-256(JCS{review_request_id, decisions sắp theo action_id}); bỏ submission_id, submitted_at."""
    decisions = sorted((d.model_dump(mode='json') for d in body.decisions), key=lambda d: d['action_id'])
    return sha256_hex(canonical_json({'review_request_id': body.review_request_id, 'decisions': decisions}))


# ---------------------------------------------------------------------- helpers

class _Col(_Collector):
    def add_rule(self, rule: PolicyRuleId, key: str, **details: Any) -> None:
        self.errors.append(rule_error(rule, key, **details))


def _new_id(prefix: str) -> str:
    return f'{prefix}_{uuid.uuid4().hex}'


def _response(submission_id: str, review: ReviewRequest, status: str, results: list[ReviewActionResult],
              resume_status: str, errors: Iterable[ContractError]) -> ReviewProcessResponse:
    return ReviewProcessResponse(submission_id=submission_id, review_request_id=review.review_request_id,
                                 status=status, action_results=results, resume_status=resume_status,
                                 errors=dedupe_errors(errors))


def _tag(errors: Iterable[ContractError], action_id: str) -> list[ContractError]:
    return [e.model_copy(update={'details': {**(e.details or {}), 'action_id': action_id}}) for e in errors]


def _failed(action_id: str, errors: list[ContractError]) -> ReviewActionResult:
    return ReviewActionResult(action_id=action_id, decision_status='FAILED', safe_error_code=errors[0].code)


def _approval(*, decision: ReviewDecision, action: ProposedAction, review: ReviewRequest, submission_id: str,
              actor_ctx: AuthenticatedActorContext, required: ApproverRole, requester: str | None,
              now: datetime) -> Approval:
    ps = build_permission_snapshot(action, required, actor_ctx, now, requester_member_id=requester, errors=[])
    return Approval(approval_id=_new_id('apr'), review_request_id=review.review_request_id,
                    submission_id=submission_id, action_id=action.action_id, project_id=action.project_id,
                    operation=action.operation, actor_id=actor_ctx.actor_id, decision=decision,
                    revision=action.revision, reviewed_payload_hash=action.payload_hash, decided_at=now,
                    expires_at=review.expires_at if decision == ReviewDecision.APPROVE else None,
                    permission_snapshot=ps)


def _check_review(body: ReviewDecisionInput, review: ReviewRequest, actions: Mapping[str, ProposedAction],
                  actor_ctx: AuthenticatedActorContext, snapshot: PlaneReadSnapshot, now: datetime,
                  col: _Col) -> None:
    if body.review_request_id != review.review_request_id:
        col.add_rule(A, 'review_mismatch', field='review_request_id')
    if review.status != 'PENDING':
        col.add_rule(A, 'review_not_pending', field='review.status')
    if now >= review.expires_at:
        col.add_rule(A, 'review_expired', field='review.expires_at')
    if any(a.project_id != actor_ctx.project_id for aid in review.action_ids if (a := actions.get(aid))):
        col.add_rule(SC, 'project_mismatch', field='review.project_id')
    _check_actor_access(_ScopeActor(actor_id=actor_ctx.plane_member_id, project_id=actor_ctx.project_id),
                        LegacySnapshotView(snapshot), col)


# ---------------------------------------------------------------------- API

def process_review_decisions(raw_body: Mapping[str, Any], actor_ctx: AuthenticatedActorContext, review: ReviewRequest,
                             actions: Mapping[str, ProposedAction], snapshot: PlaneReadSnapshot,
                             submissions: SubmissionStore, *, now: datetime,
                             requesters: Mapping[str, str] | None = None,
                             existing_approvals: Iterable[Approval] = (),
                             meeting_sources: Mapping[str, str] | None = None,
                             ) -> tuple[ReviewProcessResponse, list[Approval], ResumePayload | None,
                                        dict[str, ProposedAction]]:
    """Xử lý một submission quyết định duyệt. Xem docstring module.

    - actor_ctx: người duyệt từ server session (KHÔNG đọc actor từ body).
    - actions: action_id → ProposedAction đã lưu phía server (bản hiện tại).
    - requesters: action_id → Plane member ID người đề xuất (để MEMBER chỉ duyệt việc của chính mình).
    - existing_approvals: Approval đã lưu của các action trong review (để vô hiệu APPROVE cũ khi EDIT).
    - meeting_sources: nguồn biên bản để validate_proposal kiểm MEETING_SPAN của bản EDIT.
    Trả về Approval mới + Approval cũ vừa bị vô hiệu (invalidated_at = now)."""
    if not isinstance(actor_ctx, AuthenticatedActorContext):
        raise TypeError('actor_ctx phải là AuthenticatedActorContext do backend tạo từ server session')
    if snapshot.project_id != actor_ctx.project_id:
        raise ValueError('snapshot phải là dữ liệu của project actor (lỗi lập trình)')
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now phải là datetime có múi giờ')
    requesters = requesters or {}
    actions_out: dict[str, ProposedAction] = dict(actions)

    # 1. body
    try:
        body = ReviewDecisionInput.model_validate(dict(raw_body) if isinstance(raw_body, Mapping) else raw_body)
    except ValidationError as e:
        fields = sorted({'.'.join(str(p) for p in err['loc']) or '$' for err in e.errors()})
        sid = raw_body.get('submission_id') if isinstance(raw_body, Mapping) else None
        err = rule_error(S, 'decision_body_invalid', fields=fields)
        resp = _response(sid if isinstance(sid, str) and sid.strip() else 'invalid', review, 'REJECTED', [],
                         'WAITING', [err])
        return resp, [], None, actions_out

    # 2. idempotency
    fp = request_fingerprint(body)
    prev = submissions.get(body.submission_id)
    if prev is not None:
        same = (prev.actor_id, prev.project_id, prev.request_fingerprint) == (actor_ctx.actor_id,
                                                                               actor_ctx.project_id, fp)
        if same:
            resp = prev.response.model_copy(update={'status': 'ALREADY_PROCESSED'})
            return resp, list(prev.approvals), prev.resume, {**actions_out, **prev.actions}
        resp = _response(body.submission_id, review, 'CONFLICT', [], 'WAITING',
                         [rule_error(A, 'submission_conflict', field='submission_id')])
        return resp, [], None, actions_out

    # 3. review
    col = _Col()
    _check_review(body, review, actions, actor_ctx, snapshot, now, col)
    if col.errors:
        blocked = review.status != 'PENDING' or now >= review.expires_at
        results = [_failed(d.action_id, col.errors) for d in body.decisions]
        resp = _response(body.submission_id, review, 'REJECTED', results, 'BLOCKED' if blocked else 'WAITING',
                         col.errors)
        _store(submissions, body, actor_ctx, fp, resp, [], None, {})
        return resp, [], None, actions_out

    # 4–5. từng decision, độc lập
    results: list[ReviewActionResult] = []
    errors: list[ContractError] = []
    approvals: list[Approval] = []
    applied: dict[str, ResumeDecision] = {}
    changed: dict[str, ProposedAction] = {}
    existing = list(existing_approvals)
    for d in body.decisions:
        errs, apr, new_action, invalidated = _apply_one(d, actor_ctx, review, actions_out, snapshot, now,
                                                        body.submission_id, requesters, existing, meeting_sources)
        if errs:
            tagged = _tag(errs, d.action_id)
            errors.extend(tagged)
            results.append(_failed(d.action_id, tagged))
            continue
        approvals.append(apr)
        approvals.extend(invalidated)
        actions_out[d.action_id] = changed[d.action_id] = new_action
        results.append(ReviewActionResult(action_id=d.action_id, decision_status=_RESULT_STATUS[d.decision]))
        applied[d.action_id] = ResumeDecision(action_id=d.action_id, decision=d.decision,
                                              revision=new_action.revision, payload_hash=new_action.payload_hash,
                                              approval_id=apr.approval_id)

    # 6. resume
    ready = all(actions_out[aid].status in FINAL_STATUSES for aid in review.action_ids if aid in actions_out) \
        and all(aid in actions_out for aid in review.action_ids)
    entries = []
    for aid in review.action_ids:
        if aid in applied:
            entries.append(applied[aid])
        elif aid in actions_out and actions_out[aid].status in FINAL_STATUSES:
            a = actions_out[aid]
            entries.append(ResumeDecision(
                action_id=aid, revision=a.revision, payload_hash=a.payload_hash,
                decision=ReviewDecision.APPROVE if a.status == ActionStatus.APPROVED else ReviewDecision.REJECT))
    if ready:
        review.status = 'COMPLETED'
    status = 'ACCEPTED' if applied else 'REJECTED'
    resume = ResumePayload(review_request_id=review.review_request_id, thread_id=review.thread_id,
                           decisions=entries, resume_ready=ready) if applied else None
    resp = _response(body.submission_id, review, status, results, 'RESUMED' if ready else 'WAITING', errors)
    _store(submissions, body, actor_ctx, fp, resp, approvals, resume, changed)
    return resp, approvals, resume, actions_out


def _store(submissions: SubmissionStore, body: ReviewDecisionInput, actor_ctx: AuthenticatedActorContext, fp: str,
           resp: ReviewProcessResponse, approvals: list[Approval], resume: ResumePayload | None,
           changed: Mapping[str, ProposedAction]) -> None:
    submissions.put(SubmissionRecord(submission_id=body.submission_id, actor_id=actor_ctx.actor_id,
                                     project_id=actor_ctx.project_id, request_fingerprint=fp, response=resp,
                                     approvals=tuple(approvals), resume=resume, actions=dict(changed)))


def _apply_one(d: ReviewDecisionItem, actor_ctx: AuthenticatedActorContext, review: ReviewRequest,
               actions: Mapping[str, ProposedAction], snapshot: PlaneReadSnapshot, now: datetime,
               submission_id: str, requesters: Mapping[str, str], existing: list[Approval],
               meeting_sources: Mapping[str, str] | None,
               ) -> tuple[list[ContractError], Approval | None, ProposedAction | None, list[Approval]]:
    col = _Col()
    action = actions.get(d.action_id)
    if d.action_id not in review.action_ids or action is None:
        col.add_rule(A, 'review_action_unknown', field='action_id')
        return col.errors, None, None, []
    # Không tin object dựng sẵn (model_construct / sửa list tại chỗ): dump rồi parse lại như validate_proposal.
    action = _parse(_to_raw(action), col)
    if action is None:
        return col.errors, None, None, []
    allowed = {ActionStatus.PENDING_REVIEW} | ({ActionStatus.APPROVED} if d.decision == ReviewDecision.EDIT else set())
    if action.status not in allowed:
        col.add_rule(A, 'action_already_decided', field='action.status')
    if d.revision != action.revision:
        col.add_rule(A, 'approval_mismatch', field='revision')
    if d.reviewed_payload_hash != action.payload_hash or d.reviewed_payload_hash != review.payload_hashes.get(
            d.action_id):
        col.add_rule(A, 'approval_mismatch', field='reviewed_payload_hash')
    if not action.hash_is_valid():
        col.add_rule(S, 'hash_mismatch', field='payload_hash')
    required = review.required_roles_by_action[d.action_id]
    requester = requesters.get(d.action_id)
    col.errors.extend(check_approver(action, required, actor_ctx, now, requester_member_id=requester))
    if col.errors:
        return col.errors, None, None, []

    if d.decision != ReviewDecision.EDIT:
        apr = _approval(decision=d.decision, action=action, review=review, submission_id=submission_id,
                        actor_ctx=actor_ctx, required=required, requester=requester, now=now)
        new_status = ActionStatus.APPROVED if d.decision == ReviewDecision.APPROVE else ActionStatus.REJECTED
        return [], apr, action.model_copy(update={'status': new_status}), []

    # EDIT
    edited = d.edited_payload
    if edited.operation != action.operation:
        col.add_rule(S, 'edit_operation_mismatch', field='edited_payload.operation')
    elif payload_for_hash(edited) == payload_for_hash(action.payload):
        col.add_rule(S, 'edit_no_change', field='edited_payload')
    if col.errors:
        return col.errors, None, None, []
    rev = action.revision + 1
    new_hash = compute_payload_hash(action_id=action.action_id, project_id=action.project_id,
                                    operation=action.operation, revision=rev, payload=edited)
    candidate = action.model_copy(update={'payload': edited, 'revision': rev, 'payload_hash': new_hash,
                                          'status': ActionStatus.PENDING_REVIEW})
    vr = validate_proposal(candidate.model_dump(mode='json'), actor_ctx, snapshot, now=now,
                           meeting_sources=meeting_sources)
    if not vr.passed:
        return list(vr.errors), None, None, []
    new_action = ProposedAction.model_validate(candidate.model_dump(mode='json'))
    by_requester, _ = required_role(new_action, requester, now)
    new_required = stricter(required, stricter(vr.required_role, by_requester))
    apr = _approval(decision=ReviewDecision.EDIT, action=action, review=review, submission_id=submission_id,
                    actor_ctx=actor_ctx, required=required, requester=requester, now=now)
    invalidated = [a.model_copy(update={'invalidated_at': now}) for a in existing
                   if a.action_id == action.action_id and a.decision == ReviewDecision.APPROVE
                   and a.consumed_at is None and a.invalidated_at is None]
    review.payload_hashes = {**review.payload_hashes, action.action_id: new_hash}
    review.required_roles_by_action = {**review.required_roles_by_action, action.action_id: new_required}
    return [], apr, new_action, invalidated


__all__ = ['process_review_decisions', 'ResumePayload', 'ResumeDecision', 'ReviewProcessResponse', 'SubmissionStore',
           'SubmissionRecord', 'InMemorySubmissionStore', 'request_fingerprint']
