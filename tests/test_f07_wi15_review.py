"""Regression tests cho các lỗi tìm thấy khi review WI-15 (F07 verifier + RBAC + approval contract).

Deterministic, mock snapshot, không LLM/Plane. Mỗi test tái hiện đúng đường bypass trước khi sửa.
"""
from __future__ import annotations

import warnings
from datetime import timedelta

import pytest

from shared.errors import PolicyRuleId
from shared.models import ActionStatus, CreateWorkItemPayload
from tests.f07_helpers import HA, NOW, OWNER_CTX, action, snapshot
from tests.test_f07_approval import batch, body, item, run, statuses
from validator.approval import InMemorySubmissionStore
from validator.proposal import validate_proposal
from validator.revalidate import revalidate_approved_action

SCHEMA, APPROVAL = PolicyRuleId.SCHEMA_001.value, PolicyRuleId.APPROVAL_001.value


# ---------------------------------------------------------------------- P1: status tự khai ở validate_proposal

@pytest.mark.parametrize('status', ['APPROVED', 'EXECUTING', 'SUCCESS', 'REJECTED', 'INVALIDATED'])
def test_validate_proposal_rejects_client_claimed_post_review_status(status):
    a = action(CreateWorkItemPayload(title='Việc mới hoàn toàn')).model_dump(mode='json')
    a['status'] = status  # vd LLM/client khai "đã duyệt" để vượt review
    r = validate_proposal(a, HA, snapshot(), now=NOW)
    assert not r.passed and SCHEMA in r.policy_rule_ids
    assert any(e.details and e.details.get('field') == 'status' for e in r.errors)


@pytest.mark.parametrize('status', ['DRAFT', 'VALIDATED', 'PENDING_REVIEW'])
def test_validate_proposal_still_accepts_pre_review_status(status):
    a = action(CreateWorkItemPayload(title='Việc mới hoàn toàn')).model_dump(mode='json')
    a['status'] = status
    assert validate_proposal(a, HA, snapshot(), now=NOW).passed


# ---------------------------------------------------------------------- P2: race cùng submission_id

class RaceStore(InMemorySubmissionStore):
    """Mô phỏng hai request song song: lần get() đầu không thấy bản ghi (request kia chưa commit), sau đó request kia
    commit trước nên put() của request này trả False (UNIQUE)."""

    def __init__(self, winner):
        super().__init__()
        self._winner = winner
        self._hidden_once = True

    def get(self, submission_id):
        if self._hidden_once:
            self._hidden_once = False
            return None
        return super().get(submission_id)

    def put(self, record):
        if self._winner is not None:
            self._data[self._winner.submission_id] = self._winner
            self._winner = None
        return super().put(record)


def _winner_record():
    review, acts = batch()
    store = InMemorySubmissionStore()
    run(body(item(acts['act-1'])), HA, review, acts, store)
    return store.get('sub-1')


def test_concurrent_same_submission_returns_stored_result_not_second_approval():
    winner = _winner_record()
    review, acts = batch()
    resp, aprs, resume, out = run(body(item(acts['act-1'])), HA, review, acts, RaceStore(winner))
    assert resp.status == 'ALREADY_PROCESSED'
    assert aprs == [] and resume is None and out == acts  # không sinh approval mới, không trả state cũ (PR #5 P1)


def test_concurrent_submission_with_different_content_is_conflict_and_review_untouched():
    winner = _winner_record()
    review, acts = batch()
    before = (dict(review.payload_hashes), dict(review.required_roles_by_action), review.status)
    payload = {'operation': 'CREATE_WORK_ITEM', 'title': 'Sửa lỗi treo giỏ hàng trống (iOS)', 'priority': 'low'}
    resp, aprs, resume, out = run(body(item(acts['act-1'], decision='EDIT', edited_payload=payload)), HA, review, acts,
                                  RaceStore(winner))
    assert resp.status == 'CONFLICT' and aprs == [] and resume is None
    assert (dict(review.payload_hashes), dict(review.required_roles_by_action), review.status) == before
    assert out['act-1'].revision == 1


# ---------------------------------------------------------------------- P3: status caller truyền bị cũ

def test_rejected_action_cannot_be_approved_even_if_caller_passes_stale_status():
    review, acts = batch()
    resp, aprs, _, _ = run(body(item(acts['act-1'], 'REJECT')), HA, review, acts)
    assert statuses(resp) == {'act-1': 'REJECTED'}
    # caller quên lưu status mới → vẫn truyền PENDING_REVIEW, nhưng có Approval REJECT đã lưu
    again, aprs2, resume, _ = run(body(item(acts['act-1'], 'APPROVE'), submission_id='sub-2'), HA, review, acts,
                                  existing_approvals=aprs)
    assert statuses(again) == {'act-1': 'FAILED'} and aprs2 == [] and resume is None
    assert {(e.policy_rule_id, e.details['field']) for e in again.errors} == {(APPROVAL, 'existing_approvals')}


def test_rejected_action_cannot_be_revived_by_edit_with_stale_status():
    review, acts = batch()
    _, aprs, _, _ = run(body(item(acts['act-1'], 'REJECT')), HA, review, acts)
    payload = {'operation': 'CREATE_WORK_ITEM', 'title': 'Hồi sinh', 'priority': 'low'}
    resp, aprs2, _, _ = run(body(item(acts['act-1'], decision='EDIT', edited_payload=payload), submission_id='sub-2'),
                            HA, review, acts, existing_approvals=aprs)
    assert statuses(resp) == {'act-1': 'FAILED'} and aprs2 == []


def test_duplicate_approve_with_new_submission_and_stale_status_creates_no_second_approval():
    review, acts = batch()
    _, aprs, _, _ = run(body(item(acts['act-1'])), HA, review, acts)
    again, aprs2, _, _ = run(body(item(acts['act-1']), submission_id='sub-2'), OWNER_CTX, review, acts,
                             existing_approvals=aprs)
    assert statuses(again) == {'act-1': 'FAILED'} and aprs2 == []


def test_invalidated_old_approval_does_not_block_decision_on_same_revision():
    review, acts = batch()
    _, aprs, _, _ = run(body(item(acts['act-1'])), HA, review, acts)
    invalid = [a.model_copy(update={'invalidated_at': NOW}) for a in aprs]
    ok, aprs2, _, _ = run(body(item(acts['act-1']), submission_id='sub-2'), HA, review, acts,
                          existing_approvals=invalid)
    assert statuses(ok) == {'act-1': 'APPROVED'} and len(aprs2) == 1


# ---------------------------------------------------------------------- P4: approval gắn với review

def test_revalidate_rejects_approval_from_another_review_when_review_id_given():
    review, acts = batch()
    _, [apr], _, out = run(body(item(acts['act-1'])), HA, review, acts)
    kw = dict(now=NOW + timedelta(minutes=1), required_role=review.required_roles_by_action['act-1'],
              review_expires_at=review.expires_at, requester_member_id='m-ha', current_review=review)
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        good = revalidate_approved_action(out['act-1'], apr, HA, snapshot(), review_request_id=review.review_request_id,
                                          **kw)
        bad = revalidate_approved_action(out['act-1'], apr, HA, snapshot(), review_request_id='rr-other', **kw)
    assert good.passed
    assert not bad.passed and APPROVAL in bad.policy_rule_ids
    assert any(e.details.get('field') == 'approval.review_request_id' for e in bad.errors)


def test_approved_action_is_not_executed_and_validation_has_no_write_path():
    review, acts = batch()
    _, [apr], _, out = run(body(item(acts['act-1'])), HA, review, acts)
    assert out['act-1'].status == ActionStatus.APPROVED and apr.consumed_at is None  # APPROVED ≠ EXECUTED
