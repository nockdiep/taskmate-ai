"""F07 revalidate_approved_action — kiểm tra lại NGAY TRƯỚC F08 (đặc tả §6.1, §7.1, §7.2 "Stale data / TOCTOU", §8).

    res = revalidate_approved_action(action, approval, actor_ctx, snapshot, now=now,
                                     required_role=review.required_roles_by_action[action.action_id],
                                     review_expires_at=review.expires_at,
                                     requester_member_id=<người đề xuất, backend lưu>,
                                     review_request_id=review.review_request_id,
                                     current_review=<ReviewRequest nạp lại từ store backend ngay lúc này>)
    if not res.passed:
        # Caller BẮT BUỘC: action → INVALIDATED, approval.invalidated_at = now, ghi audit; KHÔNG gọi F08.
        # Muốn thực thi tiếp phải tạo revision/approval mới qua F06.

DETERMINISTIC, chỉ đọc snapshot (dữ liệu Plane đọc lại tại thời điểm này). Gom MỌI lỗi:
  - F07-APPROVAL-001: decision APPROVE; approval khớp action_id, revision, project_id, operation;
    reviewed_payload_hash == action.payload_hash; expires_at có, > now và ≤ review_expires_at (D20);
    consumed_at / invalidated_at là None; approval.actor_id == permission_snapshot.actor_id == actor_ctx.actor_id;
    action.status == APPROVED; current_review (backend trusted) bắt buộc, còn PENDING/COMPLETED, cùng
    review_request_id với approval và review.payload_hashes[action_id] == action.payload_hash ==
    approval.reviewed_payload_hash (chống replay revision cũ sau EDIT — Codex PR #5 P1).
  - F07-SCHEMA-001: action parse lại được và payload_hash vẫn khớp nội dung; thiếu before_state_fingerprint.
  - F07-ROLE-001: check_approver với quyền HIỆN TẠI (actor_ctx mới từ session + vai trò Plane đọc lại trong
    snapshot); permission_snapshot lúc duyệt không cho phép hoặc yêu cầu thấp hơn required_role.
  - F07-SCOPE-001: actor còn là member active; assignee còn active + eligible; cycle/label/work item còn thuộc project.
  - F07-STALE-001: UPDATE/ASSIGN/ATTACH_CYCLE → compute_work_item_fingerprint(item hiện tại) ≠
    before_state_fingerprint. CREATE → có Work Item trùng tiêu đề ngoài duplicate_candidates.
  - F07-READ-001: dữ liệu cần đọc lại chưa đầy đủ / không xác định.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from shared.errors import PolicyRuleId
from shared.models import (
    ActionStatus,
    Approval,
    ApproverRole,
    ContractError,
    CreateWorkItemPayload,
    EventType,
    Operation,
    ProposedAction,
    ReviewDecision,
    ReviewRequest,
    ValidationResult,
)
from observability import TraceContext, emit
from observability.store import TraceStore
from validator.context import AuthenticatedActorContext, LegacySnapshotView, PlaneReadSnapshot, normalize_plane_role
from validator.fingerprint import compute_work_item_fingerprint
from validator.policy import build_result, rule_error
from validator.rbac import _RANK, check_approver, required_role as compute_required_role, stricter
from validator.validate import ActorContext as _ScopeActor
from validator.validate import (_check_actor_access, _check_ids, _Collector, _parse, _raw_identity, _to_raw,
                                scoped_trace_context)

TARGETED_OPS = frozenset({Operation.UPDATE_WORK_ITEM, Operation.ASSIGN, Operation.ATTACH_CYCLE})
A, R, S, ST, RD = (PolicyRuleId.APPROVAL_001, PolicyRuleId.ROLE_001, PolicyRuleId.SCOPE_001,
                   PolicyRuleId.STALE_001, PolicyRuleId.READ_001)


class _Col(_Collector):
    def add_rule(self, rule: PolicyRuleId, key: str, **details: Any) -> None:
        self.errors.append(rule_error(rule, key, **details))


def _aware(name: str, value: datetime) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f'{name} phải là datetime có múi giờ')


def _norm_title(text: str) -> str:
    return re.sub(r'\s+', ' ', unicodedata.normalize('NFC', text)).strip().casefold()


def _parse_approval(approval: Any, col: _Col) -> Approval | None:
    """Không tin object dựng sẵn (model_construct bỏ qua validator): dump rồi parse lại."""
    try:
        data = approval.model_dump(mode='json', warnings=False) if isinstance(approval, Approval) else approval
        return Approval.model_validate(data)
    except (ValidationError, Exception):  # noqa: BLE001 — mọi lỗi đều là approval không hợp lệ
        col.add_rule(A, 'approval_invalid', field='approval')
        return None


def _check_approval(action: ProposedAction, ap: Approval, actor_ctx: AuthenticatedActorContext, now: datetime,
                    review_expires_at: datetime, required: ApproverRole, col: _Col) -> None:
    if action.status != ActionStatus.APPROVED:
        col.add_rule(A, 'action_not_approved', field='action.status')
    if ap.decision != ReviewDecision.APPROVE:
        col.add_rule(A, 'approval_not_approve', field='approval.decision')
    for field, got, want in (('action_id', ap.action_id, action.action_id), ('revision', ap.revision, action.revision),
                             ('reviewed_payload_hash', ap.reviewed_payload_hash, action.payload_hash),
                             ('project_id', ap.project_id, action.project_id),
                             ('operation', ap.operation, action.operation)):
        if got != want:
            col.add_rule(A, 'approval_mismatch', field=f'approval.{field}')
    if ap.decided_at > now:
        col.add_rule(A, 'approval_mismatch', field='approval.decided_at')  # duyệt "trong tương lai" = giả mạo/lệch giờ
    if ap.expires_at is None or ap.expires_at <= now or ap.expires_at > review_expires_at:
        col.add_rule(A, 'approval_expired', field='approval.expires_at')
    if ap.consumed_at is not None:
        col.add_rule(A, 'approval_used', field='approval.consumed_at')
    if ap.invalidated_at is not None:
        col.add_rule(A, 'approval_used', field='approval.invalidated_at')
    if not (ap.actor_id == ap.permission_snapshot.actor_id == actor_ctx.actor_id):
        col.add_rule(A, 'approval_actor_mismatch', field='approval.actor_id')
    ps = ap.permission_snapshot
    if not ps.allowed:
        col.add_rule(R, 'role_insufficient', field='approval.permission_snapshot.allowed')
    if _RANK[ps.required_approval_role] < _RANK[required]:
        col.add_rule(R, 'role_snapshot_weaker', field='approval.permission_snapshot.required_approval_role')


def _check_current_plane_role(actor_ctx: AuthenticatedActorContext, snapshot: PlaneReadSnapshot, col: _Col) -> None:
    """Vai trò Plane đọc lại trong snapshot phải còn cho phép ghi (bị hạ xuống guest sau khi duyệt → chặn)."""
    page = snapshot.list_members()
    roles = {normalize_plane_role(m.role) for m in page.items
             if m.member_id == actor_ctx.plane_member_id and m.project_id == snapshot.project_id}
    if roles and not roles <= {'admin', 'member'}:
        col.add_rule(R, 'role_plane_forbidden', field='plane_role')


def _check_stale(action: ProposedAction, snapshot: PlaneReadSnapshot, col: _Col) -> None:
    p = action.payload
    if action.operation in TARGETED_OPS:
        if not action.before_state_fingerprint:
            col.add_rule(PolicyRuleId.SCHEMA_001, 'fingerprint_missing', field='before_state_fingerprint')
            return
        look = snapshot.get_work_item(p.work_item_id)
        item = look.item
        if look.status == 'FOUND' and item is not None and item.work_item_id == p.work_item_id \
                and item.project_id == snapshot.project_id:
            if compute_work_item_fingerprint(item) != action.before_state_fingerprint:
                col.add_rule(ST, 'stale_fingerprint', field='before_state_fingerprint')
        # NOT_FOUND / khác project → SCOPE-001, UNKNOWN / mâu thuẫn → READ-001 (đã báo ở _check_ids).
        return
    if isinstance(p, CreateWorkItemPayload):
        # Quét TOÀN BỘ danh sách (query=None) rồi tự so tiêu đề chuẩn hóa: không phụ thuộc ngữ nghĩa search
        # của adapter (khoảng trắng, dấu, hoa thường) — bỏ sót một bản trùng là tạo trùng thật trên Plane.
        page = snapshot.search_work_items(None)
        if not page.complete:
            col.add_rule(RD, 'duplicate_check_incomplete', field='duplicate_candidates', source='work_items')
            return
        known = {d.work_item_id for d in action.duplicate_candidates}
        title = _norm_title(p.title)
        if any(w.project_id == snapshot.project_id and w.work_item_id not in known and _norm_title(w.title) == title
               for w in page.items):
            col.add_rule(ST, 'stale_duplicate', field='payload.title')


def _parse_review(review: Any) -> ReviewRequest | None:
    """Không tin object dựng sẵn (model_construct bỏ qua validator): dump rồi parse lại. Lỗi → None (fail-closed)."""
    if review is None:
        return None
    try:
        data = review.model_dump(mode='json', warnings=False) if isinstance(review, ReviewRequest) else review
        return ReviewRequest.model_validate(data)
    except Exception:  # noqa: BLE001 — mọi lỗi đều là review không xác minh được
        return None


def _check_current_review(action: ProposedAction, ap: Approval | None, review: ReviewRequest | None,
                          review_request_id: str | None, col: _Col) -> None:
    """Ràng buộc với ReviewRequest HIỆN TẠI do backend nạp từ store tin cậy (Codex PR #5 P1).

    payload_hash đã gồm revision, nên so hash = so cả revision. Thiếu review / không xác minh được → fail-closed.
    `review` ở đây đã qua _parse_review (None = thiếu hoặc không parse được)."""
    if review is None:
        col.add_rule(A, 'approval_mismatch', field='review')
        return
    if review.status not in ('PENDING', 'COMPLETED'):
        col.add_rule(A, 'review_not_pending', field='review.status')
    if review_request_id is not None and review.review_request_id != review_request_id:
        col.add_rule(A, 'approval_mismatch', field='review.review_request_id')
    if ap is not None and ap.review_request_id != review.review_request_id:
        col.add_rule(A, 'approval_mismatch', field='approval.review_request_id')
    current_hash = review.payload_hashes.get(action.action_id) if action.action_id in review.action_ids else None
    if current_hash is None or current_hash != action.payload_hash \
            or (ap is not None and current_hash != ap.reviewed_payload_hash):
        col.add_rule(A, 'approval_mismatch', field='review.payload_hashes')


def revalidate_approved_action(action: ProposedAction, approval: Approval, actor_ctx: AuthenticatedActorContext,
                               snapshot: PlaneReadSnapshot, *, now: datetime, required_role: ApproverRole,
                               review_expires_at: datetime, requester_member_id: str | None = None,
                               review_request_id: str | None = None,
                               current_review: ReviewRequest | None = None,
                               trace_ctx: TraceContext | None = None,
                               store: TraceStore | None = None) -> ValidationResult:
    """Kiểm tra lại action đã APPROVED ngay trước F08. passed=False → caller đặt action INVALIDATED và
    approval.invalidated_at, KHÔNG gọi F08 (kể cả khi lỗi chỉ là READ-001: fail-closed, cần duyệt lại).

    - actor_ctx: người duyệt, từ server session HIỆN TẠI (không dùng lại context lúc duyệt).
    - snapshot: dữ liệu Plane vừa đọc lại của project actor.
    - required_role: ReviewRequest.required_roles_by_action[action_id] (đã stricter qua các lần EDIT).
    - review_expires_at: ReviewRequest.expires_at (D20: approval không được sống lâu hơn review).
    - requester_member_id: Plane member ID người đề xuất (để MEMBER chỉ duyệt việc của chính mình).
    - review_request_id: ReviewRequest mà F06 đang thực thi. NÊN truyền: approval phải thuộc đúng review này (chống
      dùng lại approval của một review/lô khác cho cùng action). None → không kiểm được ràng buộc này.
    - current_review: ReviewRequest HIỆN TẠI backend nạp từ store tin cậy ngay trước F08 (KHÔNG lấy từ client / từ
      response replay). BẮT BUỘC: review.payload_hashes[action_id] phải bằng action.payload_hash và
      approval.reviewed_payload_hash; review_request_id khớp approval; status PENDING/COMPLETED; required_role và
      expires_at lấy chặt hơn giữa tham số và review. None → F07-APPROVAL-001 (fail-closed)."""
    if not isinstance(actor_ctx, AuthenticatedActorContext):
        raise TypeError('actor_ctx phải là AuthenticatedActorContext do backend tạo từ server session')
    if snapshot.project_id != actor_ctx.project_id:
        raise ValueError('snapshot phải là dữ liệu của project actor (lỗi lập trình)')
    _aware('now', now)
    _aware('review_expires_at', review_expires_at)
    required = ApproverRole(required_role)
    cur_review = _parse_review(current_review)
    if cur_review is not None:
        # Lấy giá trị chặt hơn giữa tham số caller và review đã lưu (không để tham số nới lỏng review).
        rid = action.get('action_id') if isinstance(action, dict) else getattr(action, 'action_id', None)
        if rid in cur_review.required_roles_by_action:
            required = stricter(required, cur_review.required_roles_by_action[rid])
        review_expires_at = min(review_expires_at, cur_review.expires_at)

    col = _Col()
    raw = _to_raw(action)
    parsed = _parse(raw, col)
    ap = _parse_approval(approval, col)
    if parsed is None:
        action_id, revision = _raw_identity(raw if isinstance(raw, dict) else {})
    else:
        action_id, revision = parsed.action_id, parsed.revision
        if not parsed.hash_is_valid():
            col.add_rule(PolicyRuleId.SCHEMA_001, 'hash_mismatch', field='payload_hash')
        if ap is not None:
            _check_approval(parsed, ap, actor_ctx, now, review_expires_at, required, col)
            if review_request_id is not None and ap.review_request_id != review_request_id:
                col.add_rule(A, 'approval_mismatch', field='approval.review_request_id')
        _check_current_review(parsed, ap, cur_review, review_request_id, col)
        if parsed.project_id != actor_ctx.project_id:
            col.add_rule(S, 'project_mismatch', field='project_id')
        view = LegacySnapshotView(snapshot)
        _check_actor_access(_ScopeActor(actor_id=actor_ctx.plane_member_id, project_id=actor_ctx.project_id),
                            view, col)
        _check_current_plane_role(actor_ctx, snapshot, col)
        # Chỉ đọc lại ID mà WRITE sẽ dùng (payload). Evidence/duplicate_candidates bị xóa sau duyệt không chặn ghi.
        _check_ids(parsed.model_copy(update={'evidence_refs': [], 'duplicate_candidates': []}), view, col)
        _check_stale(parsed, snapshot, col)

        look = snapshot.get_work_item(parsed.payload.work_item_id) if parsed.operation in TARGETED_OPS else None
        current = look.item if look is not None and look.status == 'FOUND' else None
        recomputed, _ = compute_required_role(parsed, requester_member_id, now, current=current)
        col.errors.extend(check_approver(parsed, stricter(required, recomputed), actor_ctx, now,
                                         requester_member_id=requester_member_id, current=current))

    ctx, trace_foreign = scoped_trace_context(trace_ctx, actor_ctx.project_id, actor_ctx.actor_id)
    if trace_foreign:
        col.add_rule(S, 'trace_project_mismatch', field='trace_ctx.project_id')
    result = build_result(action_id=action_id, revision=revision, errors=col.errors, checked_at=now)
    if ctx is not None:
        emit(EventType.F07_VALIDATION, {
            'action_id': result.action_id, 'revision': result.revision, 'passed': result.passed,
            'policy_rule_ids': result.policy_rule_ids,
            'safe_error_code': result.errors[0].code if result.errors else None,
            'permission_result': 'REVALIDATED' if result.passed else 'REVALIDATION_FAILED',
        }, ctx=ctx, occurred_at=now, actor_ref=actor_ctx.actor_id, store=store)
    return result


__all__ = ['revalidate_approved_action', 'TARGETED_OPS']
