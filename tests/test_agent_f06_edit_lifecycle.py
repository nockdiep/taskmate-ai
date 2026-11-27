"""F06 review lifecycle: EDIT là chỉnh sửa, KHÔNG phải quyết định cuối (SPEC v7.2 §4.5, §6.1, §6.3, A13, A22).

Luồng THẬT: AgentRunner LangGraph + SQLite checkpointer + SQLiteReviewService (F06 bền) + MockProposalValidator
(F07 xác định) + double F07 revalidate/F08 ghi lời gọi. Không LLM thật, không Plane.

Bất biến được khóa:
- EDIT áp ngay trong review đang mở (revision/hash mới, F07 trên đúng bản lưu), không tạo Approval, không hoàn tất
  nhóm, không resume graph, không F08; hạn review không đổi.
- Nhóm chỉ hoàn tất khi mọi action có APPROVE/REJECT; chỉ action APPROVE hợp lệ (đúng revision/hash) được thực thi.
- Sửa action đã duyệt (nhóm còn chờ, chưa claim) vô hiệu ĐÚNG approval đó; approval khác giữ nguyên.
- Kiểm tra + ghi EDIT/APPROVE là một transaction: không race; restart, hết hạn, quyền, idempotency, worker F08,
  không thực thi trùng, tương thích review/checkpoint cũ.
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest

from agent.durable_hitl import SQLiteReviewService
from agent.hitl import MockProposalValidator, ReviewOutcomeItem
from executor.run_approved import find_candidates
from shared.models import (
    REVIEW_TTL,
    Approval,
    ActionStatus,
    ErrorCode,
    Priority,
    ReviewDecision,
    ReviewDecisionInput,
    ReviewDecisionItem,
)
from tests.agent_doubles import ScriptedLLM
from tests.test_agent_day3 import F02_GOOD, F02_SCRIPT, KNOWN_MEMBERS, MEETING, MEMBER_MINH, OWNER
from tests.test_agent_wi17 import Executor, Revalidator, make_runner


# ----------------------------------------------------------------------------- helpers


def start_batch(tmp_path, *, name="f06.sqlite3", **kw):
    """Lô F02 thật gồm 2 action (A, B) đang PENDING_REVIEW."""
    db = tmp_path / name
    runner, review, rv, ex, clock = make_runner(db, llm=ScriptedLLM(list(F02_SCRIPT), f02=[F02_GOOD]), **kw)
    state = runner.start_meeting(thread_id="f06-batch", session_user_id="u-ngan", project_id="proj-web",
                                 source_ref="meeting-f06", meeting_text=MEETING, session_member_id="mem-ngan")
    pending = [a for a in state.draft_actions if a.status == ActionStatus.PENDING_REVIEW]
    assert len(pending) == 2 and state.review_request_id
    return db, runner, review, rv, ex, clock, state, pending


def cur(review, state, action_id):
    return review.current_actions(state.review_request_id)[action_id]


def decide(runner, review, state, decisions, *, submission, reviewer=OWNER):
    """decisions: [(action_id, 'APPROVE'|'REJECT'|'EDIT', edited_payload|None)] gắn với bản HIỆN TẠI trong F06."""
    items = []
    for aid, kind, edited in decisions:
        a = cur(review, state, aid)
        values = dict(action_id=aid, decision=kind, revision=a.revision, reviewed_payload_hash=a.payload_hash)
        if edited is not None:
            values["edited_payload"] = edited
        items.append(ReviewDecisionItem(**values))
    return runner.submit_review(thread_id=state.thread_id, reviewer=reviewer, decision=ReviewDecisionInput(
        review_request_id=state.review_request_id, submission_id=submission, decisions=items))


def retitle(review, state, aid, title):
    return cur(review, state, aid).payload.model_copy(update={"title": title})


def approvals_of(review, state, aid):
    return [x for x in review.approvals(state.review_request_id) if x.action_id == aid]


def final(result, aid):
    return next(a for a in result.state.draft_actions if a.action_id == aid)


# ----------------------------------------------------------------------------- EDIT nhiều lần, trong nhóm


def test_repeated_edits_chain_revisions_without_approval_or_completion(tmp_path):
    _, runner, review, _, ex, clock, state, (a, b) = start_batch(tmp_path)
    expires = review.get_request(state.review_request_id).expires_at
    hashes = [a.payload_hash]
    for i in range(3):
        clock.advance(300)
        r = decide(runner, review, state, [(a.action_id, "EDIT", retitle(review, state, a.action_id, f"Bản {i}"))],
                   submission=f"edit-{i}")
        assert r.status == "WAITING" and r.response.action_results[0].decision_status == "PENDING_REVIEW"
        hashes.append(cur(review, state, a.action_id).payload_hash)
    now_a = cur(review, state, a.action_id)
    assert now_a.revision == 4 and len(set(hashes)) == 4 and now_a.payload.title == "Bản 2"
    history = review.edit_history(state.review_request_id)
    assert [(e.from_revision, e.to_revision) for e in history] == [(1, 2), (2, 3), (3, 4)]
    assert [e.from_payload_hash for e in history] == hashes[:3] and [e.to_payload_hash for e in history] == hashes[1:]
    assert all(e.actor_id == OWNER.session_user_id and e.validation.passed for e in history)
    req = review.get_request(state.review_request_id)
    assert req.status == "PENDING" and req.expires_at == expires          # không kéo dài hạn review
    assert review.approvals(state.review_request_id) == [] and ex.calls == []
    assert runner.graph.get_state(runner._config(state.thread_id)).next == ("wait_review",)
    review.close()


def test_a_approved_b_edited_group_waits_then_approve_b_executes_both(tmp_path):
    _, runner, review, rv, ex, _, state, (a, b) = start_batch(tmp_path)
    r1 = decide(runner, review, state, [(a.action_id, "APPROVE", None)], submission="approve-a")
    assert r1.status == "WAITING" and ex.calls == []
    r2 = decide(runner, review, state, [(b.action_id, "EDIT", retitle(review, state, b.action_id, "B đã sửa"))],
                submission="edit-b")
    # Sự cố gốc: EDIT của B từng hoàn tất nhóm và kích hoạt thực thi A. Nay nhóm vẫn chờ, A chưa thực thi.
    assert r2.status == "WAITING" and r2.response.resume_status == "WAITING"
    assert review.get_request(state.review_request_id).status == "PENDING"
    assert ex.calls == [] and rv.calls == []
    [approval_a] = approvals_of(review, state, a.action_id)
    assert approval_a.invalidated_at is None and approval_a.consumed_at is None     # approval A được bảo toàn
    assert find_candidates(review, "proj-web", now=approval_a.decided_at) == []       # worker: nhóm chưa COMPLETED
    r3 = decide(runner, review, state, [(b.action_id, "APPROVE", None)], submission="approve-b")
    assert r3.status == "RESUMED"
    assert final(r3, a.action_id).status == ActionStatus.SUCCESS
    done_b = final(r3, b.action_id)
    assert (done_b.status, done_b.revision, done_b.payload.title) == (ActionStatus.SUCCESS, 2, "B đã sửa")
    assert sorted(ex.calls) == sorted([(a.action_id, 1), (b.action_id, 2)])
    assert [(x[0], x[1]) for x in rv.calls] == [(c[0], c[1]) for c in ex.calls]       # F07 revalidate trước mỗi F08
    review.close()


def test_a_approved_b_edited_then_rejected_only_a_executes(tmp_path):
    _, runner, review, _, ex, _, state, (a, b) = start_batch(tmp_path)
    decide(runner, review, state, [(a.action_id, "APPROVE", None)], submission="approve-a")
    decide(runner, review, state, [(b.action_id, "EDIT", retitle(review, state, b.action_id, "B sửa"))],
           submission="edit-b")
    assert ex.calls == []
    r = decide(runner, review, state, [(b.action_id, "REJECT", None)], submission="reject-b")
    assert r.status == "RESUMED"
    assert final(r, a.action_id).status == ActionStatus.SUCCESS
    rejected_b = final(r, b.action_id)
    assert rejected_b.status == ActionStatus.REJECTED and rejected_b.revision == 2   # từ chối đúng bản đã sửa
    assert ex.calls == [(a.action_id, 1)]
    review.close()


# ----------------------------------------------------------------------------- sửa action đã duyệt


def test_edit_after_approve_invalidates_only_that_approval_and_requires_new_one(tmp_path):
    _, runner, review, _, ex, _, state, (a, b) = start_batch(tmp_path)
    # Duyệt A trước; B chưa quyết định nên nhóm còn chờ khi sửa A.
    decide(runner, review, state, [(a.action_id, "APPROVE", None)], submission="approve-a")
    [old_a] = approvals_of(review, state, a.action_id)
    r = decide(runner, review, state, [(a.action_id, "EDIT", retitle(review, state, a.action_id, "A sửa sau duyệt"))],
               submission="edit-a-after-approve")
    assert r.status == "WAITING" and r.response.action_results[0].decision_status == "PENDING_REVIEW"
    [old_a] = approvals_of(review, state, a.action_id)
    assert old_a.invalidated_at is not None and old_a.revision == 1                  # vô hiệu đúng approval A
    [edit] = review.edit_history(state.review_request_id)
    assert edit.invalidated_approval_id == old_a.approval_id
    # Approval cũ không áp dụng cho payload mới; approval cũ cũng không dùng lại được.
    stale = runner.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=ReviewDecisionInput(
        review_request_id=state.review_request_id, submission_id="stale-a", decisions=[ReviewDecisionItem(
            action_id=a.action_id, decision="APPROVE", revision=1, reviewed_payload_hash=a.payload_hash)]))
    assert stale.response.action_results[0].safe_error_code == ErrorCode.APPROVAL_INVALID
    decide(runner, review, state, [(b.action_id, "APPROVE", None)], submission="approve-b")
    assert review.get_request(state.review_request_id).status == "PENDING" and ex.calls == []   # A cần duyệt lại
    r = decide(runner, review, state, [(a.action_id, "APPROVE", None)], submission="approve-a-2")
    assert r.status == "RESUMED"
    assert sorted(ex.calls) == sorted([(a.action_id, 2), (b.action_id, 1)])          # A chỉ chạy bản rev 2
    assert approvals_of(review, state, b.action_id)[0].invalidated_at is None
    review.close()


def test_rejected_action_cannot_be_edited(tmp_path):
    _, runner, review, _, ex, _, state, (a, b) = start_batch(tmp_path)
    decide(runner, review, state, [(a.action_id, "REJECT", None)], submission="reject-a")
    r = decide(runner, review, state, [(a.action_id, "EDIT", retitle(review, state, a.action_id, "x"))],
               submission="edit-rejected")
    assert r.response.action_results[0].safe_error_code == ErrorCode.APPROVAL_INVALID
    assert cur(review, state, a.action_id).revision == 1 and ex.calls == []
    review.close()


def test_edit_after_approve_refused_when_claimed(tmp_path):
    """Phòng thủ: nếu đã có claim F08 cho bản đã duyệt (không xảy ra khi nhóm PENDING), EDIT bị từ chối nguyên tử."""
    _, runner, review, _, ex, clock, state, (a, b) = start_batch(tmp_path)
    decide(runner, review, state, [(a.action_id, "APPROVE", None)], submission="approve-a")
    [approval] = approvals_of(review, state, a.action_id)
    assert review.claim_execution(cur(review, state, a.action_id), approval, now=clock.now())
    r = decide(runner, review, state, [(a.action_id, "EDIT", retitle(review, state, a.action_id, "x"))],
               submission="edit-claimed")
    assert r.response.action_results[0].safe_error_code == ErrorCode.APPROVAL_INVALID
    assert approvals_of(review, state, a.action_id)[0].invalidated_at is None
    assert cur(review, state, a.action_id).revision == 1
    review.close()


# ----------------------------------------------------------------------------- F07, quyền, idempotency


class RejectTitleValidator(MockProposalValidator):
    def validate_proposal(self, action, **kw):
        res = super().validate_proposal(action, **kw)
        if getattr(action.payload, "title", "") == "CẤM":
            from agent.hitl import _error
            from shared.errors import PolicyRuleId
            return res.model_copy(update={"passed": False, "policy_rule_ids": ["F07-SCHEMA-001"],
                                          "errors": [_error(PolicyRuleId.SCHEMA_001, "tiêu đề không hợp lệ")]})
        return res


def test_f07_rejected_edit_keeps_previous_valid_revision_and_reason(tmp_path):
    validator = RejectTitleValidator(known_member_ids=KNOWN_MEMBERS)
    _, runner, review, _, ex, _, state, (a, b) = start_batch(tmp_path, validator=validator)
    before = cur(review, state, a.action_id)
    r = decide(runner, review, state, [(a.action_id, "EDIT", retitle(review, state, a.action_id, "CẤM"))],
               submission="bad-edit")
    assert r.status == "WAITING" and r.response.status == "REJECTED"
    assert r.response.action_results[0].safe_error_code == ErrorCode.VALIDATION_FAILED
    after = cur(review, state, a.action_id)
    assert (after.revision, after.payload_hash) == (before.revision, before.payload_hash)
    assert review.get_request(state.review_request_id).payload_hashes[a.action_id] == before.payload_hash
    [why] = review.edit_rejections(state.review_request_id).values()
    assert why.base_revision == 1 and "tiêu đề không hợp lệ" in why.errors[0].safe_message
    assert review.edit_history(state.review_request_id) == [] and ex.calls == []
    # Bản hợp lệ trước đó vẫn duyệt được.
    decide(runner, review, state, [(b.action_id, "REJECT", None)], submission="reject-b")
    r = decide(runner, review, state, [(a.action_id, "APPROVE", None)], submission="approve-a")
    assert r.status == "RESUMED" and ex.calls == [(a.action_id, 1)]
    review.close()


def test_forged_prepared_edit_is_refused_by_service(tmp_path):
    """Service không tin bản sửa không khớp revise_action(bản hiện tại, payload) dù kèm F07 'đạt'."""
    from agent.hitl import PreparedEdit, revise_action
    _, runner, review, _, ex, clock, state, (a, b) = start_batch(tmp_path)
    base = cur(review, state, a.action_id)
    wanted = base.payload.model_copy(update={"title": "thật"})
    forged = revise_action(base, base.payload.model_copy(update={"title": "khác"}))
    vr = MockProposalValidator(known_member_ids=KNOWN_MEMBERS).validate_proposal(
        forged, session_user_id="u-ngan", session_member_id="mem-ngan", project_id="proj-web", now=clock.now())
    assert vr.passed
    resp = review.submit_decisions(ReviewDecisionInput(
        review_request_id=state.review_request_id, submission_id="forged", decisions=[ReviewDecisionItem(
            action_id=a.action_id, decision="EDIT", revision=1, reviewed_payload_hash=base.payload_hash,
            edited_payload=wanted)]), reviewer=OWNER, now=clock.now(),
        prepared_edits={a.action_id: PreparedEdit(forged, vr)}, requester_member_id="mem-ngan")
    assert resp.action_results[0].safe_error_code == ErrorCode.VALIDATION_FAILED
    assert cur(review, state, a.action_id).revision == 1
    review.close()


def test_reviewer_without_permission_cannot_edit(tmp_path):
    _, runner, review, _, ex, _, state, (a, b) = start_batch(tmp_path)
    owner_only = next(x for x in (a, b)
                      if review.get_request(state.review_request_id).required_roles_by_action[x.action_id].value != "MEMBER")
    r = decide(runner, review, state, [(owner_only.action_id, "EDIT",
                                        retitle(review, state, owner_only.action_id, "Member sửa"))],
               submission="member-edit", reviewer=MEMBER_MINH)
    assert r.response.action_results[0].safe_error_code == ErrorCode.FORBIDDEN
    assert cur(review, state, owner_only.action_id).revision == 1
    assert review.edit_history(state.review_request_id) == []
    review.close()


def test_edit_can_only_raise_required_role(tmp_path):
    _, runner, review, _, _, _, state, (a, b) = start_batch(tmp_path)
    req = review.get_request(state.review_request_id)
    member_level = next((x for x in (a, b) if req.required_roles_by_action[x.action_id].value == "MEMBER"), None)
    if member_level is None:
        pytest.skip("lô mẫu không có action mức MEMBER")
    edited = cur(review, state, member_level.action_id).payload.model_copy(update={"priority": Priority.HIGH})
    decide(runner, review, state, [(member_level.action_id, "EDIT", edited)], submission="raise")
    assert review.get_request(state.review_request_id).required_roles_by_action[member_level.action_id].value == "OWNER"
    review.close()


def test_duplicate_edit_submission_is_idempotent(tmp_path):
    _, runner, review, _, _, _, state, (a, b) = start_batch(tmp_path)
    base = cur(review, state, a.action_id)
    body = ReviewDecisionInput(review_request_id=state.review_request_id, submission_id="dup", decisions=[
        ReviewDecisionItem(action_id=a.action_id, decision="EDIT", revision=1, reviewed_payload_hash=base.payload_hash,
                           edited_payload=base.payload.model_copy(update={"title": "một lần"}))])
    first = runner.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=body)
    again = runner.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=body)
    assert first.response.status == "ACCEPTED" and again.response.status == "ALREADY_PROCESSED"
    assert cur(review, state, a.action_id).revision == 2 and len(review.edit_history(state.review_request_id)) == 1
    conflict = runner.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=body.model_copy(
        update={"decisions": [body.decisions[0].model_copy(update={"edited_payload": base.payload.model_copy(
            update={"title": "khác"})})]}))
    assert conflict.response.status == "CONFLICT" and cur(review, state, a.action_id).revision == 2
    review.close()


# ----------------------------------------------------------------------------- race, restart, hết hạn


def test_concurrent_edit_and_final_approve_are_serialized(tmp_path):
    """A đã duyệt; đồng thời: (1) sửa A, (2) duyệt B (quyết định cuối). Hai service độc lập trên CÙNG file SQLite
    (mô phỏng hai process). Kết quả hợp lệ duy nhất: hoặc EDIT thắng (A về chờ duyệt, approval A vô hiệu, nhóm PENDING),
    hoặc APPROVE B thắng (nhóm COMPLETED, EDIT bị từ chối, approval A còn nguyên). Không bao giờ COMPLETED với approval A
    đã vô hiệu, và F08 không được chạy trên approval vô hiệu."""
    from agent.hitl import PreparedEdit, revise_action
    outcomes = set()
    for trial in range(6):
        db, runner, review, _, _, clock, state, (a, b) = start_batch(tmp_path, name=f"race-{trial}.sqlite3")
        decide(runner, review, state, [(a.action_id, "APPROVE", None)], submission="approve-a")
        base_a, base_b = cur(review, state, a.action_id), cur(review, state, b.action_id)
        revised = revise_action(base_a, base_a.payload.model_copy(update={"title": "race"}))
        vr = MockProposalValidator(known_member_ids=KNOWN_MEMBERS).validate_proposal(
            revised, session_user_id="u-ngan", session_member_id="mem-ngan", project_id="proj-web", now=clock.now())
        s1, s2 = SQLiteReviewService(db), SQLiteReviewService(db)
        barrier = Barrier(2)

        def edit():
            barrier.wait(timeout=10)
            return s1.submit_decisions(ReviewDecisionInput(
                review_request_id=state.review_request_id, submission_id=f"race-edit-{trial}", decisions=[
                    ReviewDecisionItem(action_id=a.action_id, decision="EDIT", revision=1,
                                       reviewed_payload_hash=base_a.payload_hash, edited_payload=revised.payload)]),
                reviewer=OWNER, now=clock.now(), prepared_edits={a.action_id: PreparedEdit(revised, vr)},
                requester_member_id="mem-ngan")

        def approve_b():
            barrier.wait(timeout=10)
            return s2.submit_decisions(ReviewDecisionInput(
                review_request_id=state.review_request_id, submission_id=f"race-b-{trial}", decisions=[
                    ReviewDecisionItem(action_id=b.action_id, decision="APPROVE", revision=1,
                                       reviewed_payload_hash=base_b.payload_hash)]), reviewer=OWNER, now=clock.now())

        with ThreadPoolExecutor(max_workers=2) as pool:
            fe, fb = pool.submit(edit), pool.submit(approve_b)
            re_, rb = fe.result(timeout=30), fb.result(timeout=30)
        check = SQLiteReviewService(db)
        req = check.get_request(state.review_request_id)
        [appr_a] = [x for x in check.approvals(state.review_request_id) if x.action_id == a.action_id
                    and x.decision == ReviewDecision.APPROVE and x.revision == 1]
        edit_ok = re_.action_results[0].safe_error_code is None
        b_ok = rb.action_results[0].safe_error_code is None
        if edit_ok:
            assert appr_a.invalidated_at is not None
            assert check.current_actions(state.review_request_id)[a.action_id].revision == 2
            assert req.status == "PENDING"           # B có thể đã được duyệt, nhưng A phải duyệt lại
        else:
            assert b_ok and req.status == "COMPLETED" and appr_a.invalidated_at is None
            assert check.current_actions(state.review_request_id)[a.action_id].revision == 1
        assert not (req.status == "COMPLETED" and appr_a.invalidated_at is not None)
        cands = find_candidates(check, "proj-web", now=clock.now())
        assert all(c.approval.invalidated_at is None and c.action.revision == c.approval.revision for c in cands)
        outcomes.add("edit" if edit_ok else "approve")
        for svc in (s1, s2, check, review):
            svc.close()
    assert outcomes <= {"edit", "approve"}


def test_restart_mid_review_keeps_edited_revision_and_executes_once(tmp_path):
    db, runner, review, _, ex, clock, state, (a, b) = start_batch(tmp_path)
    decide(runner, review, state, [(a.action_id, "APPROVE", None)], submission="approve-a")
    decide(runner, review, state, [(b.action_id, "EDIT", retitle(review, state, b.action_id, "B sau restart"))],
           submission="edit-b")
    review.close()
    runner2, review2, _, ex2, _ = make_runner(db, clock=clock)
    assert runner2.graph.get_state(runner2._config(state.thread_id)).next == ("wait_review",)
    assert cur(review2, state, b.action_id).revision == 2
    assert len(review2.edit_history(state.review_request_id)) == 1
    r = decide(runner2, review2, state, [(b.action_id, "APPROVE", None)], submission="approve-b")
    assert r.status == "RESUMED"
    assert sorted(ex2.calls) == sorted([(a.action_id, 1), (b.action_id, 2)])
    # Gửi lại / resume lại không thực thi trùng.
    again = decide(runner2, review2, state, [(b.action_id, "APPROVE", None)], submission="approve-b")
    assert again.status in ("NOT_WAITING", "WAITING") and len(ex2.calls) == 2
    for x in (a, b):
        rev = 1 if x is a else 2
        assert review2.is_claimed(x.action_id, rev) and review2.get_execution(x.action_id, rev) is not None
    assert find_candidates(review2, "proj-web", now=clock.now()) == []               # đã consume: worker bỏ qua
    review2.close()


def test_expired_review_after_edit_executes_nothing(tmp_path):
    _, runner, review, _, ex, clock, state, (a, b) = start_batch(tmp_path)
    decide(runner, review, state, [(a.action_id, "APPROVE", None)], submission="approve-a")
    decide(runner, review, state, [(b.action_id, "EDIT", retitle(review, state, b.action_id, "B"))],
           submission="edit-b")
    clock.advance((REVIEW_TTL + timedelta(minutes=1)).total_seconds())
    r = runner.expire_review(thread_id=state.thread_id)
    assert r.status == "RESUMED"
    assert final(r, a.action_id).status in (ActionStatus.INVALIDATED, ActionStatus.EXPIRED)
    done_b = final(r, b.action_id)
    assert done_b.status == ActionStatus.EXPIRED and done_b.revision == 2              # bản hiện tại, không ghi
    assert ex.calls == []
    late = decide(runner, review, state, [(b.action_id, "APPROVE", None)], submission="late")
    assert late.response is None or late.response.action_results[0].safe_error_code is not None
    assert ex.calls == []
    review.close()


# ----------------------------------------------------------------------------- an toàn khi resume, dữ liệu cũ


def test_tampered_edit_chain_fails_closed_at_resume(tmp_path):
    _, runner, review, _, ex, _, state, (a, b) = start_batch(tmp_path)
    decide(runner, review, state, [(b.action_id, "EDIT", retitle(review, state, b.action_id, "B"))],
           submission="edit-b")
    stored = review._reviews[state.review_request_id]
    bad = stored.edits[0].validation.model_copy(update={"revision": 9})
    stored.edits[0] = stored.edits[0].model_copy(update={"validation": bad})
    review._save(stored)
    decide(runner, review, state, [(a.action_id, "APPROVE", None)], submission="approve-a")
    r = decide(runner, review, state, [(b.action_id, "APPROVE", None)], submission="approve-b")
    assert r.status == "RESUMED"
    assert final(r, b.action_id).status == ActionStatus.INVALIDATED                    # không F08 cho B
    assert ex.calls == [(a.action_id, 1)]
    assert ErrorCode.APPROVAL_INVALID in [e.code for e in r.state.errors]
    review.close()


def test_legacy_review_document_and_legacy_edit_decision_still_resume(tmp_path):
    """Tài liệu review ghi trước thay đổi (không có edits/edit_rejections) vẫn nạp được; review cũ đã hoàn tất với
    quyết định EDIT kiểu cũ vẫn đi đúng đường cũ khi resume (revision mới → review mới), không thực thi."""
    db, runner, review, _, ex, clock, state, (a, b) = start_batch(tmp_path)
    stored = review._reviews[state.review_request_id]
    now = clock.now()
    for x, kind in ((a, ReviewDecision.EDIT), (b, ReviewDecision.REJECT)):
        edited =x.payload.model_copy(update={"title": "legacy edit"}) if kind == ReviewDecision.EDIT else None
        stored.decisions[x.action_id] = ReviewOutcomeItem(
            action_id=x.action_id, decision=kind, revision=1, reviewed_payload_hash=x.payload_hash,
            approval_id=f"legacy-{x.action_id[:8]}", reviewer_ref="pseud-legacy", decided_at=now, edited_payload=edited)
    review._set_status(stored, "COMPLETED")
    review._save(stored)
    with review._conn:   # bỏ hai khóa mới khỏi JSON để mô phỏng tài liệu cũ
        raw = json.loads(review._conn.execute("SELECT document FROM hitl_review_documents WHERE review_request_id=?",
                                              (state.review_request_id,)).fetchone()[0])
        raw.pop("edits"), raw.pop("edit_rejections")
        review._conn.execute("UPDATE hitl_review_documents SET document=? WHERE review_request_id=?",
                             (json.dumps(raw), state.review_request_id))
    review.close()
    runner2, review2, _, ex2, _ = make_runner(db, clock=clock)
    assert review2.edit_history(state.review_request_id) == []
    r = runner2.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=ReviewDecisionInput(
        review_request_id=state.review_request_id, submission_id="legacy-poke", decisions=[ReviewDecisionItem(
            action_id=b.action_id, decision="REJECT", revision=1, reviewed_payload_hash=b.payload_hash)]))
    assert r.status == "RESUMED"
    edited = final(r, a.action_id)
    assert edited.revision == 2 and edited.status == ActionStatus.PENDING_REVIEW and edited.payload.title == "legacy edit"
    assert r.state.review_request_id and r.state.review_request_id != state.review_request_id
    assert final(r, b.action_id).status == ActionStatus.REJECTED and ex2.calls == []
    review2.close()


def test_edit_never_creates_approval_record_shape(tmp_path):
    _, runner, review, _, _, _, state, (a, b) = start_batch(tmp_path)
    decide(runner, review, state, [(a.action_id, "EDIT", retitle(review, state, a.action_id, "x"))], submission="e")
    assert all(isinstance(x, Approval) and x.decision != ReviewDecision.EDIT
               for x in review.approvals(state.review_request_id))
    review.close()
