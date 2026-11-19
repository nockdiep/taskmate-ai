"""WI-07: Plane READ adapter (MCP) + mock adapter. Offline hoàn toàn — không gọi Plane thật, không WRITE."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import pytest

from plane.mcp_read_adapter import (
    READ_TOOL_ALLOWLIST,
    PlaneMCPReadAdapter,
    ToolNotAllowedError,
    classify_error_text,
    extract_page,
)
from plane.mock_adapter import MOCK_CURSOR, MOCK_MODES, PlaneMockAdapter, load_fixture
from shared.contracts import ToolResult
from shared.models import ErrorCode, MemberSummary, PaginatedResult, Priority, WorkItemDetail

FIX = load_fixture()
SBX = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'
DEV = '8e609f62-a4ab-4945-b48b-02440cfa0145'
ITEM_A = '03a045bc-f4d6-4820-8f52-4eb22bec0da3'  # SBX-7, có detail sample thật (G04)
BOT_ID = '95e13251-2e55-475f-be8e-b534abfda3af'

# 10 tool bị chặn có trong bằng chứng G07 + các tool ghi/xóa điển hình của Plane MCP.
BLOCKED_TOOLS = sorted(set(FIX['G07_write_isolation']['blocked_sample']) | {
    'create_issue', 'update_issue', 'delete_issue', 'create_project', 'update_project', 'delete_project',
    'create_cycle', 'update_cycle', 'delete_cycle', 'add_cycle_issues', 'transfer_cycle_issues',
    'create_label', 'update_label', 'delete_label', 'create_module', 'add_module_issues',
    'create_issue_comment', 'get_user', 'get_issue_comments',
})


def run(coro):
    return asyncio.run(coro)


def _text(obj: Any) -> str:
    return obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)


@dataclass
class FakeResult:
    content: list
    is_error: bool = False


@dataclass
class FakeBlock:
    text: str


@dataclass
class FakeSession:
    """Session MCP giả: responses[tool] = dữ liệu | text | Exception | list các phần tử đó (lần lượt)."""
    responses: dict[str, Any]
    is_error: bool = False
    calls: list = field(default_factory=list)

    async def call_tool(self, name, arguments=None):
        self.calls.append((name, arguments))
        resp = self.responses[name]
        if isinstance(resp, list) and resp and isinstance(resp[0], _Seq):
            resp = resp.pop(0).value
        if isinstance(resp, BaseException):
            raise resp
        if callable(resp):
            return await resp(arguments)
        return FakeResult([FakeBlock(_text(resp))], self.is_error)


@dataclass
class _Seq:
    value: Any


async def _no_sleep(_):
    return None


def make(session, **kw) -> PlaneMCPReadAdapter:
    kw.setdefault('sleep', _no_sleep)
    return PlaneMCPReadAdapter(session, **kw)


def assert_coherent(res: ToolResult):
    """Dựng lại qua validator để chắc chắn ToolResult.coherent() vẫn đúng."""
    ToolResult.model_validate(res.model_dump())
    if res.status == 'SUCCESS':
        assert res.read_complete and res.error_code is None
    else:
        assert not res.read_complete and res.error_code is not None


# ============================================================================ G07 allowlist

def test_allowlist_is_exactly_seven_read_tools():
    assert READ_TOOL_ALLOWLIST == {
        'get_projects', 'get_workspace_members', 'list_project_issues', 'get_issue_using_readable_identifier',
        'list_cycles', 'list_labels', 'list_states'}
    assert set(FIX['G07_write_isolation']['allowed_read_tools']) == READ_TOOL_ALLOWLIST


@pytest.mark.parametrize('tool', BLOCKED_TOOLS)
def test_non_allowlisted_tool_blocked_before_transport(tool):
    session = FakeSession(responses={})
    adapter = make(session)
    res = run(adapter.invoke_tool(tool, {'project_id': SBX, 'name': 'x'}))
    assert res.status == 'ERROR' and res.error_code == ErrorCode.SCOPE_VIOLATION and res.data is None
    with pytest.raises(ToolNotAllowedError) as exc:
        run(adapter._invoke(tool, {}))
    assert exc.value.code == ErrorCode.SCOPE_VIOLATION
    assert session.calls == []  # không chạm transport
    assert_coherent(res)


def test_mock_also_blocks_and_never_reaches_fixture_session():
    adapter = PlaneMockAdapter('success')
    for tool in BLOCKED_TOOLS:
        assert run(adapter.invoke_tool(tool)).error_code == ErrorCode.SCOPE_VIOLATION
    assert adapter.calls == []


def test_adapter_has_no_write_methods():
    public = {n for n in dir(PlaneMCPReadAdapter) if not n.startswith('_')}
    assert not any(n.startswith(('create', 'update', 'delete', 'add', 'transfer', 'assign', 'attach')) for n in public)


def test_invoke_tool_redacts_email():
    res = run(PlaneMockAdapter('success').invoke_tool('get_workspace_members'))
    assert res.status == 'SUCCESS'
    assert '@' not in json.dumps(res.data)


# ============================================================================ G03/G10 members

def test_members_hide_email_and_bot_not_eligible():
    res = run(PlaneMockAdapter('success').list_members(SBX))
    assert res.status == 'SUCCESS' and res.read_complete
    assert len(res.data) == len(FIX['G03_members']) == 6
    dumped = json.dumps([m.model_dump(mode='json') for m in res.data])
    assert '@' not in dumped and 'email' not in dumped and 'avatar' not in dumped
    by_id = {m.member_id: m for m in res.data}
    bot = by_id[BOT_ID]
    assert bot.display_name == 'Plane' and bot.eligible is False and bot.status == 'active' and bot.role == 'admin'
    assert sum(m.eligible for m in res.data) == 5
    assert all(isinstance(m, MemberSummary) and m.project_id == SBX for m in res.data)
    assert_coherent(res)


def test_inactive_member_not_eligible():
    raw = [{'id': 'u1', 'display_name': 'a', 'is_active': False, 'is_bot': False, 'role': 15, 'email': 'x@y.z'}]
    res = run(make(FakeSession({'get_workspace_members': raw})).list_members(SBX))
    m = res.data[0]
    assert (m.status, m.eligible, m.role) == ('inactive', False, 'member')


# ============================================================================ G04 enrich

def test_search_enriches_missing_fields_from_detail():
    adapter = PlaneMockAdapter('success')
    res = run(adapter.search_work_items(SBX))
    assert res.status == 'SUCCESS' and isinstance(res.data, PaginatedResult)
    assert res.data.complete and res.data.next_cursor is None
    assert len(res.data.items) == 7
    detail_calls = [a for n, a in adapter.calls if n == 'get_issue_using_readable_identifier']
    assert len(detail_calls) == 7
    assert {'project_identifier': 'SBX', 'issue_identifier': '7'} in detail_calls
    item = next(i for i in res.data.items if i.work_item_id == ITEM_A)
    assert item.title == 'Việc con A'
    assert item.state_id == '581db3c6-b00c-496b-a49b-c87cba1137df'
    assert item.priority == Priority.NONE and item.assignee_ids == [] and item.label_ids == []
    assert item.cycle_id is None and item.due_date is None
    assert_coherent(res)


def test_search_without_enrich_maps_list_rows_only():
    adapter = PlaneMockAdapter('success')
    res = run(adapter.search_work_items(SBX, enrich_details=False))
    assert res.status == 'SUCCESS' and len(res.data.items) == 7
    assert all(n != 'get_issue_using_readable_identifier' for n, _ in adapter.calls)
    high = next(i for i in res.data.items if i.title == 'Thử gán người và hạn chót')
    assert high.priority == Priority.HIGH and high.state_id == 'a1357254-739c-48a3-8171-339467fb6037'


def test_detail_mapping_full_fields_and_extra_dropped():
    detail = {**FIX['G04_issue_detail_sample'],
              'assignees': ['m1', {'id': 'm2'}], 'labels': [{'id': 'l1'}], 'cycle_id': 'c1',
              'target_date': '2026-11-30', 'description_stripped': 'Mô tả', 'priority': 'urgent'}
    session = FakeSession({'get_projects': FIX['G03_projects'], 'get_issue_using_readable_identifier': detail,
                           'list_project_issues': FIX['G04_list_project_issues']})
    res = run(make(session).get_work_item(SBX, ITEM_A))
    assert res.status == 'SUCCESS' and isinstance(res.data, WorkItemDetail)
    d = res.data
    assert (d.work_item_id, d.title, d.assignee_ids, d.label_ids, d.cycle_id) == (ITEM_A, 'Việc con A', ['m1', 'm2'], ['l1'], 'c1')
    assert d.due_date == date(2026, 11, 30) and d.description == 'Mô tả' and d.priority == Priority.URGENT
    assert d.provenance.endswith('get_issue_using_readable_identifier')
    assert set(d.model_dump()) == set(WorkItemDetail.model_fields)  # extra='forbid' không bị vi phạm
    assert_coherent(res)


def test_get_work_item_by_readable_id_and_wrong_project_prefix():
    adapter = PlaneMockAdapter('success')
    assert run(adapter.get_work_item(SBX, 'SBX-7')).data.work_item_id == ITEM_A
    res = run(adapter.get_work_item(SBX, 'DEV-7'))
    assert res.status == 'ERROR' and res.error_code == ErrorCode.SCOPE_VIOLATION


def test_get_work_item_not_found_only_after_complete_read():
    res = run(PlaneMockAdapter('success').get_work_item(SBX, 'no-such-uuid'))
    assert res.status == 'ERROR' and res.error_code == ErrorCode.NOT_FOUND
    res = run(PlaneMockAdapter('incomplete_pagination').get_work_item(SBX, 'fa881169-d99e-4337-bb76-b7a942a3912d'))
    assert res.status == 'INCOMPLETE' and res.error_code == ErrorCode.PAGINATION_INCOMPLETE and res.data is None
    assert_coherent(res)


def test_search_filters():
    adapter = PlaneMockAdapter('success')
    assert [i.work_item_id for i in run(adapter.search_work_items(SBX, query='việc con a')).data.items] == [ITEM_A]
    todo = 'c19ea9f6-b006-4a69-8dca-96b9e6b04c22'
    assert len(run(adapter.search_work_items(SBX, state_id=todo)).data.items) == 2
    assert run(adapter.search_work_items(SBX, assignee_id='nobody')).data.items == []
    res = run(adapter.search_work_items(SBX, label_id='x', enrich_details=False))
    assert res.status == 'ERROR' and res.error_code == ErrorCode.VALIDATION_FAILED


# ============================================================================ G08 lỗi / timeout

@pytest.mark.parametrize('status,code', [
    (401, ErrorCode.AUTH_FAILED), (403, ErrorCode.FORBIDDEN), (404, ErrorCode.NOT_FOUND),
    (429, ErrorCode.RATE_LIMITED), (408, ErrorCode.TIMEOUT), (504, ErrorCode.TIMEOUT),
    (500, ErrorCode.UPSTREAM_ERROR), (502, ErrorCode.UPSTREAM_ERROR)])
def test_classify_http_status_in_text(status, code):
    assert classify_error_text(f'Request failed: Request failed with status code {status}') == code


def test_404_with_is_error_false_from_g08_evidence():
    ev = FIX['G08_not_found_check']
    assert ev['is_error'] is False
    session = FakeSession({'get_projects': FIX['G03_projects'],
                           'get_issue_using_readable_identifier': ev['response']})
    res = run(make(session).get_work_item(SBX, 'SBX-999999'))
    assert (res.status, res.error_code, res.data, res.read_complete) == ('ERROR', ErrorCode.NOT_FOUND, None, False)
    assert_coherent(res)


def test_json_text_mentioning_status_code_is_data_not_error():
    rows = [{**FIX['G03_projects'][0], 'name': 'Fix: status code 404 when login'}]
    res = run(make(FakeSession({'get_projects': rows})).list_projects())
    assert res.status == 'SUCCESS' and res.data[0].name.startswith('Fix')


def test_is_error_true_and_non_json_are_upstream_errors():
    res = run(make(FakeSession({'get_projects': 'boom'}, is_error=True)).list_projects())
    assert res.error_code == ErrorCode.UPSTREAM_ERROR
    res = run(make(FakeSession({'get_projects': 'not json at all'})).list_projects())
    assert res.error_code == ErrorCode.UPSTREAM_ERROR


def test_timeout_maps_to_timeout_error():
    async def slow(_):
        await asyncio.sleep(1)
    res = run(make(FakeSession({'get_projects': slow}), timeout_seconds=0.01, max_retries=0).list_projects())
    assert (res.status, res.error_code, res.data) == ('ERROR', ErrorCode.TIMEOUT, None)
    assert_coherent(res)


def test_read_retry_on_429_then_success_but_not_on_403():
    rl = 'Request failed: Request failed with status code 429'
    session = FakeSession({'get_projects': [_Seq(rl), _Seq(FIX['G03_projects'])]})
    res = run(make(session, max_retries=2).list_projects())
    assert res.status == 'SUCCESS' and len(session.calls) == 2
    session = FakeSession({'get_projects': 'Request failed with status code 403'})
    res = run(make(session, max_retries=2).list_projects())
    assert res.error_code == ErrorCode.FORBIDDEN and len(session.calls) == 1


def test_transport_exception_message_not_leaked():
    session = FakeSession({'get_projects': RuntimeError('https://api.plane.so?token=SECRET')})
    res = run(make(session, max_retries=0).list_projects())
    assert res.error_code == ErrorCode.UPSTREAM_ERROR
    assert 'SECRET' not in res.model_dump_json()


# ============================================================================ phân trang / scope

def test_complete_envelope_drops_plane_raw_cursor():
    raw = FIX['G04_list_states']
    assert raw['next_cursor'] and raw['next_page_results'] is False
    rows, complete, cursor = extract_page(raw)
    assert complete and cursor is None and len(rows) == 6
    res = run(PlaneMockAdapter('success').list_states(SBX))
    assert res.status == 'SUCCESS' and res.data.next_cursor is None
    assert {r.kind for r in res.data.items} == {'STATE'} and len(res.data.items) == 6


@pytest.mark.parametrize('envelope', [
    {'results': [{'id': 's1', 'name': 'A'}], 'next_page_results': True, 'next_cursor': '100:1:0'},
    {'results': [{'id': 's1', 'name': 'A'}], 'total_count': 5},
])
def test_incomplete_envelope_is_incomplete(envelope):
    res = run(make(FakeSession({'list_states': envelope})).list_states(SBX))
    assert res.status == 'INCOMPLETE' and not res.read_complete
    assert res.error_code == ErrorCode.PAGINATION_INCOMPLETE
    assert res.data.complete is False and res.data.next_cursor
    assert_coherent(res)


def test_labels_and_cycles_map_to_plane_ref():
    adapter = PlaneMockAdapter('success')
    labels = run(adapter.list_labels(SBX)).data.items
    cycles = run(adapter.list_cycles(SBX)).data.items
    assert {l.name for l in labels} == {'Attachments', 'cycle-test', 'ui', 'test'}
    assert [(c.name, c.kind) for c in cycles] == [('Cycle thử 1', 'CYCLE')]


def test_project_scope_enforced_before_transport():
    adapter = PlaneMockAdapter('success', allowed_project_ids={SBX})
    res = run(adapter.list_states(DEV))
    assert res.error_code == ErrorCode.SCOPE_VIOLATION and adapter.calls == []
    projects = run(adapter.list_projects()).data
    assert [p.project_id for p in projects] == [SBX]


def test_rows_of_other_project_dropped():
    env = {'results': [{'id': 's1', 'name': 'A', 'project': SBX}, {'id': 's2', 'name': 'B', 'project': DEV}],
           'next_page_results': False}
    res = run(make(FakeSession({'list_states': env})).list_states(SBX))
    assert [r.id for r in res.data.items] == ['s1']


# ============================================================================ 5 mode của mock

ALL_CALLS = [
    ('list_projects', ()), ('list_members', (SBX,)), ('search_work_items', (SBX,)),
    ('get_work_item', (SBX, ITEM_A)), ('list_states', (SBX,)), ('list_labels', (SBX,)), ('list_cycles', (SBX,)),
]


@pytest.mark.parametrize('method,args', ALL_CALLS)
def test_mode_success(method, args):
    res = run(getattr(PlaneMockAdapter('success'), method)(*args))
    assert res.status == 'SUCCESS' and res.read_complete and res.data
    assert res.provenance.startswith('mock:success')
    assert_coherent(res)


@pytest.mark.parametrize('method,args', [c for c in ALL_CALLS if c[0] != 'get_work_item'])
def test_mode_empty_complete(method, args):
    res = run(getattr(PlaneMockAdapter('empty_complete'), method)(*args))
    assert res.status == 'SUCCESS' and res.read_complete and res.error_code is None
    items = res.data.items if isinstance(res.data, PaginatedResult) else res.data
    assert items == []
    if isinstance(res.data, PaginatedResult):
        assert res.data.complete and res.data.can_conclude_absence()
    assert_coherent(res)


def test_mode_empty_complete_get_work_item_is_not_found():
    res = run(PlaneMockAdapter('empty_complete').get_work_item(SBX, ITEM_A))
    assert res.status == 'ERROR' and res.error_code == ErrorCode.NOT_FOUND


@pytest.mark.parametrize('method,args', [c for c in ALL_CALLS if c[0] != 'get_work_item'])
def test_mode_incomplete_pagination(method, args):
    res = run(getattr(PlaneMockAdapter('incomplete_pagination'), method)(*args))
    assert res.status == 'INCOMPLETE' and not res.read_complete
    assert res.error_code == ErrorCode.PAGINATION_INCOMPLETE
    if isinstance(res.data, PaginatedResult):
        assert res.data.complete is False and res.data.next_cursor == MOCK_CURSOR
        assert not res.data.can_conclude_absence()
    assert_coherent(res)


@pytest.mark.parametrize('mode,code', [('forbidden', ErrorCode.FORBIDDEN), ('timeout', ErrorCode.TIMEOUT)])
@pytest.mark.parametrize('method,args', ALL_CALLS)
def test_mode_errors(mode, code, method, args):
    res = run(getattr(PlaneMockAdapter(mode), method)(*args))
    assert (res.status, res.read_complete, res.data, res.error_code) == ('ERROR', False, None, code)
    assert_coherent(res)


def test_unknown_mode_rejected():
    assert len(MOCK_MODES) == 5
    with pytest.raises(ValueError):
        PlaneMockAdapter('partial')  # type: ignore[arg-type]


def test_plane_package_never_imports_executor_or_uses_write_token():
    """Không import executor; không có string literal PLANE_WRITE_TOKEN trong code (docstring được phép)."""
    import ast
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1] / 'plane'
    for py in root.glob('*.py'):
        tree = ast.parse(py.read_text(encoding='utf-8'))
        docstrings = {id(n.body[0].value) for n in ast.walk(tree)
                      if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                      and n.body and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert not any(a.name.startswith('executor') for a in node.names), py.name
            if isinstance(node, ast.ImportFrom):
                assert not (node.module or '').startswith('executor'), py.name
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
                assert 'PLANE_WRITE_TOKEN' not in node.value, py.name
