"""F07 validate_proposal — phần schema / ID / scope. DETERMINISTIC, không gọi LLM, không ghi Plane.

Thứ tự:
  0. ProposedAction dựng sẵn được xuất JSON rồi parse lại như dict thô (không tin object có sẵn).
  1. Dict thô: kiểm tra UPDATE-001 trên dữ liệu thô (trước khi pydantic gộp thành lỗi "field lạ"),
     bỏ assignee_ids/cycle_id rồi parse. Parse hỏng → SCHEMA-001 và DỪNG.
  2. payload_hash ≠ expected_payload_hash() → SCHEMA-001 (vẫn kiểm tra tiếp).
  3. Scope: actor phải là member ACTIVE của project trong snapshot (không có → SCOPE-001; danh sách
     member chưa đọc đủ → READ-001); project của action vs project của actor (server) → SCOPE-001.
  4. ID: member / cycle / label / work item / evidence (PLANE_WORK_ITEM) / duplicate_candidates trong
     snapshot của project actor.
     Không tìm thấy mà danh sách chưa đầy đủ → READ-001 thay vì SCOPE-001.
  5. CREATE với read_complete=False → READ-001 (CREATE ngầm kết luận "không trùng").
Gom MỌI lỗi; mỗi lần gọi phát đúng 1 event f07.validation.
Ngoại lệ: snapshot/adapter ném exception (trái quy ước ở validator.snapshot) → exception được ném tiếp,
KHÔNG có ValidationResult và KHÔNG có event (fail-closed: người gọi không bao giờ nhận passed=True).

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


def _to_raw(action: Any) -> Any:
    """ProposedAction dựng sẵn KHÔNG được tin: model_construct() hoặc sửa list tại chỗ
    (vd payload.assignee_ids.append) bỏ qua validator của pydantic. Xuất ra JSON rồi parse lại
    như dict thô để mọi bất biến (D12, D17, extra=forbid…) được kiểm tra lại."""
    if not isinstance(action, ProposedAction):
        return action
    try:
        return action.model_dump(mode='json', warnings=False)
    except Exception:  # object hỏng tới mức không serialize được → SCHEMA-001 ở _parse
        return None


def _parse(raw: Any, col: _Collector) -> ProposedAction | None:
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

_CONFLICT = object()  # sentinel: snapshot có ≥2 bản ghi cùng ID nhưng khác dữ liệu quyết định


def _index(items: Any, key: Any, facts: Any) -> dict[str, Any]:
    """ID → bản ghi; bản ghi trùng ID mà khác `facts` (project/status/eligible…) → _CONFLICT.
    Không để thứ tự bản ghi quyết định kết quả (bản đầu hay bản cuối thắng đều có thể false PASS).
    Bản ghi trùng y hệt về dữ kiện (vd hai trang đọc chồng lấn) không phải mâu thuẫn."""
    out: dict[str, Any] = {}
    for x in items:
        k = key(x)
        if k not in out:
            out[k] = x
        elif out[k] is not _CONFLICT and facts(out[k]) != facts(x):
            out[k] = _CONFLICT
    return out


def _member_facts(m: Any) -> tuple:
    return m.project_id, m.status.strip().lower(), m.eligible


def _members_by_id(snap: PlaneReadSnapshot) -> tuple[Any, dict[str, Any]]:
    page = snap.members()
    return page, _index(page.items, lambda m: m.member_id, _member_facts)


def _check_actor_access(actor: ActorContext, snap: PlaneReadSnapshot, col: _Collector) -> str:
    """Actor phải là member ACTIVE của project (File 02 §13: "actor không có access" → SCOPE-001).
    eligible (được nhận việc) KHÔNG phải điều kiện truy cập. Trả trạng thái cho permission_result."""
    page, by_id = _members_by_id(snap)
    m = by_id.get(actor.actor_id)
    if m is _CONFLICT:
        col.add(PolicyRuleId.READ_001, 'read_inconsistent', field='actor', source='members')
        return 'ACTOR_ACCESS_UNKNOWN'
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
    page, by_id = _members_by_id(snap)
    for i, mid in enumerate(ids):
        path = f'{field}[{i}]'
        m = by_id.get(mid)
        if m is _CONFLICT:
            col.add(PolicyRuleId.READ_001, 'read_inconsistent', field=path, source='members')
        elif m is None:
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
    by_id = _index([r for r in page.items if r.kind == kind], lambda r: r.id, lambda r: r.project_id)
    for i, rid in enumerate(ids):
        path = field if len(ids) == 1 and not field.endswith('_ids') else f'{field}[{i}]'
        ref = by_id.get(rid)
        if ref is _CONFLICT:
            col.add(PolicyRuleId.READ_001, 'read_inconsistent', field=path, source=kind.lower() + 's')
        elif ref is None:
            if page.complete:
                col.add(PolicyRuleId.SCOPE_001, 'ref_not_in_project', field=path)
            else:
                col.add(PolicyRuleId.READ_001, 'read_incomplete', field=path, source=kind.lower() + 's')
        elif ref.project_id != snap.project_id:
            col.add(PolicyRuleId.SCOPE_001, 'ref_not_in_project', field=path)


def _check_work_item(wid: str, snap: PlaneReadSnapshot, col: _Collector, *, field: str = 'payload.work_item_id',
                     key: str = 'work_item_not_in_project') -> None:
    look = snap.get_work_item(wid)
    if look.status == 'UNKNOWN':
        col.add(PolicyRuleId.READ_001, 'read_incomplete', field=field, source='work_items')
    elif look.item is not None and look.item.work_item_id != wid:
        # Adapter trả FOUND nhưng là item KHÁC → không xác minh được ID đã hỏi (không tin adapter mù quáng).
        col.add(PolicyRuleId.READ_001, 'read_inconsistent', field=field, source='work_items')
    elif look.status == 'NOT_FOUND' or (look.item is not None and look.item.project_id != snap.project_id):
        col.add(PolicyRuleId.SCOPE_001, key, field=field)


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

    # Hard gate §11.3 "evidence ID invalid sau F07 = 0" + §7.1 "xác minh ID thật": evidence trỏ tới
    # work item Plane phải tồn tại trong project. MEETING_SPAN/GOAL_REFERENCE/SKILL_PROFILE/OTHER chưa có
    # nguồn tra cứu trong snapshot → chỉ kiểm project_id (SKILL_PROFILE thuộc verify_recommendation, TODO).
    for i, ev in enumerate(action.evidence_refs):
        if ev.project_id is not None and ev.project_id != snap.project_id:
            col.add(PolicyRuleId.SCOPE_001, 'evidence_other_project', field=f'evidence_refs[{i}].project_id')
        elif ev.kind == 'PLANE_WORK_ITEM':
            _check_work_item(ev.source_id, snap, col, field=f'evidence_refs[{i}].source_id',
                             key='evidence_not_in_project')
    # Ứng viên trùng hiển thị cho người duyệt cũng là ID Plane: phải có thật trong project (D19).
    for i, dc in enumerate(action.duplicate_candidates):
        _check_work_item(dc.work_item_id, snap, col, field=f'duplicate_candidates[{i}].work_item_id')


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

    raw = _to_raw(action)
    parsed = _parse(raw, col)
    if parsed is None:
        action_id, revision = _raw_identity(raw if isinstance(raw, Mapping) else {})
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

    ctx, trace_foreign = scoped_trace_context(trace_ctx, actor.project_id, actor.actor_id)
    if trace_foreign:
        col.add(PolicyRuleId.SCOPE_001, 'trace_project_mismatch', field='trace_ctx.project_id')
    rule_ids = list(dict.fromkeys(e.policy_rule_id for e in col.errors if e.policy_rule_id))
    result = ValidationResult(action_id=action_id, revision=revision, passed=not col.errors,
                              policy_rule_ids=rule_ids, errors=col.errors, checked_at=checked_at)
    _emit_trace(result, actor, permission, ctx, store)
    return result


def scoped_trace_context(trace_ctx: TraceContext | None, project_id: str,
                         actor_ref: str | None) -> tuple[TraceContext | None, bool]:
    """TraceContext F07 được phép ghi vào: trace_ctx truyền vào, hoặc trace đang mở.

    Trace gắn project KHÁC project của actor (A10) → trả (trace mới gắn project actor, True): F07 phải
    chặn bằng SCOPE-001 và không ghi event vào trace của project khác. Không có trace → (None, False).
    """
    ctx = trace_ctx or current_context()
    if ctx is not None and ctx.project_id is not None and ctx.project_id != project_id:
        return TraceContext.new(project_id=project_id, actor_ref=actor_ref), True
    return ctx, False


def _emit_trace(result: ValidationResult, actor: ActorContext, permission: str,
                trace_ctx: TraceContext | None, store: TraceStore | None) -> None:
    ctx = trace_ctx or TraceContext.new(project_id=actor.project_id, actor_ref=actor.actor_id)
    emit(EventType.F07_VALIDATION, {
        'action_id': result.action_id,
        'revision': result.revision,
        'passed': result.passed,
        'policy_rule_ids': result.policy_rule_ids,
        'safe_error_code': result.errors[0].code if result.errors else None,
        'permission_result': permission,
    }, ctx=ctx, occurred_at=result.checked_at, store=store)
