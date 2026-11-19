"""Test backend sandbox của UI (Nhánh 4). Không cần Streamlit."""
from datetime import datetime, timedelta, timezone

import pytest

from shared.models import (ActionStatus, ApproverRole, ErrorCode, Priority, ReviewDecisionInput, ReviewDecisionItem,
                           REVIEW_TTL)
from ui.demo_backend import BackendError, DemoBackend, SandboxSessionStore, load_fixture
from ui.demo_backend.fixtures import check_fixture
from ui.demo_backend.session import ActorContext

P = 'proj-taskmate-demo'
OWNER, MEMBER, OTHER_OWNER = 'demo-user-an', 'demo-user-binh', 'demo-user-dung'
ACTION, REVIEW = 'act-demo-0001', 'rr-demo-0001'


@pytest.fixture
def backend():
    return DemoBackend.from_fixture()


def decide(backend, token, decision='APPROVE', *, submission_id='sub-1', **override):
    view = backend.get_review_view(token)
    a = view.actions[0].action
    item = dict(action_id=a.action_id, decision=decision, revision=a.revision, reviewed_payload_hash=a.payload_hash)
    item.update(override)
    body = ReviewDecisionInput(review_request_id=view.review.review_request_id, submission_id=submission_id,
                               decisions=[ReviewDecisionItem(**item)])
    return backend.submit_review_decisions(token, body)


# ------------------------------------------------------------------ mock JSON theo schema chung

def test_fixture_parses_with_shared_models_and_hash_is_valid():
    fx = load_fixture()
    assert check_fixture(fx) == []
    action = fx.proposed_actions[0]
    assert action.hash_is_valid(), f'hash đúng: {action.expected_payload_hash()}'
    assert action.status == ActionStatus.PENDING_REVIEW
    assert fx.review_requests[0].payload_hashes[ACTION] == action.payload_hash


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
    assert resp.status == 'ACCEPTED' and resp.resume_status == 'WAITING'
    assert resp.action_results[0].decision_status == 'APPROVED'
    result = backend.get_result_view(t)
    av = result.actions[0]
    assert av.action.status == ActionStatus.APPROVED
    apv = av.approvals[0]
    assert apv.actor_id == OWNER and apv.permission_snapshot.actor_id == OWNER
    assert apv.reviewed_payload_hash == av.action.payload_hash
    assert apv.expires_at is not None and apv.consumed_at is None  # chưa thực thi
    assert result.status_counts == {'APPROVED': 1}
    assert backend.get_review_view(t).review.status == 'COMPLETED'


def test_reject_creates_reject_approval(backend):
    t = backend.login_sandbox(OWNER, P)
    assert decide(backend, t, 'REJECT').action_results[0].decision_status == 'REJECTED'
    apv = backend.get_result_view(t).actions[0].approvals[0]
    assert apv.decision.value == 'REJECT' and apv.expires_at is None


def test_same_submission_id_is_idempotent(backend):
    t = backend.login_sandbox(OWNER, P)
    first = decide(backend, t, submission_id='sub-x')
    again = decide(backend, t, submission_id='sub-x')
    assert again.status == 'ALREADY_PROCESSED'
    assert again.action_results == first.action_results
    assert len(backend.get_result_view(t).actions[0].approvals) == 1


def test_stale_hash_or_revision_rejected(backend):
    t = backend.login_sandbox(OWNER, P)
    assert decide(backend, t, reviewed_payload_hash='0' * 64).action_results[0].safe_error_code == ErrorCode.APPROVAL_INVALID
    assert decide(backend, t, submission_id='sub-2', revision=2).action_results[0].safe_error_code == ErrorCode.APPROVAL_INVALID


def test_edit_not_supported_yet(backend):
    t = backend.login_sandbox(OWNER, P)
    a = backend.get_review_view(t).actions[0].action
    body = ReviewDecisionInput(review_request_id=REVIEW, submission_id='sub-e', decisions=[ReviewDecisionItem(
        action_id=ACTION, decision='EDIT', revision=1, reviewed_payload_hash=a.payload_hash,
        edited_payload=a.payload.model_copy(update={'priority': Priority.LOW}))])
    assert backend.submit_review_decisions(t, body).action_results[0].safe_error_code == ErrorCode.VALIDATION_FAILED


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
    assert view.review.status == 'EXPIRED'
    assert view.actions[0].action.status == ActionStatus.EXPIRED
    with pytest.raises(BackendError) as e:
        decide(backend, t)
    assert e.value.error.code == ErrorCode.APPROVAL_INVALID


def test_reset_restores_pending(backend):
    t = backend.login_sandbox(OWNER, P)
    decide(backend, t)
    backend.reset_project(t)
    assert backend.get_review_view(t).actions[0].action.status == ActionStatus.PENDING_REVIEW


def test_views_are_copies(backend):
    t = backend.login_sandbox(OWNER, P)
    backend.get_review_view(t).actions[0].action.status = ActionStatus.APPROVED
    assert backend.get_review_view(t).actions[0].action.status == ActionStatus.PENDING_REVIEW


def test_chat_mock_reports_pending(backend):
    t = backend.login_sandbox(MEMBER, P)
    assert len(backend.get_chat(t)) == 2
    reply = backend.send_chat(t, 'Tình hình?')
    assert 'PENDING_REVIEW' in reply
    with pytest.raises(BackendError):
        backend.send_chat(t, '   ')
