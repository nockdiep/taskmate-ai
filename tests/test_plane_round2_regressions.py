"""WI-07 — regression cho Deep Adversarial Review (Codex, vòng 2): H-02, H-03, H-04, M-01, M-02, L-01.
Viết TRƯỚC khi sửa để tái hiện. Offline: session giả, không gọi Plane.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import pytest

import plane.mcp_read_adapter as mra
from plane.mock_adapter import DEFAULT_SNAPSHOT, PlaneMockAdapter, load_fixture
from shared.contracts import ToolResult
from shared.models import ErrorCode, PaginatedResult

SNAP = load_fixture(DEFAULT_SNAPSHOT)
SBX = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'
DEV = '8e609f62-a4ab-4945-b48b-02440cfa0145'
M = [m['id'] for m in SNAP['workspace_members']]
BOT = '95e13251-2e55-475f-be8e-b534abfda3af'
T = 5.0
STATE_ROWS = SNAP['states'][SBX]['results']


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

    async def call_tool(self, name, arguments=None):
        self.calls.append(name)
        resp = self.responses[name]
        if callable(resp):
            resp = await resp(arguments or {})
        return _R([_B(resp if isinstance(resp, str) else json.dumps(resp, ensure_ascii=False))])


def make(raw, **kw):
    kw.setdefault('allowed_project_ids', {SBX, DEV})
    kw.setdefault('actor_projects', lambda _a: {SBX})
    kw.setdefault('trusted_full_list_tools', {'get_projects', 'get_workspace_members'})
    return mra.PlaneMCPReadAdapter(raw, **kw)


def env(rows, **meta):
    return {'results': rows, **meta}


def states(meta_rows=None, **meta):
    rows = STATE_ROWS if meta_rows is None else meta_rows
    return env(rows, **meta)


def err(res, code):
    assert (res.status, res.error_code, res.data, res.read_complete) == ('ERROR', code, None, False), \
        (res.status, res.error_code)
    ToolResult.model_validate(res.model_dump())


# ============================================================================ H-02 deadline / cancellation

def resistant(delay_after_cancel: float, data: Any, started: list | None = None):
    """Coroutine bỏ qua CancelledError rồi vẫn trả dữ liệu hợp lệ (transport không hợp tác)."""
    async def fn(_args):
        if started is not None:
            started.append(time.monotonic())
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(delay_after_cancel)
        return data
    return fn


def test_h02_cancellation_resistant_call_never_returns_late_success():
    ok_env = states(total_count=len(STATE_ROWS), count=len(STATE_ROWS), next_page_results=False)
    with make(Raw({'list_states': resistant(0.25, ok_env)})) as a:
        t0 = time.monotonic()
        res = a.list_states(project_id=SBX, page_cursor=None, timeout_s=0.2)
        elapsed = time.monotonic() - t0
    err(res, ErrorCode.TIMEOUT)
    assert elapsed < 0.4, f'trả sau deadline quá xa: {elapsed:.3f}s'


def test_h02_timeout_returns_at_deadline_even_if_transport_ignores_cancel():
    with make(Raw({'list_states': resistant(2.0, {})})) as a:
        t0 = time.monotonic()
        res = a.list_states(project_id=SBX, page_cursor=None, timeout_s=0.15)
        assert time.monotonic() - t0 < 0.4
        err(res, ErrorCode.TIMEOUT)
        assert a.inflight_count == 1  # transport vẫn chạy ngầm → được theo dõi, không bị "quên"


def test_h02_inflight_calls_bounded_under_retry_storm():
    raw = Raw({'list_states': resistant(1.5, {})})
    with make(raw, max_inflight=2) as a:
        results = [a.list_states(project_id=SBX, page_cursor=None, timeout_s=0.05) for _ in range(10)]
        assert len(raw.calls) == 2, 'retry/lời gọi lặp không được mở thêm transport khi đã đủ inflight'
        assert a.inflight_count == 2
    assert [r.error_code for r in results[:2]] == [ErrorCode.TIMEOUT] * 2
    assert all(r.status == 'ERROR' and r.error_code == ErrorCode.UPSTREAM_ERROR for r in results[2:])


def test_h02_inflight_slot_released_when_background_call_finishes():
    with make(Raw({'list_states': resistant(0.2, {})}), max_inflight=1) as a:
        a.list_states(project_id=SBX, page_cursor=None, timeout_s=0.05)
        assert a.inflight_count == 1
        deadline = time.monotonic() + 3
        while a.inflight_count and time.monotonic() < deadline:
            time.sleep(0.02)
        assert a.inflight_count == 0


def test_h02_deadline_rechecked_after_result_before_return():
    """Kết quả về kịp nhưng bước hoàn tất phía caller (map/ToolResult, GIL, đồng hồ chậm) vượt deadline → TIMEOUT."""
    from datetime import datetime, timezone

    def slow_clock_on_caller_thread():
        if threading.current_thread().name != 'plane-mcp-loop':
            time.sleep(0.25)
        return datetime.now(timezone.utc)

    ok_env = states(total_count=len(STATE_ROWS), count=len(STATE_ROWS), next_page_results=False)
    with make(Raw({'list_states': ok_env}), clock=slow_clock_on_caller_thread) as a:
        res = a.list_states(project_id=SBX, page_cursor=None, timeout_s=0.2)
    err(res, ErrorCode.TIMEOUT)


@pytest.mark.parametrize('bad', [1e300, 10 ** 12])
def test_l01_huge_timeout_is_validation_failed_not_upstream(bad):
    raw = Raw({'list_states': states(total_count=len(STATE_ROWS))})
    with make(raw) as a:
        err(a.list_states(project_id=SBX, page_cursor=None, timeout_s=bad), ErrorCode.VALIDATION_FAILED)
        assert raw.calls == [] and a.inflight_count == 0


def test_h02_max_inflight_validated():
    with pytest.raises(ValueError):
        make(Raw({}), max_inflight=0)


# ============================================================================ H-03 pagination metadata

@pytest.mark.parametrize('meta', [
    dict(total_count=-1),
    dict(total_count=-1, next_page_results=False),
    dict(total_count=True),
    dict(total_count='6'),
    dict(total_count=6.0),
    dict(total_results=-3),
    dict(count=-1, total_count=6),
    dict(count=2, total_count=6, next_page_results=False),          # count < rows
    dict(count=99, total_count=6),                                  # count > rows
    dict(total_count=2, next_page_results=False),                   # rows > total
    dict(total_count=6, total_results=7),                           # hai total mâu thuẫn
    dict(total_count=9, next_page_results=False),                   # thiếu row nhưng nói hết trang
    dict(total_count=6, next_page_results=True),                    # đủ row nhưng nói còn trang
    dict(total_count=6, next_page_results='false'),                 # kiểu sai
])
def test_h03_invalid_or_conflicting_metadata_fails_closed(meta):
    with make(Raw({'list_states': states(**meta)})) as a:
        err(a.list_states(project_id=SBX, page_cursor=None, timeout_s=T), ErrorCode.UPSTREAM_ERROR)


@pytest.mark.parametrize('meta', [dict(total_count=-1), dict(total_count=0, next_page_results=True),
                                  dict(total_count=True, next_page_results=False)])
def test_h03_no_fake_empty_complete(meta):
    with make(Raw({'list_states': env([], **meta)})) as a:
        err(a.list_states(project_id=SBX, page_cursor=None, timeout_s=T), ErrorCode.UPSTREAM_ERROR)


def test_h03_valid_metadata_still_works():
    n = len(STATE_ROWS)
    with make(Raw({'list_states': states(total_count=n, count=n, total_results=n, next_page_results=False)})) as a:
        res = a.list_states(project_id=SBX, page_cursor=None, timeout_s=T)
    assert res.status == 'SUCCESS' and len(res.data.items) == n
    with make(Raw({'list_states': env([], total_count=0, count=0, next_page_results=False)})) as a:
        res = a.list_states(project_id=SBX, page_cursor=None, timeout_s=T)
    assert res.status == 'SUCCESS' and res.data.can_conclude_absence()
    with make(Raw({'list_states': states(STATE_ROWS[:2], total_count=n, next_page_results=True)})) as a:
        res = a.list_states(project_id=SBX, page_cursor=None, timeout_s=T)
    assert res.status == 'INCOMPLETE'


def test_h03_next_page_false_without_total_is_not_proof_of_completeness():
    with make(Raw({'list_states': states(next_page_results=False)})) as a:
        res = a.list_states(project_id=SBX, page_cursor=None, timeout_s=T)
    assert res.status == 'INCOMPLETE' and not res.read_complete


@pytest.mark.parametrize('meta', [dict(total_count=-5), dict(total_count=0), dict(count=0, total_count=7)])
def test_h03_no_false_not_found_from_invalid_metadata(meta):
    issues = SNAP['project_issues'][SBX]['results']
    with make(Raw({'get_projects': SNAP['projects'], 'list_project_issues': env(issues, **meta)})) as a:
        res = a.get_work_item(project_id=SBX, work_item_id='no-such-uuid', timeout_s=T)
    err(res, ErrorCode.UPSTREAM_ERROR)


# ============================================================================ H-04 project membership

def ws_raw():
    return Raw({'get_workspace_members': SNAP['workspace_members']})


def test_h04_no_membership_source_never_returns_workspace_as_project_members():
    """Kể cả khi workspace list được tin là đủ: không có nguồn membership project → INCOMPLETE, không data."""
    with make(ws_raw()) as a:
        res = a.list_members(project_id=SBX, page_cursor=None, timeout_s=T)
    assert (res.status, res.error_code, res.data, res.read_complete) == \
        ('INCOMPLETE', ErrorCode.PAGINATION_INCOMPLETE, None, False)


def membership(mapping: dict[str, tuple[list[str], bool] | None]):
    async def source(project_id):
        return mapping.get(project_id)
    return source


def test_h04_only_verified_project_members_returned_and_eligible():
    src = membership({SBX: ([M[0], M[1], BOT], True)})
    with make(ws_raw(), project_member_source=src) as a:
        res = a.list_members(project_id=SBX, page_cursor=None, timeout_s=T)
    assert res.status == 'SUCCESS'
    by = {m.member_id: m for m in res.data.items}
    assert set(by) == {M[0], M[1], BOT}                   # workspace member khác bị loại
    assert by[M[0]].eligible and by[M[1]].eligible and not by[BOT].eligible
    assert all(m.project_id == SBX for m in res.data.items)


def test_h04_membership_unknown_for_project_is_incomplete():
    with make(ws_raw(), project_member_source=membership({SBX: ([M[0]], True)})) as a:
        res = a.list_members(project_id=DEV, page_cursor=None, timeout_s=T)
    assert res.status == 'INCOMPLETE' and res.data is None


def test_h04_member_missing_from_complete_workspace_list_fails_closed():
    with make(ws_raw(), project_member_source=membership({SBX: ([M[0], 'ghost-member'], True)})) as a:
        err(a.list_members(project_id=SBX, page_cursor=None, timeout_s=T), ErrorCode.UPSTREAM_ERROR)


def test_h04_incomplete_membership_or_workspace_is_incomplete():
    with make(ws_raw(), project_member_source=membership({SBX: ([M[0]], False)})) as a:
        res = a.list_members(project_id=SBX, page_cursor=None, timeout_s=T)
    assert res.status == 'INCOMPLETE' and [m.member_id for m in res.data.items] == [M[0]]
    with make(ws_raw(), project_member_source=membership({SBX: ([M[0]], True)}),
              trusted_full_list_tools={'get_projects'}) as a:
        res = a.list_members(project_id=SBX, page_cursor=None, timeout_s=T)
    assert res.status == 'INCOMPLETE'


def test_h04_mock_uses_synthetic_membership_not_workspace():
    with PlaneMockAdapter('success') as a:
        res = a.list_members(project_id=SBX, page_cursor=None, timeout_s=T)
    assert res.status == 'SUCCESS'
    assert {m.member_id for m in res.data.items} == set(SNAP['project_members'][SBX])
    assert len(res.data.items) < len(SNAP['workspace_members'])


# ============================================================================ M-01 duplicate IDs

def test_m01_identical_duplicate_rows_deduplicated():
    rows = [STATE_ROWS[0], STATE_ROWS[0], *STATE_ROWS[1:]]
    with make(Raw({'list_states': env(rows, total_count=len(rows), next_page_results=False)})) as a:
        res = a.list_states(project_id=SBX, page_cursor=None, timeout_s=T)
    assert res.status == 'SUCCESS' and len(res.data.items) == len(STATE_ROWS)
    assert len({r.id for r in res.data.items}) == len(res.data.items)


@pytest.mark.parametrize('tool', ['list_states', 'get_workspace_members', 'list_project_issues', 'get_projects'])
def test_m01_conflicting_duplicate_records_fail_closed(tool):
    base = {'list_states': STATE_ROWS, 'get_workspace_members': SNAP['workspace_members'],
            'list_project_issues': SNAP['project_issues'][SBX]['results'], 'get_projects': SNAP['projects']}[tool]
    rows = [*base, {**base[0], 'name': 'Bản ghi khác cùng ID'}]
    payload = rows if tool in ('get_workspace_members', 'get_projects') else env(rows, total_count=len(rows),
                                                                                    next_page_results=False)
    responses = {'get_projects': SNAP['projects'], 'list_states': states(total_count=len(STATE_ROWS)),
                 'get_workspace_members': SNAP['workspace_members'],
                 'list_project_issues': SNAP['project_issues'][SBX], tool: payload}
    method = {'list_states': ('list_states', dict(project_id=SBX, page_cursor=None)),
              'get_workspace_members': ('list_members', dict(project_id=SBX, page_cursor=None)),
              'list_project_issues': ('search_work_items', dict(project_id=SBX, query=None, page_cursor=None)),
              'get_projects': ('list_projects', dict(actor_scope='u', page_cursor=None))}[tool]
    with make(Raw(responses), project_member_source=membership({SBX: (M, True)})) as a:
        err(getattr(a, method[0])(**method[1], timeout_s=T), ErrorCode.UPSTREAM_ERROR)


# ============================================================================ M-02 lifecycle

def test_m02_close_with_inflight_call_is_clean_and_idempotent():
    started = threading.Event()

    async def slow(_):
        started.set()
        await asyncio.sleep(5)
        return {}

    loop_errors: list = []
    a = make(Raw({'list_states': slow}))
    a._loop.loop.call_soon_threadsafe(a._loop.loop.set_exception_handler, lambda _l, ctx: loop_errors.append(ctx))
    box: dict = {}
    th = threading.Thread(target=lambda: box.setdefault('r', a.list_states(project_id=SBX, page_cursor=None,
                                                                           timeout_s=5)))
    th.start()
    assert started.wait(2)
    t0 = time.monotonic()
    a.close()
    a.close()
    th.join(3)
    assert not th.is_alive() and time.monotonic() - t0 < 2.5
    err(box['r'], ErrorCode.UPSTREAM_ERROR)
    assert loop_errors == []
    res = a.list_states(project_id=SBX, page_cursor=None, timeout_s=T)
    err(res, ErrorCode.UPSTREAM_ERROR)


def test_m02_close_bounded_with_cancellation_resistant_task():
    a = make(Raw({'list_states': resistant(30, {})}))
    a.list_states(project_id=SBX, page_cursor=None, timeout_s=0.05)
    t0 = time.monotonic()
    a.close()
    assert time.monotonic() - t0 < 4


def test_m02_concurrent_close_from_many_threads():
    a = make(Raw({'list_states': states(total_count=len(STATE_ROWS))}))
    ths = [threading.Thread(target=a.close) for _ in range(8)]
    for t in ths:
        t.start()
    for t in ths:
        t.join(5)
    assert not any(t.is_alive() for t in ths)


# ============================================================================ L-01 input validation

@pytest.mark.parametrize('method,kwargs', [
    ('search_work_items', dict(project_id=SBX, query=123, page_cursor=None)),
    ('search_work_items', dict(project_id=SBX, query=['x'], page_cursor=None)),
    ('list_states', dict(project_id=123, page_cursor=None)),
    ('list_members', dict(project_id=['x'], page_cursor=None)),
    ('get_work_item', dict(project_id=SBX, work_item_id=7)),
    ('list_projects', dict(actor_scope=None, page_cursor=None)),
    ('list_labels', dict(project_id=SBX, page_cursor=5)),
])
def test_l01_malformed_caller_input_is_validation_failed(method, kwargs):
    raw = Raw({})
    with make(raw) as a:
        res = getattr(a, method)(**kwargs, timeout_s=T)
    err(res, ErrorCode.VALIDATION_FAILED)
    assert raw.calls == []


# ============================================================================ H-01 không tái phát (smoke)

def test_h01_still_closed():
    leak = {'id': 'x', 'name': 'leak', 'project': 'outside'}
    with make(Raw({'list_states': env([leak], total_count=1, next_page_results=False)})) as a:
        err(a.list_states(project_id=SBX, page_cursor=None, timeout_s=T), ErrorCode.SCOPE_VIOLATION)


# ============================================================================ phòng thủ allowlist ở constructor

def test_adapter_rewraps_broadened_allowlisted_session():
    raw = Raw({'create_issue': {'id': 'new'}})
    broad = mra.AllowlistedSession(raw, allowlist=mra.READ_TOOL_ALLOWLIST | {'create_issue'})
    with make(broad) as a:
        with pytest.raises(mra.ToolNotAllowedError):
            asyncio.run(a._transport.call_tool('create_issue', {}))
    assert raw.calls == []
