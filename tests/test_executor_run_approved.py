"""F08 ở process riêng (executor.run_approved) trên CÙNG store F06 của UI — offline, Plane MOCK, không gọi LLM thật.

Process UI: AgentBackend + runtime KHÔNG có F08 (giống ui.live_review) → Approve dừng ở APPROVED.
Process F08 (mô phỏng): kết nối SQLite riêng tới agent_review.sqlite3 / trace.sqlite3 của UI, F07 revalidate, F08Executor
ghi vào MockPlaneWriteAdapter dùng chung với Plane READ của UI.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest

from executor import run_approved as cli
from executor.agent_port import F08Executor
from executor.store import ExecutorStore
from executor.write_adapter import MockPlaneWriteAdapter
from observability.store import TraceStore
from runtime import FreshPlaneRead, StaticSessionDirectory, build_runtime
from runtime.wiring import F07ApprovalRevalidator, RequesterTrackingReviewService
from shared.models import ActionStatus, ApproverRole, ErrorCode, ReviewDecision
from tests.agent_doubles import ScriptedLLM
from ui.agent_backend import AgentBackend
from ui.tests.test_ui_agent_backend import ACTORS, F05, F05_ROUTE, OTHER_PROJECT, OWNER, P, TITLE, _body

ROLES = {(a.actor_id, a.project_id): a.taskmate_role for a in ACTORS}


def _now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture
def env(tmp_path):
    plane = MockPlaneWriteAdapter('read-back', id_factory=lambda: str(uuid.uuid4()))
    data = tmp_path / 'ui'
    rt = build_runtime(data_dir=data, llm=ScriptedLLM(list(F05_ROUTE), [F05]), sessions=StaticSessionDirectory(ROLES),
                       plane=FreshPlaneRead(plane.read_adapter))
    assert rt.executor is None and rt.wiring['f08'].startswith('NOT WIRED')
    backend = AgentBackend(rt, ACTORS, project_names={P: 'Sandbox'})
    yield backend, plane, data
    backend.close()


def f08_process(data, plane, *, roles=ROLES, project_id=P, **kwargs):
    """Một lượt `python -m executor.run_approved` (phần lõi), kết nối riêng tới file của UI."""
    review = RequesterTrackingReviewService(data / 'agent_review.sqlite3')
    trace = TraceStore(data / 'trace.sqlite3')
    store = ExecutorStore(data / 'executor.sqlite3')
    read = FreshPlaneRead(plane.read_adapter)
    try:
        reval = F07ApprovalRevalidator(read, review, StaticSessionDirectory(roles), trace_store=trace)
        executor = F08Executor(store=store, write_adapter=plane, read_adapter=plane.read_adapter,
                               revalidate=reval.revalidate_approved_action, now=_now)
        return cli.run_approved(review=review, plane=read, revalidator=reval, executor=executor,
                                project_id=project_id, now=_now, trace_store=trace, executor_store=store, **kwargs)
    finally:
        store.close()
        trace.close()
        review.close()


def _propose_and_approve(backend):
    token = backend.login_sandbox(OWNER, P)
    backend.send_chat(token, f'Tạo task "{TITLE}"')
    [group] = backend.get_review_view(token).groups
    assert backend.submit_review_decisions(token, _body(group)).status == 'ACCEPTED'
    return token, group


def test_ui_approval_stops_then_separate_f08_writes_once_with_readback_audit_trace(env):
    backend, plane, data = env
    token, group = _propose_and_approve(backend)
    aid = group.actions[0].action.action_id
    [av] = backend.get_result_view(token).actions
    assert av.action.status == ActionStatus.APPROVED and av.execution is None and plane.requests == []
    assert [r.action_id for r in f08_process(data, plane, dry_run=True)] == [aid] and plane.requests == []

    [res] = f08_process(data, plane)
    assert res.status == ActionStatus.SUCCESS and res.execution.readback.confirmed is True
    assert [r['step'] for r in plane.requests] == ['CREATE']

    result = backend.get_result_view(token)
    [av] = result.actions
    [approval] = av.approvals
    assert av.action.status == ActionStatus.SUCCESS and av.note is None
    assert av.execution.approval_id == approval.approval_id and approval.consumed_at is not None
    [(wid, item)] = result.plane_writes
    assert (wid, item.title, item.project_id, item.work_item_id) == (aid, TITLE, P, av.execution.plane_work_item_id)
    assert {e.event_type for e in result.audit_events if e.action_id == aid} >= {
        'APPROVAL_CONSUMED', 'EXECUTION_STARTED', 'EXECUTION_FINISHED'}
    [event] = backend.get_trace_view(token, av.trace_id).f08
    assert (event['result'], event['readback'], event['attempt_id']) == ('SUCCESS', 'CONFIRMED', av.execution.attempt_id)

    # Chạy lại F08, UI gửi lại cùng quyết định (document cũ) → không WRITE mới, consumed_at không bị ghi đè.
    assert f08_process(data, plane) == []
    assert backend.submit_review_decisions(token, _body(group)).status == 'ALREADY_PROCESSED'
    fresh = RequesterTrackingReviewService(data / 'agent_review.sqlite3')
    try:
        assert fresh.get_approval(approval.approval_id).consumed_at == approval.consumed_at
    finally:
        fresh.close()
    assert [r['step'] for r in plane.requests] == ['CREATE']
    assert len(backend.get_trace_view(token, av.trace_id).f08) == 1


def test_owner_assignee_edit_only_new_revision_is_executed(env):
    backend, plane, data = env
    token = backend.login_sandbox(OWNER, P)
    backend.send_chat(token, f'Tạo task "{TITLE}"')
    [group] = backend.get_review_view(token).groups
    original = group.actions[0].action
    member_id = ACTORS[1].plane_member_id
    edited = original.payload.model_copy(update={'assignee_ids': [member_id]}).model_dump(mode='json')
    body = {'review_request_id': group.review.review_request_id, 'submission_id': 'edit-1',
            'decisions': [{'action_id': original.action_id, 'decision': ReviewDecision.EDIT.value,
                           'revision': original.revision, 'reviewed_payload_hash': original.payload_hash,
                           'edited_payload': edited}]}
    assert backend.submit_review_decisions(token, body).status == 'ACCEPTED'
    assert f08_process(data, plane) == []                                    # EDIT không phải approval

    [reopened] = [g for g in backend.get_review_view(token).groups if g.review.status == 'PENDING']
    revised = reopened.actions[0].action
    assert revised.revision == original.revision + 1 and revised.payload.assignee_ids == [member_id]
    assert backend.submit_review_decisions(token, _body(reopened, submission_id='ok-2')).status == 'ACCEPTED'
    [res] = f08_process(data, plane)
    assert (res.revision, res.status) == (revised.revision, ActionStatus.SUCCESS)
    assert res.execution.revision == revised.revision
    [step] = plane.requests
    assert step['step'] == 'CREATE'
    av = backend.get_result_view(token).find(revised.action_id)
    assert av.action.status == ActionStatus.SUCCESS
    assert backend.get_result_view(token).plane_writes[0][1].assignee_ids == [member_id]


def test_revalidate_blocks_demoted_approver_and_other_project_is_ignored(env):
    backend, plane, data = env
    _propose_and_approve(backend)
    assert f08_process(data, plane, project_id=OTHER_PROJECT) == []
    demoted = {k: v for k, v in ROLES.items() if k != (OWNER, P)}
    [res] = f08_process(data, plane, roles=demoted)
    assert res.status == ActionStatus.INVALIDATED and res.execution is None
    assert any(e.code == ErrorCode.UPSTREAM_ERROR for e in res.errors)
    assert plane.requests == []
    # F07 chặn trước claim: khi quyền được khôi phục, approval vẫn chạy được đúng một lần.
    assert ROLES[(OWNER, P)] == ApproverRole.OWNER
    [res] = f08_process(data, plane)
    assert res.status == ActionStatus.SUCCESS and [r['step'] for r in plane.requests] == ['CREATE']


def test_cli_refuses_live_write_without_flag_or_executor_role(env, monkeypatch, capsys):
    _, plane, data = env
    built = []
    monkeypatch.setattr('executor.write_adapter.PlaneWriteAdapter.from_env', lambda *a, **k: built.append(1))
    monkeypatch.setattr('plane.mcp_read_adapter.PlaneMCPReadAdapter.connect', lambda *a, **k: built.append(2))
    monkeypatch.setattr('shared.config.load_dotenv', lambda *a, **k: None)
    monkeypatch.delenv(cli.PROCESS_ROLE_ENV, raising=False)
    base = ['--project-id', P, '--data-dir', str(data)]
    with pytest.raises(SystemExit) as exc:
        cli.main(base)                                                          # thiếu --live-write
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        cli.main([*base, '--live-write'])                                       # thiếu TASKMATE_PROCESS_ROLE
    assert exc.value.code == 2
    assert cli.main([*base, '--dry-run']) == 0                                  # chỉ liệt kê
    assert 'Không có approval' in capsys.readouterr().out
    assert built == [] and plane.requests == []


def test_agent_f07_result_is_reused_by_f08_without_a_second_plane_snapshot(env, monkeypatch):
    backend, plane, data = env
    _propose_and_approve(backend)
    validate = F07ApprovalRevalidator.revalidate_approved_action
    calls = 0

    def fail_second_revalidation(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        result = validate(self, *args, **kwargs)
        return result.model_copy(update={'passed': False}) if calls == 2 else result

    monkeypatch.setattr(F07ApprovalRevalidator, 'revalidate_approved_action', fail_second_revalidation)
    [res] = f08_process(data, plane)
    assert res.status == ActionStatus.SUCCESS and res.execution is not None
    review = RequesterTrackingReviewService(data / 'agent_review.sqlite3')
    try:
        [approval] = [p for r in review._reviews.values() for p in r.approvals]
        assert approval.invalidated_at is None and approval.consumed_at is not None
        assert review.is_claimed(res.action_id, res.revision)
        assert review.get_execution(res.action_id, res.revision) is not None
    finally:
        review.close()
    assert f08_process(data, plane) == []
    assert calls == 1


def test_started_claim_without_prewrite_proof_stays_unknown(env):
    backend, plane, data = env
    _propose_and_approve(backend)
    review = RequesterTrackingReviewService(data / 'agent_review.sqlite3')
    try:
        [candidate] = cli.find_candidates(review, P, now=_now())
        assert review.claim_execution(candidate.action, candidate.approval, now=_now())
        [res] = f08_process(data, plane)
        assert res.status == ActionStatus.UNKNOWN_RESULT
        review.reload()
        assert review.get_approval(candidate.approval.approval_id).invalidated_at is None
    finally:
        review.close()
    assert plane.requests == []
