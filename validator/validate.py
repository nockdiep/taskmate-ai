"""F07 validate_proposal — phần schema / ID / scope. DETERMINISTIC, không gọi LLM, không ghi Plane.

Thứ tự:
  1. Dict thô: kiểm tra UPDATE-001 trên dữ liệu thô (trước khi pydantic gộp thành lỗi "field lạ"),
     bỏ assignee_ids/cycle_id rồi parse. Parse hỏng → SCHEMA-001 và DỪNG.
  2. payload_hash ≠ expected_payload_hash() → SCHEMA-001 (vẫn kiểm tra tiếp).
  3. Scope: actor phải là member ACTIVE của project trong snapshot (không có → SCOPE-001; danh sách
     member chưa đọc đủ → READ-001); project của action vs project của actor (server) → SCOPE-001.
  4. ID: member / cycle / label / work item / evidence trong snapshot của project actor.
     Không tìm thấy mà danh sách chưa đầy đủ → READ-001 thay vì SCOPE-001.
  5. CREATE với read_complete=False → READ-001 (CREATE ngầm kết luận "không trùng").
Gom MỌI lỗi; mỗi lần gọi phát đúng 1 event f07.validation.

TODO (bước sau, chưa cài ở đây): ROLE-001, APPROVAL-001 (revalidate_approved_action), STALE-001,
F03-001 (verify_recommendation), LIMIT-001 (Agent đếm qua ToolBudget.record_validator_reject).
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from pydantic import ValidationError

from shared.errors import PolicyRuleId
from shared.models import (
    AssignPayload,
    AttachCyclePayload,
    ContractError,
    CreateWorkItemPayload,
    EventType,
    Operation,
    ProposedAction,
    UpdateWorkItemPayload,
    ValidationResult,
)
from observability import TraceContext, current_context, emit
from observability.store import TraceStore
from validator.rules import make_error
from validator.snapshot import PlaneReadSnapshot, RefKind

UPDATE_FORBIDDEN_FIELDS = ('assignee_ids', 'cycle_id')
ACTIVE_MEMBER_STATUSES = frozenset({'active'})  # so sánh không phân biệt hoa thường
UNKNOWN_ACTION_ID = 'unknown'


@dataclass(frozen=True)
class ActorContext:
    """Danh tính từ SERVER SESSION. Không bao giờ lấy actor_id/project_id từ payload hay client.

    actor_id là Plane member ID của người dùng (server ánh xạ từ tài khoản đăng nhập), để F07 đối
    chiếu được với snapshot.members(). project_id là project người dùng đang làm việc — CHƯA được tin
    là có quyền: validate_proposal tự kiểm tra actor có trong danh sách member của project."""
    actor_id: str
    project_id: str

    def __post_init__(self) -> None:
        if not self.actor_id or not self.project_id:
            raise ValueError('ActorContext cần actor_id và project_id khác rỗng')


class _Collector:
    def __init__(self) -> None:
        self.errors: list[ContractError] = []

    def add(self, rule: PolicyRuleId, key: str, **details: Any) -> None:
        self.errors.append(make_error(rule, key, details or None))


# ---------------------------------------------------------------------- bước 1: parse

def _raw_identity(raw: Mapping[str, Any]) -> tuple[str, int]:
    aid = raw.get('action_id')
    rev = raw.get('revision')
    return (aid if isinstance(aid, str) and aid.strip() else UNKNOWN_ACTION_ID,
            rev if isinstance(rev, int) and not isinstance(rev, bool) and rev >= 1 else 1)


def _is_update(raw: Mapping[str, Any]) -> bool:
    payload = raw.get('payload')
    op = payload.get('operation') if isinstance(payload, Mapping) else None
    return Operation.UPDATE_WORK_ITEM.value in (op, raw.get('operation'))


def _parse(raw: ProposedAction | Mapping[str, Any], col: _Collector) -> ProposedAction | None:
    if isinstance(raw, ProposedAction):
        return raw
    if not isinstance(raw, Mapping):
        col.add(PolicyRuleId.SCHEMA_001, 'schema_invalid', fields=['$'])
        return None
    data = copy.deepcopy(dict(raw))
    payload = data.get('payload')
    if _is_update(data) and isinstance(payload, dict):
        found = [f for f in UPDATE_FORBIDDEN_FIELDS if f in payload]
        if found:
            col.add(PolicyRuleId.UPDATE_001, 'update_forbidden_field', fields=[f'payload.{f}' for f in found])
            for f in found:
                payload.pop(f)
    try:
        return ProposedAction.model_validate(data)
    except ValidationError as e:
        fields = sorted({'.'.join(str(p) for p in err['loc']) or '$' for err in e.errors()})
        col.add(PolicyRuleId.SCHEMA_001, 'schema_invalid', fields=fields)
        return None


# ---------------------------------------------------------------------- bước 3–5: scope / ID

def _check_actor_access(actor: ActorContext, snap: PlaneReadSnapshot, col: _Collector) -> str:
    """Actor phải là member ACTIVE của project (File 02 §13: "actor không có access" → SCOPE-001).
    eligible (được nhận việc) KHÔNG phải điều kiện truy cập. Trả trạng thái cho permission_result."""
    page = snap.members()
    m = next((x for x in page.items if x.member_id == actor.actor_id), None)
    if m is None:
        if page.complete:
            col.add(PolicyRuleId.SCOPE_001, 'actor_no_access', field='actor')
            return 'ACTOR_NO_ACCESS'
        col.add(PolicyRuleId.READ_001, 'read_incomplete', field='actor', source='members')
        return 'ACTOR_ACCESS_UNKNOWN'
    if m.project_id != snap.project_id or m.status.strip().lower() not in ACTIVE_MEMBER_STATUSES:
        col.add(PolicyRuleId.SCOPE_001, 'actor_no_access', field='actor')
        return 'ACTOR_NO_ACCESS'
    return 'ACTOR_OK'


def _check_members(ids: list[str], field: str, snap: PlaneReadSnapshot, col: _Collector) -> None:
    if not ids:
        return
    page = snap.members()
    by_id = {m.member_id: m for m in page.items}
    for i, mid in enumerate(ids):
        path = f'{field}[{i}]'
        m = by_id.get(mid)
        if m is None:
            if page.complete:
                col.add(PolicyRuleId.SCOPE_001, 'member_not_in_project', field=path)
            else:
                col.add(PolicyRuleId.READ_001, 'read_incomplete', field=path, source='members')
        elif m.project_id != snap.project_id:
            col.add(PolicyRuleId.SCOPE_001, 'member_not_in_project', field=path)
        elif not m.eligible or m.status.strip().lower() not in ACTIVE_MEMBER_STATUSES:
            col.add(PolicyRuleId.SCOPE_001, 'member_not_eligible', field=path)


def _check_refs(ids: list[str], kind: RefKind, field: str, snap: PlaneReadSnapshot, col: _Collector) -> None:
    if not ids:
        return
    page = snap.refs(kind)
    by_id = {r.id: r for r in page.items if r.kind == kind}
    for i, rid in enumerate(ids):
        path = field if len(ids) == 1 and not field.endswith('_ids') else f'{field}[{i}]'
        ref = by_id.get(rid)
        if ref is None:
            if page.complete:
                col.add(PolicyRuleId.SCOPE_001, 'ref_not_in_project', field=path)
            else:
                col.add(PolicyRuleId.READ_001, 'read_incomplete', field=path, source=kind.lower() + 's')
        elif ref.project_id != snap.project_id:
            col.add(PolicyRuleId.SCOPE_001, 'ref_not_in_project', field=path)


def _check_work_item(wid: str, snap: PlaneReadSnapshot, col: _Collector) -> None:
    look = snap.get_work_item(wid)
    if look.status == 'UNKNOWN':
        col.add(PolicyRuleId.READ_001, 'read_incomplete', field='payload.work_item_id', source='work_items')
    elif look.status == 'NOT_FOUND' or (look.item is not None and look.item.project_id != snap.project_id):
        col.add(PolicyRuleId.SCOPE_001, 'work_item_not_in_project', field='payload.work_item_id')


def _check_ids(action: ProposedAction, snap: PlaneReadSnapshot, col: _Collector) -> None:
    p = action.payload
    if isinstance(p, CreateWorkItemPayload):
        _check_members(p.assignee_ids or [], 'payload.assignee_ids', snap, col)
        _check_refs([p.cycle_id] if p.cycle_id else [], 'CYCLE', 'payload.cycle_id', snap, col)
        _check_refs(p.label_ids or [], 'LABEL', 'payload.label_ids', snap, col)
    elif isinstance(p, UpdateWorkItemPayload):
        _check_work_item(p.work_item_id, snap, col)
        _check_refs(p.label_ids or [], 'LABEL', 'payload.label_ids', snap, col)
    elif isinstance(p, AssignPayload):
        _check_work_item(p.work_item_id, snap, col)
        _check_members(p.assignee_ids, 'payload.assignee_ids', snap, col)
    elif isinstance(p, AttachCyclePayload):
        _check_work_item(p.work_item_id, snap, col)
        _check_refs([p.cycle_id], 'CYCLE', 'payload.cycle_id', snap, col)
    # state_id: hiện chưa payload nào mang state_id; snapshot đã hỗ trợ refs('STATE') cho khi cần.

    for i, ev in enumerate(action.evidence_refs):
        if ev.project_id is not None and ev.project_id != snap.project_id:
            col.add(PolicyRuleId.SCOPE_001, 'evidence_other_project', field=f'evidence_refs[{i}].project_id')


# ---------------------------------------------------------------------- API

def validate_proposal(action: ProposedAction | Mapping[str, Any], actor: ActorContext, snapshot: PlaneReadSnapshot,
                      *, now: datetime | None = None, trace_ctx: TraceContext | None = None,
                      store: TraceStore | None = None) -> ValidationResult:
    """Kiểm tra một ProposedAction (hoặc dict thô) trước F06. Trả ValidationResult; không ném lỗi nghiệp vụ.

    - actor: từ server session. snapshot: dữ liệu Plane của project actor (snapshot.project_id == actor.project_id).
    - Phát 1 event f07.validation qua observability (dùng TraceContext đang mở, hoặc trace_ctx;
      nếu không có thì tạo trace mới).
    """
    if snapshot.project_id != actor.project_id:
        raise ValueError('snapshot phải là dữ liệu của project actor (lỗi lập trình, không phải lỗi đề xuất)')
    checked_at = now or datetime.now(timezone.utc)
    col = _Collector()

    parsed = _parse(action, col)
    if parsed is None:
        action_id, revision = _raw_identity(action if isinstance(action, Mapping) else {})
        permission = 'NOT_EVALUATED'
    else:
        action_id, revision = parsed.action_id, parsed.revision
        if not parsed.hash_is_valid():
            col.add(PolicyRuleId.SCHEMA_001, 'hash_mismatch', field='payload_hash')
        access = _check_actor_access(actor, snapshot, col)
        project_ok = parsed.project_id == actor.project_id
        if not project_ok:
            col.add(PolicyRuleId.SCOPE_001, 'project_mismatch', field='project_id')
        # permission_result: ROLE-001 chưa cài → chỉ báo kết quả truy cập/scope.
        if access != 'ACTOR_OK':
            permission = access
        elif not project_ok:
            permission = 'SCOPE_DENIED'
        else:
            permission = 'SCOPE_OK_ROLE_NOT_EVALUATED'
        _check_ids(parsed, snapshot, col)
        if parsed.operation == Operation.CREATE_WORK_ITEM and not parsed.read_complete:
            col.add(PolicyRuleId.READ_001, 'create_read_incomplete', field='read_complete')

    rule_ids = list(dict.fromkeys(e.policy_rule_id for e in col.errors if e.policy_rule_id))
    result = ValidationResult(action_id=action_id, revision=revision, passed=not col.errors,
                              policy_rule_ids=rule_ids, errors=col.errors, checked_at=checked_at)
    _emit_trace(result, actor, permission, trace_ctx, store)
    return result


def _emit_trace(result: ValidationResult, actor: ActorContext, permission: str,
                trace_ctx: TraceContext | None, store: TraceStore | None) -> None:
    ctx = trace_ctx or current_context() or TraceContext.new(project_id=actor.project_id, actor_ref=actor.actor_id)
    emit(EventType.F07_VALIDATION, {
        'action_id': result.action_id,
        'revision': result.revision,
        'passed': result.passed,
        'policy_rule_ids': result.policy_rule_ids,
        'safe_error_code': result.errors[0].code if result.errors else None,
        'permission_result': permission,
    }, ctx=ctx, occurred_at=result.checked_at, store=store)
