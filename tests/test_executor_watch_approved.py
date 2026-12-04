"""F08 worker (executor.watch_approved): người dùng duyệt trên UI → worker (process riêng, khởi động MỘT lần) tự thực thi.

Offline: Plane MOCK (MockPlaneWriteAdapter), UI = AgentBackend thật không có F08 (giống ui.live_review), F06/F07/F08 thật.
Worker gọi lại đúng lõi run_approved — kiểm: thực thi approval mới sau khi worker đã chạy, đúng một lần (không ghi trùng
qua nhiều chu kỳ), UI hiển thị kết quả, approval bị F07 chặn chỉ thử lại sau retry_after, lỗi một chu kỳ không dừng
worker, CLI từ chối khi thiếu --live-write / role executor / WRITE token.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from executor import run_approved as core
from executor import watch_approved as worker
from executor.agent_port import F08Executor
from executor.store import ExecutorStore
from executor.write_adapter import PlaneWriteAdapter
from observability.store import TraceStore
from runtime import FreshPlaneRead, StaticSessionDirectory
from runtime.wiring import F07ApprovalRevalidator, RequesterTrackingReviewService
from shared.models import ActionStatus
from tests.test_executor_run_approved import ROLES, _now, _propose_and_approve, env  # noqa: F401 — env là fixture
from ui.tests.test_ui_agent_backend import OWNER, P


class Worker:
    """Wiring của worker (giống watch_approved.main) trên file của UI, plane MOCK dùng chung với UI."""

    def __init__(self, data, plane, roles):
        self.review = RequesterTrackingReviewService(data / 'agent_review.sqlite3')
        self.trace = TraceStore(data / 'trace.sqlite3')
        self.store = ExecutorStore(data / 'executor.sqlite3')
        self.read = FreshPlaneRead(plane.read_adapter)
        self.reval = F07ApprovalRevalidator(self.read, self.review, StaticSessionDirectory(roles), trace_store=self.trace)
        self.executor = F08Executor(store=self.store, write_adapter=plane, read_adapter=plane.read_adapter,
                                    revalidate=self.reval.revalidate_approved_action, now=_now)
        self.lines: list[str] = []

    def watch(self, **kw):
        kw.setdefault('sleep', lambda _s: None)
        return worker.watch(review=self.review, plane=self.read, revalidator=self.reval, executor=self.executor,
                            project_id=P, now=_now, trace_store=self.trace, executor_store=self.store,
                            log=self.lines.append, **kw)

    def close(self):
        self.store.close()
        self.trace.close()
        self.review.close()


@pytest.fixture
def wk(env):
    backend, plane, data = env
    roles = dict(ROLES)                     # mutable: test hạ / khôi phục quyền người duyệt
    w = Worker(data, plane, roles)
    w.roles = roles
    yield backend, plane, w
    w.close()


def test_worker_started_once_executes_approval_made_later_exactly_once_and_ui_shows_result(wk):
    backend, plane, w = wk
    approved = {}

    def sleep(_s):                          # người dùng bấm Duyệt SAU khi worker đã chạy (giữa hai chu kỳ)
        if not approved:
            approved['token'], approved['group'] = _propose_and_approve(backend)

    results = w.watch(max_polls=4, sleep=sleep)
    assert [r.status for r in results] == [ActionStatus.SUCCESS]                   # đúng một lần qua 4 chu kỳ
    assert [r['step'] for r in plane.requests] == ['CREATE']                       # không ghi trùng
    av = backend.get_result_view(approved['token']).find(approved['group'].actions[0].action.action_id)
    assert av.action.status == ActionStatus.SUCCESS and av.execution.readback.confirmed is True   # UI thấy kết quả
    assert av.execution.execution_mode == 'MOCK'
    assert av.approvals[0].consumed_at is not None
    assert any('SUCCESS' in line for line in w.lines)


def test_worker_with_nothing_approved_does_not_write(wk):
    _, plane, w = wk
    assert w.watch(max_polls=3) == [] and plane.requests == []


def test_failed_rest_attempt_keeps_adapter_in_store_audit_trace_and_ui(wk):
    class RejectCreate:
        def send(self, method, url, **kwargs):
            assert method == 'POST'
            return 400, b'{}'

    backend, _, w = wk
    token, group = _propose_and_approve(backend)
    aid = group.actions[0].action.action_id
    writer = PlaneWriteAdapter(token='offline-test', workspace_slug='test', base_url='https://example.invalid',
                               transport=RejectCreate())
    w.executor = F08Executor(store=w.store, write_adapter=writer, read_adapter=w.read,
                             revalidate=w.reval.revalidate_approved_action, now=_now)
    [run] = w.watch(max_polls=1)
    ex = run.execution
    assert run.status == ActionStatus.FAILED and ex.execution_mode == 'LIVE'
    assert w.store.get_execution(ex.attempt_id).adapter == 'plane-rest-v1'
    assert any(a.event_id == f'f08:{ex.attempt_id}:finished' for a in w.store.list_audit_events(aid))
    av = backend.get_result_view(token).find(aid)
    assert av.execution.adapter == 'plane-rest-v1'
    rows = backend.get_trace_view(token, av.trace_id).f08
    assert any(r['attempt_id'] == ex.attempt_id and r['adapter'] == ex.adapter
               and r['result'] == 'FAILED' for r in rows)
    assert ex.model_validate(ex.model_dump(exclude={'adapter'})).execution_mode == 'UNKNOWN'


def test_worker_ignores_approvals_from_before_its_live_window(wk):
    backend, plane, w = wk
    _propose_and_approve(backend)
    assert core.find_candidates(w.review, P, now=_now())
    assert w.watch(max_polls=2, approved_from=_now() + timedelta(seconds=1)) == []
    assert plane.requests == []


def test_worker_resumes_unclaimed_approval_with_same_cutoff_after_restart(wk):
    backend, plane, w = wk
    cutoff = _now() - timedelta(seconds=1)
    assert w.watch(max_polls=1, approved_from=cutoff) == []
    token, group = _propose_and_approve(backend)
    backend._threads.clear()  # browser/backend session index is not durable
    assert [r.status for r in w.watch(max_polls=1, approved_from=cutoff)] == [ActionStatus.SUCCESS]
    aid = group.actions[0].action.action_id
    assert backend.get_result_view(token).find(aid).action.status == ActionStatus.SUCCESS
    assert w.watch(max_polls=1, approved_from=cutoff) == []
    assert [r['step'] for r in plane.requests] == ['CREATE']


def test_blocked_before_claim_is_retried_only_after_retry_after(wk):
    backend, plane, w = wk
    _propose_and_approve(backend)
    w.roles.pop((OWNER, P))                                                       # F07 revalidate sẽ chặn
    clock = {'t': 0.0}
    calls = []
    real = w.reval.revalidate_approved_action
    w.reval.revalidate_approved_action = lambda *a, **k: calls.append(1) or real(*a, **k)
    w.executor = F08Executor(store=w.store, write_adapter=plane, read_adapter=plane.read_adapter,
                             revalidate=w.reval.revalidate_approved_action, now=_now)
    first = w.watch(max_polls=3, monotonic=lambda: clock['t'], retry_after_s=60)
    assert [r.status for r in first] == [ActionStatus.INVALIDATED] and plane.requests == []
    assert len(calls) == 1                                                        # không lặp F07 mỗi chu kỳ
    w.roles[(OWNER, P)] = ROLES[(OWNER, P)]                                       # quyền được khôi phục
    clock['t'] = 61.0
    again = w.watch(max_polls=1, monotonic=lambda: clock['t'], retry_after_s=60)
    assert [r.status for r in again] == [ActionStatus.SUCCESS] and [r['step'] for r in plane.requests] == ['CREATE']


def test_one_failing_cycle_does_not_stop_worker(wk, monkeypatch):
    backend, plane, w = wk
    _propose_and_approve(backend)
    real = core.find_candidates
    state = {'n': 0}

    def flaky(*a, **k):
        state['n'] += 1
        if state['n'] == 1:
            raise RuntimeError('db busy http://secret.invalid')
        return real(*a, **k)
    monkeypatch.setattr(core, 'find_candidates', flaky)
    results = w.watch(max_polls=2)
    assert [r.status for r in results] == [ActionStatus.SUCCESS]
    assert w.lines[0] == 'Chu kỳ F08 lỗi (RuntimeError); thử lại ở chu kỳ sau.'      # không lộ nội dung lỗi
    assert 'secret' not in ' '.join(w.lines)


def test_cli_refuses_without_live_write_executor_role_or_write_token(env, monkeypatch):
    _, plane, data = env
    built = []
    monkeypatch.setattr('plane.mcp_read_adapter.PlaneMCPReadAdapter.connect', lambda *a, **k: built.append('read'))
    monkeypatch.setattr('shared.config.load_dotenv', lambda *a, **k: None)
    monkeypatch.delenv(core.PROCESS_ROLE_ENV, raising=False)
    monkeypatch.delenv('PLANE_WRITE_TOKEN', raising=False)
    base = ['--project-id', P, '--data-dir', str(data), '--approved-from', _now().isoformat()]
    for argv, env_role in ((base, None), ([*base, '--live-write'], None), ([*base, '--live-write'], 'executor')):
        if env_role:
            monkeypatch.setenv(core.PROCESS_ROLE_ENV, env_role)
        with pytest.raises(SystemExit) as exc:
            worker.main(argv)          # thiếu --live-write / thiếu role executor / thiếu PLANE_WRITE_TOKEN
        assert exc.value.code == 2
    assert built == [] and plane.requests == []
