"""WI-07 — regression cho nghiệm thu Codex vòng 2: H-05, H-06, M-03, L-02. Viết TRƯỚC khi sửa. Offline."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest

import plane.mcp_read_adapter as mra
from plane.mock_adapter import DEFAULT_SNAPSHOT, load_fixture
from shared.contracts import ToolResult
from shared.models import ErrorCode, ToolBudget

SNAP = load_fixture(DEFAULT_SNAPSHOT)
SBX = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'
T = 5.0
STATES = {'results': SNAP['states'][SBX]['results'], 'total_count': len(SNAP['states'][SBX]['results']),
          'next_page_results': False}


@dataclass
class _B:
    text: str


@dataclass
class _R:
    content: list
    is_error: bool = False


@dataclass
class Raw:
    responses: dict[str, Any]
    calls: list = field(default_factory=list)
    active: int = 0
    peak: int = 0

    async def call_tool(self, name, arguments=None):
        self.calls.append(name)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            resp = self.responses[name]
            if callable(resp):
                resp = await resp(arguments or {})
            return _R([_B(resp if isinstance(resp, str) else json.dumps(resp, ensure_ascii=False))])
        finally:
            self.active -= 1


def make(raw, **kw):
    kw.setdefault('allowed_project_ids', {SBX})
    kw.setdefault('actor_projects', lambda _a: {SBX})
    kw.setdefault('trusted_full_list_tools', {'get_projects', 'get_workspace_members'})
    return mra.PlaneMCPReadAdapter(raw, **kw)


def err(res, code):
    assert (res.status, res.error_code, res.data, res.read_complete) == ('ERROR', code, None, False), \
        (res.status, res.error_code)
    ToolResult.model_validate(res.model_dump())


def wait_until(pred, timeout=4.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def resistant(after_cancel: float, data: Any, done: list | None = None):
    """Transport bỏ qua MỌI lần cancel; kết thúc `after_cancel` giây sau lần cancel đầu tiên."""
    async def fn(_args):
        loop = asyncio.get_running_loop()
        end = None
        while True:
            try:
                if end is None:
                    await asyncio.sleep(30)
                remaining = end - loop.time()
                if remaining <= 0:
                    break
                await asyncio.sleep(remaining)
            except asyncio.CancelledError:
                if end is None:
                    end = loop.time() + after_cancel
        if done is not None:
            done.append(time.monotonic())
        return data
    return fn


# ============================================================================ H-05 deadline + authorization

def test_h05_slow_sync_authorization_respects_deadline_and_starts_no_transport():
    def slow_actor_projects(_actor):
        time.sleep(0.25)
        return {SBX}

    raw = Raw({'get_projects': SNAP['projects']})
    with make(raw, actor_projects=slow_actor_projects) as a:
        t0 = time.monotonic()
        res = a.list_projects(actor_scope='alice', page_cursor=None, timeout_s=0.03)
        elapsed = time.monotonic() - t0
        time.sleep(0.4)  # resolver chậm xong muộn: vẫn không được mở transport
        late_calls = list(raw.calls)
    err(res, ErrorCode.TIMEOUT)
    assert elapsed < 0.15, f'trả sau {elapsed:.3f}s'
    assert late_calls == []


def test_h05_blocked_authorization_does_not_spawn_unbounded_threads():
    gate = threading.Event()

    def blocked(_actor):
        gate.wait(5)
        return {SBX}

    raw = Raw({'get_projects': SNAP['projects']})
    before = {t.ident for t in threading.enumerate()}
    with make(raw, actor_projects=blocked) as a:
        results = [a.list_projects(actor_scope='alice', page_cursor=None, timeout_s=0.03) for _ in range(10)]
        new_threads = [t for t in threading.enumerate() if t.ident not in before and t.name != 'plane-mcp-loop']
        assert len(new_threads) <= mra.DEFAULT_AUTHZ_WORKERS
        gate.set()
        time.sleep(0.2)
    assert all(r.status == 'ERROR' and r.error_code in (ErrorCode.TIMEOUT, ErrorCode.UPSTREAM_ERROR) for r in results)
    assert raw.calls == []


def test_h05_authorization_denial_still_enforced_when_resolver_is_offloaded():
    raw = Raw({'get_projects': SNAP['projects']})
    with make(raw, actor_projects=lambda a: set(), allowed_project_ids={SBX}) as a:
        res = a.list_projects(actor_scope='eve', page_cursor=None, timeout_s=T)
    assert res.status == 'SUCCESS' and res.data.items == []  # không tự cấp quyền
    with make(raw, actor_projects=lambda a: (_ for _ in ()).throw(RuntimeError('db'))) as a:
        err(a.list_projects(actor_scope='eve', page_cursor=None, timeout_s=T), ErrorCode.SCOPE_VIOLATION)


def test_h05_task_never_created_after_deadline():
    """Guard ở _start: nếu loop chỉ kịp chạy start() sau deadline (loop bận, caller bị trễ lịch) → không tạo task,
    body (phân quyền/transport) không chạy. Không tái hiện được ổn định qua API công khai nên kiểm tra trực tiếp."""
    ran: list = []

    async def body():
        ran.append(True)
        return None, True

    with make(Raw({})) as a:
        outcome, _abandon = a._start(body, time.monotonic() - 0.001)
        with pytest.raises(mra.PlaneReadError) as exc:
            outcome.result(timeout=2)
        assert exc.value.code == ErrorCode.TIMEOUT
        assert ran == [] and a.inflight_count == 0


def test_h05_no_transport_after_deadline_when_async_step_ignores_cancel():
    """Nguồn membership bỏ qua cancel rồi trả về sau deadline → KHÔNG được gọi get_workspace_members nữa."""
    async def stubborn_source(_pid):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)
        return ['u1'], True

    raw = Raw({'get_workspace_members': [{'id': 'u1', 'display_name': 'a', 'is_active': True, 'is_bot': False}]})
    with make(raw, project_member_source=stubborn_source) as a:
        res = a.list_members(project_id=SBX, page_cursor=None, timeout_s=0.05)
        assert wait_until(lambda: a.inflight_count == 0)
        assert raw.calls == []
    err(res, ErrorCode.TIMEOUT)


# ============================================================================ H-06 cleanup sau late task

def test_h06_loop_cleaned_up_after_last_late_task_finishes():
    done: list = []
    loop_errors: list = []
    # close_timeout_s ngắn hơn thời gian task muộn còn chạy → task kết thúc SAU khi close() đã trả về.
    a = make(Raw({'list_states': resistant(0.8, STATES, done)}), close_timeout_s=0.2)
    a._loop.loop.call_soon_threadsafe(a._loop.loop.set_exception_handler, lambda _l, ctx: loop_errors.append(ctx))
    err(a.list_states(project_id=SBX, page_cursor=None, timeout_s=0.05), ErrorCode.TIMEOUT)
    t0 = time.monotonic()
    a.close()
    assert time.monotonic() - t0 < 1.0
    assert not done and a.inflight_count == 1, 'kịch bản phải có task còn chạy sau close()'
    assert not a._loop.loop.is_closed() and a._loop.thread_alive(), 'không được đóng loop khi task còn chạy'
    assert wait_until(lambda: a._loop.loop.is_closed() and not a._loop.thread_alive(), 5), 'loop không được dọn'
    assert done and a.inflight_count == 0 and loop_errors == []


def test_h06_close_idempotent_and_thread_safe_with_late_task():
    a = make(Raw({'list_states': resistant(0.8, STATES)}), close_timeout_s=0.2)
    a.list_states(project_id=SBX, page_cursor=None, timeout_s=0.05)
    ths = [threading.Thread(target=a.close) for _ in range(6)]
    for t in ths:
        t.start()
    for t in ths:
        t.join(6)
    a.close()
    assert not any(t.is_alive() for t in ths)
    assert wait_until(lambda: a._loop.loop.is_closed() and not a._loop.thread_alive(), 5)
    err(a.list_states(project_id=SBX, page_cursor=None, timeout_s=T), ErrorCode.UPSTREAM_ERROR)


def test_h06_connect_does_not_close_session_while_late_task_uses_it():
    events: list = []
    raw = Raw({'list_states': resistant(0.8, STATES, events)})

    @asynccontextmanager
    async def factory():
        try:
            yield raw
        finally:
            events.append('session_closed')

    with mra.PlaneMCPReadAdapter.connect(allowed_project_ids={SBX}, session_factory=factory,
                                         close_timeout_s=0.2) as a:
        err(a.list_states(project_id=SBX, page_cursor=None, timeout_s=0.05), ErrorCode.TIMEOUT)
        loop = a._loop
    assert events == [], 'session không được đóng khi task muộn còn dùng transport'
    assert wait_until(lambda: 'session_closed' in events and loop.loop.is_closed() and not loop.thread_alive(), 6)
    assert isinstance(events[0], float) and events[1] == 'session_closed', events  # late task xong TRƯỚC khi đóng


def test_h06_close_without_late_task_cleans_immediately():
    a = make(Raw({'list_states': STATES}))
    assert a.list_states(project_id=SBX, page_cursor=None, timeout_s=T).status == 'SUCCESS'
    a.close()
    assert a._loop.loop.is_closed() and not a._loop.thread_alive()


# ============================================================================ M-03 giới hạn transport thật

def test_m03_raw_transport_concurrency_bounded_within_one_call():
    async def slow_detail(args):
        await asyncio.sleep(0.05)
        rid = {str(r['sequence_id']): r['id'] for r in SNAP['project_issues'][SBX]['results']}[args['issue_identifier']]
        return SNAP['issue_details'][rid]

    raw = Raw({'get_projects': SNAP['projects'], 'list_project_issues': SNAP['project_issues'][SBX],
               'get_issue_using_readable_identifier': slow_detail})
    with make(raw, max_transport_calls=2, enrich_concurrency=4) as a:
        res = a.search_work_items(project_id=SBX, query=None, page_cursor=None, timeout_s=T)
    assert res.status == 'SUCCESS' and raw.peak <= 2


def test_m03_raw_transport_concurrency_bounded_across_logical_calls():
    async def slow(_a):
        await asyncio.sleep(0.1)
        return STATES

    raw = Raw({'list_states': slow})
    with make(raw, max_transport_calls=3, max_inflight=10) as a:
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(8) as ex:
            out = list(ex.map(lambda _: a.list_states(project_id=SBX, page_cursor=None, timeout_s=T), range(8)))
    assert all(r.status == 'SUCCESS' for r in out) and raw.peak <= 3


def test_m03_waiting_for_transport_slot_respects_deadline():
    raw = Raw({'list_states': resistant(1.0, STATES)})
    with make(raw, max_transport_calls=1, max_inflight=5) as a:
        a.list_states(project_id=SBX, page_cursor=None, timeout_s=0.05)   # chiếm suất transport duy nhất
        t0 = time.monotonic()
        res = a.list_states(project_id=SBX, page_cursor=None, timeout_s=0.1)
        assert time.monotonic() - t0 < 0.3
        err(res, ErrorCode.TIMEOUT)
        assert len(raw.calls) == 1


@pytest.mark.parametrize('bad', [0, -1, True, 1.5])
def test_m03_max_transport_calls_validated(bad):
    with pytest.raises(ValueError):
        make(Raw({}), max_transport_calls=bad)


# ============================================================================ L-02 trần timeout cấp ứng dụng

def test_l02_timeout_ceiling_derived_from_existing_agent_budget():
    assert mra.MAX_TIMEOUT_S == ToolBudget.model_fields['max_run_seconds'].default == 120   # P6: 60 → 120


@pytest.mark.parametrize('bad', [120.001, 121, 3600, 10 ** 6])
def test_l02_timeout_above_ceiling_is_validation_failed(bad):
    raw = Raw({'list_states': STATES})
    with make(raw) as a:
        err(a.list_states(project_id=SBX, page_cursor=None, timeout_s=bad), ErrorCode.VALIDATION_FAILED)
    assert raw.calls == []


def test_l02_timeout_at_ceiling_accepted():
    with make(Raw({'list_states': STATES})) as a:
        assert a.list_states(project_id=SBX, page_cursor=None, timeout_s=120).status == 'SUCCESS'


def test_connect_timeout_cancels_pending_session_startup():
    threads = []
    cleaned = threading.Event()

    @asynccontextmanager
    async def stalled_session():
        threads.append(threading.current_thread())
        try:
            await asyncio.Event().wait()
            yield
        finally:
            cleaned.set()

    with pytest.raises(mra.PlaneReadError) as error:
        with mra.PlaneMCPReadAdapter.connect(allowed_project_ids={SBX}, session_factory=stalled_session,
                                             startup_timeout_s=0.1):
            pytest.fail('stalled session unexpectedly initialized')
    assert error.value.code == ErrorCode.TIMEOUT
    assert cleaned.is_set()
    assert len(threads) == 1 and not threads[0].is_alive()
