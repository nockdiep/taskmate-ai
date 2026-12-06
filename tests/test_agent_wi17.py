"""WI-17: real LangGraph interrupt + SQLite review/checkpoint persistence."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from shared.models import (
    ActionStatus, ContractError, ErrorCode, Execution, ExecutionAttemptStatus,
    ReviewDecisionInput, ReviewDecisionItem, ValidationResult,
)

import pytest

from agent.checkpoint import open_sqlite_checkpointer
from agent.durable_hitl import SQLiteReviewService
from agent.graph import AgentDeps
from agent.hitl import (
    ApprovalConsumptionError, ApprovalNotFoundError, ExecutionClaimMismatch, ExecutionStorePort, ExecutorPort, InMemoryReviewService,
    MockProposalValidator, ReviewServicePort,
)
from agent.runner import AgentRunner
from tests.agent_doubles import FakeClock, FakePlaneRead, ScriptedLLM
from tests.test_agent_day3 import (
    F02_GOOD, F02_SCRIPT, F05_SCRIPT, KNOWN_MEMBERS, MEETING, OWNER,
    OWNER_NO_PLANE_WRITE, f05, item,
)


class Revalidator:
    def __init__(self, passed=True):
        self.passed = passed
        self.calls = []

    def revalidate_approved_action(self, action, approval, *, actor, now):
        self.calls.append((action.action_id, action.revision, approval.approval_id))
        errors = [] if self.passed else [ContractError(
            code=ErrorCode.STALE_STATE, safe_message="stale", retryable=False)]
        return ValidationResult(action_id=action.action_id, revision=action.revision,
                                passed=self.passed, errors=errors, checked_at=now)


class Executor:
    def __init__(self, *, fail=False, mutate=None):
        self.calls = []
        self.fail = fail
        self.mutate = mutate or {}

    def execute_approved_action(self, action, approval, validation, *, actor, now) -> Execution:
        self.calls.append((action.action_id, action.revision))
        if self.fail:
            raise TimeoutError("unknown write result")
        values = dict(action_id=action.action_id, revision=action.revision,
                      approval_id=approval.approval_id, attempt_id=f"attempt-{len(self.calls)}",
                      status=ExecutionAttemptStatus.SUCCESS,
                      request_fingerprint=f"fp-{action.action_id}-{action.revision}",
                      started_at=now, finished_at=now)
        values.update(self.mutate)
        return Execution(**values)


class BarrierExecutor(Executor):
    def __init__(self, barrier):
        super().__init__()
        self.barrier = barrier

    def execute_approved_action(self, action, approval, validation, *, actor, now) -> Execution:
        self.barrier.wait(timeout=10)
        return super().execute_approved_action(action, approval, validation, actor=actor, now=now)


class RaisingAfterEditValidator(MockProposalValidator):
    """F07 that works for the original proposal but raises when validating an EDIT revision."""

    def validate_proposal(self, action, **kw):
        if action.revision > 1:
            raise RuntimeError("upstream validator down")
        return super().validate_proposal(action, **kw)


class InMemoryExecutionStore:
    """Minimal ExecutionStorePort double (separate from the F06 review service)."""

    def __init__(self, review):
        self.review = review
        self.claims = {}

    def claim_execution(self, action, approval, *, now):
        key = (action.action_id, action.revision)
        if key in self.claims:
            return False
        self.claims[key] = [approval.approval_id, None]
        return True

    def is_claimed(self, action_id, revision):
        return (action_id, revision) in self.claims

    def get_execution(self, action_id, revision):
        claim = self.claims.get((action_id, revision))
        return claim[1] if claim else None

    def save_execution(self, execution):
        claim = self.claims.get((execution.action_id, execution.revision))
        if claim is None or claim[0] != execution.approval_id or claim[1] is not None:
            raise ExecutionClaimMismatch("claim mismatch")
        claim[1] = execution

    def consume_approval(self, approval_id, *, now):
        for r in self.review._reviews.values():
            for i, ap in enumerate(r.approvals):
                if ap.approval_id == approval_id:
                    r.approvals[i] = ap.model_copy(update={"consumed_at": now})


class DelegatingExecutionStore:
    def __init__(self, durable, *, fail_consume=False):
        self.durable = durable
        self.fail_consume = fail_consume
        self.consume_calls = 0

    def claim_execution(self, *args, **kwargs):
        return self.durable.claim_execution(*args, **kwargs)

    def is_claimed(self, *args, **kwargs):
        return self.durable.is_claimed(*args, **kwargs)

    def get_execution(self, *args, **kwargs):
        return self.durable.get_execution(*args, **kwargs)

    def save_execution(self, *args, **kwargs):
        return self.durable.save_execution(*args, **kwargs)

    def consume_approval(self, *args, **kwargs):
        self.consume_calls += 1
        if self.fail_consume:
            raise RuntimeError("consume unavailable")
        return self.durable.consume_approval(*args, **kwargs)


def make_runner(db, *, llm=None, clock=None, revalidator=None, executor=None, validator=None,
                review=None, execution_store=None):
    clock = clock or FakeClock()
    review = review or SQLiteReviewService(db)
    validator = validator or MockProposalValidator(known_member_ids=KNOWN_MEMBERS)
    rv, ex = revalidator or Revalidator(), executor or Executor()
    deps = AgentDeps(plane=FakePlaneRead(clock), llm=llm or ScriptedLLM([]), clock=clock,
                     validator=validator, review=review,
                     approval_validator=rv, executor=ex, execution_store=execution_store)
    runner = AgentRunner(deps, checkpointer=open_sqlite_checkpointer(db))
    return runner, review, rv, ex, clock


def start_pending(tmp_path, thread="wi17-thread", **kw):
    db = tmp_path / "wi17.sqlite3"
    runner, review, rv, ex, clock = make_runner(
        db, llm=ScriptedLLM(list(F05_SCRIPT), [f05()]), **kw)
    state = runner.start_turn(thread_id=thread, session_user_id="u-ngan",
                              user_request='Tạo task "API quên mật khẩu" trong TaskMate Web',
                              project_id="proj-web", session_member_id="mem-ngan")
    return db, runner, review, rv, ex, clock, state


def body(state, kind="APPROVE", *, submission="sub-1", edited=None, revision=None, payload_hash=None):
    action = next(a for a in state.draft_actions if a.status == ActionStatus.PENDING_REVIEW)
    item = dict(action_id=action.action_id, decision=kind,
                revision=revision or action.revision,
                reviewed_payload_hash=payload_hash or action.payload_hash)
    if edited is not None:
        item["edited_payload"] = edited
    return ReviewDecisionInput(review_request_id=state.review_request_id,
                               submission_id=submission,
                               decisions=[ReviewDecisionItem(**item)])


def test_interrupt_then_approve_revalidates_and_executes_once(tmp_path):
    _, runner, review, rv, ex, _, state = start_pending(tmp_path)
    assert runner.graph.get_state(runner._config(state.thread_id)).next == ("wait_review",)
    assert ex.calls == []
    result = runner.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=body(state))
    assert result.status == "RESUMED"
    assert len(rv.calls) == 1 and len(ex.calls) == 1
    assert result.state.draft_actions[0].status == ActionStatus.SUCCESS
    approval = review.approvals(state.review_request_id)[0]
    assert approval.consumed_at is not None
    again = runner.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=body(state))
    assert again.response.status == "ALREADY_PROCESSED" and len(ex.calls) == 1
    review.close()


def test_reject_stale_unauthorized_and_revalidation_failure_never_write(tmp_path):
    for suffix, mutate in [
        ("reject", lambda s: body(s, "REJECT")),
        ("stale", lambda s: body(s, revision=2)),
        ("hash", lambda s: body(s, payload_hash="0" * 64)),
    ]:
        db, runner, review, _, ex, _, state = start_pending(tmp_path, f"thread-{suffix}")
        runner.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=mutate(state))
        assert ex.calls == []
        review.close()

    _, runner, review, _, ex, _, state = start_pending(tmp_path, "thread-unauthorized")
    result = runner.submit_review(thread_id=state.thread_id, reviewer=OWNER_NO_PLANE_WRITE,
                                  decision=body(state))
    assert result.response.status == "REJECTED" and ex.calls == []
    review.close()

    rv = Revalidator(False)
    db = tmp_path / "revalidate.sqlite3"
    runner, review, _, ex, _ = make_runner(db, llm=ScriptedLLM(list(F05_SCRIPT), [f05()]), revalidator=rv)
    state = runner.start_turn(thread_id="revalidate", session_user_id="u-ngan", user_request="task",
                              project_id="proj-web", session_member_id="mem-ngan")
    result = runner.submit_review(thread_id="revalidate", reviewer=OWNER, decision=body(state))
    assert ex.calls == [] and result.state.draft_actions[0].status == ActionStatus.INVALIDATED
    review.close()


def test_restart_and_commit_before_resume_recovery(tmp_path):
    db, first, review1, _, ex1, clock, state = start_pending(tmp_path)
    decision = body(state, submission="recover")
    # Simulate process death after backend commit and before Command(resume).
    response = review1.submit_decisions(decision, reviewer=OWNER, now=clock.now())
    assert response.status == "ACCEPTED" and ex1.calls == []
    review1.close()

    second, review2, _, ex2, _ = make_runner(db, clock=clock)
    result = second.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=decision)
    assert result.status == "RESUMED" and ex2.calls == [(state.draft_actions[0].action_id, 1)]
    review2.close()


def test_recovery_with_durable_execution_record_never_rewrites(tmp_path):
    db, first, review1, _, _, clock, state = start_pending(tmp_path, "post-write")
    decision = body(state, submission="post-write-sub")
    review1.submit_decisions(decision, reviewer=OWNER, now=clock.now())
    approval = review1.approvals(state.review_request_id)[0]
    action = state.draft_actions[0]
    assert review1.claim_execution(action, approval, now=clock.now())
    execution = Execution(action_id=action.action_id, revision=action.revision,
        approval_id=approval.approval_id, attempt_id="attempt-durable",
        status=ExecutionAttemptStatus.SUCCESS, request_fingerprint="fp-durable",
        started_at=clock.now(), finished_at=clock.now())
    review1.save_execution(execution)
    review1.consume_approval(approval.approval_id, now=clock.now())
    review1.close()

    second, review2, _, ex2, _ = make_runner(db, clock=clock)
    result = second.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=decision)
    assert result.state.draft_actions[0].status == ActionStatus.SUCCESS
    assert ex2.calls == []
    review2.close()


def _current_body(review, state, kind="APPROVE", *, submission, edited=None):
    """Quyết định gắn với bản HIỆN TẠI trong F06 (sau EDIT tại chỗ, checkpoint còn revision cũ tới khi nhóm hoàn tất)."""
    [action] = review.current_actions(state.review_request_id).values()
    item = dict(action_id=action.action_id, decision=kind, revision=action.revision,
                reviewed_payload_hash=action.payload_hash)
    if edited is not None:
        item["edited_payload"] = edited
    return ReviewDecisionInput(review_request_id=state.review_request_id, submission_id=submission,
                               decisions=[ReviewDecisionItem(**item)])


def test_edit_creates_new_revision_hash_and_interrupt(tmp_path):
    # Ngữ nghĩa mới (F06 lifecycle): EDIT không phải quyết định cuối → không resume graph, không tạo Approval; bản sửa
    # (rev 2, hash mới, F07 đạt) thay action NGAY trong review đang mở; graph vẫn dừng ở wait_review.
    _, runner, review, _, ex, _, state = start_pending(tmp_path)
    old = state.draft_actions[0]
    edited = old.payload.model_copy(update={"title": "Đã sửa"})
    first = runner.submit_review(thread_id=state.thread_id, reviewer=OWNER,
                                 decision=body(state, "EDIT", edited=edited))
    assert first.status == "WAITING" and first.response.resume_status == "WAITING"
    assert first.response.action_results[0].decision_status == "PENDING_REVIEW"
    assert runner.graph.get_state(runner._config(state.thread_id)).next == ("wait_review",)
    [revised] = review.current_actions(state.review_request_id).values()
    assert revised.revision == 2 and revised.payload_hash != old.payload_hash and revised.hash_is_valid()
    assert revised.status == ActionStatus.PENDING_REVIEW and ex.calls == []
    assert review.approvals(state.review_request_id) == []                    # EDIT không tạo Approval
    assert review.get_request(state.review_request_id).payload_hashes[old.action_id] == revised.payload_hash
    [edit] = review.edit_history(state.review_request_id)
    assert (edit.from_revision, edit.to_revision, edit.from_payload_hash, edit.to_payload_hash) == (
        1, 2, old.payload_hash, revised.payload_hash) and edit.validation.passed
    # APPROVE theo revision/hash cũ bị từ chối; chỉ APPROVE đúng bản mới mới hoàn tất và thực thi rev 2.
    stale = runner.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=body(state, submission="stale"))
    assert stale.status == "WAITING" and stale.response.action_results[0].safe_error_code == ErrorCode.APPROVAL_INVALID
    second = runner.submit_review(thread_id=state.thread_id, reviewer=OWNER,
                                  decision=_current_body(review, state, submission="sub-2"))
    assert second.status == "RESUMED"
    assert second.state.draft_actions[0].status == ActionStatus.SUCCESS and ex.calls == [(old.action_id, 2)]
    assert second.state.draft_actions[0].payload.title == "Đã sửa"
    review.close()


def test_wrong_thread_forged_resume_and_unknown_result_fail_safe(tmp_path):
    from langgraph.types import Command
    _, runner, review, _, ex, _, state = start_pending(tmp_path)
    assert runner.submit_review(thread_id="wrong", reviewer=OWNER, decision=body(state)).status == "REJECTED"
    try:
        runner.graph.invoke(Command(resume={"review_request_id": state.review_request_id,
                                            "submission_id": "forged"}),
                            config=runner._config(state.thread_id))
    except ValueError:
        pass
    assert ex.calls == []
    review.close()

    db = tmp_path / "unknown.sqlite3"
    bad = Executor(fail=True)
    runner, review, _, _, _ = make_runner(db, llm=ScriptedLLM(list(F05_SCRIPT), [f05()]), executor=bad)
    state = runner.start_turn(thread_id="unknown", session_user_id="u-ngan", user_request="task",
                              project_id="proj-web", session_member_id="mem-ngan")
    result = runner.submit_review(thread_id="unknown", reviewer=OWNER, decision=body(state))
    assert result.state.draft_actions[0].status == ActionStatus.UNKNOWN_RESULT and len(bad.calls) == 1
    runner.submit_review(thread_id="unknown", reviewer=OWNER, decision=body(state))
    assert len(bad.calls) == 1
    review.close()


def test_batch_approve_reject_edit_are_isolated(tmp_path):
    third = "Đã thống nhất: bổ sung kiểm thử tải."
    meeting = MEETING + "6. " + third + "\n"
    extraction = {"items": [*F02_GOOD["items"], item("ACTION", "Kiểm thử tải", third)]}
    db = tmp_path / "batch.sqlite3"
    runner, review, _, ex, _ = make_runner(
        db, llm=ScriptedLLM(list(F02_SCRIPT), f02=[extraction]))
    state = runner.start_meeting(thread_id="batch", session_user_id="u-ngan",
        project_id="proj-web", source_ref="meeting-batch", meeting_text=meeting,
        session_member_id="mem-ngan")
    pending = [a for a in state.draft_actions if a.status == ActionStatus.PENDING_REVIEW]
    assert len(pending) == 3
    decisions = []
    for action, kind in zip(pending, ("APPROVE", "REJECT", "EDIT")):
        values = dict(action_id=action.action_id, decision=kind, revision=action.revision,
                      reviewed_payload_hash=action.payload_hash)
        if kind == "EDIT":
            values["edited_payload"] = action.payload.model_copy(update={"title": "Kiểm thử tải đã sửa"})
        decisions.append(ReviewDecisionItem(**values))
    result = runner.submit_review(thread_id="batch", reviewer=OWNER,
        decision=ReviewDecisionInput(review_request_id=state.review_request_id,
                                     submission_id="batch-sub", decisions=decisions))
    # Ngữ nghĩa mới: EDIT không tính là quyết định → nhóm CHƯA hoàn tất, chưa có action nào được thực thi (kể cả
    # action đã APPROVE); action sửa ở rev 2 trong cùng review, vẫn chờ duyệt.
    assert result.status == "WAITING" and ex.calls == []
    codes = {r.action_id: r.decision_status for r in result.response.action_results}
    assert codes == {pending[0].action_id: "APPROVED", pending[1].action_id: "REJECTED",
                     pending[2].action_id: "PENDING_REVIEW"}
    current = review.current_actions(state.review_request_id)
    assert current[pending[2].action_id].revision == 2
    assert current[pending[0].action_id].revision == current[pending[1].action_id].revision == 1
    # Quyết định cuối cho action đã sửa (đúng rev 2) → nhóm hoàn tất; chỉ action APPROVE được thực thi, cô lập.
    edited = current[pending[2].action_id]
    final = runner.submit_review(thread_id="batch", reviewer=OWNER, decision=ReviewDecisionInput(
        review_request_id=state.review_request_id, submission_id="batch-sub-2",
        decisions=[ReviewDecisionItem(action_id=edited.action_id, decision="APPROVE", revision=2,
                                      reviewed_payload_hash=edited.payload_hash)]))
    assert final.status == "RESUMED"
    by_id = {a.action_id: a for a in final.state.draft_actions}
    assert by_id[pending[0].action_id].status == ActionStatus.SUCCESS
    assert by_id[pending[1].action_id].status == ActionStatus.REJECTED
    assert by_id[pending[2].action_id].status == ActionStatus.SUCCESS
    assert by_id[pending[2].action_id].payload.title == "Kiểm thử tải đã sửa"
    assert sorted(ex.calls) == sorted([(pending[0].action_id, 1), (pending[2].action_id, 2)])
    review.close()


# ----------------------------------------------------------------------------- review-fix regressions


def _codes(state):
    return [e.code for e in state.errors]


@pytest.mark.parametrize("field,value", [
    ("action_id", "act-someone-else"),
    ("revision", 7),
    ("approval_id", "appr-someone-else"),
])
def test_f08_output_identity_mismatch_is_not_persisted_or_trusted(tmp_path, field, value):
    _, runner, review, _, ex, _, state = start_pending(tmp_path, executor=Executor(mutate={field: value}))
    action = state.draft_actions[0]
    result = runner.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=body(state))
    final = result.state.draft_actions[0]
    assert len(ex.calls) == 1
    assert final.status == ActionStatus.UNKNOWN_RESULT  # F08 was invoked: never assumed FAILED, never SUCCESS
    assert ErrorCode.UNKNOWN_WRITE_RESULT in _codes(result.state)
    assert result.state.executions == []  # no wrongly-linked execution in state/audit
    assert review.get_execution(action.action_id, action.revision) is None  # claim still STARTED, nothing bound
    assert review.get_execution(action.action_id, 7) is None
    assert review.approvals(state.review_request_id)[0].consumed_at is None
    review.close()


class LaxExecutionStore(InMemoryExecutionStore):
    """Store that does not itself bind approval_id: proves the graph does not trust F08 identity fields."""

    def __init__(self, review):
        super().__init__(review)
        self.saved = []
        self.consumed = []

    def save_execution(self, execution):
        self.saved.append(execution)

    def consume_approval(self, approval_id, *, now):
        self.consumed.append(approval_id)


@pytest.mark.parametrize("field,value", [
    ("action_id", "act-someone-else"),
    ("revision", 7),
    ("approval_id", "appr-someone-else"),
])
def test_graph_itself_rejects_f08_identity_mismatch(tmp_path, field, value):
    mem = InMemoryReviewService()
    store = LaxExecutionStore(mem)
    runner, _, _, ex, _ = make_runner(tmp_path / "lax.sqlite3", review=mem, execution_store=store,
                                      executor=Executor(mutate={field: value}),
                                      llm=ScriptedLLM(list(F05_SCRIPT), [f05()]))
    state = runner.start_turn(thread_id="lax", session_user_id="u-ngan", user_request="task",
                              project_id="proj-web", session_member_id="mem-ngan")
    result = runner.submit_review(thread_id="lax", reviewer=OWNER, decision=body(state))
    assert len(ex.calls) == 1
    assert result.state.draft_actions[0].status == ActionStatus.UNKNOWN_RESULT
    assert store.saved == [] and store.consumed == [] and result.state.executions == []


def test_recovery_after_f08_output_mismatch_never_writes_again(tmp_path):
    db, first, review1, _, ex1, clock, state = start_pending(
        tmp_path, "mismatch-recover", executor=Executor(mutate={"approval_id": "appr-forged"}))
    decision = body(state, submission="mm-sub")
    first.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=decision)
    assert len(ex1.calls) == 1
    # Same process: retrying the submission does not re-run F08.
    first.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=decision)
    assert len(ex1.calls) == 1
    review1.close()

    # Restart with an honest executor: the STARTED claim still blocks a second WRITE.
    second, review2, rv2, ex2, _ = make_runner(db, clock=clock)
    again = second.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=decision)
    assert again.status == "NOT_WAITING" and ex2.calls == []
    action = state.draft_actions[0]
    approval = review2.approvals(state.review_request_id)[0]
    assert review2.claim_execution(action, approval, now=clock.now()) is False
    assert review2.get_execution(action.action_id, action.revision) is None
    assert ex2.calls == []
    review2.close()


def test_recovery_with_started_claim_after_mismatch_reports_unknown(tmp_path):
    """Process dies after the mismatched F08 output (claim STARTED, checkpoint still at wait_review)."""
    db, _, review1, _, _, clock, state = start_pending(tmp_path, "mismatch-crash")
    decision = body(state, submission="mc-sub")
    review1.submit_decisions(decision, reviewer=OWNER, now=clock.now())
    approval = review1.approvals(state.review_request_id)[0]
    assert review1.claim_execution(state.draft_actions[0], approval, now=clock.now())
    review1.close()

    second, review2, rv2, ex2, _ = make_runner(db, clock=clock)
    result = second.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=decision)
    assert result.status == "RESUMED"
    assert result.state.draft_actions[0].status == ActionStatus.UNKNOWN_RESULT
    assert ErrorCode.UNKNOWN_WRITE_RESULT in _codes(result.state)
    assert ex2.calls == [] and rv2.calls == []
    review2.close()


def test_started_claim_stays_unknown_after_approval_expiry(tmp_path):
    db, _, review1, _, _, clock, state = start_pending(tmp_path, "started-expired")
    decision = body(state, submission="se-sub")
    review1.submit_decisions(decision, reviewer=OWNER, now=clock.now())
    approval = review1.approvals(state.review_request_id)[0]
    assert review1.claim_execution(state.draft_actions[0], approval, now=clock.now())
    review1.close()  # crash while F08 was in flight
    clock.advance(25 * 3600)

    second, review2, rv2, ex2, _ = make_runner(db, clock=clock)
    result = second.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=decision)
    assert result.state.draft_actions[0].status == ActionStatus.UNKNOWN_RESULT  # not INVALIDATED (= NO WRITE)
    assert ErrorCode.UNKNOWN_WRITE_RESULT in _codes(result.state)
    assert ex2.calls == [] and rv2.calls == []
    review2.close()


def test_save_execution_rejects_unmatched_claims(tmp_path):
    _, _, review, _, _, clock, state = start_pending(tmp_path, "save-claim")
    review.submit_decisions(body(state, submission="s"), reviewer=OWNER, now=clock.now())
    approval = review.approvals(state.review_request_id)[0]
    action = state.draft_actions[0]

    def execution(**kw):
        values = dict(action_id=action.action_id, revision=action.revision, approval_id=approval.approval_id,
                      attempt_id="att", status=ExecutionAttemptStatus.SUCCESS, request_fingerprint="fp",
                      started_at=clock.now(), finished_at=clock.now())
        values.update(kw)
        return Execution(**values)

    with pytest.raises(ExecutionClaimMismatch):  # claim does not exist yet
        review.save_execution(execution())
    assert review.claim_execution(action, approval, now=clock.now())
    for bad in (dict(approval_id="appr-other"), dict(revision=action.revision + 1),
                dict(action_id="act-other")):
        with pytest.raises(ExecutionClaimMismatch):
            review.save_execution(execution(**bad))
    assert review.get_execution(action.action_id, action.revision) is None
    review.save_execution(execution())
    with pytest.raises(ExecutionClaimMismatch):  # a bound claim is never overwritten
        review.save_execution(execution(attempt_id="att-2", status=ExecutionAttemptStatus.FAILED))
    assert review.get_execution(action.action_id, action.revision).attempt_id == "att"
    # A tampered row whose execution no longer matches its claim is refused on read.
    review._conn.execute("UPDATE hitl_execution_claims SET approval_id = ?", ("appr-tampered",))
    review._conn.commit()
    with pytest.raises(ExecutionClaimMismatch):
        review.get_execution(action.action_id, action.revision)
    review.close()


def test_recovery_rejects_durable_execution_linked_to_other_approval(tmp_path):
    db, _, review1, _, _, clock, state = start_pending(tmp_path, "other-approval")
    decision = body(state, submission="oa-sub")
    review1.submit_decisions(decision, reviewer=OWNER, now=clock.now())
    approval = review1.approvals(state.review_request_id)[0]
    action = state.draft_actions[0]
    foreign = approval.model_copy(update={"approval_id": "appr-foreign"})
    assert review1.claim_execution(action, foreign, now=clock.now())
    review1.save_execution(Execution(action_id=action.action_id, revision=action.revision,
        approval_id="appr-foreign", attempt_id="att-foreign", status=ExecutionAttemptStatus.SUCCESS,
        request_fingerprint="fp", started_at=clock.now(), finished_at=clock.now()))
    review1.close()

    second, review2, rv2, ex2, _ = make_runner(db, clock=clock)
    result = second.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=decision)
    final = result.state.draft_actions[0]
    assert final.status == ActionStatus.UNKNOWN_RESULT
    assert ErrorCode.APPROVAL_INVALID in _codes(result.state)
    assert result.state.executions == []
    assert ex2.calls == [] and rv2.calls == []
    assert review2.approvals(state.review_request_id)[0].consumed_at is None
    review2.close()


def test_recovery_reports_durable_execution_even_after_approval_expiry(tmp_path):
    db, _, review1, _, _, clock, state = start_pending(tmp_path, "expired-after-write")
    decision = body(state, submission="exp-sub")
    review1.submit_decisions(decision, reviewer=OWNER, now=clock.now())
    approval = review1.approvals(state.review_request_id)[0]
    action = state.draft_actions[0]
    assert review1.claim_execution(action, approval, now=clock.now())
    review1.save_execution(Execution(action_id=action.action_id, revision=action.revision,
        approval_id=approval.approval_id, attempt_id="att", status=ExecutionAttemptStatus.SUCCESS,
        request_fingerprint="fp", started_at=clock.now(), finished_at=clock.now()))
    review1.close()  # crash before consume_approval and before Command(resume)
    clock.advance(25 * 3600)

    second, review2, rv2, ex2, _ = make_runner(db, clock=clock)
    result = second.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=decision)
    assert result.state.draft_actions[0].status == ActionStatus.SUCCESS  # not INVALIDATED (= NO WRITE)
    assert [x.attempt_id for x in result.state.executions] == ["att"]
    assert ex2.calls == [] and rv2.calls == []
    assert review2.approvals(state.review_request_id)[0].consumed_at is not None
    review2.close()

    # Verify the backfill itself is durable, not only the in-memory model.
    persisted = SQLiteReviewService(db)
    assert persisted.approvals(state.review_request_id)[0].consumed_at is not None
    persisted.close()


def test_recovery_consume_failure_keeps_durable_success_and_structured_error(tmp_path):
    db, _, review1, _, _, clock, state = start_pending(tmp_path, "consume-fails")
    decision = body(state, submission="cf-sub")
    review1.submit_decisions(decision, reviewer=OWNER, now=clock.now())
    approval = review1.approvals(state.review_request_id)[0]
    action = state.draft_actions[0]
    assert review1.claim_execution(action, approval, now=clock.now())
    review1.save_execution(Execution(action_id=action.action_id, revision=action.revision,
        approval_id=approval.approval_id, attempt_id="att-consume-fails",
        status=ExecutionAttemptStatus.SUCCESS, request_fingerprint="fp",
        started_at=clock.now(), finished_at=clock.now()))
    review1.close()

    review2 = SQLiteReviewService(db)
    store = DelegatingExecutionStore(review2, fail_consume=True)
    second, _, rv2, ex2, _ = make_runner(db, clock=clock, review=review2, execution_store=store)
    result = second.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=decision)
    assert result.state.draft_actions[0].status == ActionStatus.SUCCESS
    assert [x.attempt_id for x in result.state.executions] == ["att-consume-fails"]
    assert ErrorCode.UPSTREAM_ERROR in _codes(result.state)
    assert store.consume_calls == 1 and ex2.calls == [] and rv2.calls == []
    assert review2.approvals(state.review_request_id)[0].consumed_at is None
    review2.close()


def test_recovery_already_consumed_has_no_extra_consume_side_effect(tmp_path):
    db, _, review1, _, _, clock, state = start_pending(tmp_path, "already-consumed")
    decision = body(state, submission="ac-sub")
    review1.submit_decisions(decision, reviewer=OWNER, now=clock.now())
    approval = review1.approvals(state.review_request_id)[0]
    action = state.draft_actions[0]
    assert review1.claim_execution(action, approval, now=clock.now())
    review1.save_execution(Execution(action_id=action.action_id, revision=action.revision,
        approval_id=approval.approval_id, attempt_id="att-consumed",
        status=ExecutionAttemptStatus.SUCCESS, request_fingerprint="fp",
        started_at=clock.now(), finished_at=clock.now()))
    review1.consume_approval(approval.approval_id, now=clock.now())
    consumed_at = review1.approvals(state.review_request_id)[0].consumed_at
    review1.close()

    review2 = SQLiteReviewService(db)
    store = DelegatingExecutionStore(review2)
    second, _, rv2, ex2, _ = make_runner(db, clock=clock, review=review2, execution_store=store)
    result = second.submit_review(thread_id=state.thread_id, reviewer=OWNER, decision=decision)
    assert result.state.draft_actions[0].status == ActionStatus.SUCCESS
    assert store.consume_calls == 0 and ex2.calls == [] and rv2.calls == []
    assert review2.approvals(state.review_request_id)[0].consumed_at == consumed_at
    review2.close()


def test_consume_unknown_approval_raises_typed_error_without_mutation(tmp_path):
    _, _, review, _, _, clock, state = start_pending(tmp_path, "missing-approval")
    review.submit_decisions(body(state, submission="ma-sub"), reviewer=OWNER, now=clock.now())
    before = [a.model_dump(mode="json") for a in review.approvals(state.review_request_id)]
    with pytest.raises(ApprovalNotFoundError):
        review.consume_approval("approval-does-not-exist", now=clock.now())
    after = [a.model_dump(mode="json") for a in review.approvals(state.review_request_id)]
    assert after == before and all(a.consumed_at is None for a in review.approvals(state.review_request_id))
    review.close()


def test_consume_persistence_failure_rolls_back_in_memory_approval(tmp_path, monkeypatch):
    _, _, review, _, _, clock, state = start_pending(tmp_path, "consume-save-fails")
    review.submit_decisions(body(state, submission="csf-sub"), reviewer=OWNER, now=clock.now())
    approval = review.approvals(state.review_request_id)[0]
    action = state.draft_actions[0]
    assert review.claim_execution(action, approval, now=clock.now())
    review.save_execution(Execution(action_id=action.action_id, revision=action.revision,
        approval_id=approval.approval_id, attempt_id="att-save-fails",
        status=ExecutionAttemptStatus.SUCCESS, request_fingerprint="fp",
        started_at=clock.now(), finished_at=clock.now()))

    def fail_save(_review):
        raise OSError("sqlite unavailable")

    monkeypatch.setattr(review, "_save", fail_save)
    with pytest.raises(OSError):
        review.consume_approval(approval.approval_id, now=clock.now())
    assert review.approvals(state.review_request_id)[0].consumed_at is None
    review.close()


def test_consume_refuses_non_approve_decisions(tmp_path):
    # EDIT không còn tạo Approval (xem test_edit_does_not_create_approval_or_complete_group), nên ca EDIT của test
    # tham số hóa cũ không còn bản ghi để consume; bất biến "chỉ APPROVE được consume" giữ nguyên với REJECT.
    _, _, review, _, _, clock, state = start_pending(tmp_path, "consume-reject")
    review.submit_decisions(body(state, "REJECT", submission="sub-REJECT"), reviewer=OWNER, now=clock.now())
    approval = review.approvals(state.review_request_id)[0]
    with pytest.raises(ApprovalConsumptionError):
        review.consume_approval(approval.approval_id, now=clock.now())
    assert review.approvals(state.review_request_id)[0].consumed_at is None
    review.close()


def test_edit_does_not_create_approval_or_complete_group(tmp_path):
    _, _, review, _, _, clock, state = start_pending(tmp_path, "consume-edit")
    action = state.draft_actions[0]
    edited = action.payload.model_copy(update={"title": "edited"})
    # Gọi thẳng service không kèm bản đã qua F07 → fail closed, không đổi gì.
    resp = review.submit_decisions(body(state, "EDIT", submission="sub-EDIT", edited=edited),
                                   reviewer=OWNER, now=clock.now())
    assert resp.action_results[0].safe_error_code == ErrorCode.VALIDATION_FAILED
    assert review.approvals(state.review_request_id) == []
    assert review.get_request(state.review_request_id).status == "PENDING"
    assert review.current_actions(state.review_request_id)[action.action_id].revision == 1
    review.close()


def test_consume_requires_matching_durable_execution(tmp_path):
    _, _, review, _, _, clock, state = start_pending(tmp_path, "consume-needs-execution")
    review.submit_decisions(body(state, submission="missing-ex"), reviewer=OWNER, now=clock.now())
    approval = review.approvals(state.review_request_id)[0]
    action = state.draft_actions[0]
    with pytest.raises(ApprovalConsumptionError):
        review.consume_approval(approval.approval_id, now=clock.now())
    assert review.claim_execution(action, approval, now=clock.now())
    with pytest.raises(ApprovalConsumptionError):  # STARTED is not a durable result
        review.consume_approval(approval.approval_id, now=clock.now())
    assert review.approvals(state.review_request_id)[0].consumed_at is None
    review.close()


def test_consume_refuses_invalidated_or_mismatched_approval(tmp_path):
    _, _, review, _, _, clock, state = start_pending(tmp_path, "consume-mismatch")
    review.submit_decisions(body(state, submission="mismatch-sub"), reviewer=OWNER, now=clock.now())
    approval = review.approvals(state.review_request_id)[0]
    action = state.draft_actions[0]
    foreign = approval.model_copy(update={"approval_id": "approval-foreign"})
    assert review.claim_execution(action, foreign, now=clock.now())
    review.save_execution(Execution(action_id=action.action_id, revision=action.revision,
        approval_id=foreign.approval_id, attempt_id="att-foreign-consume",
        status=ExecutionAttemptStatus.SUCCESS, request_fingerprint="fp",
        started_at=clock.now(), finished_at=clock.now()))
    with pytest.raises(ApprovalConsumptionError):
        review.consume_approval(approval.approval_id, now=clock.now())
    assert review.approvals(state.review_request_id)[0].consumed_at is None

    stored = review._reviews[state.review_request_id]
    stored.approvals[0] = approval.model_copy(update={"invalidated_at": clock.now()})
    review._save(stored)
    with pytest.raises(ApprovalConsumptionError):
        review.consume_approval(approval.approval_id, now=clock.now())
    assert stored.approvals[0].consumed_at is None
    review.close()


def test_two_workflow_threads_share_sqlite_store_without_transaction_interleaving(tmp_path):
    db = tmp_path / "concurrent.sqlite3"
    clock = FakeClock()
    review = SQLiteReviewService(db)
    runners = []
    states = []
    executors = []
    barrier = Barrier(2)
    for index in range(2):
        executor = BarrierExecutor(barrier)
        runner, _, _, executor, _ = make_runner(
            db, clock=clock, review=review,
            executor=executor,
            llm=ScriptedLLM(list(F05_SCRIPT), [f05(title=f"Task {index}")]))
        state = runner.start_turn(thread_id=f"concurrent-{index}", session_user_id="u-ngan",
            user_request=f"Tạo task {index}", project_id="proj-web", session_member_id="mem-ngan")
        runners.append(runner)
        states.append(state)
        executors.append(executor)

    def approve(index):
        return runners[index].submit_review(thread_id=states[index].thread_id, reviewer=OWNER,
            decision=body(states[index], submission=f"concurrent-sub-{index}"))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(approve, range(2)))

    assert [r.state.draft_actions[0].status for r in results] == [ActionStatus.SUCCESS] * 2
    assert [len(ex.calls) for ex in executors] == [1, 1]
    for state in states:
        approval = review.approvals(state.review_request_id)[0]
        action = state.draft_actions[0]
        assert approval.consumed_at is not None
        execution = review.get_execution(action.action_id, action.revision)
        assert execution is not None and execution.approval_id == approval.approval_id
    review.close()

    reopened = SQLiteReviewService(db)
    assert all(reopened.approvals(state.review_request_id)[0].consumed_at is not None for state in states)
    reopened.close()


def test_edit_validator_exception_fails_closed(tmp_path):
    validator = RaisingAfterEditValidator(known_member_ids=KNOWN_MEMBERS)
    _, runner, review, rv, ex, _, state = start_pending(tmp_path, "edit-raise", validator=validator)
    old = state.draft_actions[0]
    edited = old.payload.model_copy(update={"title": "Đã sửa"})
    result = runner.submit_review(thread_id=state.thread_id, reviewer=OWNER,
                                  decision=body(state, "EDIT", edited=edited))
    # Ngữ nghĩa mới: F07 lỗi khi kiểm bản sửa → fail closed TẠI LÚC SỬA: bản hợp lệ trước đó giữ nguyên và vẫn chờ
    # duyệt (không INVALIDATED cả action, không resume); lý do lưu để UI hiển thị.
    assert result.status == "WAITING"
    assert result.response.action_results[0].safe_error_code == ErrorCode.UPSTREAM_ERROR
    [kept] = review.current_actions(state.review_request_id).values()
    assert (kept.revision, kept.payload_hash) == (1, old.payload_hash)
    assert review.get_request(state.review_request_id).payload_hashes[old.action_id] == old.payload_hash
    assert review.edit_history(state.review_request_id) == []
    [why] = review.edit_rejections(state.review_request_id).values()
    assert why.base_revision == 1 and why.errors[0].code == ErrorCode.UPSTREAM_ERROR
    assert runner.graph.get_state(runner._config(state.thread_id)).next == ("wait_review",)
    assert len(review._reviews) == 1  # no new review request
    assert review.approvals(state.review_request_id) == []
    assert ex.calls == [] and rv.calls == []
    review.close()


def test_port_compatibility_review_only_service_and_separate_store(tmp_path):
    mem = InMemoryReviewService()
    assert isinstance(mem, ReviewServicePort)  # Agent ngày 3 F06 still satisfies the review port
    assert not isinstance(mem, ExecutionStorePort)
    sqlite_review = SQLiteReviewService(tmp_path / "compat.sqlite3")
    assert isinstance(sqlite_review, ReviewServicePort) and isinstance(sqlite_review, ExecutionStorePort)
    sqlite_review.close()
    assert isinstance(Executor(), ExecutorPort)
    assert ExecutorPort.execute_approved_action.__annotations__["return"] in (Execution, "Execution")

    # F08 configured but the review service cannot persist execution claims → fail closed, no WRITE.
    runner, _, rv, ex, _ = make_runner(tmp_path / "nostore.sqlite3", review=InMemoryReviewService(),
                                       llm=ScriptedLLM(list(F05_SCRIPT), [f05()]))
    state = runner.start_turn(thread_id="nostore", session_user_id="u-ngan", user_request="task",
                              project_id="proj-web", session_member_id="mem-ngan")
    result = runner.submit_review(thread_id="nostore", reviewer=OWNER, decision=body(state))
    assert result.state.draft_actions[0].status == ActionStatus.INVALIDATED
    assert ErrorCode.UPSTREAM_ERROR in _codes(result.state) and ex.calls == [] and rv.calls == []

    # Review-only F06 + explicit ExecutionStorePort works end to end.
    mem = InMemoryReviewService()
    store = InMemoryExecutionStore(mem)
    assert isinstance(store, ExecutionStorePort)
    runner, _, rv, ex, _ = make_runner(tmp_path / "store.sqlite3", review=mem, execution_store=store,
                                       llm=ScriptedLLM(list(F05_SCRIPT), [f05()]))
    state = runner.start_turn(thread_id="store", session_user_id="u-ngan", user_request="task",
                              project_id="proj-web", session_member_id="mem-ngan")
    result = runner.submit_review(thread_id="store", reviewer=OWNER, decision=body(state))
    assert result.state.draft_actions[0].status == ActionStatus.SUCCESS and len(ex.calls) == 1
    assert mem.approvals(state.review_request_id)[0].consumed_at is not None
