"""F07 RBAC — vai trò duyệt theo action (đặc tả §6.2, §6.3; D23 "required_role_by_action theo POL-ROLE-001").

Mã rule dùng shared.errors.PolicyRuleId.ROLE_001 ("F07-ROLE-001") — tên "POL-ROLE-001" trong Decision Log là
cùng một rule; repo chốt hệ F07-* (docs/06).

required_role(action, requester_member_id, now) → (role, reasons)
    MEMBER khi TẤT CẢ: tự giao (assignee == người đề xuất) hoặc không giao; priority ∈ {None, none, low, medium};
    không có Cycle (không cycle_id, không ATTACH_CYCLE); due_date không ở quá khứ (Asia/Ho_Chi_Minh, D27).
    Ngược lại OWNER. AUTHORIZED_ROLE được coi tương đương OWNER khi so sánh.
    Tùy chọn current=WorkItemSummary (trạng thái hiện tại trên Plane) cho UPDATE/ASSIGN/ATTACH_CYCLE: work item
    đang high/urgent, đang trong Cycle hoặc đang giao cho người khác → OWNER (không "hạ priority/bỏ Cycle để né
    duyệt", §6.2).

check_approver(action, required, actor_ctx, now) → list[ContractError] (rỗng = được duyệt)
    TaskMate ∩ Plane: Plane role admin/member mới được ghi; guest/viewer/không rõ → ROLE-001.
    Vai trò cần = stricter(required truyền vào, required_role tính lại từ payload) — người gọi không hạ được.
    MEMBER chỉ duyệt việc tự giao/không giao do CHÍNH mình đề xuất (requester_member_id == người duyệt).
"""
from __future__ import annotations

from datetime import datetime
from typing import Iterable

from shared.errors import PolicyRuleId
from shared.models import (
    ApproverRole,
    AssignPayload,
    AttachCyclePayload,
    ContractError,
    CreateWorkItemPayload,
    PermissionSnapshot,
    Priority,
    ProposedAction,
    UpdateWorkItemPayload,
    WorkItemSummary,
    is_due_date_in_past,
)
from validator.context import AuthenticatedActorContext
from validator.policy import POLICY_VERSION, rule_error

MEMBER_PRIORITIES = frozenset({None, Priority.NONE, Priority.LOW, Priority.MEDIUM})
OWNER_LEVEL = frozenset({ApproverRole.OWNER, ApproverRole.AUTHORIZED_ROLE})
_RANK = {ApproverRole.MEMBER: 0, ApproverRole.OWNER: 1, ApproverRole.AUTHORIZED_ROLE: 1}


def _require_aware(now: datetime) -> None:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now phải là datetime có múi giờ')


def stricter(a: ApproverRole, b: ApproverRole) -> ApproverRole:
    """Vai trò chặt hơn; dùng sau EDIT để vai trò yêu cầu không bao giờ giảm.
    OWNER và AUTHORIZED_ROLE cùng mức — giữ giá trị đầu (vai trò đã yêu cầu trước đó)."""
    a, b = ApproverRole(a), ApproverRole(b)
    return a if _RANK[a] >= _RANK[b] else b


def _new_assignees(action: ProposedAction) -> list[str] | None:
    """Danh sách assignee mà action ĐẶT (None = action không đụng tới assignee)."""
    p = action.payload
    if isinstance(p, CreateWorkItemPayload):
        return list(p.assignee_ids or [])
    if isinstance(p, AssignPayload):
        return list(p.assignee_ids)
    return None


def required_role(action: ProposedAction, requester_member_id: str | None, now: datetime, *,
                  current: WorkItemSummary | None = None) -> tuple[ApproverRole, list[str]]:
    """Vai trò tối thiểu để duyệt action + mã lý do (rỗng khi MEMBER đủ). Deterministic, không đọc Plane."""
    _require_aware(now)
    p = action.payload
    reasons: list[str] = []

    assignees = _new_assignees(action)
    if assignees and any(a != requester_member_id for a in assignees):
        reasons.append('assign_other')  # requester không xác định → không chứng minh được "tự giao"

    priority = getattr(p, 'priority', None)
    if priority not in MEMBER_PRIORITIES:
        reasons.append('priority_high')

    if isinstance(p, AttachCyclePayload) or (isinstance(p, CreateWorkItemPayload) and p.cycle_id):
        reasons.append('cycle')

    due = getattr(p, 'due_date', None)
    if due is not None and is_due_date_in_past(due, now=now):
        reasons.append('due_date_past')

    if current is not None and isinstance(p, (UpdateWorkItemPayload, AssignPayload, AttachCyclePayload)):
        if current.priority not in MEMBER_PRIORITIES:
            reasons.append('current_priority_high')
        if current.cycle_id:
            reasons.append('current_in_cycle')
        if any(a != requester_member_id for a in current.assignee_ids):
            reasons.append('current_assigned_other')
        elif not current.assignees_known:
            # WI-01: [] chưa xác minh không chứng minh "không giao cho người khác" → fail closed lên OWNER.
            reasons.append('current_assignees_unknown')

    return (ApproverRole.OWNER if reasons else ApproverRole.MEMBER), reasons


def check_approver(action: ProposedAction, required: ApproverRole, actor_ctx: AuthenticatedActorContext,
                   now: datetime, *, requester_member_id: str | None = None,
                   current: WorkItemSummary | None = None) -> list[ContractError]:
    """Kiểm tra người duyệt (actor_ctx từ server session) có đủ quyền duyệt action. Rỗng = hợp lệ.

    requester_member_id: Plane member ID của người ĐỀ XUẤT action (backend lưu khi tạo proposal).
    Thiếu → không chứng minh được "việc của chính mình" → MEMBER không được duyệt (fail-closed)."""
    _require_aware(now)
    errors: list[ContractError] = []
    if action.project_id != actor_ctx.project_id:
        errors.append(rule_error(PolicyRuleId.SCOPE_001, 'project_mismatch', field='project_id'))

    if actor_ctx.plane_role == 'unknown':
        errors.append(rule_error(PolicyRuleId.ROLE_001, 'role_unknown', field='plane_role'))
    elif not actor_ctx.plane_can_write:
        errors.append(rule_error(PolicyRuleId.ROLE_001, 'role_plane_forbidden', field='plane_role'))

    recomputed, reasons = required_role(action, requester_member_id, now, current=current)
    effective = stricter(ApproverRole(required), recomputed)
    role = actor_ctx.taskmate_role

    if effective in OWNER_LEVEL:
        if role not in OWNER_LEVEL:
            errors.append(rule_error(PolicyRuleId.ROLE_001, 'role_insufficient', field='taskmate_role',
                                     required=effective.value, reasons=sorted(reasons) or ['required_by_caller']))
    elif role == ApproverRole.MEMBER:
        me = actor_ctx.plane_member_id
        own_request = requester_member_id is not None and requester_member_id == me
        own_assignee = all(a == me for a in (_new_assignees(action) or []))
        if not (own_request and own_assignee):
            errors.append(rule_error(PolicyRuleId.ROLE_001, 'role_member_not_own', field='taskmate_role'))
    elif role not in OWNER_LEVEL:  # phòng enum mở rộng sau này
        errors.append(rule_error(PolicyRuleId.ROLE_001, 'role_unknown', field='taskmate_role'))
    return errors


def _permissions(actor_ctx: AuthenticatedActorContext) -> list[str]:
    # plane_member:<id> — Approval.actor_id là ID tài khoản TaskMate; F08 cần Plane member ID của người duyệt để
    # kiểm tra membership trước WRITE (cùng quy ước agent/hitl.py; không đổi schema PermissionSnapshot).
    perms = ['project:read', f'plane_member:{actor_ctx.plane_member_id}']
    if actor_ctx.plane_can_write:
        perms.append('plane:write')
        perms.append('approve:member_self')
        if actor_ctx.taskmate_role in OWNER_LEVEL:
            perms.append('approve:owner')
    return perms


def build_permission_snapshot(action: ProposedAction, required: ApproverRole, actor_ctx: AuthenticatedActorContext,
                              now: datetime, *, requester_member_id: str | None = None,
                              current: WorkItemSummary | None = None,
                              errors: Iterable[ContractError] | None = None) -> PermissionSnapshot:
    """PermissionSnapshot cho Approval: chụp quyền tại thời điểm duyệt (actor/project từ server session).

    errors: kết quả check_approver đã có (tránh tính hai lần); None → tự gọi check_approver."""
    errs = list(errors) if errors is not None else check_approver(
        action, required, actor_ctx, now, requester_member_id=requester_member_id, current=current)
    recomputed, _ = required_role(action, requester_member_id, now, current=current)
    return PermissionSnapshot(actor_id=actor_ctx.actor_id, project_id=actor_ctx.project_id,
                              taskmate_role=actor_ctx.taskmate_role.value, plane_role=actor_ctx.plane_role,
                              required_approval_role=stricter(ApproverRole(required), recomputed),
                              permissions=_permissions(actor_ctx), allowed=not errs, checked_at=now,
                              policy_version=POLICY_VERSION)


__all__ = ['required_role', 'check_approver', 'stricter', 'build_permission_snapshot', 'MEMBER_PRIORITIES',
           'OWNER_LEVEL']
