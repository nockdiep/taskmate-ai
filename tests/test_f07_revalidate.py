"""F07 revalidate_approved_action — APPROVAL/SCHEMA/ROLE/SCOPE/STALE/READ-001 ngay trước F08."""
from datetime import timedelta

import pytest

from f07_helpers import (
    HA, MEMBERS, NOW, OTHER, OWNER_CTX, P, READ, ROLE, SCHEMA, SCOPE, WORK_ITEMS, action, actor, dup, member, page,
    ref, wi,
)
from shared.errors import RULE_ERROR_CODE, PolicyRuleId, default_retryable
from shared.models import (
    Approval,
    ApproverRole,
    AssignPayload,
    AttachCyclePayload,
    CreateWorkItemPayload,
    PermissionSnapshot,
    REVIEW_TTL,
    ReviewRequest,
    UpdateWorkItemPayload,
    ValidationResult,
)
from observability import TraceContext, TraceStore, set_default_store
from validator.context import InMemoryPlaneSnapshot
from validator.fingerprint import compute_work_item_fingerprint
from validator.rbac import build_permission_snapshot
from validator.revalidate import revalidate_approved_action

APPROVAL, STALE = PolicyRuleId.APPROVAL_001.value, PolicyRuleId.STALE_001.value
M, O = ApproverRole.MEMBER, ApproverRole.OWNER
REVIEW_EXP = NOW + timedelta(hours=21)        # review phát hành NOW-3h, TTL 24h
DECIDED = NOW - timedelta(hours=2)
TITLE = 'Sửa lỗi treo giỏ hàng trống'
WI = {w.work_item_id: w for w in WORK_ITEMS}


def snap(*, members=None, work_items=None, cycles=None, labels=None, members_complete=True, wi_complete=True):
    return InMemoryPlaneSnapshot(
        P,
        members=page(MEMBERS if members is None else members, members_complete),
        cycles=page(cycles if cycles is not None else [ref('c-s12', 'CYCLE')]),
        labels=page(labels if labels is not None else [ref('l-backend', 'LABEL')]),
        states=page([ref('s-todo', 'STATE')]),
        work_items=page(WORK_ITEMS if work_items is None else work_items, wi_complete))


def replace_member(mid, **kw):
    return [member(mid, **kw) if m.member_id == mid else m for m in MEMBERS]


def replace_wi(wid, **changes):
    return [w.model_copy(update=changes) if w.work_item_id == wid else w for w in WORK_ITEMS]


def approved(payload, *, target=None, **kw):
    fp = compute_work_item_fingerprint(WI[target]) if target else None
    a = action(payload, fingerprint=fp, **kw) if target else action(payload, **kw)
    return a.model_copy(update={'status': 'APPROVED'})


def approve(a, approver, required, *, requester, decision='APPROVE', expires_at=REVIEW_EXP, **over):
    ps = build_permission_snapshot(a, required, approver, DECIDED, requester_member_id=requester)
    data = dict(approval_id='apr-1', review_request_id='rr-1', submission_id='sub-1', action_id=a.action_id,
                project_id=a.project_id, operation=a.operation, actor_id=approver.actor_id, decision=decision,
                revision=a.revision, reviewed_payload_hash=a.payload_hash, decided_at=DECIDED, expires_at=expires_at,
                permission_snapshot=ps)
    data.update(over)
    return Approval(**data)


# Kịch bản chuẩn (đều PASS với snapshot mặc định)
def create_own():
    return approved(CreateWorkItemPayload(title=TITLE))


def update_own():
    return approved(UpdateWorkItemPayload(work_item_id='wi-16', title='Sửa lỗi đăng nhập (OTP)'), target='wi-16')


def assign_other():
    return approved(AssignPayload(work_item_id='wi-18', assignee_ids=['m-khoa']), target='wi-18')


def attach_cycle():
    return approved(AttachCyclePayload(work_item_id='wi-18', cycle_id='c-s12'), target='wi-18')


def current_review(a, required):
    """ReviewRequest backend đang lưu cho action (trusted state): hash hiện tại = a.payload_hash."""
    return ReviewRequest(review_request_id='rr-1', thread_id='thr-1', action_ids=[a.action_id],
                         payload_hashes={a.action_id: a.payload_hash}, required_roles_by_action={a.action_id: required},
                         review_summary='1 đề xuất', status='PENDING', issued_at=REVIEW_EXP - REVIEW_TTL,
                         expires_at=REVIEW_EXP)


def run(a, ap, *, ctx=HA, required=M, requester='m-ha', snapshot=None, review_expires_at=REVIEW_EXP, now=NOW):
    return revalidate_approved_action(a, ap, ctx, snapshot or snap(), now=now, required_role=required,
                                      review_expires_at=review_expires_at, requester_member_id=requester,
                                      current_review=current_review(a, required))


def member_case(a_fn, **approve_over):
    a = a_fn()
    return a, approve(a, HA, M, requester='m-ha', **approve_over)


def owner_case(a_fn, **approve_over):
    a = a_fn()
    return a, approve(a, OWNER_CTX, O, requester='m-ha', **approve_over)


# (case_id, builder → (action, approval), run kwargs, expected rule ids)
CASES = [
    # ------------------------------------------------------------------ PASS
    ('pass-create-member-own', lambda: member_case(create_own), {}, []),
    ('pass-update-member-own', lambda: member_case(update_own), {}, []),
    ('pass-assign-other-owner', lambda: owner_case(assign_other), {'ctx': OWNER_CTX, 'required': O}, []),
    ('pass-attach-cycle-owner', lambda: owner_case(attach_cycle), {'ctx': OWNER_CTX, 'required': O}, []),
    ('pass-create-duplicate-already-listed',
     lambda: member_case(lambda: approved(CreateWorkItemPayload(title=TITLE), duplicate_candidates=[dup('wi-20')])),
     {'snapshot': snap(work_items=WORK_ITEMS + [wi('wi-20', title=TITLE)])}, []),
    ('pass-evidence-deleted-after-approval',
     lambda: member_case(lambda: approved(CreateWorkItemPayload(title=TITLE), duplicate_candidates=[dup('wi-gone')])),
     {}, []),
    # ------------------------------------------------------------------ APPROVAL-001
    ('approval-reject-decision', lambda: member_case(create_own, decision='REJECT'), {}, [APPROVAL]),
    ('approval-edit-decision', lambda: member_case(create_own, decision='EDIT'), {}, [APPROVAL]),
    ('approval-other-action', lambda: member_case(create_own, action_id='act-other'), {}, [APPROVAL]),
    ('approval-other-revision', lambda: member_case(create_own, revision=2), {}, [APPROVAL]),
    ('approval-other-hash', lambda: member_case(create_own, reviewed_payload_hash='0' * 64), {}, [APPROVAL]),
    ('approval-other-operation', lambda: member_case(create_own, operation='ASSIGN'), {}, [APPROVAL]),
    ('approval-no-expiry', lambda: member_case(create_own, expires_at=None), {}, [APPROVAL]),
    ('approval-expired', lambda: member_case(create_own, expires_at=NOW - timedelta(minutes=1)), {}, [APPROVAL]),
    ('approval-expires-exactly-now', lambda: member_case(create_own, expires_at=NOW), {}, [APPROVAL]),
    ('approval-outlives-review', lambda: member_case(create_own, expires_at=REVIEW_EXP + timedelta(hours=1)), {},
     [APPROVAL]),
    ('approval-consumed', lambda: member_case(create_own, consumed_at=NOW - timedelta(minutes=5)), {}, [APPROVAL]),
    ('approval-invalidated', lambda: member_case(create_own, invalidated_at=NOW - timedelta(minutes=5)), {},
     [APPROVAL]),
    ('approval-actor-not-session', lambda: member_case(create_own),
     {'ctx': actor('m-ha', actor_id='u-someone-else')}, [APPROVAL]),
    ('action-not-approved-status', lambda: (lambda a: (a, approve(a, HA, M, requester='m-ha')))(
        create_own().model_copy(update={'status': 'PENDING_REVIEW'})), {}, [APPROVAL]),
    # ------------------------------------------------------------------ SCHEMA-001
    ('schema-payload-edited-after-approval', lambda: _edited_after_approval(rehash=False), {}, [SCHEMA]),
    ('schema-update-without-fingerprint',
     lambda: member_case(lambda: approved(UpdateWorkItemPayload(work_item_id='wi-16', title='x'), fingerprint=None)),
     {}, [SCHEMA]),
    # ------------------------------------------------------------------ ROLE-001 (quyền HIỆN TẠI)
    ('role-plane-downgraded-in-session', lambda: member_case(create_own), {'ctx': actor('m-ha', M, 'guest')}, [ROLE]),
    ('role-plane-downgraded-in-snapshot', lambda: member_case(create_own),
     {'snapshot': snap(members=replace_member('m-ha', role='guest'))}, [ROLE]),
    ('role-owner-demoted-to-member', lambda: owner_case(assign_other),
     {'ctx': actor('m-hung', M, 'admin'), 'required': O}, [ROLE]),
    ('role-snapshot-weaker-than-required', lambda: owner_case(assign_other, permission_snapshot=PermissionSnapshot(
        actor_id=OWNER_CTX.actor_id, project_id=P, required_approval_role=M, permissions=[], allowed=True,
        checked_at=DECIDED, policy_version='f07-v0.1')), {'ctx': OWNER_CTX, 'required': O}, [ROLE]),
    ('role-snapshot-not-allowed', lambda: owner_case(assign_other, permission_snapshot=PermissionSnapshot(
        actor_id=OWNER_CTX.actor_id, project_id=P, required_approval_role=O, permissions=[], allowed=False,
        checked_at=DECIDED, policy_version='f07-v0.1')), {'ctx': OWNER_CTX, 'required': O}, [ROLE]),
    ('role-required-passed-too-low', lambda: member_case(assign_other), {'required': M}, [ROLE]),
    # ------------------------------------------------------------------ SCOPE-001 (đọc lại member/cycle/label)
    ('scope-assignee-no-longer-eligible', lambda: owner_case(assign_other),
     {'ctx': OWNER_CTX, 'required': O, 'snapshot': snap(members=replace_member('m-khoa', eligible=False))}, [SCOPE]),
    ('scope-assignee-removed', lambda: owner_case(assign_other),
     {'ctx': OWNER_CTX, 'required': O, 'snapshot': snap(members=replace_member('m-khoa', status='removed'))}, [SCOPE]),
    ('scope-cycle-deleted', lambda: owner_case(attach_cycle),
     {'ctx': OWNER_CTX, 'required': O, 'snapshot': snap(cycles=[])}, [SCOPE]),
    ('scope-label-deleted',
     lambda: member_case(lambda: approved(UpdateWorkItemPayload(work_item_id='wi-16', label_ids=['l-backend']),
                                          target='wi-16')), {'snapshot': snap(labels=[])}, [SCOPE]),
    ('scope-approver-left-project', lambda: member_case(create_own),
     {'snapshot': snap(members=replace_member('m-ha', status='removed'))}, [SCOPE]),
    ('scope-target-deleted', lambda: member_case(update_own),
     {'snapshot': snap(work_items=[w for w in WORK_ITEMS if w.work_item_id != 'wi-16'])}, [SCOPE]),
    ('scope-session-other-project', lambda: member_case(create_own),
     {'ctx': actor('m-ha', project=OTHER), 'snapshot': InMemoryPlaneSnapshot(
         OTHER, members=page([member('m-ha', project=OTHER)]), work_items=page([]))}, [SCOPE]),
    # ------------------------------------------------------------------ STALE-001
    ('stale-title-edited-while-waiting', lambda: member_case(update_own),
     {'snapshot': snap(work_items=replace_wi('wi-16', title='Ai đó đã sửa', updated_at=NOW - timedelta(minutes=30)))},
     [STALE]),
    ('stale-state-moved', lambda: member_case(update_own),
     {'snapshot': snap(work_items=replace_wi('wi-16', state_id='s-done'))}, [STALE]),
    ('stale-cycle-attached-meanwhile', lambda: owner_case(assign_other),
     {'ctx': OWNER_CTX, 'required': O, 'snapshot': snap(work_items=replace_wi('wi-18', cycle_id='c-s12'))}, [STALE]),
    ('stale-reassigned-meanwhile', lambda: member_case(update_own),
     {'snapshot': snap(work_items=replace_wi('wi-16', assignee_ids=['m-khoa']))}, [ROLE, STALE]),
    ('stale-duplicate-appeared', lambda: member_case(create_own),
     {'snapshot': snap(work_items=WORK_ITEMS + [wi('wi-21', title='  sửa LỖI treo giỏ hàng   trống ')])}, [STALE]),
    # ------------------------------------------------------------------ READ-001
    ('read-duplicate-search-incomplete', lambda: member_case(create_own), {'snapshot': snap(wi_complete=False)},
     [READ]),
    ('read-target-unknown', lambda: member_case(update_own),
     {'snapshot': snap(work_items=[w for w in WORK_ITEMS if w.work_item_id != 'wi-16'], wi_complete=False)}, [READ]),
    ('read-members-incomplete', lambda: owner_case(assign_other),
     {'ctx': OWNER_CTX, 'required': O, 'snapshot': snap(members=[m for m in MEMBERS if m.member_id != 'm-khoa'],
                                                         members_complete=False)}, [READ]),
]


def _edited_after_approval(*, rehash):
    a = update_own()
    ap = approve(a, HA, M, requester='m-ha')
    edited = a.model_copy(update={'payload': UpdateWorkItemPayload(work_item_id='wi-16', title='Tiêu đề bị tráo')})
    if rehash:
        edited = edited.model_copy(update={'payload_hash': edited.expected_payload_hash()})
    return edited, ap


@pytest.mark.parametrize('case_id,build,kw,expected', CASES, ids=[c[0] for c in CASES])
def test_revalidate_cases(case_id, build, kw, expected):
    a, ap = build()
    res = run(a, ap, **kw)
    assert type(res) is ValidationResult
    assert res.policy_rule_ids == expected, [e.model_dump() for e in res.errors]
    assert res.passed == (not expected)
    for e in res.errors:
        assert e.code == RULE_ERROR_CODE[PolicyRuleId(e.policy_rule_id)] and e.retryable == default_retryable(e.code)
        assert 'm-' not in e.safe_message and 'wi-' not in e.safe_message


def test_every_branch_has_fail_case_and_pass_exists():
    assert {r for c in CASES for r in c[3]} == {APPROVAL, SCHEMA, ROLE, SCOPE, STALE, READ}
    assert sum(1 for c in CASES if not c[3]) >= 4


def test_payload_swapped_with_new_hash_breaks_approval_binding():
    a, ap = _edited_after_approval(rehash=True)
    res = run(a, ap)
    assert APPROVAL in res.policy_rule_ids and STALE not in res.policy_rule_ids


def test_member_lost_eligibility_after_approval_points_to_assignee():
    a, ap = owner_case(assign_other)
    res = run(a, ap, ctx=OWNER_CTX, required=O, snapshot=snap(members=replace_member('m-khoa', eligible=False)))
    assert [(e.policy_rule_id, e.details['field']) for e in res.errors] == [(SCOPE, 'payload.assignee_ids[0]')]


def test_work_item_edited_while_waiting_reports_fingerprint():
    a, ap = member_case(update_own)
    res = run(a, ap, snapshot=snap(work_items=replace_wi('wi-16', description='Bổ sung bước tái hiện')))
    [e] = res.errors
    assert e.policy_rule_id == STALE and e.code.value == 'STALE_STATE' and not e.retryable


def test_many_failures_collected():
    a, ap = owner_case(assign_other, consumed_at=NOW - timedelta(minutes=1), expires_at=None)
    res = run(a, ap, ctx=actor('m-hung', M, 'guest'), required=O,
              snapshot=snap(members=replace_member('m-khoa', eligible=False),
                            work_items=replace_wi('wi-18', title='Đã bị sửa')))
    assert res.policy_rule_ids == sorted([APPROVAL, ROLE, SCOPE, STALE])
    fields = {e.details['field'] for e in res.errors}
    assert {'approval.consumed_at', 'approval.expires_at', 'payload.assignee_ids[0]',
            'before_state_fingerprint'} <= fields


def test_prebuilt_approval_bypassing_validation_is_rejected():
    a = create_own()
    good = approve(a, HA, M, requester='m-ha')
    forged = Approval.model_construct(**{**dict(good), 'actor_id': 'u-attacker'})  # lệch permission_snapshot
    res = run(a, forged)
    assert res.policy_rule_ids == [APPROVAL]


def test_programming_errors_raise():
    a, ap = member_case(create_own)
    with pytest.raises(ValueError):
        run(a, ap, snapshot=InMemoryPlaneSnapshot(OTHER))
    with pytest.raises(ValueError):
        run(a, ap, review_expires_at=REVIEW_EXP.replace(tzinfo=None))
    from validator import ActorContext
    with pytest.raises(TypeError):
        revalidate_approved_action(a, ap, ActorContext(actor_id='m-ha', project_id=P), snap(), now=NOW,
                                   required_role=M, review_expires_at=REVIEW_EXP)


def test_emits_event_only_with_trace_context(tmp_path, monkeypatch):
    monkeypatch.setenv('TASKMATE_PSEUDONYM_SALT', 'test-salt')
    store = TraceStore(tmp_path / 'rv.sqlite3')
    old = set_default_store(store)
    try:
        a, ap = member_case(create_own)
        run(a, ap)
        assert store.count('trace_events') == 0
        revalidate_approved_action(a, ap, HA, snap(), now=NOW, required_role=M, review_expires_at=REVIEW_EXP,
                                   requester_member_id='m-ha', trace_ctx=TraceContext.new(project_id=P))
        assert store.count('trace_events') == 1
    finally:
        set_default_store(old)
        store.close()
