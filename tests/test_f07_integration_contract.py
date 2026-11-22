"""Hợp đồng đầu-cuối F07 không cần Plane thật:

ProposedAction (UPDATE có before_state_fingerprint; CREATE có Cycle) → validate_proposal → ReviewRequest
→ process_review_decisions(APPROVE) → revalidate_approved_action → F08.

`f08_gate` là đúng quy ước bên gọi đã ghi trong validator.revalidate: chỉ gọi executor khi revalidate passed.
Executor ở đây là spy (đếm lần gọi). Phần gọi executor.service thật tự skip khi module chưa có / chạm credential.
"""
from __future__ import annotations

import importlib
import pathlib
from datetime import timedelta

import pytest

from f07_helpers import HA, NOW, OWNER_CTX, P, SCHEMA, WORK_ITEMS, actor, member, page, ref, wi
from shared.errors import PolicyRuleId
from shared.models import (
    ActionStatus,
    ApproverRole,
    CreateWorkItemPayload,
    ProposedAction,
    REVIEW_TTL,
    ReviewRequest,
    UpdateWorkItemPayload,
)
from shared.hashing import compute_payload_hash
from validator.approval import InMemorySubmissionStore, process_review_decisions
from validator.context import InMemoryPlaneSnapshot
from validator.fingerprint import compute_work_item_fingerprint
from validator.proposal import validate_proposal
from validator.revalidate import revalidate_approved_action

APPROVAL, STALE = PolicyRuleId.APPROVAL_001.value, PolicyRuleId.STALE_001.value
ISSUED = NOW - timedelta(minutes=30)
LATER = NOW + timedelta(minutes=20)          # thời điểm F08 chạy, sau khi duyệt
WI16 = next(w for w in WORK_ITEMS if w.work_item_id == 'wi-16')
MEMBERS = [member('m-hung', role='admin'), member('m-ha'), member('m-khoa')]
REQUESTERS = {'act-upd': 'm-ha', 'act-new': 'm-ha'}


def plane(work_items=None, *, members=None):
    return InMemoryPlaneSnapshot(P, members=page(members or MEMBERS),
                                 cycles=page([ref('c-s12', 'CYCLE')]), labels=page([ref('l-backend', 'LABEL')]),
                                 states=page([ref('s-todo', 'STATE')]),
                                 work_items=page(work_items if work_items is not None else WORK_ITEMS))


def draft(payload, action_id, fingerprint=None) -> ProposedAction:
    h = compute_payload_hash(action_id=action_id, project_id=P, operation=payload.operation, revision=1,
                             payload=payload)
    return ProposedAction(action_id=action_id, project_id=P, source_feature='F05', operation=payload.operation,
                          payload=payload, read_complete=True, assignment_resolution='UNASSIGNED',
                          before_state_fingerprint=fingerprint, revision=1, payload_hash=h, status='DRAFT',
                          created_at=NOW)


class SpyExecutor:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def __call__(self, action, approval) -> str:
        self.calls.append((action.action_id, action.revision))
        return 'SUCCESS'


def f08_gate(action, approval, approver, snapshot, review, executor, *, now=LATER):
    """Quy ước bên gọi (validator/revalidate.py): fail → INVALIDATED + invalidated_at, KHÔNG gọi F08."""
    if approval is None:
        return None, None
    rv = revalidate_approved_action(action, approval, approver, snapshot, now=now,
                                    required_role=review.required_roles_by_action[action.action_id],
                                    review_expires_at=review.expires_at,
                                    requester_member_id=REQUESTERS[action.action_id],
                                    review_request_id=review.review_request_id, current_review=review)
    if not rv.passed:
        return rv, None
    return rv, executor(action, approval)


@pytest.fixture()
def flow():
    """Agent đề xuất (m-ha) → F07 validate → F06 tạo ReviewRequest."""
    upd = draft(UpdateWorkItemPayload(work_item_id='wi-16', title='Sửa lỗi đăng nhập bằng OTP'), 'act-upd',
                fingerprint=compute_work_item_fingerprint(WI16))
    new = draft(CreateWorkItemPayload(title='Màn hình lịch sử đơn hàng', cycle_id='c-s12', priority='medium'),
                'act-new')
    actions, roles = {}, {}
    for a in (upd, new):
        res = validate_proposal(a, HA, plane(), now=NOW)
        assert res.passed, res.errors
        actions[a.action_id] = a.model_copy(update={'status': ActionStatus.PENDING_REVIEW})
        roles[a.action_id] = res.required_role
    assert roles == {'act-upd': ApproverRole.MEMBER, 'act-new': ApproverRole.OWNER}  # CREATE + Cycle cần Owner
    review = ReviewRequest(review_request_id='rr-1', thread_id='thr-1', action_ids=list(actions),
                           payload_hashes={k: a.payload_hash for k, a in actions.items()},
                           required_roles_by_action=roles, review_summary='2 đề xuất', status='PENDING',
                           issued_at=ISSUED, expires_at=ISSUED + REVIEW_TTL)
    return review, actions, InMemorySubmissionStore()


def decide(review, actions, store, who, *items, sid='sub-1', **extra):
    body = {'review_request_id': review.review_request_id, 'submission_id': sid, **extra,
            'decisions': [{'action_id': a.action_id, 'decision': d, 'revision': a.revision,
                           'reviewed_payload_hash': a.payload_hash} for a, d in items]}
    return process_review_decisions(body, who, review, actions, plane(), store, now=NOW, requesters=REQUESTERS)


# ---------------------------------------------------------------------- đường thành công

def test_end_to_end_happy_path_reaches_executor_once_per_action(flow):
    review, actions, store = flow
    r1, [a_upd], _, actions = decide(review, actions, store, HA, (actions['act-upd'], 'APPROVE'))
    r2, [a_new], resume, actions = decide(review, actions, store, OWNER_CTX, (actions['act-new'], 'APPROVE'),
                                          sid='sub-2')
    assert (r1.status, r2.status, resume.resume_ready, r2.resume_status) == ('ACCEPTED', 'ACCEPTED', True, 'RESUMED')
    spy = SpyExecutor()
    rv1, out1 = f08_gate(actions['act-upd'], a_upd, HA, plane(), review, spy)
    rv2, out2 = f08_gate(actions['act-new'], a_new, OWNER_CTX, plane(), review, spy)
    assert rv1.passed and rv2.passed and out1 == out2 == 'SUCCESS'
    assert spy.calls == [('act-upd', 1), ('act-new', 1)]


# ---------------------------------------------------------------------- không có approval hợp lệ → không tới F08

def test_member_cannot_produce_approval_for_owner_action(flow):
    review, actions, store = flow
    resp, approvals, _, _ = decide(review, actions, store, HA, (actions['act-new'], 'APPROVE'))
    assert approvals == [] and resp.action_results[0].decision_status == 'FAILED'
    spy = SpyExecutor()
    assert f08_gate(actions['act-new'], None, HA, plane(), review, spy) == (None, None) and spy.calls == []


@pytest.mark.parametrize('case', ['reject', 'consumed', 'invalidated', 'expired', 'other-actor', 'old-revision'])
def test_invalid_approval_never_reaches_executor(flow, case):
    review, actions, store = flow
    decision = 'REJECT' if case == 'reject' else 'APPROVE'
    _, [apr], _, actions = decide(review, actions, store, HA, (actions['act-upd'], decision))
    who, now, action = HA, LATER, actions['act-upd']
    if case == 'reject':
        action = action.model_copy(update={'status': ActionStatus.APPROVED})  # kể cả action bị đặt nhầm trạng thái
    elif case == 'consumed':
        apr = apr.model_copy(update={'consumed_at': LATER - timedelta(minutes=1)})   # dùng lại approval
    elif case == 'invalidated':
        apr = apr.model_copy(update={'invalidated_at': LATER - timedelta(minutes=1)})
    elif case == 'expired':
        now = review.expires_at + timedelta(seconds=1)
    elif case == 'other-actor':
        who = actor('m-khoa')                                                       # session khác người duyệt
    else:  # old-revision: payload bị sửa sau duyệt (revision 2, hash mới) nhưng dùng approval của revision 1
        edited = UpdateWorkItemPayload(work_item_id='wi-16', title='Bị tráo sau khi duyệt')
        action = action.model_copy(update={'payload': edited, 'revision': 2, 'payload_hash': compute_payload_hash(
            action_id='act-upd', project_id=P, operation='UPDATE_WORK_ITEM', revision=2, payload=edited)})
    spy = SpyExecutor()
    rv, out = f08_gate(action, apr, who, plane(), review, spy, now=now)
    assert not rv.passed and APPROVAL in rv.policy_rule_ids and out is None and spy.calls == []


def test_approval_cannot_be_reused_after_executor_consumes_it(flow):
    review, actions, store = flow
    _, [apr], _, actions = decide(review, actions, store, HA, (actions['act-upd'], 'APPROVE'))
    spy = SpyExecutor()
    assert f08_gate(actions['act-upd'], apr, HA, plane(), review, spy)[1] == 'SUCCESS'
    consumed = apr.model_copy(update={'consumed_at': LATER})   # F08 đặt consumed_at khi claim
    rv, out = f08_gate(actions['act-upd'], consumed, HA, plane(), review, spy, now=LATER + timedelta(minutes=1))
    assert not rv.passed and out is None and len(spy.calls) == 1


# ---------------------------------------------------------------------- TOCTOU

def test_fingerprint_drift_is_stale_and_executor_not_called(flow):
    review, actions, store = flow
    _, [apr], _, actions = decide(review, actions, store, HA, (actions['act-upd'], 'APPROVE'))
    edited_meanwhile = [w.model_copy(update={'title': 'Người khác vừa sửa', 'updated_at': NOW + timedelta(minutes=5)})
                        if w.work_item_id == 'wi-16' else w for w in WORK_ITEMS]
    spy = SpyExecutor()
    rv, out = f08_gate(actions['act-upd'], apr, HA, plane(edited_meanwhile), review, spy)
    assert rv.policy_rule_ids == [STALE] and out is None and spy.calls == []


def test_duplicate_appearing_before_create_is_stale(flow):
    review, actions, store = flow
    _, [apr], _, actions = decide(review, actions, store, OWNER_CTX, (actions['act-new'], 'APPROVE'))
    spy = SpyExecutor()
    rv, _ = f08_gate(actions['act-new'], apr, OWNER_CTX,
                     plane(WORK_ITEMS + [wi('wi-30', title='màn hình LỊCH SỬ đơn hàng')]), review, spy)
    assert rv.policy_rule_ids == [STALE] and spy.calls == []


def test_assignee_or_owner_demoted_after_approval_blocks_executor(flow):
    review, actions, store = flow
    _, [apr], _, actions = decide(review, actions, store, OWNER_CTX, (actions['act-new'], 'APPROVE'))
    spy = SpyExecutor()
    demoted = [member('m-hung', role='guest'), member('m-ha'), member('m-khoa')]
    rv, _ = f08_gate(actions['act-new'], apr, OWNER_CTX, plane(members=demoted), review, spy)
    assert PolicyRuleId.ROLE_001.value in rv.policy_rule_ids and spy.calls == []


# ---------------------------------------------------------------------- body giả mạo

@pytest.mark.parametrize('forged', [{'actor_id': 'u-m-hung'}, {'approved': True}, {'user_id': 'u-m-hung'},
                                    {'role': 'OWNER'}, {'permission_snapshot': {'allowed': True}}])
def test_forged_client_body_never_creates_approval(flow, forged):
    review, actions, store = flow
    resp, approvals, resume, out = decide(review, actions, store, HA, (actions['act-new'], 'APPROVE'), **forged)
    assert resp.status == 'REJECTED' and approvals == [] and resume is None
    assert resp.errors[0].policy_rule_id == SCHEMA and out['act-new'].status == ActionStatus.PENDING_REVIEW


def test_forged_fields_inside_decision_item_are_rejected(flow):
    review, actions, store = flow
    body = {'review_request_id': 'rr-1', 'submission_id': 'sub-x', 'decisions': [{
        'action_id': 'act-new', 'decision': 'APPROVE', 'revision': 1,
        'reviewed_payload_hash': actions['act-new'].payload_hash, 'actor_id': 'u-m-hung', 'approved': True}]}
    resp, approvals, _, _ = process_review_decisions(body, HA, review, actions, plane(), store, now=NOW,
                                                     requesters=REQUESTERS)
    assert approvals == [] and resp.status == 'REJECTED'


def test_prebuilt_action_object_is_not_trusted(flow):
    review, actions, store = flow
    good = actions['act-upd']
    broken = ProposedAction.model_construct(**{**dict(good), 'operation': 'ASSIGN'})  # operation ≠ payload (D12)
    resp, approvals, _, _ = decide(review, {**actions, 'act-upd': broken}, store, HA, (good, 'APPROVE'))
    assert approvals == [] and resp.errors[0].policy_rule_id == SCHEMA


def test_future_dated_approval_is_rejected(flow):
    review, actions, store = flow
    _, [apr], _, actions = decide(review, actions, store, HA, (actions['act-upd'], 'APPROVE'))
    rv, out = f08_gate(actions['act-upd'], apr, HA, plane(), review, SpyExecutor(), now=NOW - timedelta(minutes=1))
    assert not rv.passed and APPROVAL in rv.policy_rule_ids and out is None


# ---------------------------------------------------------------------- executor.service thật (khi có)

def _load_executor():
    path = pathlib.Path('executor/service.py')
    if not path.exists():
        pytest.skip('executor/service.py chưa có trong repo (nhánh F08 chưa merge) — chỉ chạy với spy executor')
    src = path.read_text(encoding='utf-8')
    if any(marker in src for marker in ('PLANE_WRITE_TOKEN', 'get_plane_write_token', 'executor.credentials')):
        pytest.skip('executor.service chạm credential ghi — test F07 không import')
    try:
        svc = importlib.import_module('executor.service')
        wa = importlib.import_module('executor.write_adapter')
        st = importlib.import_module('executor.store')
    except ImportError as e:  # pragma: no cover - phụ thuộc nhánh F08
        pytest.skip(f'không import được executor.*: {e}')
    if not all(hasattr(m, n) for m, n in ((svc, 'execute_approved_action'), (wa, 'MockPlaneWriteAdapter'),
                                          (st, 'ExecutorStore'))):
        pytest.skip('API executor khác bản tham khảo (execute_approved_action / MockPlaneWriteAdapter / ExecutorStore)')
    return svc, wa, st


def _executor_snapshot(wa, plane_members):
    """Plane mock cho F08 với project MiniShop; member Plane là Plane member ID (≠ ID tài khoản TaskMate)."""
    snap = wa.load_fixture()
    snap['projects'].append({'id': P, 'name': 'Mini Shop', 'identifier': 'MINI'})
    snap['states'][P] = {'results': [{'id': 's-todo', 'group': 'backlog'}]}
    snap['cycles'][P] = {'results': [{'id': 'c-s12'}]}
    snap['project_issues'][P] = {'total_count': 0, 'count': 0, 'results': []}
    template = dict(snap['workspace_members'][0])
    for mid, role, slug in plane_members:
        snap['workspace_members'].append({**template, 'id': mid, 'display_name': mid, 'email': f'{mid}@example.com',
                                          'role': role, 'role_slug': slug})
    snap['project_members'][P] = [mid for mid, _, _ in plane_members]
    return snap


def _run_real_executor(svc, wa, st, flow, tmp_path, mode, plane_members):
    review, actions, store = flow
    _, [apr], _, actions = decide(review, actions, store, OWNER_CTX, (actions['act-new'], 'APPROVE'))
    action = actions['act-new']
    assert apr.actor_id == OWNER_CTX.actor_id != OWNER_CTX.plane_member_id   # tài khoản ≠ Plane member
    try:
        adapter = wa.MockPlaneWriteAdapter(mode=mode, snapshot=_executor_snapshot(wa, plane_members),
                                           clock=lambda: LATER)
    except TypeError as e:
        pytest.skip(f'MockPlaneWriteAdapter không nhận mode={mode!r}: {e}')
    db = tmp_path / 'f08.sqlite3'
    with st.ExecutorStore(db, clock=lambda: LATER) as executor_store:
        # F06 owns trusted durable state; F08 only consumes persisted records.
        executor_store.save_action(action)
        executor_store.save_approval(apr)
        outcome = svc.execute_approved_action(
            action, apr, store=executor_store, write_adapter=adapter,
            read_adapter=adapter.read_adapter,
            revalidate_fn=lambda a, p: revalidate_approved_action(
                a, p, OWNER_CTX, plane(), now=LATER, required_role=review.required_roles_by_action[a.action_id],
                review_expires_at=review.expires_at, requester_member_id=REQUESTERS[a.action_id],
                review_request_id=review.review_request_id, current_review=review),
            # verify_membership để mặc định (True) như production: F08 tự đọc membership Plane trước WRITE.
            fingerprint_fn=compute_work_item_fingerprint, clock=lambda: LATER)
    return action, apr, adapter, db, outcome


@pytest.mark.parametrize('mode', ['success', 'partial', 'unknown', 'read-back'])
def test_real_executor_after_revalidate(flow, tmp_path, mode):  # pragma: no cover - chạy khi F08 merge
    svc, wa, st = _load_executor()
    action, apr, _, db, outcome = _run_real_executor(svc, wa, st, flow, tmp_path, mode,
                                                     [(OWNER_CTX.plane_member_id, 20, 'admin')])
    assert outcome.action_id == action.action_id and outcome.revision == action.revision
    assert outcome.kind == 'EXECUTED', outcome.errors
    if mode == 'success':
        assert outcome.execution is not None and outcome.execution.status.value == 'SUCCESS'
        with st.ExecutorStore(db) as reopened:                               # durable, không chỉ trong outcome
            assert reopened.get_action(action.action_id, action.revision).status == ActionStatus.SUCCESS
            assert reopened.get_approval(apr.approval_id).consumed_at is not None
            assert [e.status.value for e in reopened.list_executions(action.action_id)] == ['SUCCESS']


def test_real_executor_blocks_write_when_approver_left_plane(flow, tmp_path):  # pragma: no cover
    svc, wa, st = _load_executor()
    action, apr, adapter, db, outcome = _run_real_executor(svc, wa, st, flow, tmp_path, 'success',
                                                           [('m-khoa', 15, 'member')])
    assert outcome.kind == 'INVALIDATED' and PolicyRuleId.ROLE_001.value in [e.policy_rule_id for e in outcome.errors]
    with st.ExecutorStore(db) as reopened:
        assert reopened.list_executions(action.action_id) == []                # không claim, không WRITE
        assert reopened.get_approval(apr.approval_id).consumed_at is None
