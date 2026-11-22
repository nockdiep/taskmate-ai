"""F07 validate_proposal (bản đầy đủ) — DETERMINISTIC: không LLM, không mạng, không Plane WRITE, không credential.

validate_proposal(raw_or_action, actor_ctx, snapshot, *, now, meeting_sources=None) → ProposalValidationResult
(là một ValidationResult, thêm required_role / role_reasons). GOM MỌI lỗi, không dừng ở lỗi đầu tiên
(trừ khi không parse được ProposedAction — khi đó chỉ còn lỗi SCHEMA-001/UPDATE-001).

Các bước
  1. SCHEMA-001 / UPDATE-001: object dựng sẵn được xuất JSON rồi parse lại như dict thô; UPDATE-001 kiểm tra
     assignee_ids/cycle_id trên DICT THÔ (D28) trước khi pydantic gộp thành "field lạ". Field lạ (approved,
     actor_id, ...) → SCHEMA-001 nhờ extra=forbid. payload_hash ≠ expected_payload_hash() → SCHEMA-001.
     UPDATE/ASSIGN/ATTACH_CYCLE thiếu before_state_fingerprint → SCHEMA-001 (D19).
  2. SCOPE-001: project_id == actor_ctx.project_id; actor (plane_member_id) là member active của project;
     assignee active + eligible; cycle/label/work item/duplicate_candidates thuộc project (dùng lại
     validator.validate); evidence phải ghi project_id và đúng project.
  3. Evidence: provenance khác rỗng, captured_at không ở tương lai; PLANE_WORK_ITEM tồn tại trong project;
     MEETING_SPAN: source_hash == compute_source_hash(nguồn), 0 ≤ start < end ≤ len(normalize_source_text(nguồn)),
     excerpt == đoạn [start, end). Không tra được nguồn → fail.
  4. READ-001: danh sách chưa đọc đủ mà cần kết luận "không tồn tại"; CREATE read_complete=False và không có
     duplicate_candidates; CREATE tuyên bố không trùng (read_complete=True, không ứng viên) nhưng
     snapshot.search_work_items(title) chưa đầy đủ.
  5. required_role (rbac.required_role) với requester = actor_ctx (người đang đề xuất) và trạng thái hiện tại
     của work item nếu đọc được.

Trace: phát đúng 1 event f07.validation khi có TraceContext (trace_ctx truyền vào hoặc đang mở bằng use_trace);
không có ngữ cảnh trace → không phát (hàm thuần, dùng được trong test/UI mock).
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from shared.errors import PolicyRuleId
from shared.hashing import compute_source_hash, normalize_source_text
from shared.models import (
    ActionStatus,
    ApproverRole,
    EventType,
    Operation,
    ProposedAction,
    ValidationResult,
    WorkItemSummary,
)
from observability import TraceContext, emit
from observability.store import TraceStore
from validator.context import AuthenticatedActorContext, LegacySnapshotView, PlaneReadSnapshot
from validator.policy import build_result, rule_error
from validator.rbac import required_role
from validator.validate import ActorContext as _ScopeActor
from validator.validate import (_check_actor_access, _check_ids, _Collector, _parse, _raw_identity, _to_raw,
                                scoped_trace_context)

FINGERPRINT_REQUIRED_OPS = frozenset({Operation.UPDATE_WORK_ITEM, Operation.ASSIGN, Operation.ATTACH_CYCLE})
# Đặc tả §6.1: F07 validate_proposal chạy TRƯỚC review (DRAFT → VALIDATED); PENDING_REVIEW cho bản EDIT (approval.py).
# Trạng thái sau duyệt/thực thi do Agent/LLM tự khai (APPROVED, EXECUTING, SUCCESS...) không bao giờ hợp lệ ở đây.
PRE_REVIEW_STATUSES = frozenset({ActionStatus.DRAFT, ActionStatus.VALIDATED, ActionStatus.PENDING_REVIEW})


class ProposalValidationResult(ValidationResult):
    """ValidationResult + vai trò duyệt tối thiểu (D23). required_role=None khi không parse được action.
    Cần ValidationResult thuần (vd lưu theo schema File 01) → .as_validation_result()."""
    required_role: ApproverRole | None = None
    role_reasons: list[str] = []

    def as_validation_result(self) -> ValidationResult:
        return ValidationResult.model_validate(self.model_dump(exclude={'required_role', 'role_reasons'}))


def _require_aware(now: datetime) -> None:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now phải là datetime có múi giờ')


class _Col(_Collector):
    """Collector dùng chung với validator.validate, thêm khóa message mới của validator.policy."""

    def add_rule(self, rule: PolicyRuleId, key: str, **details: Any) -> None:
        self.errors.append(rule_error(rule, key, **details))


# ---------------------------------------------------------------------- evidence

def _check_meeting_span(i: int, ev: Any, sources: Mapping[str, str] | None, col: _Col) -> None:
    path = f'evidence_refs[{i}]'
    text = (sources or {}).get(ev.source_id)
    if not isinstance(text, str):
        col.add_rule(PolicyRuleId.SCHEMA_001, 'evidence_source_unavailable', field=f'{path}.source_id')
        return
    reasons: list[str] = []
    if ev.source_hash != compute_source_hash(text):
        reasons.append('source_hash')
    norm = normalize_source_text(text)
    start, end = ev.span_start, ev.span_end
    if start is None or end is None or not (0 <= start < end <= len(norm)):
        reasons.append('span_out_of_range')
    elif ev.excerpt is None or ev.excerpt != norm[start:end]:
        reasons.append('excerpt')
    if reasons:
        col.add_rule(PolicyRuleId.SCHEMA_001, 'evidence_span_mismatch', field=path, reasons=reasons)


def _check_evidence(action: ProposedAction, now: datetime, sources: Mapping[str, str] | None, col: _Col) -> None:
    for i, ev in enumerate(action.evidence_refs):
        path = f'evidence_refs[{i}]'
        if not ev.provenance.strip():
            col.add_rule(PolicyRuleId.SCHEMA_001, 'evidence_provenance_missing', field=f'{path}.provenance')
        if ev.captured_at > now:
            col.add_rule(PolicyRuleId.SCHEMA_001, 'evidence_provenance_missing', field=f'{path}.captured_at')
        if ev.project_id is None:
            col.add_rule(PolicyRuleId.SCOPE_001, 'evidence_project_missing', field=f'{path}.project_id')
        # project khác / PLANE_WORK_ITEM không tồn tại: đã kiểm ở _check_ids (validator.validate).
        if ev.kind == 'MEETING_SPAN':
            _check_meeting_span(i, ev, sources, col)


# ---------------------------------------------------------------------- READ / duplicate

def _check_read(action: ProposedAction, snapshot: PlaneReadSnapshot, col: _Col) -> None:
    if action.operation != Operation.CREATE_WORK_ITEM or action.duplicate_candidates:
        return
    if not action.read_complete:
        col.add_rule(PolicyRuleId.READ_001, 'create_read_incomplete', field='read_complete')
        return
    # Đề xuất ngầm kết luận "không trùng": F07 tự xác nhận danh sách work item dùng để tra trùng là đầy đủ.
    page = snapshot.search_work_items(action.payload.title)
    if not page.complete:
        col.add_rule(PolicyRuleId.READ_001, 'duplicate_check_incomplete', field='duplicate_candidates',
                     source='work_items')


def _current_item(action: ProposedAction, snapshot: PlaneReadSnapshot) -> WorkItemSummary | None:
    wid = getattr(action.payload, 'work_item_id', None)
    if wid is None:
        return None
    look = snapshot.get_work_item(wid)
    if look.item is not None and look.item.work_item_id == wid and look.item.project_id == snapshot.project_id:
        return look.item
    return None


# ---------------------------------------------------------------------- API

def validate_proposal(raw_or_action: ProposedAction | Mapping[str, Any], actor_ctx: AuthenticatedActorContext,
                      snapshot: PlaneReadSnapshot, *, now: datetime,
                      meeting_sources: Mapping[str, str] | None = None,
                      trace_ctx: TraceContext | None = None,
                      store: TraceStore | None = None) -> ProposalValidationResult:
    """Kiểm tra một ProposedAction (hoặc dict thô từ Agent) trước F06. Không ném lỗi nghiệp vụ.

    - actor_ctx: AuthenticatedActorContext từ server session (người đề xuất).
    - snapshot: dữ liệu Plane của project actor (snapshot.project_id phải == actor_ctx.project_id).
    - meeting_sources: source_id → văn bản gốc biên bản họp (để kiểm MEETING_SPAN). Thiếu nguồn → fail.
    Lỗi lập trình (sai kiểu actor_ctx, snapshot khác project, now không múi giờ) → ném ValueError/TypeError."""
    if not isinstance(actor_ctx, AuthenticatedActorContext):
        raise TypeError('actor_ctx phải là AuthenticatedActorContext do backend tạo từ server session')
    if snapshot.project_id != actor_ctx.project_id:
        raise ValueError('snapshot phải là dữ liệu của project actor (lỗi lập trình, không phải lỗi đề xuất)')
    _require_aware(now)

    col = _Col()
    view = LegacySnapshotView(snapshot)
    raw = _to_raw(raw_or_action)
    parsed = _parse(raw, col)
    role: ApproverRole | None = None
    reasons: list[str] = []

    if parsed is None:
        action_id, revision = _raw_identity(raw if isinstance(raw, Mapping) else {})
    else:
        action_id, revision = parsed.action_id, parsed.revision
        if not parsed.hash_is_valid():
            col.add_rule(PolicyRuleId.SCHEMA_001, 'hash_mismatch', field='payload_hash')
        if parsed.status not in PRE_REVIEW_STATUSES:
            col.add_rule(PolicyRuleId.SCHEMA_001, 'action_status_invalid', field='status')
        if parsed.operation in FINGERPRINT_REQUIRED_OPS and not parsed.before_state_fingerprint:
            col.add_rule(PolicyRuleId.SCHEMA_001, 'fingerprint_missing', field='before_state_fingerprint')
        if parsed.project_id != actor_ctx.project_id:
            col.add_rule(PolicyRuleId.SCOPE_001, 'project_mismatch', field='project_id')
        _check_actor_access(_ScopeActor(actor_id=actor_ctx.plane_member_id, project_id=actor_ctx.project_id),
                            view, col)
        _check_ids(parsed, view, col)
        _check_evidence(parsed, now, meeting_sources, col)
        _check_read(parsed, snapshot, col)
        role, reasons = required_role(parsed, actor_ctx.plane_member_id, now,
                                      current=_current_item(parsed, snapshot))

    ctx, trace_foreign = scoped_trace_context(trace_ctx, actor_ctx.project_id, actor_ctx.actor_id)
    if trace_foreign:
        col.add_rule(PolicyRuleId.SCOPE_001, 'trace_project_mismatch', field='trace_ctx.project_id')
    result = build_result(action_id=action_id, revision=revision, errors=col.errors, checked_at=now,
                          result_cls=ProposalValidationResult, required_role=role, role_reasons=reasons)
    _maybe_emit(result, actor_ctx, ctx, store)
    return result  # type: ignore[return-value]


def _maybe_emit(result: ProposalValidationResult, actor_ctx: AuthenticatedActorContext,
                ctx: TraceContext | None, store: TraceStore | None) -> None:
    if ctx is None:
        return
    emit(EventType.F07_VALIDATION, {
        'action_id': result.action_id,
        'revision': result.revision,
        'passed': result.passed,
        'policy_rule_ids': result.policy_rule_ids,
        'safe_error_code': result.errors[0].code if result.errors else None,
        'permission_result': f'REQUIRED_{result.required_role.value}' if result.required_role else 'NOT_EVALUATED',
    }, ctx=ctx, occurred_at=result.checked_at, actor_ref=actor_ctx.actor_id, store=store)


__all__ = ['validate_proposal', 'ProposalValidationResult', 'FINGERPRINT_REQUIRED_OPS']
