"""Test backend sandbox của UI (Nhánh 4). Không cần Streamlit."""
from datetime import datetime, timedelta, timezone

import pytest

from shared.models import (ActionStatus, ApproverRole, ErrorCode, ReviewDecision, ReviewDecisionInput, ReviewDecisionItem,
                           REVIEW_TTL)
from ui.demo_backend import BackendError, DemoBackend, SandboxSessionStore, load_fixture, request_fingerprint
from ui.demo_backend.fixtures import check_fixture
from ui.demo_backend.session import ActorContext

P = 'proj-taskmate-demo'
OWNER, MEMBER, OTHER_OWNER = 'demo-user-an', 'demo-user-binh', 'demo-user-dung'
ACTION, REVIEW = 'act-demo-0001', 'rr-demo-0001'


@pytest.fixture
def backend():
    return DemoBackend.from_fixture()


def review_of(view, action_id=ACTION):
    """Review chứa action (có nhiều review: proposal mẫu F05, lô F02 mẫu, đề xuất từ chat)."""
    return next(g.review for g in view.groups if any(av.action.action_id == action_id for av in g.actions))


def decide(backend, token, decision='APPROVE', *, submission_id='sub-1', action_id=ACTION, **override):
    view = backend.get_review_view(token)
    a = view.find(action_id).action
    item = dict(action_id=a.action_id, decision=decision, revision=a.revision, reviewed_payload_hash=a.payload_hash)
    item.update(override)
    body = ReviewDecisionInput(review_request_id=review_of(view, action_id).review_request_id,
                               submission_id=submission_id, decisions=[ReviewDecisionItem(**item)])
    return backend.submit_review_decisions(token, body)


# ------------------------------------------------------------------ mock JSON theo schema chung

def test_fixture_parses_with_shared_models_and_hash_is_valid():
    fx = load_fixture()
    assert check_fixture(fx) == []
    action = next(a for a in fx.proposed_actions if a.action_id == ACTION)
    assert action.hash_is_valid(), f'hash đúng: {action.expected_payload_hash()}'
    assert action.status == ActionStatus.PENDING_REVIEW
    rr = next(r for r in fx.review_requests if r.review_request_id == REVIEW)
    assert rr.payload_hashes[ACTION] == action.payload_hash


def test_sandbox_reissues_review_with_24h_ttl(backend):
    t = backend.login_sandbox(OWNER, P)
    rr = backend.get_review_view(t).review
    assert rr.status == 'PENDING'
    assert rr.expires_at - rr.issued_at == REVIEW_TTL
    assert rr.expires_at > datetime.now(timezone.utc)


# ------------------------------------------------------------------ phiên giả lập

def test_login_rejects_actor_outside_project(backend):
    with pytest.raises(BackendError) as e:
        backend.login_sandbox(OTHER_OWNER, P)
    assert e.value.error.code == ErrorCode.FORBIDDEN
    with pytest.raises(BackendError) as e:
        backend.login_sandbox('ke-gia-mao', P)
    assert e.value.error.code == ErrorCode.NOT_FOUND


def test_actor_comes_from_session_not_from_ui(backend):
    t = backend.login_sandbox(MEMBER, P)
    ctx = backend.whoami(t)
    assert (ctx.actor_id, ctx.project_id, ctx.taskmate_role, ctx.is_simulated) == (MEMBER, P, ApproverRole.MEMBER, True)


@pytest.mark.parametrize('bad', [None, '', 'token-bia', 123])
def test_invalid_token_is_auth_failed(backend, bad):
    with pytest.raises(BackendError) as e:
        backend.get_review_view(bad)
    assert e.value.error.code == ErrorCode.AUTH_FAILED


def test_logout_revokes_token(backend):
    t = backend.login_sandbox(OWNER, P)
    backend.logout(t)
    with pytest.raises(BackendError):
        backend.whoami(t)


def test_session_expires():
    store = SandboxSessionStore(ttl=timedelta(minutes=1))
    ctx = ActorContext('a', 'A', 'p', 'P', 'm', ApproverRole.MEMBER, 'member')
    now = datetime(2026, 11, 19, tzinfo=timezone.utc)
    token, _ = store.create(ctx, now=now)
    assert store.get(token, now=now + timedelta(seconds=59)) is not None
    assert store.get(token, now=now + timedelta(minutes=1)) is None


def test_store_does_not_keep_raw_token(backend):
    t = backend.login_sandbox(OWNER, P)
    assert t not in backend._sessions._by_digest  # chỉ lưu SHA-256 của token


# ------------------------------------------------------------------ review / quyết định

def test_review_page_shows_pending_proposal(backend):
    view = backend.get_review_view(backend.login_sandbox(MEMBER, P))
    assert view.review.review_request_id == REVIEW
    av = view.actions[0]
    assert av.action.action_id == ACTION and av.action.status == ActionStatus.PENDING_REVIEW
    assert av.required_role == ApproverRole.OWNER
    assert av.role_ok is False and av.can_decide is False
    assert av.assignee_names == ['Lê Minh Chi']


def test_body_with_actor_id_is_rejected(backend):
    t = backend.login_sandbox(MEMBER, P)
    a = backend.get_review_view(t).actions[0].action
    forged = {'review_request_id': REVIEW, 'submission_id': 's-forged', 'actor_id': OWNER,
              'decisions': [{'action_id': ACTION, 'decision': 'APPROVE', 'revision': a.revision,
                             'reviewed_payload_hash': a.payload_hash}]}
    with pytest.raises(BackendError) as e:
        backend.submit_review_decisions(t, forged)
    assert e.value.error.code == ErrorCode.VALIDATION_FAILED
    assert 'actor_id' in e.value.error.details['fields']
    assert backend.get_review_view(t).actions[0].action.status == ActionStatus.PENDING_REVIEW


def test_member_cannot_approve_owner_required_action(backend):
    t = backend.login_sandbox(MEMBER, P)
    resp = decide(backend, t)
    assert resp.status == 'REJECTED'
    assert resp.action_results[0].safe_error_code == ErrorCode.FORBIDDEN
    assert backend.get_review_view(t).actions[0].action.status == ActionStatus.PENDING_REVIEW


def test_owner_approves_and_approval_uses_session_actor(backend):
    t = backend.login_sandbox(OWNER, P)
    resp = decide(backend, t)
    # APPROVE → F07 revalidate → Executor MOCK: review chỉ có 1 action nên luồng chạy tiếp (RESUMED).
    assert resp.status == 'ACCEPTED' and resp.resume_status == 'RESUMED'
    assert resp.action_results[0].decision_status == 'SUCCESS'
    result = backend.get_result_view(t)
    av = result.find(ACTION)
    assert av.action.status == ActionStatus.SUCCESS
    apv = av.approvals[0]
    assert apv.actor_id == OWNER and apv.permission_snapshot.actor_id == OWNER
    assert apv.reviewed_payload_hash == av.action.payload_hash
    assert apv.expires_at is not None and apv.consumed_at is not None  # Executor đã dùng approval
    assert av.execution.readback.confirmed is True
    assert result.status_counts == {'SUCCESS': 1, 'PENDING_REVIEW': 3}
    assert review_of(backend.get_review_view(t)).status == 'COMPLETED'


def test_reject_creates_reject_approval(backend):
    t = backend.login_sandbox(OWNER, P)
    assert decide(backend, t, 'REJECT').action_results[0].decision_status == 'REJECTED'
    av = backend.get_result_view(t).find(ACTION)
    apv = av.approvals[0]
    assert apv.decision.value == 'REJECT' and apv.expires_at is None
    assert av.execution is None and backend._state[P].svc.store.write_calls == []   # REJECT: không ghi


def test_same_submission_id_is_idempotent(backend):
    t = backend.login_sandbox(OWNER, P)
    first = decide(backend, t, submission_id='sub-x')
    again = decide(backend, t, submission_id='sub-x')
    assert again.status == 'ALREADY_PROCESSED'
    assert again.action_results == first.action_results
    assert len(backend.get_result_view(t).find(ACTION).approvals) == 1
    assert len(backend._state[P].svc.store.write_calls) == 1          # không ghi lần hai


def test_stale_hash_or_revision_rejected(backend):
    t = backend.login_sandbox(OWNER, P)
    assert decide(backend, t, reviewed_payload_hash='0' * 64).action_results[0].safe_error_code == ErrorCode.APPROVAL_INVALID
    assert decide(backend, t, submission_id='sub-2', revision=2).action_results[0].safe_error_code == ErrorCode.APPROVAL_INVALID


def test_edit_without_change_is_rejected(backend):
    t = backend.login_sandbox(OWNER, P)
    a = backend.get_review_view(t).find(ACTION).action
    body = ReviewDecisionInput(review_request_id=REVIEW, submission_id='sub-e', decisions=[ReviewDecisionItem(
        action_id=ACTION, decision='EDIT', revision=1, reviewed_payload_hash=a.payload_hash,
        edited_payload=a.payload.model_copy())])
    assert backend.submit_review_decisions(t, body).action_results[0].safe_error_code == ErrorCode.VALIDATION_FAILED
    assert backend.get_review_view(t).find(ACTION).action.revision == 1


def test_project_scope_isolated(backend):
    t = backend.login_sandbox(OTHER_OWNER, 'proj-marketing-demo')
    assert backend.get_review_view(t).review is None
    body = ReviewDecisionInput(review_request_id=REVIEW, submission_id='sub-s', decisions=[ReviewDecisionItem(
        action_id=ACTION, decision='APPROVE', revision=1, reviewed_payload_hash='a' * 64)])
    with pytest.raises(BackendError) as e:
        backend.submit_review_decisions(t, body)
    assert e.value.error.code == ErrorCode.NOT_FOUND


def test_expired_review_blocks_decision(backend):
    t = backend.login_sandbox(OWNER, P)
    st_ = backend._state[P]
    past = datetime.now(timezone.utc) - timedelta(hours=25)
    st_.reviews[REVIEW] = st_.reviews[REVIEW].model_copy(update={'issued_at': past, 'expires_at': past + REVIEW_TTL})
    view = backend.get_review_view(t)
    assert review_of(view).status == 'EXPIRED'
    assert view.find(ACTION).action.status == ActionStatus.EXPIRED
    with pytest.raises(BackendError) as e:
        decide(backend, t)
    assert e.value.error.code == ErrorCode.APPROVAL_INVALID


def test_views_are_copies(backend):
    t = backend.login_sandbox(OWNER, P)
    backend.get_review_view(t).find(ACTION).action.status = ActionStatus.APPROVED
    assert backend.get_review_view(t).find(ACTION).action.status == ActionStatus.PENDING_REVIEW


def test_chat_mock_reports_pending(backend):
    t = backend.login_sandbox(MEMBER, P)
    assert len(backend.get_chat(t)) == 3
    reply = backend.send_chat(t, 'Tình hình?')
    assert 'PENDING_REVIEW' in reply
    with pytest.raises(BackendError):
        backend.send_chat(t, '   ')


# ------------------------------------------------------------------ idempotency theo fingerprint (D25)

def test_same_submission_id_different_decision_is_conflict(backend):
    t = backend.login_sandbox(OWNER, P)
    first = decide(backend, t, 'APPROVE', submission_id='sub-fp')
    again = decide(backend, t, 'REJECT', submission_id='sub-fp')   # cùng ID, khác nội dung
    assert first.status == 'ACCEPTED'
    assert again.status == 'CONFLICT' and again.action_results == []
    res = backend.get_result_view(t)
    assert res.find(ACTION).action.status == ActionStatus.SUCCESS     # quyết định đầu giữ nguyên
    assert len(res.find(ACTION).approvals) == 1
    assert any(e.event_type == 'f06.review.conflict' for e in res.audit_events)


def test_same_submission_id_from_other_actor_is_conflict(backend):
    owner = backend.login_sandbox(OWNER, P)
    member = backend.login_sandbox(MEMBER, P)
    decide(backend, member, submission_id='sub-shared')            # member bị FORBIDDEN nhưng vẫn ghi sổ
    assert decide(backend, owner, submission_id='sub-shared').status == 'CONFLICT'
    assert backend.get_review_view(owner).actions[0].action.status == ActionStatus.PENDING_REVIEW


def test_conflict_audit_does_not_leak_other_project_fingerprint(backend):
    """Regression: CONFLICT do actor/project khác dùng lại submission_id không được ghi fingerprint
    request của project kia vào audit (hiển thị ở Result) của project hiện tại."""
    owner = backend.login_sandbox(OWNER, P)
    decide(backend, owner, submission_id='sub-cross')
    other = backend.login_sandbox(OTHER_OWNER, 'proj-marketing-demo')
    body = ReviewDecisionInput(review_request_id=REVIEW, submission_id='sub-cross', decisions=[ReviewDecisionItem(
        action_id=ACTION, decision='REJECT', revision=1, reviewed_payload_hash='b' * 64)])
    assert backend.submit_review_decisions(other, body).status == 'CONFLICT'
    conflicts = [e for e in backend.get_result_view(other).audit_events if e.event_type == 'f06.review.conflict']
    assert len(conflicts) == 1 and conflicts[0].before_fingerprint is None
    assert all(e.event_type != 'f06.review.conflict' for e in backend.get_result_view(owner).audit_events)
    assert backend.get_result_view(owner).find(ACTION).action.status == ActionStatus.SUCCESS


def test_conflict_audit_keeps_fingerprint_for_same_actor(backend):
    t = backend.login_sandbox(OWNER, P)
    decide(backend, t, 'APPROVE', submission_id='sub-own')
    decide(backend, t, 'REJECT', submission_id='sub-own')
    ev = next(e for e in backend.get_result_view(t).audit_events if e.event_type == 'f06.review.conflict')
    assert ev.before_fingerprint is not None and ev.before_fingerprint != ev.after_fingerprint


def test_submitted_at_does_not_change_fingerprint(backend):
    t = backend.login_sandbox(OWNER, P)
    a = backend.get_review_view(t).actions[0].action
    item = ReviewDecisionItem(action_id=ACTION, decision='APPROVE', revision=1, reviewed_payload_hash=a.payload_hash)
    b1 = ReviewDecisionInput(review_request_id=REVIEW, submission_id='s', decisions=[item],
                             submitted_at=datetime(2026, 11, 19, 1, tzinfo=timezone.utc))
    b2 = b1.model_copy(update={'submitted_at': datetime(2026, 11, 19, 2, tzinfo=timezone.utc), 'submission_id': 'x'})
    b3 = b1.model_copy(update={'decisions': [item.model_copy(update={'decision': ReviewDecision.REJECT})]})
    assert request_fingerprint(b1) == request_fingerprint(b2) != request_fingerprint(b3)
    assert backend.submit_review_decisions(t, b1).status == 'ACCEPTED'
    assert backend.submit_review_decisions(t, b1.model_copy(update={'submitted_at': None})).status == 'ALREADY_PROCESSED'


def test_fingerprint_ignores_decision_order():
    mk = lambda aid: ReviewDecisionItem(action_id=aid, decision='REJECT', revision=1, reviewed_payload_hash='a' * 64)
    x = ReviewDecisionInput(review_request_id=REVIEW, submission_id='s', decisions=[mk('a1'), mk('a2')])
    y = ReviewDecisionInput(review_request_id=REVIEW, submission_id='s', decisions=[mk('a2'), mk('a1')])
    assert request_fingerprint(x) == request_fingerprint(y)


# ------------------------------------------------------------------ reset: quyền + phạm vi

def test_member_cannot_reset(backend):
    owner = backend.login_sandbox(OWNER, P)
    decide(backend, owner)
    member = backend.login_sandbox(MEMBER, P)
    assert backend.describe_reset(member).allowed is False
    with pytest.raises(BackendError) as e:
        backend.reset_project(member)
    assert e.value.error.code == ErrorCode.FORBIDDEN
    assert backend.get_result_view(owner).find(ACTION).action.status == ActionStatus.SUCCESS


def test_reset_scope_and_isolation(backend):
    owner = backend.login_sandbox(OWNER, P)
    member = backend.login_sandbox(MEMBER, P)
    other_project = backend.login_sandbox(OTHER_OWNER, 'proj-marketing-demo')
    backend.send_chat(member, 'xin chào')
    old_rr = backend.get_review_view(member).review.review_request_id
    first = decide(backend, owner, submission_id='sub-before-reset')

    scope = backend.describe_reset(owner)
    assert scope.other_active_sessions == 1                       # chỉ đếm phiên khác CÙNG project
    res = backend.reset_project(owner)
    assert res.epoch == 1 and res.other_active_sessions == 1

    # Có reset: proposal về PENDING, approval cũ biến mất, review mới có ID mới.
    view = backend.get_review_view(member)
    assert view.actions[0].action.status == ActionStatus.PENDING_REVIEW and view.actions[0].approvals == []
    assert view.review.review_request_id != old_rr and view.review.status == 'PENDING'
    # Không reset: phiên + chat của phiên khác, project khác, audit log.
    assert backend.whoami(member).actor_id == MEMBER
    assert any(m['content'] == 'xin chào' for m in backend.get_chat(member))
    assert backend.whoami(other_project).project_id == 'proj-marketing-demo'
    audit = backend.get_result_view(owner).audit_events
    assert any(e.event_type == 'f06.review.decision' for e in audit)       # sự kiện trước reset vẫn còn
    assert any(e.event_type == 'demo.reset' and e.result.startswith('OK') for e in audit)

    # Form cũ (review_request_id cũ) ở phiên khác không thể gửi vào review mới.
    a = view.actions[0].action
    stale = ReviewDecisionInput(review_request_id=old_rr, submission_id='sub-stale-tab', decisions=[
        ReviewDecisionItem(action_id=ACTION, decision='APPROVE', revision=1, reviewed_payload_hash=a.payload_hash)])
    with pytest.raises(BackendError) as e:
        backend.submit_review_decisions(owner, stale)
    assert e.value.error.code == ErrorCode.STALE_STATE

    # Replay request trước reset: trả kết quả cũ, KHÔNG áp dụng lại vào review mới.
    replay = backend.submit_review_decisions(owner, ReviewDecisionInput(
        review_request_id=old_rr, submission_id='sub-before-reset', decisions=stale.decisions))
    assert replay.status == 'ALREADY_PROCESSED' and replay.action_results == first.action_results
    assert backend.get_review_view(owner).actions[0].action.status == ActionStatus.PENDING_REVIEW

    # Review mới vẫn duyệt bình thường.
    assert decide(backend, owner, submission_id='sub-after-reset').status == 'ACCEPTED'


def test_reset_does_not_touch_other_project(backend):
    owner = backend.login_sandbox(OWNER, P)
    other = backend.login_sandbox(OTHER_OWNER, 'proj-marketing-demo')
    backend.reset_project(other)
    assert backend.describe_reset(owner).epoch == 0
    assert backend.get_review_view(owner).review.review_request_id == REVIEW
