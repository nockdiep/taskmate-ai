"""Regression tests cho GitHub PR #5 (Codex review).

P1 — replay submission cũ (ALREADY_PROCESSED) không được hồi sinh action/approval cũ; revalidate phải đối chiếu
     review.payload_hashes hiện tại (trusted backend state).
P2 — InMemoryPlaneSnapshot.get_work_item: nhiều bản ghi cùng ID/project nhưng khác dữ kiện → UNKNOWN (READ-001).

Deterministic, mock snapshot, không LLM/Plane WRITE.
"""
from __future__ import annotations

import threading
from datetime import timedelta

import pytest

from shared.errors import PolicyRuleId
from shared.models import ActionStatus, Approval, UpdateWorkItemPayload
from tests.f07_helpers import HA, NOW, OWNER_CTX, P, WORK_ITEMS, page, snapshot, wi
from tests.test_f07_approval import REQUESTERS, batch, body, item, run, statuses
from validator.approval import InMemorySubmissionStore, process_review_decisions
from validator.context import InMemoryPlaneSnapshot
from validator.fingerprint import compute_work_item_fingerprint
from validator.proposal import validate_proposal
from validator.revalidate import revalidate_approved_action

APPROVAL, READ, STALE = (PolicyRuleId.APPROVAL_001.value, PolicyRuleId.READ_001.value,
                         PolicyRuleId.STALE_001.value)
LATER = NOW + timedelta(minutes=5)
EDIT_PAYLOAD = {'operation': 'CREATE_WORK_ITEM', 'title': 'Sửa lỗi treo giỏ hàng trống (iOS)', 'priority': 'low'}


# ---------------------------------------------------------------------- caller mô phỏng (F06 backend)

class Backend:
    """Caller áp dụng kết quả theo contract: actions_out thay bản lưu, approvals upsert theo approval_id,
    resume != None → resume Agent (đếm số lần)."""

    def __init__(self):
        self.review, self.actions = batch()
        self.store = InMemorySubmissionStore()
        self.approvals: dict[str, Approval] = {}
        self.resumes: list = []

    def submit(self, raw, who=HA):
        resp, aprs, resume, out = process_review_decisions(
            raw, who, self.review, self.actions, snapshot(), self.store, now=NOW, requesters=REQUESTERS,
            existing_approvals=list(self.approvals.values()))
        self.actions = out
        for a in aprs:
            self.approvals[a.approval_id] = a
        if resume is not None:
            self.resumes.append(resume)
        return resp, aprs, resume, out


def approve_then_edit():
    be = Backend()
    rev1 = be.actions['act-1']
    a_body = body(item(rev1), submission_id='sub-A')
    ra, [apr_a], _, _ = be.submit(a_body)
    assert ra.status == 'ACCEPTED' and be.actions['act-1'].status == ActionStatus.APPROVED
    rb, aprs_b, _, _ = be.submit(body(item(be.actions['act-1'], 'EDIT', edited_payload=EDIT_PAYLOAD),
                                      submission_id='sub-B'))
    assert statuses(rb) == {'act-1': 'EDITED'}
    assert be.approvals[apr_a.approval_id].invalidated_at == NOW
    assert be.actions['act-1'].revision == 2
    return be, rev1, a_body, apr_a


# ---------------------------------------------------------------------- P1: APPROVE → EDIT → retry A

def test_retry_of_old_approve_does_not_resurrect_revision_1_or_old_approval():
    be, rev1, a_body, apr_a = approve_then_edit()
    rev2 = be.actions['act-1']
    resumes_before = len(be.resumes)

    resp, aprs, resume, out = be.submit(a_body)  # cùng submission_id + cùng fingerprint

    assert resp.status == 'ALREADY_PROCESSED' and resp.submission_id == 'sub-A'
    assert statuses(resp) == {'act-1': 'APPROVED'}          # kết quả LỊCH SỬ của submission A
    assert aprs == [] and resume is None                    # không có gì để persist / không resume
    assert be.actions['act-1'] == rev2 and be.actions['act-1'].revision == 2
    assert be.actions['act-1'].status == ActionStatus.PENDING_REVIEW
    assert be.approvals[apr_a.approval_id].invalidated_at == NOW
    assert be.review.payload_hashes['act-1'] == rev2.payload_hash
    assert len(be.resumes) == resumes_before


def test_replay_does_not_overwrite_consumed_or_invalidated_markers_set_after_original():
    be = Backend()
    a_body = body(item(be.actions['act-1']), submission_id='sub-A')
    _, [apr], _, _ = be.submit(a_body)
    be.approvals[apr.approval_id] = apr.model_copy(update={'consumed_at': LATER})  # F08 đã claim sau đó
    _, aprs, _, _ = be.submit(a_body)
    assert aprs == [] and be.approvals[apr.approval_id].consumed_at == LATER


def test_replay_of_resuming_submission_does_not_issue_second_resume():
    be = Backend()
    r, _, res, _ = be.submit(body(*(item(a) for a in be.actions.values()), submission_id='sub-R'), OWNER_CTX)
    assert r.resume_status == 'RESUMED' and res.resume_ready and be.review.status == 'COMPLETED'
    again, aprs, res2, _ = be.submit(body(*(item(a) for a in batch()[1].values()), submission_id='sub-R'),
                                     OWNER_CTX)
    assert again.status == 'ALREADY_PROCESSED' and aprs == [] and res2 is None
    assert len(be.resumes) == 1 and be.review.status == 'COMPLETED'
    # lịch sử vẫn lấy được từ store (approval_id gốc) mà không phát hành lại
    assert be.store.get('sub-R').resume.resume_ready


def test_same_submission_id_with_different_body_is_conflict_and_changes_nothing():
    be, rev1, a_body, apr_a = approve_then_edit()
    snap_before = (dict(be.actions), dict(be.approvals), dict(be.review.payload_hashes))
    resp, aprs, resume, _ = be.submit(body(item(rev1, 'REJECT'), submission_id='sub-A'))
    assert resp.status == 'CONFLICT' and aprs == [] and resume is None
    assert (dict(be.actions), dict(be.approvals), dict(be.review.payload_hashes)) == snap_before


def test_old_revision_cannot_be_reapproved_with_new_submission_after_edit():
    be, rev1, _, _ = approve_then_edit()
    resp, aprs, _, _ = be.submit(body(item(rev1), submission_id='sub-C'))
    assert statuses(resp) == {'act-1': 'FAILED'} and aprs == []
    assert be.actions['act-1'].revision == 2


def test_concurrent_same_submission_loser_returns_nothing_to_persist():
    review, acts = batch()
    store = InMemorySubmissionStore()
    gate = threading.Barrier(2)
    out, lock = [], threading.Lock()

    def worker():
        gate.wait()
        r = process_review_decisions(body(*(item(a) for a in acts.values())), OWNER_CTX, review, acts, snapshot(),
                                     store, now=NOW, requesters=REQUESTERS)
        with lock:
            out.append(r)

    ts = [threading.Thread(target=worker) for _ in range(2)]
    [t.start() for t in ts]
    [t.join(5) for t in ts]
    by_status = {r[0].status: r for r in out}
    assert set(by_status) == {'ACCEPTED', 'ALREADY_PROCESSED'}
    w, l = by_status['ACCEPTED'], by_status['ALREADY_PROCESSED']
    assert len(w[1]) == 3 and w[2].resume_ready
    assert l[1] == [] and l[2] is None and l[3] == acts         # loser: không approval, không resume, không đổi action
    assert {a.approval_id for a in store.get('sub-1').approvals} == {a.approval_id for a in w[1]}


# ---------------------------------------------------------------------- P1: F07 revalidate gắn review hiện tại

def _reval(action, apr, review, **kw):
    return revalidate_approved_action(action, apr, HA, snapshot(), now=LATER,
                                      required_role=review.required_roles_by_action['act-1'],
                                      review_expires_at=review.expires_at, requester_member_id='m-ha',
                                      review_request_id=review.review_request_id, **kw)


def test_stale_revision_1_and_stale_approval_blocked_by_current_review_hash():
    be, rev1, a_body, apr_a = approve_then_edit()
    stale_action = rev1.model_copy(update={'status': ActionStatus.APPROVED})  # caller giữ bản cũ
    res = _reval(stale_action, apr_a, be.review, current_review=be.review)     # apr_a: bản chưa invalidated
    assert not res.passed and APPROVAL in res.policy_rule_ids
    assert any(e.details.get('field') == 'review.payload_hashes' for e in res.errors)


def test_revalidate_without_trusted_review_fails_closed():
    be = Backend()
    _, [apr], _, _ = be.submit(body(item(be.actions['act-1']), submission_id='sub-A'))
    res = _reval(be.actions['act-1'], apr, be.review)
    assert not res.passed and APPROVAL in res.policy_rule_ids
    assert any(e.details.get('field') == 'review' for e in res.errors)


@pytest.mark.parametrize('case', ['other-review', 'cancelled', 'action-not-in-review'])
def test_revalidate_rejects_unverifiable_or_mismatched_review(case):
    be = Backend()
    _, [apr], _, _ = be.submit(body(item(be.actions['act-1']), submission_id='sub-A'))
    d = be.review.model_dump(mode='json')
    if case == 'other-review':
        d['review_request_id'] = 'rr-other'
    elif case == 'cancelled':
        d['status'] = 'CANCELLED'
    else:
        d['action_ids'] = ['act-2', 'act-3']
        d['payload_hashes'].pop('act-1')
        d['required_roles_by_action'].pop('act-1')
    cur = type(be.review).model_validate(d)
    res = _reval(be.actions['act-1'], apr, be.review, current_review=cur)
    assert not res.passed and APPROVAL in res.policy_rule_ids


@pytest.mark.parametrize('as_dict', [False, True])
def test_stored_review_role_cannot_be_loosened_by_caller_parameter(as_dict):
    be = Backend()
    _, [apr], _, _ = be.submit(body(item(be.actions['act-1']), submission_id='sub-A'))
    d = be.review.model_dump(mode='json')
    d['required_roles_by_action']['act-1'] = 'OWNER'          # backend đã nâng vai trò
    cur = type(be.review).model_validate(d)
    act = be.actions['act-1'].model_dump(mode='json') if as_dict else be.actions['act-1']
    res = revalidate_approved_action(act, apr, HA, snapshot(), now=LATER, required_role='MEMBER',
                                     review_expires_at=be.review.expires_at, requester_member_id='m-ha',
                                     current_review=cur)
    assert not res.passed and PolicyRuleId.ROLE_001.value in res.policy_rule_ids


def test_current_revision_2_approval_passes_with_current_review():
    be, *_ = approve_then_edit()
    r, [apr2], _, _ = be.submit(body(item(be.actions['act-1']), submission_id='sub-C'))
    assert statuses(r) == {'act-1': 'APPROVED'} and apr2.revision == 2
    res = _reval(be.actions['act-1'], apr2, be.review, current_review=be.review)
    assert res.passed, res.errors


# ---------------------------------------------------------------------- P2: duplicate WorkItemSummary

OLD = wi('wi-16', assignees=['m-ha'], priority='low', title='Sửa lỗi đăng nhập')
REST = [w for w in WORK_ITEMS if w.work_item_id != 'wi-16']


def _snap(items):
    return InMemoryPlaneSnapshot(P, work_items=page(items))


def changed(base, **change):
    """Bản ghi mới cùng ID, parse lại theo schema (không model_copy để enum priority được validate)."""
    return type(base).model_validate({**base.model_dump(mode='json'), **change})


@pytest.mark.parametrize('change', [
    {'title': 'Sửa lỗi đăng nhập (mới)'},
    {'priority': 'urgent'},
    {'assignee_ids': ['m-khoa']},
    {'title': 'Mới', 'priority': 'high', 'assignee_ids': ['m-khoa']},
    {'cycle_id': 'c-s12'},
    {'updated_at': NOW + timedelta(minutes=1)},
])
@pytest.mark.parametrize('order', ['old-new', 'new-old'])
def test_conflicting_duplicates_are_unknown(change, order):
    new = changed(OLD, **change)
    items = [OLD, new] if order == 'old-new' else [new, OLD]
    look = _snap(items).get_work_item('wi-16')
    assert look.status == 'UNKNOWN' and look.item is None


def test_identical_duplicates_are_found():
    look = _snap([OLD, OLD.model_copy()]).get_work_item('wi-16')
    assert look.status == 'FOUND' and look.item == OLD


def test_duplicates_differing_only_in_id_list_order_are_found():
    a = wi('wi-9', assignees=['m-ha', 'm-khoa'])
    b = a.model_copy(update={'assignee_ids': ['m-khoa', 'm-ha']})
    assert _snap([a, b]).get_work_item('wi-9').status == 'FOUND'


def test_duplicates_in_different_projects_still_unknown():
    other = changed(OLD, project_id='proj-other')
    assert _snap([OLD, other]).get_work_item('wi-16').status == 'UNKNOWN'


@pytest.mark.parametrize('order', ['old-new', 'new-old'])
def test_validate_proposal_fails_closed_on_conflicting_duplicates(order):
    new = changed(OLD, priority='urgent')
    items = ([OLD, new] if order == 'old-new' else [new, OLD]) + REST
    from tests.f07_helpers import action
    a = action(UpdateWorkItemPayload(work_item_id='wi-16', title='Sửa lỗi đăng nhập (OTP)'),
               fingerprint=compute_work_item_fingerprint(OLD))
    r = validate_proposal(a.model_dump(mode='json'), HA, snapshot(work_items=items), now=NOW)
    assert not r.passed and READ in r.policy_rule_ids


@pytest.mark.parametrize('order', ['old-new', 'new-old'])
def test_revalidate_fails_closed_on_conflicting_duplicates(order):
    from tests.test_f07_revalidate import approve, update_own
    a = update_own()
    ap = approve(a, HA, 'MEMBER', requester='m-ha')
    new = changed(OLD, title='Người khác vừa sửa')
    items = ([OLD, new] if order == 'old-new' else [new, OLD]) + REST
    res = revalidate_approved_action(a, ap, HA, snapshot(work_items=items), now=NOW, required_role='MEMBER',
                                     review_expires_at=NOW + timedelta(hours=21), requester_member_id='m-ha')
    assert not res.passed and READ in res.policy_rule_ids and STALE not in res.policy_rule_ids
