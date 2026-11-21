"""validator.approval.process_review_decisions — F06 ↔ F07 approval contract (§6.1–6.3, D20, D23, D25)."""
from datetime import timedelta

import pytest
from pydantic import ValidationError

from f07_helpers import HA, KHOA, NOW, OTHER, OWNER_CTX, P, ROLE, SCHEMA, SCOPE, action, actor, snapshot
from shared.errors import PolicyRuleId
from shared.models import (
    ActionStatus,
    ApproverRole,
    AssignPayload,
    AttachCyclePayload,
    CreateWorkItemPayload,
    ErrorCode,
    REVIEW_TTL,
    ReviewDecisionResponse,
    ReviewRequest,
    UpdateWorkItemPayload,
)
from validator.approval import (
    InMemorySubmissionStore,
    ResumePayload,
    SubmissionStore,
    process_review_decisions,
    request_fingerprint,
)
from validator.context import InMemoryPlaneSnapshot
from validator.rbac import required_role

APPROVAL = PolicyRuleId.APPROVAL_001.value
M, O = ApproverRole.MEMBER, ApproverRole.OWNER
ISSUED = NOW - timedelta(hours=1)
REQUESTERS = {'act-1': 'm-ha', 'act-2': 'm-ha', 'act-3': 'm-ha'}


def pending(payload, action_id):
    return action(payload, action_id=action_id).model_copy(update={'status': ActionStatus.PENDING_REVIEW})


def batch():
    """Lô 3 action do m-ha đề xuất: act-1 tự làm (MEMBER), act-2 giao người khác (OWNER), act-3 priority high (OWNER)."""
    acts = {
        'act-1': pending(CreateWorkItemPayload(title='Sửa lỗi treo giỏ hàng trống', priority='low'), 'act-1'),
        'act-2': pending(AssignPayload(work_item_id='wi-18', assignee_ids=['m-khoa']), 'act-2'),
        'act-3': pending(CreateWorkItemPayload(title='Tối ưu truy vấn đơn hàng', priority='high'), 'act-3'),
    }
    roles = {aid: required_role(a, REQUESTERS[aid], NOW)[0] for aid, a in acts.items()}
    assert roles == {'act-1': M, 'act-2': O, 'act-3': O}
    review = ReviewRequest(review_request_id='rr-1', thread_id='thr-1', action_ids=list(acts),
                           payload_hashes={k: a.payload_hash for k, a in acts.items()}, required_roles_by_action=roles,
                           review_summary='Lô 3 đề xuất', status='PENDING', issued_at=ISSUED,
                           expires_at=ISSUED + REVIEW_TTL)
    return review, acts


def item(a, decision='APPROVE', **kw):
    d = {'action_id': a.action_id, 'decision': decision, 'revision': a.revision, 'reviewed_payload_hash': a.payload_hash}
    d.update(kw)
    return d


def body(*items, submission_id='sub-1', **extra):
    return {'review_request_id': 'rr-1', 'submission_id': submission_id, 'decisions': list(items), **extra}


def run(raw, who, review, acts, store=None, *, now=NOW, snap=None, **kw):
    return process_review_decisions(raw, who, review, acts, snap or snapshot(), store or InMemorySubmissionStore(),
                                    now=now, requesters=REQUESTERS, **kw)


def statuses(resp):
    return {r.action_id: r.decision_status for r in resp.action_results}


# ---------------------------------------------------------------------- 1. body / actor từ session

@pytest.mark.parametrize('extra,field', [({'actor_id': 'u-m-hung'}, 'actor_id'), ({'approved': True}, 'approved'),
                                         ({'user_id': 'u-m-hung'}, 'user_id'), ({'role': 'OWNER'}, 'role')])
def test_body_with_client_identity_fields_is_rejected(extra, field):
    review, acts = batch()
    resp, aprs, resume, out = run(body(item(acts['act-1']), **extra), HA, review, acts)
    assert resp.status == 'REJECTED' and aprs == [] and resume is None and out == acts
    [e] = resp.errors
    assert e.policy_rule_id == SCHEMA and e.code == ErrorCode.VALIDATION_FAILED and field in e.details['fields']


def test_approved_flag_inside_decision_item_is_rejected():
    review, acts = batch()
    resp, aprs, _, _ = run(body(item(acts['act-1'], approved=True, actor_id='u-m-hung')), HA, review, acts)
    assert resp.status == 'REJECTED' and not aprs
    assert {'decisions.0.approved', 'decisions.0.actor_id'} <= set(resp.errors[0].details['fields'])


def test_forged_actor_cannot_change_approval_actor():
    review, acts = batch()
    forged, _, _, _ = run(body(item(acts['act-2']), actor_id=OWNER_CTX.actor_id), HA, review, acts)
    assert forged.status == 'REJECTED'
    resp, [apr], _, out = run(body(item(acts['act-1'])), HA, review, acts)
    assert resp.status == 'ACCEPTED' and apr.actor_id == HA.actor_id == apr.permission_snapshot.actor_id
    assert out['act-1'].status == ActionStatus.APPROVED and apr.expires_at == review.expires_at


# ---------------------------------------------------------------------- 2. idempotency

def test_same_submission_is_already_processed():
    review, acts = batch()
    store = InMemorySubmissionStore()
    assert isinstance(store, SubmissionStore)
    r1, a1, res1, out1 = run(body(item(acts['act-1'])), HA, review, acts, store)
    # gửi lại: submitted_at khác không ảnh hưởng fingerprint
    r2, a2, res2, out2 = run(body(item(acts['act-1']), submitted_at=NOW.isoformat()), HA, review, out1, store)
    assert r1.status == 'ACCEPTED' and r2.status == 'ALREADY_PROCESSED'
    assert r2.submission_id == r1.submission_id and r2.action_results == r1.action_results
    # replay = kết quả lịch sử: không trả approval/resume để persist lại, actions giữ bản caller truyền (PR #5 P1)
    assert a2 == [] and res2 is None and out2 == out1
    assert [a.approval_id for a in store.get('sub-1').approvals] == [a.approval_id for a in a1]
    assert out2['act-1'].status == ActionStatus.APPROVED


@pytest.mark.parametrize('second', ['other-decision', 'other-actor', 'other-project'])
def test_same_submission_different_content_or_actor_is_conflict(second):
    review, acts = batch()
    store = InMemorySubmissionStore()
    run(body(item(acts['act-1'])), HA, review, acts, store)
    raw, who, snap = body(item(acts['act-1'])), HA, snapshot()
    if second == 'other-decision':
        raw = body(item(acts['act-1'], decision='REJECT'))
    elif second == 'other-actor':
        who = OWNER_CTX
    else:
        who = actor('m-ha', project=OTHER)
        snap = InMemoryPlaneSnapshot(OTHER)
    resp, aprs, resume, out = run(raw, who, review, acts, store, snap=snap)
    assert resp.status == 'CONFLICT' and aprs == [] and resume is None and out == acts
    assert resp.errors[0].policy_rule_id == APPROVAL


def test_fingerprint_ignores_order_submission_id_and_time():
    from shared.models import ReviewDecisionInput
    review, acts = batch()
    a = ReviewDecisionInput.model_validate(body(item(acts['act-1']), item(acts['act-3'], decision='REJECT')))
    b = ReviewDecisionInput.model_validate(body(item(acts['act-3'], decision='REJECT'), item(acts['act-1']),
                                                submission_id='sub-9', submitted_at=NOW.isoformat()))
    assert request_fingerprint(a) == request_fingerprint(b)


# ---------------------------------------------------------------------- 3. review

def test_expired_review_blocks_everything():
    review, acts = batch()
    resp, aprs, resume, out = run(body(item(acts['act-1'])), HA, review, acts, now=review.expires_at)
    assert (resp.status, resp.resume_status, aprs, resume) == ('REJECTED', 'BLOCKED', [], None)
    assert out['act-1'].status == ActionStatus.PENDING_REVIEW
    assert resp.action_results[0].safe_error_code == ErrorCode.APPROVAL_INVALID


def test_review_of_other_project_is_rejected():
    review, acts = batch()
    other = actor('m-hung', O, 'admin', project=OTHER)
    resp, aprs, _, _ = run(body(item(acts['act-2'])), other, review, acts,
                           snap=InMemoryPlaneSnapshot(OTHER, members=snapshot().list_members()))
    assert resp.status == 'REJECTED' and not aprs and SCOPE in {e.policy_rule_id for e in resp.errors}


def test_review_not_pending_and_wrong_review_id():
    review, acts = batch()
    review.status = 'CANCELLED'
    resp, _, _, _ = run(body(item(acts['act-1'])), HA, review, acts)
    assert resp.status == 'REJECTED' and resp.resume_status == 'BLOCKED'
    review2, acts2 = batch()
    resp2, _, _, _ = run({**body(item(acts2['act-1'])), 'review_request_id': 'rr-x'}, HA, review2, acts2)
    assert resp2.status == 'REJECTED' and resp2.errors[0].details['field'] == 'review_request_id'


def test_action_outside_review_is_rejected_individually():
    review, acts = batch()
    stranger = pending(CreateWorkItemPayload(title='Khác'), 'act-x')
    resp, aprs, _, _ = run(body(item(stranger), item(acts['act-1'])), HA, review, {**acts, 'act-x': stranger})
    assert statuses(resp) == {'act-x': 'FAILED', 'act-1': 'APPROVED'} and len(aprs) == 1


# ---------------------------------------------------------------------- 4. từng action độc lập

def test_member_can_only_approve_own_item_in_batch_of_three():
    review, acts = batch()
    resp, aprs, resume, out = run(body(*(item(a) for a in acts.values())), HA, review, acts)
    assert statuses(resp) == {'act-1': 'APPROVED', 'act-2': 'FAILED', 'act-3': 'FAILED'}
    assert [r.safe_error_code for r in resp.action_results] == [None, ErrorCode.FORBIDDEN, ErrorCode.FORBIDDEN]
    assert {e.details['action_id'] for e in resp.errors if e.policy_rule_id == ROLE} == {'act-2', 'act-3'}
    assert [a.action_id for a in aprs] == ['act-1'] and resp.status == 'ACCEPTED'
    assert not resume.resume_ready and resp.resume_status == 'WAITING'
    assert out['act-2'].status == ActionStatus.PENDING_REVIEW


def test_resume_ready_after_owner_finishes_batch():
    review, acts = batch()
    store = InMemorySubmissionStore()
    _, _, r1, out = run(body(item(acts['act-1'])), HA, review, acts, store)
    assert not r1.resume_ready
    resp, aprs, r2, out = run(body(item(out['act-2']), item(out['act-3'], decision='REJECT'), submission_id='sub-2'),
                              OWNER_CTX, review, out, store)
    assert r2.resume_ready and resp.resume_status == 'RESUMED' and review.status == 'COMPLETED'
    assert {(d.action_id, d.decision.value, d.approval_id is not None) for d in r2.decisions} == {
        ('act-1', 'APPROVE', False), ('act-2', 'APPROVE', True), ('act-3', 'REJECT', True)}
    rej = next(a for a in aprs if a.action_id == 'act-3')
    assert rej.decision == 'REJECT' and rej.expires_at is None and out['act-3'].status == ActionStatus.REJECTED


def test_member_cannot_reject_owner_level_item():
    review, acts = batch()
    resp, aprs, _, _ = run(body(item(acts['act-2'], decision='REJECT')), HA, review, acts)
    assert statuses(resp) == {'act-2': 'FAILED'} and not aprs and resp.status == 'REJECTED'


def test_guest_cannot_approve():
    review, acts = batch()
    resp, aprs, _, _ = run(body(item(acts['act-1'])), actor('m-ha', M, 'guest'), review, acts)
    assert statuses(resp) == {'act-1': 'FAILED'} and not aprs


@pytest.mark.parametrize('change', [{'revision': 2}, {'reviewed_payload_hash': '0' * 64}])
def test_wrong_revision_or_hash_rejected(change):
    review, acts = batch()
    resp, aprs, _, _ = run(body(item(acts['act-1'], **change)), HA, review, acts)
    assert statuses(resp) == {'act-1': 'FAILED'} and resp.errors[0].policy_rule_id == APPROVAL and not aprs


def test_already_decided_action_cannot_be_decided_again():
    review, acts = batch()
    store = InMemorySubmissionStore()
    _, _, _, out = run(body(item(acts['act-1'])), HA, review, acts, store)
    resp, aprs, _, _ = run(body(item(out['act-1'], decision='REJECT'), submission_id='sub-2'), HA, review, out, store)
    assert statuses(resp) == {'act-1': 'FAILED'} and not aprs


# ---------------------------------------------------------------------- 5. EDIT

def edit_act1(review, acts, store, *, title='Sửa lỗi treo giỏ hàng trống (iOS)', who=HA, sid='sub-e',
              priority='low', existing_approvals=()):
    payload = {'operation': 'CREATE_WORK_ITEM', 'title': title, 'priority': priority}
    return run(body(item(acts['act-1'], decision='EDIT', edited_payload=payload), submission_id=sid), who, review,
               acts, store, existing_approvals=existing_approvals)


def test_edit_creates_new_revision_and_old_hash_is_rejected():
    review, acts = batch()
    store = InMemorySubmissionStore()
    old = acts['act-1']
    resp, [apr], resume, out = edit_act1(review, acts, store)
    new = out['act-1']
    assert statuses(resp) == {'act-1': 'EDITED'}
    assert (apr.decision, apr.revision, apr.reviewed_payload_hash) == ('EDIT', 1, old.payload_hash)
    assert new.revision == 2 and new.hash_is_valid() and new.payload_hash != old.payload_hash
    assert new.status == ActionStatus.PENDING_REVIEW and review.payload_hashes['act-1'] == new.payload_hash
    assert not resume.resume_ready
    # bản cũ (revision 1 / hash cũ) không duyệt được nữa
    stale, aprs, _, _ = run(body(item(old), submission_id='sub-old'), HA, review, out, store)
    assert statuses(stale) == {'act-1': 'FAILED'} and not aprs
    fields = {e.details['field'] for e in stale.errors}
    assert {'revision', 'reviewed_payload_hash'} <= fields
    ok, [a2], _, _ = run(body(item(new), submission_id='sub-new'), HA, review, out, store)
    assert statuses(ok) == {'act-1': 'APPROVED'} and a2.revision == 2 and a2.reviewed_payload_hash == new.payload_hash


def test_edit_never_lowers_required_role():
    review, acts = batch()
    # Owner sửa act-3 từ high → low: vai trò vẫn OWNER (không hạ priority để né duyệt)
    payload = {'operation': 'CREATE_WORK_ITEM', 'title': 'Tối ưu truy vấn đơn hàng', 'priority': 'low'}
    resp, _, _, out = run(body(item(acts['act-3'], decision='EDIT', edited_payload=payload)), OWNER_CTX, review, acts)
    assert statuses(resp) == {'act-3': 'EDITED'} and review.required_roles_by_action['act-3'] == O
    # member vẫn không duyệt được bản đã hạ priority
    m, aprs, _, _ = run(body(item(out['act-3']), submission_id='sub-m'), HA, review, out)
    assert statuses(m) == {'act-3': 'FAILED'} and not aprs


def test_edit_raises_role_when_new_payload_needs_owner():
    review, acts = batch()
    resp, _, _, out = edit_act1(review, acts, InMemorySubmissionStore(), priority='urgent')
    assert statuses(resp) == {'act-1': 'EDITED'} and review.required_roles_by_action['act-1'] == O


def test_edit_invalidates_unused_approval_of_approved_action():
    review, acts = batch()
    store = InMemorySubmissionStore()
    _, [apr], _, out = run(body(item(acts['act-1'])), HA, review, acts, store)
    other = apr.model_copy(update={'approval_id': 'apr-other-action', 'action_id': 'act-3'})
    resp, aprs, _, out2 = edit_act1(review, out, store, existing_approvals=[apr, other])
    assert statuses(resp) == {'act-1': 'EDITED'}
    inv = [a for a in aprs if a.approval_id == apr.approval_id]
    assert len(inv) == 1 and inv[0].invalidated_at == NOW
    assert all(a.approval_id != 'apr-other-action' for a in aprs)  # approval của action khác không bị đụng tới
    assert out2['act-1'].status == ActionStatus.PENDING_REVIEW


def test_edit_blocked_when_approval_of_this_revision_already_consumed():
    """WI-15 review: approval của revision hiện tại đã consumed (F08 đã claim/ghi) mà status caller truyền vẫn là
    APPROVED (dữ liệu cũ) → không cho EDIT tạo revision mới của việc đã thực thi (có thể dẫn tới ghi lần hai)."""
    review, acts = batch()
    store = InMemorySubmissionStore()
    _, [apr], _, out = run(body(item(acts['act-1'])), HA, review, acts, store)
    used = apr.model_copy(update={'consumed_at': NOW})
    resp, aprs, _, out2 = edit_act1(review, out, store, existing_approvals=[used])
    assert statuses(resp) == {'act-1': 'FAILED'} and aprs == []
    assert {e.details['field'] for e in resp.errors} == {'existing_approvals'}
    assert out2['act-1'].revision == 1 and review.payload_hashes['act-1'] == acts['act-1'].payload_hash


@pytest.mark.parametrize('case,payload,rule', [
    ('no-change', {'operation': 'CREATE_WORK_ITEM', 'title': 'Sửa lỗi treo giỏ hàng trống', 'priority': 'low'},
     SCHEMA),
    ('operation-changed', {'operation': 'ASSIGN', 'work_item_id': 'wi-18', 'assignee_ids': ['m-ha']}, SCHEMA),
    ('invalid-label', {'operation': 'CREATE_WORK_ITEM', 'title': 'x', 'label_ids': ['l-foreign']}, SCOPE),
    ('invalid-assignee', {'operation': 'CREATE_WORK_ITEM', 'title': 'x', 'assignee_ids': ['m-off']}, SCOPE),
])
def test_invalid_edit_keeps_old_version(case, payload, rule):
    review, acts = batch()
    before = dict(review.payload_hashes)
    resp, aprs, _, out = run(body(item(acts['act-1'], decision='EDIT', edited_payload=payload)), OWNER_CTX, review,
                             acts)
    assert statuses(resp) == {'act-1': 'FAILED'} and not aprs, case
    assert rule in {e.policy_rule_id for e in resp.errors}
    assert out['act-1'] == acts['act-1'] and review.payload_hashes == before


# ---------------------------------------------------------------------- 6. ResumePayload / response

def test_resume_payload_forbids_extra_fields_and_response_is_file02_shape():
    with pytest.raises(ValidationError):
        ResumePayload(review_request_id='rr-1', thread_id='thr-1', decisions=[], resume_ready=False, actor_id='x')
    review, acts = batch()
    resp, _, _, _ = run(body(item(acts['act-1'])), HA, review, acts)
    plain = resp.as_response()
    assert type(plain) is ReviewDecisionResponse and plain.status == 'ACCEPTED'


def test_errors_never_leak_ids_in_safe_message():
    review, acts = batch()
    resp, _, _, _ = run(body(*(item(a) for a in acts.values())), KHOA, review, acts)
    assert resp.errors
    for e in resp.errors:
        assert 'm-' not in e.safe_message and 'act-' not in e.safe_message and P not in e.safe_message

@pytest.mark.parametrize('payload', [
    UpdateWorkItemPayload(work_item_id='wi-18', description='Mô tả mới'),
    AssignPayload(work_item_id='wi-18', assignee_ids=['m-khoa']),
    AttachCyclePayload(work_item_id='wi-18', cycle_id='c-s12'),
])
def test_edit_rejects_switch_to_another_existing_target(payload):
    review, acts = batch()
    original = pending(payload, 'act-2')
    acts['act-2'] = original
    review.payload_hashes['act-2'] = original.payload_hash
    before = review.model_dump()
    edited = payload.model_copy(update={'work_item_id': 'wi-16'})
    resp, approvals, resume, out = run(body(item(original, 'EDIT', edited_payload=edited)),
                                       OWNER_CTX, review, acts)
    assert statuses(resp)['act-2'] == 'FAILED'
    assert [(e.policy_rule_id, e.details['field']) for e in resp.errors] == [(SCHEMA, 'edited_payload.work_item_id')]
    assert not approvals and resume is None
    assert review.model_dump() == before and out['act-2'] == original
