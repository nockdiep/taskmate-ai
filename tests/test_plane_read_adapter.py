"""WI-07: Plane READ adapter (MCP) + mock adapter — hành vi chức năng. Offline hoàn toàn: không gọi Plane, không WRITE.

Mọi kết quả ở đây là MOCK/unit test, KHÔNG phải bằng chứng Gate (SPEC §9.2). Regression C1/H1–H7 ở
tests/test_plane_wi07_regressions.py.
"""
from __future__ import annotations

import ast
import asyncio
import json
import pathlib
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import pytest

from plane.mcp_read_adapter import (
    READ_TOOL_ALLOWLIST,
    AllowlistedSession,
    PlaneMCPReadAdapter,
    ToolNotAllowedError,
    classify_error_text,
    extract_page,
)
from plane.mock_adapter import DEFAULT_SNAPSHOT, MOCK_MODES, PlaneMockAdapter, load_fixture
from shared.contracts import ToolResult
from shared.models import ErrorCode, PaginatedResult, Priority, WorkItemDetail

EVIDENCE = load_fixture(pathlib.Path(__file__).resolve().parents[1] / 'fixtures' / 'gate_g01_g10_evidence.json')
SNAP = load_fixture(DEFAULT_SNAPSHOT)
SBX = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'
DEV = '8e609f62-a4ab-4945-b48b-02440cfa0145'
ITEM_A = '03a045bc-f4d6-4820-8f52-4eb22bec0da3'  # SBX-7, detail sample thật (G04)
ITEM_2 = 'c4466e44-8d1b-416b-88fa-2c4f8c03fa71'  # SBX-2, detail TỔNG HỢP trong snapshot
BOT_ID = '95e13251-2e55-475f-be8e-b534abfda3af'
T = 5.0

BLOCKED_TOOLS = sorted(set(EVIDENCE['G07_write_isolation']['blocked_sample']) | {
    'create_issue', 'update_issue', 'delete_issue', 'create_project', 'update_project', 'delete_project',
    'create_cycle', 'update_cycle', 'delete_cycle', 'add_cycle_issues', 'transfer_cycle_issues',
    'create_label', 'update_label', 'delete_label', 'create_module', 'add_module_issues',
    'create_issue_comment', 'get_user', 'get_issue_comments',
})


@dataclass
class FakeBlock:
    text: str


@dataclass
class FakeResult:
    content: list
    is_error: bool = False


@dataclass
class FakeSession:
    responses: dict[str, Any]
    is_error: bool = False
    calls: list = field(default_factory=list)

    async def call_tool(self, name, arguments=None):
        self.calls.append((name, arguments))
        resp = self.responses[name]
        if isinstance(resp, BaseException):
            raise resp
        text = resp if isinstance(resp, str) else json.dumps(resp, ensure_ascii=False)
        return FakeResult([FakeBlock(text)], self.is_error)


def make(session, **kw) -> PlaneMCPReadAdapter:
    kw.setdefault('allowed_project_ids', {SBX})
    kw.setdefault('actor_projects', lambda _a: {SBX})
    kw.setdefault('trusted_full_list_tools', {'get_projects', 'get_workspace_members'})
    return PlaneMCPReadAdapter(session, **kw)


def assert_coherent(res: ToolResult):
    ToolResult.model_validate(res.model_dump())
    if res.status == 'SUCCESS':
        assert res.read_complete and res.error_code is None
    else:
        assert not res.read_complete and res.error_code is not None
    if isinstance(res.data, PaginatedResult):
        assert res.data.complete == res.read_complete


ALL_CALLS = [
    ('list_projects', dict(actor_scope='u1', page_cursor=None, timeout_s=T)),
    ('list_members', dict(project_id=SBX, page_cursor=None, timeout_s=T)),
    ('search_work_items', dict(project_id=SBX, query=None, page_cursor=None, timeout_s=T)),
    ('get_work_item', dict(project_id=SBX, work_item_id=ITEM_A, timeout_s=T)),
    ('list_states', dict(project_id=SBX, page_cursor=None, timeout_s=T)),
    ('list_labels', dict(project_id=SBX, page_cursor=None, timeout_s=T)),
    ('list_cycles', dict(project_id=SBX, page_cursor=None, timeout_s=T)),
]


def call(adapter, method, **override):
    kwargs = dict(dict(ALL_CALLS)[method], **override)
    with adapter:
        return getattr(adapter, method)(**kwargs)


# ============================================================================ G07 allowlist (dispatcher-level, offline)

def test_allowlist_is_exactly_seven_read_tools():
    assert READ_TOOL_ALLOWLIST == {
        'get_projects', 'get_workspace_members', 'list_project_issues', 'get_issue_using_readable_identifier',
        'list_cycles', 'list_labels', 'list_states'}
    assert set(EVIDENCE['G07_write_isolation']['allowed_read_tools']) == READ_TOOL_ALLOWLIST


@pytest.mark.parametrize('tool', BLOCKED_TOOLS)
def test_non_allowlisted_tool_blocked_before_transport(tool):
    raw = FakeSession(responses={})
    with pytest.raises(ToolNotAllowedError) as exc:
        asyncio.run(AllowlistedSession(raw).call_tool(tool, {'project_id': SBX, 'name': 'x'}))
    assert exc.value.code == ErrorCode.SCOPE_VIOLATION and tool not in str(exc.value)
    assert raw.calls == []


def test_adapter_has_no_write_methods():
    public = {n for n in dir(PlaneMCPReadAdapter) if not n.startswith('_')}
    assert not any(n.startswith(('create', 'update', 'delete', 'add', 'transfer', 'assign', 'attach', 'invoke'))
                   for n in public)


# ============================================================================ G03/G10 members

def test_members_hide_email_only_verified_members_bot_not_eligible():
    """H-04: chỉ member có trong nguồn membership (snapshot TỔNG HỢP) được trả; bot không eligible."""
    res = call(PlaneMockAdapter('success'), 'list_members')
    assert res.status == 'SUCCESS' and res.read_complete
    items = res.data.items
    assert {m.member_id for m in items} == set(SNAP['project_members'][SBX])
    dumped = json.dumps([m.model_dump(mode='json') for m in items])
    assert '@' not in dumped and 'email' not in dumped and 'avatar' not in dumped
    bot = next(m for m in items if m.member_id == BOT_ID)
    assert (bot.display_name, bot.status, bot.role, bot.eligible) == ('Plane', 'active', 'workspace:admin', False)
    assert all(m.project_id == SBX for m in items)
    assert sum(m.eligible for m in items) == len(items) - 1
    assert_coherent(res)


def test_inactive_member_status():
    raw = [{'id': 'u1', 'display_name': 'a', 'is_active': False, 'is_bot': False, 'role': 15, 'email': 'x@y.z'}]

    async def source(_pid):
        return ['u1'], True
    res = call(make(FakeSession({'get_workspace_members': raw}), project_member_source=source), 'list_members')
    m = res.data.items[0]
    assert (m.status, m.eligible, m.role) == ('inactive', False, 'workspace:member')


def test_member_keeps_username_and_maps_full_name_from_profile_fields():
    raw = [{'id': 'u1', 'display_name': 'ngoc.diep', 'first_name': 'Ngọc', 'last_name': 'Diệp',
            'is_active': True, 'is_bot': False, 'role': 15}]

    async def source(_pid):
        return ['u1'], True

    res = call(make(FakeSession({'get_workspace_members': raw}), project_member_source=source), 'list_members')
    member = res.data.items[0]
    assert member.display_name == 'ngoc.diep'
    assert member.full_name == 'Ngọc Diệp'
    assert member.preferred_name == 'Ngọc Diệp'


def test_member_does_not_infer_full_name_from_username():
    raw = [{'id': 'u1', 'display_name': 'ngoc.diep', 'is_active': True, 'is_bot': False, 'role': 15}]

    async def source(_pid):
        return ['u1'], True

    member = call(make(FakeSession({'get_workspace_members': raw}), project_member_source=source),
                  'list_members').data.items[0]
    assert member.full_name is None and member.preferred_name == 'ngoc.diep'


# ============================================================================ G04 enrich

def test_search_enriches_every_row_from_detail():
    adapter = PlaneMockAdapter('success')
    res = call(adapter, 'search_work_items')
    assert res.status == 'SUCCESS' and res.data.complete and res.data.next_cursor is None
    assert len(res.data.items) == 7
    detail_calls = [a for n, a in adapter.calls if n == 'get_issue_using_readable_identifier']
    assert len(detail_calls) == 7 and {'project_identifier': 'SBX', 'issue_identifier': '7'} in detail_calls
    a = next(i for i in res.data.items if i.work_item_id == ITEM_A)
    assert (a.title, a.state_id, a.priority, a.assignee_ids, a.cycle_id) == (
        'Việc con A', '581db3c6-b00c-496b-a49b-c87cba1137df', Priority.NONE, [], None)
    two = next(i for i in res.data.items if i.work_item_id == ITEM_2)
    assert two.priority == Priority.HIGH and two.assignee_ids and two.due_date == date(2026, 11, 30)
    assert_coherent(res)


def test_detail_mapping_full_fields():
    detail = {**SNAP['issue_details'][ITEM_A], 'assignees': ['m1', {'id': 'm2'}], 'labels': [{'id': 'l1'}],
              'cycle_id': 'c1', 'target_date': '2026-11-30', 'description_stripped': 'Mô tả', 'priority': 'urgent'}
    session = FakeSession({'get_projects': SNAP['projects'], 'get_issue_using_readable_identifier': detail,
                           'list_project_issues': SNAP['project_issues'][SBX]})
    res = call(make(session), 'get_work_item')
    assert res.status == 'SUCCESS' and isinstance(res.data, WorkItemDetail)
    d = res.data
    assert (d.work_item_id, d.assignee_ids, d.label_ids, d.cycle_id) == (ITEM_A, ['m1', 'm2'], ['l1'], 'c1')
    assert d.due_date == date(2026, 11, 30) and d.description == 'Mô tả' and d.priority == Priority.URGENT
    assert d.provenance.endswith('get_issue_using_readable_identifier')
    assert_coherent(res)


@pytest.mark.parametrize('field_name,value', [('assignees', [None]), ('labels', 'l1'), ('priority', 'critical')])
def test_malformed_detail_fields_are_errors_not_silently_dropped(field_name, value):
    detail = {**SNAP['issue_details'][ITEM_A], field_name: value}
    session = FakeSession({'get_projects': SNAP['projects'], 'get_issue_using_readable_identifier': detail})
    res = call(make(session), 'get_work_item', work_item_id='SBX-7')
    assert (res.status, res.error_code) == ('ERROR', ErrorCode.UPSTREAM_ERROR)


def test_detail_from_other_project_or_without_project_rejected():
    """H-01: project khác → SCOPE_VIOLATION; thiếu ownership → UPSTREAM_ERROR (không chứng minh được scope)."""
    for project, code in ((DEV, ErrorCode.SCOPE_VIOLATION), (None, ErrorCode.UPSTREAM_ERROR)):
        detail = {**SNAP['issue_details'][ITEM_A], 'project': project}
        session = FakeSession({'get_projects': SNAP['projects'], 'get_issue_using_readable_identifier': detail})
        res = call(make(session), 'get_work_item', work_item_id='SBX-7')
        assert (res.status, res.error_code, res.data) == ('ERROR', code, None)


def test_get_work_item_by_readable_id_and_wrong_project_prefix():
    assert call(PlaneMockAdapter('success'), 'get_work_item', work_item_id='SBX-7').data.work_item_id == ITEM_A
    res = call(PlaneMockAdapter('success'), 'get_work_item', work_item_id='DEV-7')
    assert res.status == 'ERROR' and res.error_code == ErrorCode.SCOPE_VIOLATION


def test_get_work_item_not_found_only_after_complete_read():
    res = call(PlaneMockAdapter('success'), 'get_work_item', work_item_id='no-such-uuid')
    assert res.status == 'ERROR' and res.error_code == ErrorCode.NOT_FOUND
    res = call(PlaneMockAdapter('incomplete_pagination'), 'get_work_item',
               work_item_id='fa881169-d99e-4337-bb76-b7a942a3912d')
    assert res.status == 'INCOMPLETE' and res.error_code == ErrorCode.PAGINATION_INCOMPLETE and res.data is None
    assert_coherent(res)


# ------------------------------------------------------------------ state_group (bổ sung contract đã duyệt)


def _detail_with(group):
    raw = dict(SNAP['issue_details'][ITEM_A])
    if group == '<missing>':
        raw.pop('state_group', None)
    else:
        raw['state_group'] = group
    return raw


def _get_a(raw):
    session = FakeSession({'get_projects': SNAP['projects'], 'get_issue_using_readable_identifier': raw})
    return call(make(session), 'get_work_item', work_item_id='SBX-7')


def test_state_group_mapped_from_real_g04_sample():
    """G04 live: detail thật của SBX-7 có state_group="backlog" → giữ nguyên trong DTO (trước đây bị bỏ)."""
    assert EVIDENCE['G04_issue_detail_sample']['state_group'] == 'backlog'
    res = call(PlaneMockAdapter('success'), 'get_work_item', work_item_id='SBX-7')
    assert res.status == 'SUCCESS' and res.data.state_group == 'backlog'
    items = {i.work_item_id: i for i in call(PlaneMockAdapter('success'), 'search_work_items').data.items}
    assert items[ITEM_A].state_group == 'backlog'
    assert items[ITEM_2].state_group is None                                    # detail tổng hợp: null → None


@pytest.mark.parametrize('group', ['backlog', 'unstarted', 'started', 'completed', 'cancelled'])
def test_state_group_accepts_the_five_verified_groups(group):
    assert group in {s['group'] for s in EVIDENCE['G04_list_states']['results']}   # bằng chứng live list_states
    res = _get_a(_detail_with(group))
    assert res.status == 'SUCCESS' and res.data.state_group == group


@pytest.mark.parametrize('group, expected', [(None, None), ('<missing>', None), ({'group': 'started'}, 'started'),
                                             ({'id': 'x', 'group': None}, None)])
def test_state_group_absent_or_object_form(group, expected):
    res = _get_a(_detail_with(group))
    assert res.status == 'SUCCESS' and res.data.state_group == expected


@pytest.mark.parametrize('group', ['triage', 'Done', 7, ['started']])
def test_unknown_state_group_is_upstream_error_not_silently_dropped(group):
    res = _get_a(_detail_with(group))
    assert (res.status, res.error_code, res.data) == ('ERROR', ErrorCode.UPSTREAM_ERROR, None)
    assert_coherent(res)


def test_state_group_is_backward_compatible_and_outside_fingerprints():
    """Dữ liệu cũ (không có state_group) vẫn hợp lệ; before_state_fingerprint F07 == F08 và KHÔNG đổi theo state_group."""
    from executor.service import compute_work_item_fingerprint as f08_fp
    from validator.fingerprint import compute_work_item_fingerprint as f07_fp
    base = call(PlaneMockAdapter('success'), 'get_work_item', work_item_id='SBX-7').data
    old = WorkItemDetail.model_validate(base.model_dump(mode='json', exclude={'state_group'}))
    assert old.state_group is None
    moved = base.model_copy(update={'state_group': 'completed'})
    assert f07_fp(base) == f07_fp(old) == f07_fp(moved) == f08_fp(base) == f08_fp(moved)
    with pytest.raises(ValueError):
        WorkItemDetail.model_validate({**base.model_dump(mode='json'), 'state_group': 'triage'})


def test_search_query_matches_title_and_description():
    assert [i.work_item_id for i in call(PlaneMockAdapter('success'), 'search_work_items', query='việc con a').data.items] == [ITEM_A]
    hits = call(PlaneMockAdapter('success'), 'search_work_items', query='hạn chót').data.items
    assert {i.work_item_id for i in hits} == {ITEM_2}
    assert call(PlaneMockAdapter('success'), 'search_work_items', query='không-có-gì').data.items == []


def test_search_detail_rate_limited_keeps_code():
    session = FakeSession({'list_project_issues': SNAP['project_issues'][SBX], 'get_projects': SNAP['projects'],
                           'get_issue_using_readable_identifier': 'Request failed with status code 429'})
    res = call(make(session), 'search_work_items')
    assert (res.status, res.error_code, res.data) == ('ERROR', ErrorCode.RATE_LIMITED, None)


# ============================================================================ G08 lỗi / timeout

@pytest.mark.parametrize('status,code', [
    (401, ErrorCode.AUTH_FAILED), (403, ErrorCode.FORBIDDEN), (404, ErrorCode.NOT_FOUND),
    (429, ErrorCode.RATE_LIMITED), (408, ErrorCode.TIMEOUT), (504, ErrorCode.TIMEOUT),
    (500, ErrorCode.UPSTREAM_ERROR), (502, ErrorCode.UPSTREAM_ERROR)])
def test_classify_http_status_in_text(status, code):
    assert classify_error_text(f'Request failed: Request failed with status code {status}') == code


def test_404_with_is_error_false_from_g08_evidence():
    ev = EVIDENCE['G08_not_found_check']
    assert ev['is_error'] is False
    session = FakeSession({'get_projects': SNAP['projects'], 'get_issue_using_readable_identifier': ev['response']})
    res = call(make(session), 'get_work_item', work_item_id='SBX-999999')
    assert (res.status, res.error_code, res.data, res.read_complete) == ('ERROR', ErrorCode.NOT_FOUND, None, False)
    assert_coherent(res)


def test_json_text_mentioning_status_code_is_data_not_error():
    rows = [{**SNAP['projects'][0], 'name': 'Fix: status code 404 when login'}]
    res = call(make(FakeSession({'get_projects': rows})), 'list_projects')
    assert res.status == 'SUCCESS' and res.data.items[0].name.startswith('Fix')


def test_is_error_true_and_non_json_are_upstream_errors():
    assert call(make(FakeSession({'get_projects': 'boom'}, is_error=True)), 'list_projects').error_code == ErrorCode.UPSTREAM_ERROR
    assert call(make(FakeSession({'get_projects': 'not json'})), 'list_projects').error_code == ErrorCode.UPSTREAM_ERROR


def test_transport_exception_message_not_leaked():
    session = FakeSession({'get_projects': RuntimeError('https://api.plane.so?token=SECRET')})
    res = call(make(session), 'list_projects')
    assert res.error_code == ErrorCode.UPSTREAM_ERROR and 'SECRET' not in res.model_dump_json()


# ============================================================================ phân trang / scope

def test_complete_envelope_drops_plane_raw_cursor():
    raw = SNAP['states'][SBX]
    assert raw['next_cursor'] and raw['next_page_results'] is False
    rows, complete = extract_page(raw)
    assert complete and len(rows) == 6
    res = call(PlaneMockAdapter('success'), 'list_states')
    assert res.status == 'SUCCESS' and res.data.next_cursor is None
    assert {r.kind for r in res.data.items} == {'STATE'} and len(res.data.items) == 6


def test_labels_and_cycles_map_to_plane_ref():
    labels = call(PlaneMockAdapter('success'), 'list_labels').data.items
    cycles = call(PlaneMockAdapter('success'), 'list_cycles').data.items
    assert {l.name for l in labels} == {'Attachments', 'cycle-test', 'ui', 'test'}
    assert [(c.name, c.kind) for c in cycles] == [('Cycle thử 1', 'CYCLE')]


def test_rows_of_other_project_fail_closed_not_dropped():
    """H-01: không lọc bỏ row project khác rồi giữ complete=True (chi tiết: test_plane_h01_scope_rows.py)."""
    env = {'results': [{'id': 's1', 'name': 'A', 'project': SBX}, {'id': 's2', 'name': 'B', 'project': DEV}],
           'next_page_results': False}
    res = call(make(FakeSession({'list_states': env})), 'list_states')
    assert (res.status, res.error_code, res.data, res.read_complete) == ('ERROR', ErrorCode.SCOPE_VIOLATION, None, False)


def test_mock_project_without_snapshot_data_is_not_found_not_empty():
    res = call(PlaneMockAdapter('success'), 'list_states', project_id=DEV)
    assert res.error_code == ErrorCode.NOT_FOUND  # không trả "DEV không có state" như đọc đủ


# ============================================================================ 5 mode của mock

@pytest.mark.parametrize('method,_', ALL_CALLS)
def test_mode_success(method, _):
    res = call(PlaneMockAdapter('success'), method)
    assert res.status == 'SUCCESS' and res.read_complete and res.data
    assert res.provenance.startswith('mock:success:')
    assert_coherent(res)


@pytest.mark.parametrize('method,_', [c for c in ALL_CALLS if c[0] != 'get_work_item'])
def test_mode_empty_complete(method, _):
    res = call(PlaneMockAdapter('empty_complete'), method)
    assert res.status == 'SUCCESS' and res.read_complete and res.error_code is None
    assert res.data.items == [] and res.data.complete and res.data.can_conclude_absence()
    assert_coherent(res)


def test_mode_empty_complete_get_work_item_is_not_found():
    res = call(PlaneMockAdapter('empty_complete'), 'get_work_item')
    assert res.status == 'ERROR' and res.error_code == ErrorCode.NOT_FOUND


@pytest.mark.parametrize('method,_', [c for c in ALL_CALLS if c[0] != 'get_work_item'])
def test_mode_incomplete_pagination(method, _):
    res = call(PlaneMockAdapter('incomplete_pagination'), method)
    assert res.status == 'INCOMPLETE' and not res.read_complete
    assert res.error_code == ErrorCode.PAGINATION_INCOMPLETE
    assert res.data.complete is False and res.data.next_cursor is None and not res.data.can_conclude_absence()
    assert_coherent(res)


@pytest.mark.parametrize('mode,code', [('forbidden', ErrorCode.FORBIDDEN), ('timeout', ErrorCode.TIMEOUT)])
@pytest.mark.parametrize('method,_', ALL_CALLS)
def test_mode_errors(mode, code, method, _):
    res = call(PlaneMockAdapter(mode), method)
    assert (res.status, res.read_complete, res.data, res.error_code) == ('ERROR', False, None, code)
    assert_coherent(res)


def test_unknown_mode_rejected():
    assert len(MOCK_MODES) == 5
    with pytest.raises(ValueError):
        PlaneMockAdapter('partial')  # type: ignore[arg-type]


def test_plane_package_never_imports_executor_or_uses_write_token():
    """Không import executor; không có string literal PLANE_WRITE_TOKEN trong code (docstring được phép)."""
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


@pytest.mark.parametrize('method,arguments', [
    ('search_work_items', {}),
    ('get_work_item', {'work_item_id': 'DEV-6'}),
])
def test_mock_does_not_relabel_sandbox_issues_as_development(method, arguments):
    result = call(PlaneMockAdapter('success'), method, project_id=DEV, **arguments)
    assert result.error_code == ErrorCode.NOT_FOUND and result.data is None
