"""F07-ROLE-001 — required_role / check_approver / stricter / build_permission_snapshot (§6.2, D23, D27)."""
from datetime import datetime, timezone

import pytest

from f07_helpers import (
    GUEST, HA, KHOA, NOW, OTHER, OWNER_CTX, ROLE, SCOPE, TODAY_VN, YESTERDAY_VN, action, actor, wi,
)
from shared.errors import RULE_ERROR_CODE, PolicyRuleId
from shared.models import (
    Approval,
    ApproverRole,
    AssignPayload,
    AttachCyclePayload,
    CreateWorkItemPayload,
    ErrorCode,
    UpdateWorkItemPayload,
)
from validator.policy import POLICY_VERSION
from validator.rbac import build_permission_snapshot, check_approver, required_role, stricter

M, O, A = ApproverRole.MEMBER, ApproverRole.OWNER, ApproverRole.AUTHORIZED_ROLE


def create(**p):
    return action(CreateWorkItemPayload(title='Sửa lỗi treo giỏ hàng trống', **p))


def update(wid='wi-18', **p):
    return action(UpdateWorkItemPayload(work_item_id=wid, **p))


def assign(wid='wi-18', who=('m-ha',)):
    return action(AssignPayload(work_item_id=wid, assignee_ids=list(who)))


def attach(wid='wi-18'):
    return action(AttachCyclePayload(work_item_id=wid, cycle_id='c-s12'))


# ---------------------------------------------------------------------- required_role

@pytest.mark.parametrize('case,build,requester,current,role,reasons', [
    ('unassigned-low', lambda: create(priority='low'), 'm-ha', None, M, []),
    ('unassigned-no-priority', lambda: create(), 'm-ha', None, M, []),
    ('priority-none', lambda: create(priority='none'), 'm-ha', None, M, []),
    ('self-assign-medium', lambda: create(assignee_ids=['m-ha'], priority='medium'), 'm-ha', None, M, []),
    ('due-today-vn', lambda: create(due_date=TODAY_VN), 'm-ha', None, M, []),
    ('assign-self-existing', lambda: assign('wi-18', ['m-ha']), 'm-ha', wi('wi-18'), M, []),
    ('unassign-own', lambda: assign('wi-16', []), 'm-ha', wi('wi-16', assignees=['m-ha']), M, []),
    ('update-own-low', lambda: update('wi-16', title='Mới'), 'm-ha', wi('wi-16', assignees=['m-ha'], priority='low'),
     M, []),
    # ---- OWNER
    ('assign-other', lambda: create(assignee_ids=['m-khoa']), 'm-ha', None, O, ['assign_other']),
    ('self-assign-unknown-requester', lambda: create(assignee_ids=['m-ha']), None, None, O, ['assign_other']),
    ('priority-high', lambda: create(priority='high'), 'm-ha', None, O, ['priority_high']),
    ('priority-urgent', lambda: update(priority='urgent'), 'm-ha', None, O, ['priority_high']),
    ('create-with-cycle', lambda: create(cycle_id='c-s12'), 'm-ha', None, O, ['cycle']),
    ('attach-cycle', lambda: attach(), 'm-ha', None, O, ['cycle']),
    ('due-yesterday', lambda: create(due_date=YESTERDAY_VN), 'm-ha', None, O, ['due_date_past']),
    ('update-due-past', lambda: update(due_date=YESTERDAY_VN), 'm-ha', None, O, ['due_date_past']),
    ('lower-priority-to-dodge', lambda: update('wi-17', priority='low'), 'm-khoa',
     wi('wi-17', assignees=['m-khoa'], priority='high'), O, ['current_priority_high']),
    ('edit-item-in-cycle', lambda: update('wi-18', title='x'), 'm-ha', wi('wi-18', cycle_id='c-s12'), O,
     ['current_in_cycle']),
    ('edit-others-item', lambda: update('wi-17', title='x'), 'm-ha', wi('wi-17', assignees=['m-khoa']), O,
     ['current_assigned_other']),
    ('many-reasons', lambda: create(assignee_ids=['m-khoa'], priority='urgent', cycle_id='c-s12',
                                    due_date=YESTERDAY_VN), 'm-ha', None, O,
     ['assign_other', 'priority_high', 'cycle', 'due_date_past']),
])
def test_required_role(case, build, requester, current, role, reasons):
    got, why = required_role(build(), requester, NOW, current=current)
    assert (got, why) == (role, reasons), case


def test_past_due_uses_ho_chi_minh_date_not_utc_date():
    # 18:00Z ngày 19/11 = 01:00 ngày 20/11 giờ VN → hạn 19/11 đã là quá khứ dù ngày UTC vẫn là 19/11.
    late_utc = datetime(2026, 11, 19, 18, 0, tzinfo=timezone.utc)
    assert required_role(create(due_date=YESTERDAY_VN), 'm-ha', late_utc) == (O, ['due_date_past'])
    early_utc = datetime(2026, 11, 19, 16, 0, tzinfo=timezone.utc)  # 23:00 ngày 19/11 giờ VN
    assert required_role(create(due_date=YESTERDAY_VN), 'm-ha', early_utc) == (M, [])


def test_required_role_needs_aware_now():
    with pytest.raises(ValueError):
        required_role(create(), 'm-ha', datetime(2026, 11, 20))


# ---------------------------------------------------------------------- stricter

@pytest.mark.parametrize('a,b,expected', [(M, M, M), (M, O, O), (O, M, O), (A, M, A), (M, A, A), (O, A, O), (A, O, A)])
def test_stricter_never_lowers(a, b, expected):
    assert stricter(a, b) == expected


def test_role_after_edit_does_not_decrease():
    before, _ = required_role(create(assignee_ids=['m-khoa']), 'm-ha', NOW)   # OWNER
    after, _ = required_role(create(), 'm-ha', NOW)                           # bản sửa: bỏ assignee → MEMBER
    assert stricter(before, after) == O


# ---------------------------------------------------------------------- check_approver

def _rules(errors):
    return sorted({e.policy_rule_id for e in errors})


@pytest.mark.parametrize('case,build,required,approver,requester,expected', [
    # ---- PASS
    ('owner-assign-other', lambda: create(assignee_ids=['m-khoa']), O, OWNER_CTX, 'm-ha', []),
    ('authorized-role-plane-member', lambda: attach(), O, actor('m-khoa', A, 'member'), 'm-ha', []),
    ('owner-approves-member-level', lambda: create(), M, OWNER_CTX, 'm-ha', []),
    ('member-own-self-assign', lambda: create(assignee_ids=['m-ha']), M, HA, 'm-ha', []),
    ('member-own-unassigned', lambda: create(priority='low'), M, HA, 'm-ha', []),
    ('owner-plane-numeric-admin', lambda: attach(), O, actor('m-hung', O, 20), 'm-ha', []),
    # ---- FAIL
    ('guest-owner-role', lambda: create(), M, actor('m-guest', O, 'guest'), 'm-guest', [ROLE]),
    ('guest-member-own', lambda: create(), M, GUEST, 'm-guest', [ROLE]),
    ('viewer', lambda: create(), M, actor('m-ha', M, 'viewer'), 'm-ha', [ROLE]),
    ('unknown-plane-role', lambda: create(), M, actor('m-ha', M, 'superuser'), 'm-ha', [ROLE]),
    ('member-approves-others-self-assign', lambda: create(assignee_ids=['m-khoa']), M, HA, 'm-khoa', [ROLE]),
    ('member-approves-others-unassigned', lambda: create(), M, HA, 'm-khoa', [ROLE]),
    ('member-requester-unknown', lambda: create(), M, HA, None, [ROLE]),
    ('member-high-priority', lambda: create(priority='high'), M, HA, 'm-ha', [ROLE]),
    ('member-past-due', lambda: create(due_date=YESTERDAY_VN), M, HA, 'm-ha', [ROLE]),
    ('member-cycle', lambda: attach(), O, HA, 'm-ha', [ROLE]),
    ('caller-passes-weaker-role', lambda: create(assignee_ids=['m-khoa']), M, KHOA, 'm-ha', [ROLE]),
    ('member-cannot-meet-owner-required', lambda: create(), O, HA, 'm-ha', [ROLE]),
    ('other-project', lambda: create(), O, actor('m-hung', O, 'admin', project=OTHER), 'm-ha', [SCOPE]),
    ('guest-and-other-project', lambda: create(priority='urgent'), O, actor('m-guest', M, 'guest', project=OTHER),
     'm-guest', [ROLE, SCOPE]),
])
def test_check_approver(case, build, required, approver, requester, expected):
    errs = check_approver(build(), required, approver, NOW, requester_member_id=requester)
    assert _rules(errs) == expected, case
    for e in errs:
        assert e.code == RULE_ERROR_CODE[PolicyRuleId(e.policy_rule_id)]
        assert 'm-' not in e.safe_message and 'proj-' not in e.safe_message


def test_role_error_is_forbidden_and_not_retryable():
    [e] = check_approver(create(priority='high'), M, HA, NOW, requester_member_id='m-ha')
    assert e.code == ErrorCode.FORBIDDEN and not e.retryable and e.details['required'] == 'OWNER'
    assert e.details['reasons'] == ['priority_high']


def test_current_state_makes_member_approval_fail():
    a = update('wi-17', title='Đổi tên')
    assert check_approver(a, M, KHOA, NOW, requester_member_id='m-khoa') == []
    errs = check_approver(a, M, KHOA, NOW, requester_member_id='m-khoa',
                          current=wi('wi-17', assignees=['m-khoa'], priority='urgent'))
    assert _rules(errs) == [ROLE]


# ---------------------------------------------------------------------- PermissionSnapshot

def test_permission_snapshot_allowed_and_usable_in_approval():
    a = create(assignee_ids=['m-khoa'])
    snap = build_permission_snapshot(a, M, OWNER_CTX, NOW, requester_member_id='m-ha')
    assert snap.allowed and snap.required_approval_role == O and snap.policy_version == POLICY_VERSION
    assert snap.actor_id == OWNER_CTX.actor_id and snap.plane_role == 'admin' and 'approve:owner' in snap.permissions
    # actor_id (tài khoản TaskMate) ≠ Plane member ID → snapshot mang Plane member ID cho F08 kiểm tra membership
    assert OWNER_CTX.actor_id != OWNER_CTX.plane_member_id
    assert f'plane_member:{OWNER_CTX.plane_member_id}' in snap.permissions
    Approval(approval_id='apr-1', review_request_id='rr-1', submission_id='sub-1', action_id=a.action_id,
             project_id=a.project_id, operation=a.operation, actor_id=OWNER_CTX.actor_id, decision='APPROVE',
             revision=a.revision, reviewed_payload_hash=a.payload_hash, decided_at=NOW, permission_snapshot=snap)


def test_permission_snapshot_denied_for_guest():
    snap = build_permission_snapshot(create(), M, GUEST, NOW, requester_member_id='m-guest')
    assert not snap.allowed and snap.permissions == ['project:read', 'plane_member:m-guest'] and snap.plane_role == 'guest'
