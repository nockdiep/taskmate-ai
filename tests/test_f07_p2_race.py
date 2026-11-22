"""P2 (Codex): race hai request cùng submission_id trên CÙNG một ReviewRequest dùng chung.

Interleaving được điều khiển bằng fake store (không sleep, không phụ thuộc timing):
  1. loser.get() → None (winner chưa commit)
  2. loser tính toán quyết định
  3. ngay trong loser.put(): winner chạy trọn vẹn — commit submission + cập nhật review (COMPLETED)
  4. loser.put() → False
Yêu cầu: loser KHÔNG được ghi đè thay đổi của winner lên review; kết quả loser khớp bản đã lưu.
"""
from __future__ import annotations

import threading
from datetime import timedelta

from shared.errors import PolicyRuleId
from shared.models import ActionStatus
from tests.f07_helpers import HA, NOW, OWNER_CTX, snapshot
from tests.test_f07_approval import REQUESTERS, batch, body, item, run, statuses
from validator.approval import InMemorySubmissionStore, process_review_decisions
from validator.revalidate import revalidate_approved_action

APPROVAL = PolicyRuleId.APPROVAL_001.value


class InterleavingStore(InMemorySubmissionStore):
    """get() của request đầu tiên không thấy bản ghi; put() của request đó chạy `winner()` trước rồi mới ghi
    (UNIQUE → False). Mô phỏng winner commit giữa get và put của loser."""

    def __init__(self):
        super().__init__()
        self.winner = None          # callable chạy request thắng
        self._loser_get_done = False
        self.puts: list[bool] = []

    def get(self, submission_id):
        if not self._loser_get_done:
            self._loser_get_done = True
            return None
        return super().get(submission_id)

    def put(self, record):
        if self.winner is not None:
            w, self.winner = self.winner, None
            w()
        ok = super().put(record)
        self.puts.append(ok)
        return ok


def approve_all(acts):
    return body(*(item(a) for a in acts.values()))


def _race(loser_body, winner_body):
    review, acts = batch()
    store = InterleavingStore()
    winner_out = {}

    def winner():
        winner_out['result'] = run(winner_body(acts), OWNER_CTX, review, acts, store)

    store.winner = winner
    loser = run(loser_body(acts), OWNER_CTX, review, acts, store)
    return review, store, winner_out['result'], loser


def test_loser_with_same_fingerprint_does_not_roll_back_winner_review_status():
    review, store, (w_resp, w_aprs, w_resume, _), (l_resp, l_aprs, l_resume, _) = _race(approve_all, approve_all)
    assert w_resp.status == 'ACCEPTED' and w_resp.resume_status == 'RESUMED' and w_resume.resume_ready
    # loser: thua race → response lịch sử của bản đã lưu, không sinh approval mới, không trả state để persist /
    # không resume lần hai (PR #5 P1)
    assert l_resp.status == 'ALREADY_PROCESSED' and l_resp.action_results == w_resp.action_results
    assert l_aprs == [] and l_resume is None
    assert store.puts == [True, False]
    # Trạng thái review dùng chung khớp submission đã commit (Codex: trước đây bị kéo về PENDING)
    assert review.status == 'COMPLETED'
    persisted = store.get('sub-1')
    assert persisted.resume.resume_ready and persisted.response.resume_status == 'RESUMED'
    assert {a.approval_id for a in persisted.approvals} == {a.approval_id for a in w_aprs}


def test_loser_with_different_fingerprint_is_conflict_and_does_not_touch_winner_state():
    def loser_body(acts):
        payload = {'operation': 'CREATE_WORK_ITEM', 'title': 'Sửa lỗi treo giỏ hàng trống (iOS)', 'priority': 'low'}
        return body(item(acts['act-1'], decision='EDIT', edited_payload=payload))

    review, store, (w_resp, w_aprs, _, _), (l_resp, l_aprs, l_resume, l_out) = _race(loser_body, approve_all)
    assert w_resp.status == 'ACCEPTED' and review.status == 'COMPLETED'
    assert l_resp.status == 'CONFLICT' and l_aprs == [] and l_resume is None
    # EDIT của loser không được lọt vào review dùng chung (payload_hash/vai trò vẫn là bản winner đã duyệt)
    _, acts = batch()
    assert review.payload_hashes == {k: a.payload_hash for k, a in acts.items()}
    assert l_out['act-1'].revision == 1


def test_loser_never_publishes_its_own_edit_when_winner_did_nothing_to_review():
    """Winner chỉ duyệt 1 action (review vẫn PENDING); loser là EDIT cùng submission_id → CONFLICT, review giữ bản
    winner (không có hash mới của loser)."""
    def winner_body(acts):
        return body(item(acts['act-1']))

    def loser_body(acts):
        payload = {'operation': 'CREATE_WORK_ITEM', 'title': 'Khác', 'priority': 'low'}
        return body(item(acts['act-1'], decision='EDIT', edited_payload=payload))

    review, store, (w_resp, *_), (l_resp, *_rest) = _race(loser_body, winner_body)
    assert w_resp.status == 'ACCEPTED' and l_resp.status == 'CONFLICT'
    _, acts = batch()
    assert review.status == 'PENDING' and review.payload_hashes['act-1'] == acts['act-1'].payload_hash


def test_real_threads_same_submission_yield_one_accept_one_already_processed():
    """Hai thread thật, cùng submission_id, cùng review, store in-memory. Barrier để cùng bắt đầu; kết quả không phụ
    thuộc thứ tự: đúng một ACCEPTED, một ALREADY_PROCESSED, một bộ approval_id, review COMPLETED."""
    review, acts = batch()
    store = InMemorySubmissionStore()
    barrier = threading.Barrier(2)
    out: list = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        r = process_review_decisions(approve_all(acts), OWNER_CTX, review, acts, snapshot(), store, now=NOW,
                                     requesters=REQUESTERS)
        with lock:
            out.append(r)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert sorted(r[0].status for r in out) == ['ACCEPTED', 'ALREADY_PROCESSED']
    # đúng MỘT bộ approval (3 cái) được phát hành; bản replay không trả approval nào (PR #5 P1)
    assert sorted(len(r[1]) for r in out) == [0, 3]
    assert sorted(r[2] is None for r in out) == [False, True]
    assert {a.approval_id for a in store.get('sub-1').approvals} == {a.approval_id for r in out for a in r[1]}
    assert review.status == 'COMPLETED'


# ---------------------------------------------------------------------- P3 / P4 vẫn giữ sau khi sửa P2

def test_p3_reject_still_cannot_become_approve():
    review, acts = batch()
    resp, aprs, _, _ = run(body(item(acts['act-1'], 'REJECT')), HA, review, acts)
    assert statuses(resp) == {'act-1': 'REJECTED'}
    again, aprs2, _, _ = run(body(item(acts['act-1']), submission_id='sub-2'), HA, review, acts,
                             existing_approvals=aprs)
    assert statuses(again) == {'act-1': 'FAILED'} and aprs2 == []


def test_p4_cross_review_binding_still_enforced():
    review, acts = batch()
    _, [apr], _, out = run(body(item(acts['act-1'])), HA, review, acts)
    kw = dict(now=NOW + timedelta(minutes=1), required_role=review.required_roles_by_action['act-1'],
              review_expires_at=review.expires_at, requester_member_id='m-ha', current_review=review)
    assert revalidate_approved_action(out['act-1'], apr, HA, snapshot(), review_request_id='rr-1', **kw).passed
    bad = revalidate_approved_action(out['act-1'], apr, HA, snapshot(), review_request_id='rr-x', **kw)
    assert not bad.passed and APPROVAL in bad.policy_rule_ids
    assert out['act-1'].status == ActionStatus.APPROVED
