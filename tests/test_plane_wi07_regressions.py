"""WI-07 — regression test cho các lỗi review Giai đoạn 1 (C1, H1–H7 + Medium). Offline, không gọi Plane.

Viết TRƯỚC khi sửa để tái hiện lỗi; giữ lại làm hồi quy. Chữ ký PlaneReadPort chép từ
origin/feature/agent:agent/ports.py (commit d560490, WI-09) — nếu WI-09 đổi port, cập nhật bảng EXPECTED_PORT.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import time
from dataclasses import dataclass, field
from typing import Any

import pytest

import plane.mcp_read_adapter as mra
import plane.mock_adapter as mock
from shared.contracts import ToolResult
from shared.models import ErrorCode, MemberSummary, PaginatedResult, ProjectSummary

SBX = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'
DEV = '8e609f62-a4ab-4945-b48b-02440cfa0145'
T = 5.0  # timeout_s mặc định cho test

# agent/ports.py PlaneReadPort: tên tham số keyword-only (theo thứ tự) của từng method.
EXPECTED_PORT = {
    'list_projects': ['actor_scope', 'page_cursor', 'timeout_s'],
    'list_members': ['project_id', 'page_cursor', 'timeout_s'],
    'search_work_items': ['project_id', 'query', 'page_cursor', 'timeout_s'],
    'get_work_item': ['project_id', 'work_item_id', 'timeout_s'],
    'list_cycles': ['project_id', 'page_cursor', 'timeout_s'],
    'list_labels': ['project_id', 'page_cursor', 'timeout_s'],
    'list_states': ['project_id', 'page_cursor', 'timeout_s'],
}
PORT_CALLS = {
    'list_projects': dict(actor_scope='user-1', page_cursor=None, timeout_s=T),
    'list_members': dict(project_id=SBX, page_cursor=None, timeout_s=T),
    'search_work_items': dict(project_id=SBX, query=None, page_cursor=None, timeout_s=T),
    'get_work_item': dict(project_id=SBX, work_item_id='SBX-7', timeout_s=T),
    'list_cycles': dict(project_id=SBX, page_cursor=None, timeout_s=T),
    'list_labels': dict(project_id=SBX, page_cursor=None, timeout_s=T),
    'list_states': dict(project_id=SBX, page_cursor=None, timeout_s=T),
}
PAGED = [m for m in EXPECTED_PORT if 'page_cursor' in EXPECTED_PORT[m]]


# ----------------------------------------------------------------------------- session MCP giả (async)

@dataclass
class _Block:
    text: str


@dataclass
class _Res:
    content: list
    is_error: bool = False


@dataclass
class RawSession:
    """MCP session thô giả. responses[tool] = dữ liệu JSON | chuỗi text | Exception | async callable."""
    responses: dict[str, Any]
    calls: list = field(default_factory=list)

    async def call_tool(self, name, arguments=None):
        self.calls.append((name, dict(arguments or {})))
        resp = self.responses[name]
        if isinstance(resp, BaseException):
            raise resp
        if callable(resp):
            resp = await resp(arguments)
        return _Res([_Block(resp if isinstance(resp, str) else json.dumps(resp, ensure_ascii=False))])


FIX = mock.load_fixture(mock.DEFAULT_SNAPSHOT) if hasattr(mock, 'DEFAULT_SNAPSHOT') else mock.load_fixture()


def _projects():
    return [{'id': SBX, 'name': 'Sandbox', 'identifier': 'SBX'}, {'id': DEV, 'name': 'Development', 'identifier': 'DEV'}]


def make(raw, **kw):
    kw.setdefault('allowed_project_ids', {SBX})
    kw.setdefault('actor_projects', lambda actor: {SBX, DEV})
    return mra.PlaneMCPReadAdapter(raw, **kw)


def contract_ok(res):
    """Kit kiểm tra của WI-09 (tests/agent_doubles.py: assert_plane_read_contract)."""
    assert isinstance(res, ToolResult)
    ToolResult.model_validate(res.model_dump())
    if res.status == 'ERROR':
        assert res.data is None and res.error_code is not None and not res.read_complete
    if isinstance(res.data, PaginatedResult):
        assert res.read_complete == res.data.complete
        assert (res.status == 'SUCCESS') == res.data.complete


# ============================================================================ C1 — tương thích PlaneReadPort

@pytest.mark.parametrize('method', sorted(EXPECTED_PORT))
def test_c1_port_signature_sync_keyword_only(method):
    fn = getattr(mra.PlaneMCPReadAdapter, method)
    assert not inspect.iscoroutinefunction(fn), 'PlaneReadPort là đồng bộ'
    params = [p for p in inspect.signature(fn).parameters.values() if p.name != 'self']
    assert [p.name for p in params] == EXPECTED_PORT[method]
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in params)


@pytest.mark.parametrize('method', sorted(EXPECTED_PORT))
def test_c1_port_call_returns_contract_toolresult(method):
    with mock.PlaneMockAdapter('success') as adapter:
        res = getattr(adapter, method)(**PORT_CALLS[method])
    contract_ok(res)
    assert res.status == 'SUCCESS', (res.status, res.error_code)
    if method in PAGED:
        assert isinstance(res.data, PaginatedResult)


def test_c1_projects_and_members_are_paginated_dtos():
    with mock.PlaneMockAdapter('success') as adapter:
        p = adapter.list_projects(**PORT_CALLS['list_projects'])
        m = adapter.list_members(**PORT_CALLS['list_members'])
    assert isinstance(p.data, PaginatedResult) and all(isinstance(x, ProjectSummary) for x in p.data.items)
    assert isinstance(m.data, PaginatedResult) and all(isinstance(x, MemberSummary) for x in m.data.items)
    assert p.data.next_cursor is None and m.data.next_cursor is None


@pytest.mark.parametrize('method', PAGED)
def test_c1_unknown_page_cursor_rejected_before_transport(method):
    """Adapter không phát hành cursor (MCP tools không nhận cursor — G02) → cursor lạ không được lặp lại trang 1."""
    with mock.PlaneMockAdapter('success') as adapter:
        res = getattr(adapter, method)(**{**PORT_CALLS[method], 'page_cursor': 'offset:3'})
        assert (res.status, res.error_code, res.data) == ('ERROR', ErrorCode.VALIDATION_FAILED, None)
        assert adapter.calls == []
    contract_ok(res)


def test_c1_timeout_s_is_respected():
    async def slow(_):
        await asyncio.sleep(10)
    with make(RawSession({'list_states': slow})) as adapter:
        t0 = time.monotonic()
        res = adapter.list_states(project_id=SBX, page_cursor=None, timeout_s=0.2)
        elapsed = time.monotonic() - t0
    assert (res.status, res.error_code) == ('ERROR', ErrorCode.TIMEOUT)
    assert elapsed < 1.5
    contract_ok(res)


@pytest.mark.parametrize('bad', [0, -1, float('nan'), float('inf')])
def test_c1_invalid_timeout_rejected(bad):
    raw = RawSession({'list_states': {'results': [], 'total_count': 0}})
    with make(raw) as adapter:
        res = adapter.list_states(project_id=SBX, page_cursor=None, timeout_s=bad)
    assert res.error_code == ErrorCode.VALIDATION_FAILED and raw.calls == []


def test_c1_concurrent_calls_from_threads():
    """Dispatcher WI-09 gọi adapter từ thread pool (BoundedCallRunner)."""
    import concurrent.futures
    with mock.PlaneMockAdapter('success') as adapter:
        with concurrent.futures.ThreadPoolExecutor(4) as ex:
            results = list(ex.map(lambda _: adapter.list_states(**PORT_CALLS['list_states']), range(8)))
    assert all(r.status == 'SUCCESS' for r in results)


# ============================================================================ H1 / H2 — không báo đủ khi thiếu

def test_h1_no_public_raw_dispatcher():
    public = {n for n in dir(mra.PlaneMCPReadAdapter) if not n.startswith('_')}
    assert 'invoke_tool' not in public


@pytest.mark.parametrize('envelope', [  # row có `project` như bằng chứng G04 thật (ownership: H-01)
    {'results': [{'id': 's1', 'name': 'A', 'project': SBX}], 'next_page_results': True, 'next_cursor': '100:1:0'},
    {'results': [{'id': 's1', 'name': 'A', 'project': SBX}], 'total_count': 5},
    {'results': [{'id': 's1', 'name': 'A', 'project': SBX}]},  # không có metadata phân trang → không chứng minh được đủ
])
def test_h1_incomplete_or_unproven_envelope_is_incomplete(envelope):
    with make(RawSession({'list_states': envelope})) as adapter:
        res = adapter.list_states(project_id=SBX, page_cursor=None, timeout_s=T)
    assert res.status == 'INCOMPLETE' and not res.read_complete
    assert res.error_code == ErrorCode.PAGINATION_INCOMPLETE
    assert res.data.complete is False and res.data.next_cursor is None  # không phát cursor không dùng được
    contract_ok(res)


def test_h2_bare_list_not_trusted_as_complete_by_default():
    members = [{'id': 'u1', 'display_name': 'a', 'is_active': True, 'is_bot': False, 'role': 15}]
    raw = RawSession({'get_workspace_members': members, 'get_projects': _projects()})

    async def source(_pid):  # membership đủ; chỉ workspace list trần là chưa được tin
        return ['u1'], True
    with make(raw, project_member_source=source) as adapter:
        m = adapter.list_members(project_id=SBX, page_cursor=None, timeout_s=T)
        p = adapter.list_projects(actor_scope='user-1', page_cursor=None, timeout_s=T)
    for res in (m, p):
        assert res.status == 'INCOMPLETE' and not res.read_complete and res.data.complete is False
        contract_ok(res)


def test_h2_bare_list_complete_only_when_explicitly_trusted():
    raw = RawSession({'get_projects': _projects()})
    with make(raw, trusted_full_list_tools={'get_projects'}) as adapter:
        res = adapter.list_projects(actor_scope='user-1', page_cursor=None, timeout_s=T)
    assert res.status == 'SUCCESS' and res.data.complete


def test_h2_trusted_list_rejects_unknown_tool_names():
    with pytest.raises(ValueError):
        make(RawSession({}), trusted_full_list_tools={'create_issue'})


# ============================================================================ H3 — workspace member ≠ project member

def test_h3_workspace_members_never_presented_as_project_members_without_evidence():
    """H3 (vòng 1) + H-04 (vòng 2): không có nguồn membership → không trả workspace member nào."""
    ws = [{'id': 'u1', 'display_name': 'a', 'is_active': True, 'is_bot': False, 'role': 15, 'email': 'a@b.c'}]
    with make(RawSession({'get_workspace_members': ws}), trusted_full_list_tools={'get_workspace_members'}) as adapter:
        res = adapter.list_members(project_id=SBX, page_cursor=None, timeout_s=T)
    assert (res.status, res.data, res.read_complete) == ('INCOMPLETE', None, False)
    with mock.PlaneMockAdapter('success') as adapter:
        res = adapter.list_members(project_id=SBX, page_cursor=None, timeout_s=T)
    assert all(m.role.startswith('workspace:') for m in res.data.items)
    dumped = json.dumps([m.model_dump(mode='json') for m in res.data.items])
    assert '@' not in dumped and 'email' not in dumped


# ============================================================================ H4 — phạm vi bắt buộc, fail-closed

def test_h4_allowed_project_ids_required():
    with pytest.raises(TypeError):
        mra.PlaneMCPReadAdapter(RawSession({}))  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        mra.PlaneMCPReadAdapter(RawSession({}), allowed_project_ids=set())


@pytest.mark.parametrize('method', [m for m in EXPECTED_PORT if m != 'list_projects'])
def test_h4_project_outside_scope_blocked_before_transport(method):
    raw = RawSession({})
    with make(raw) as adapter:
        res = getattr(adapter, method)(**{**PORT_CALLS[method], 'project_id': DEV})
    assert (res.status, res.error_code) == ('ERROR', ErrorCode.SCOPE_VIOLATION) and raw.calls == []


def test_h4_list_projects_filtered_by_actor_and_deployment_scope():
    raw = RawSession({'get_projects': _projects()})
    scopes = {'alice': {SBX, DEV}, 'bob': {DEV}}
    with make(raw, allowed_project_ids={SBX, DEV}, actor_projects=lambda a: scopes.get(a, set()),
              trusted_full_list_tools={'get_projects'}) as adapter:
        alice = adapter.list_projects(actor_scope='alice', page_cursor=None, timeout_s=T)
        bob = adapter.list_projects(actor_scope='bob', page_cursor=None, timeout_s=T)
        eve = adapter.list_projects(actor_scope='eve', page_cursor=None, timeout_s=T)
    assert {p.project_id for p in alice.data.items} == {SBX, DEV}
    assert [p.project_id for p in bob.data.items] == [DEV]
    assert eve.status == 'SUCCESS' and eve.data.items == []


def test_h4_list_projects_fails_closed_without_actor_resolver_or_actor():
    raw = RawSession({'get_projects': _projects()})
    with mra.PlaneMCPReadAdapter(raw, allowed_project_ids={SBX}) as adapter:
        res = adapter.list_projects(actor_scope='alice', page_cursor=None, timeout_s=T)
    assert res.error_code == ErrorCode.SCOPE_VIOLATION and raw.calls == []
    with make(raw) as adapter:
        res = adapter.list_projects(actor_scope='', page_cursor=None, timeout_s=T)
    assert res.error_code == ErrorCode.SCOPE_VIOLATION


def test_h4_actor_resolver_failure_is_scope_violation():
    def boom(_):
        raise RuntimeError('db down')
    with make(RawSession({'get_projects': _projects()}), actor_projects=boom) as adapter:
        res = adapter.list_projects(actor_scope='alice', page_cursor=None, timeout_s=T)
    assert res.error_code == ErrorCode.SCOPE_VIOLATION


# ============================================================================ H5 — lỗi mapping → ToolResult ERROR

@pytest.mark.parametrize('rows', [
    [{'id': 'p1', 'name': '', 'identifier': 'X'}],   # name rỗng → ValidationError
    [{'name': 'x'}],                                  # thiếu id → KeyError
    [None],                                           # row không phải dict
])
def test_h5_project_mapping_error_is_error_result(rows):
    with make(RawSession({'get_projects': rows}), allowed_project_ids={'p1'},
              trusted_full_list_tools={'get_projects'}) as adapter:
        res = adapter.list_projects(actor_scope='u', page_cursor=None, timeout_s=T)
    assert (res.status, res.error_code, res.data) == ('ERROR', ErrorCode.UPSTREAM_ERROR, None)
    contract_ok(res)


def test_h5_bad_date_in_detail_is_error_result():
    snap = mock.load_fixture(mock.DEFAULT_SNAPSHOT)
    detail = {**snap['issue_details']['03a045bc-f4d6-4820-8f52-4eb22bec0da3'], 'target_date': '30/11/2026'}
    raw = RawSession({'get_projects': _projects(), 'get_issue_using_readable_identifier': detail})
    with make(raw) as adapter:
        res = adapter.get_work_item(project_id=SBX, work_item_id='SBX-7', timeout_s=T)
    assert (res.status, res.error_code) == ('ERROR', ErrorCode.UPSTREAM_ERROR)


def test_h5_error_result_does_not_leak_raw_values():
    rows = [{'id': 'p1', 'name': '', 'identifier': 'X', 'secret': 'tok_SECRET'}]
    with make(RawSession({'get_projects': rows}), allowed_project_ids={'p1'},
              trusted_full_list_tools={'get_projects'}) as adapter:
        res = adapter.list_projects(actor_scope='u', page_cursor=None, timeout_s=T)
    assert 'SECRET' not in res.model_dump_json()


# ============================================================================ H6 — đúng 1 lần thử

@pytest.mark.parametrize('text,code', [
    ('Request failed: Request failed with status code 429', ErrorCode.RATE_LIMITED),
    ('Request failed: Request failed with status code 502', ErrorCode.UPSTREAM_ERROR),
])
def test_h6_adapter_attempts_exactly_once(text, code):
    raw = RawSession({'list_states': text})
    with make(raw) as adapter:
        res = adapter.list_states(project_id=SBX, page_cursor=None, timeout_s=T)
    assert res.error_code == code and len(raw.calls) == 1


def test_h6_timeout_attempts_exactly_once():
    raw = RawSession({'list_states': TimeoutError('t')})
    with make(raw) as adapter:
        res = adapter.list_states(project_id=SBX, page_cursor=None, timeout_s=T)
    assert res.error_code == ErrorCode.TIMEOUT and len(raw.calls) == 1


# ============================================================================ H7 — không vòng qua allowlist

def _reachable(obj, depth=4, seen=None):
    seen = seen if seen is not None else set()
    if id(obj) in seen or depth < 0:
        return
    seen.add(id(obj))
    yield obj
    attrs = {}
    if hasattr(obj, '__dict__'):
        attrs.update(vars(obj))
    for slot in getattr(type(obj), '__slots__', ()):
        if hasattr(obj, slot):
            attrs[slot] = getattr(obj, slot)
    for v in attrs.values():
        if isinstance(v, (str, bytes, int, float, bool, type(None))):
            continue
        if isinstance(v, (list, tuple, set, frozenset)):
            for x in v:
                yield from _reachable(x, depth - 1, seen)
        elif isinstance(v, dict):
            for x in v.values():
                yield from _reachable(x, depth - 1, seen)
        else:
            yield from _reachable(v, depth - 1, seen)


@pytest.mark.parametrize('factory', ['real', 'mock'])
def test_h7_no_attribute_path_reaches_raw_transport(factory):
    raw = RawSession({'create_issue': {'id': 'new'}})
    adapter = make(raw) if factory == 'real' else mock.PlaneMockAdapter('success')
    with adapter:
        sessions = [o for o in _reachable(adapter) if hasattr(o, 'call_tool') and o is not adapter]
        assert sessions, 'phải có session đã bọc allowlist'
        for s in sessions:
            assert isinstance(s, mra.AllowlistedSession), type(s)
            with pytest.raises(mra.ToolNotAllowedError):
                asyncio.run(s.call_tool('create_issue', {'name': 'x'}))
    assert raw.calls == []
    assert not hasattr(mock.PlaneMockAdapter, 'session')


def test_h7_allowlisted_session_blocks_every_non_read_tool():
    raw = RawSession({})
    guard = mra.AllowlistedSession(raw)
    for tool in ('create_issue', 'update_issue', 'delete_issue', 'get_user', 'create_issue_comment', ''):
        with pytest.raises(mra.ToolNotAllowedError):
            asyncio.run(guard.call_tool(tool, {}))
    assert raw.calls == []


# ============================================================================ Medium — mock, phụ thuộc, live wiring

def test_mock_is_deterministic():
    def snap():
        with mock.PlaneMockAdapter('success') as a:
            return [a.list_states(**PORT_CALLS['list_states']).model_dump(mode='json'),
                    a.search_work_items(**PORT_CALLS['search_work_items']).model_dump(mode='json')]
    assert snap() == snap()


def test_mock_snapshot_is_versioned_and_labelled_synthetic():
    snap = mock.load_fixture(mock.DEFAULT_SNAPSHOT)
    assert snap['dataset_version'] and 'synthetic' in snap['provenance'].lower()
    with mock.PlaneMockAdapter('success') as a:
        res = a.list_states(**PORT_CALLS['list_states'])
    assert res.provenance.startswith('mock:') and snap['dataset_version'] in res.provenance


def test_mock_does_not_fabricate_missing_details():
    snap = mock.load_fixture(mock.DEFAULT_SNAPSHOT)
    snap['issue_details'].pop(next(iter(snap['issue_details'])))
    with mock.PlaneMockAdapter('success', snapshot=snap) as a:
        res = a.search_work_items(**PORT_CALLS['search_work_items'])
    assert res.status == 'ERROR'  # không trả assignees=[] bịa như dữ liệu đầy đủ


def test_mock_assignees_come_from_snapshot_details():
    with mock.PlaneMockAdapter('success') as a:
        res = a.search_work_items(**PORT_CALLS['search_work_items'])
    snap = mock.load_fixture(mock.DEFAULT_SNAPSHOT)
    for item in res.data.items:
        raw_assignees = snap['issue_details'][item.work_item_id]['assignees']
        assert item.assignee_ids == [a if isinstance(a, str) else a['id'] for a in raw_assignees]


def test_live_requirements_file_pins_mcp():
    import pathlib
    req = (pathlib.Path(mra.__file__).parent / 'requirements-live.txt').read_text(encoding='utf-8')
    assert any(line.startswith('mcp') and '<' in line for line in req.splitlines())


def test_stdio_launch_command_uses_npx_cmd_on_windows():
    assert mra._stdio_launch_command('npx', 'win32') == ('cmd.exe', ['/d', '/s', '/c', 'npx.cmd'])
    assert mra._stdio_launch_command('npx', 'linux') == ('npx', [])


def test_connect_requires_pinned_server_version(monkeypatch):
    monkeypatch.delenv('PLANE_MCP_SERVER_VERSION', raising=False)
    with pytest.raises(ValueError):
        with mra.PlaneMCPReadAdapter.connect(allowed_project_ids={SBX}, api_key='k', workspace_slug='w'):
            pass


def test_connect_with_injected_session_factory_runs_on_private_loop():
    from contextlib import asynccontextmanager
    raw = RawSession({'list_states': {'results': [], 'total_count': 0, 'next_page_results': False}})
    closed = []

    @asynccontextmanager
    async def factory():
        try:
            yield raw
        finally:
            closed.append(True)

    with mra.PlaneMCPReadAdapter.connect(allowed_project_ids={SBX}, session_factory=factory) as adapter:
        res = adapter.list_states(project_id=SBX, page_cursor=None, timeout_s=T)
    assert res.status == 'SUCCESS' and closed == [True]
