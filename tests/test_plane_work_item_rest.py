"""P0 2026-11-23: Plane Cloud REST v1 Work Item list cho search_work_items / get_work_item. Offline (httpx.MockTransport).

Bằng chứng live (READ, 16 item): REST row mang đủ trường detail + `project`; map_work_item_summary REST == MCP detail
ngoại trừ cycle_id (MCP 0.1.5 trả null; REST khớp total_issues từng cycle 16/16) và thứ tự assignee/label (cùng tập).
Kiểm: map/lọc query dùng lại code cũ; phân trang đủ/cursor lặp/không nhất quán → INCOMPLETE; ownership TỪNG row
(thiếu → UPSTREAM_ERROR, sai → SCOPE_VIOLATION); get_work_item cùng nguồn (cycle_id nhất quán, fingerprint F07/F08 khớp);
không âm thầm quay về MCP; host không phải Cloud giữ đường MCP.
"""
from __future__ import annotations

import copy
from contextlib import asynccontextmanager

import httpx
import pytest

from executor.service import compute_work_item_fingerprint
from plane import mcp_read_adapter as mcp
from plane.mcp_read_adapter import REST_WORK_ITEMS, map_work_item_summary
from plane.work_item_list import CloudWorkItemList
from tests.test_plane_read_adapter import EVIDENCE, SBX, SNAP, FakeSession, make

DEV = '8e609f62-a4ab-4945-b48b-02440cfa0145'
CYCLE = '11111111-1111-4111-8111-111111111111'
BASE = EVIDENCE['G04_issue_detail_sample']          # detail thật (G04) — cùng tập trường với row REST (đo live)


def row(n: int, **over) -> dict:
    r = copy.deepcopy(BASE)
    r.update({'id': f'00000000-0000-4000-8000-{n:012d}', 'sequence_id': n, 'name': f'Hạng mục {n}',
              'project': SBX, 'cycle_id': CYCLE, 'description_stripped': f'mô tả {n}'})
    r.update(over)
    return r


def body(rows, *, more=False, cursor=None, total=None):
    return {'results': rows, 'next_page_results': more, 'next_cursor': cursor,
            'total_count': len(rows) if total is None else total}


def source(handler, per_page=100):
    return CloudWorkItemList(workspace_slug='unit-team', api_key='unit-read', per_page=per_page,
                             transport=httpx.MockTransport(handler))


def adapter(handler, per_page=100, **kw):
    session = FakeSession({'get_projects': SNAP['projects'], **kw.pop('responses', {})})
    return session, make(session, work_item_source=source(handler, per_page), **kw)


def one_page(rows):
    return lambda request: httpx.Response(200, json=body(rows))


# ------------------------------------------------------------------ search_work_items


def test_search_uses_one_rest_list_reuses_mapping_and_keeps_cycle_id():
    rows = [row(1), row(2, cycle_id=None), row(3, labels=[CYCLE])]
    seen = []

    def handle(request):
        seen.append(request)
        assert request.method == 'GET' and request.headers['X-Api-Key'] == 'unit-read'
        assert request.url.path == f'/api/v1/workspaces/unit-team/projects/{SBX}/issues/'
        return httpx.Response(200, json=body(rows))
    session, a = adapter(handle)
    with a:
        res = a.search_work_items(project_id=SBX, query=None, timeout_s=5)
    assert res.status == 'SUCCESS' and res.read_complete and res.data.complete
    assert res.data.items == [map_work_item_summary(r, project_id=SBX) for r in rows]   # dùng lại mapping cũ
    assert [i.cycle_id for i in res.data.items] == [CYCLE, None, CYCLE]
    assert res.data.provenance.endswith(REST_WORK_ITEMS) and len(seen) == 1
    assert not [c for c in session.calls if c[0] in ('list_project_issues', 'get_issue_using_readable_identifier')]


def test_search_query_filter_unchanged():
    rows = [row(1, name='Thiết kế CSDL'), row(2, name='Khác', description_stripped='có thiết kế csdl bên trong'),
            row(3, name='Không liên quan')]
    _, a = adapter(one_page(rows))
    with a:
        res = a.search_work_items(project_id=SBX, query='thiết kế csdl', timeout_s=5)
    assert [i.title for i in res.data.items] == ['Thiết kế CSDL', 'Khác']          # khớp title HOẶC description


def test_search_walks_every_page_with_cursor():
    pages = {None: body([row(1)], more=True, cursor='c-1', total=3), 'c-1': body([row(2)], more=True, cursor='c-2', total=3),
             'c-2': body([row(3)], total=3)}
    calls = []

    def handle(request):
        cursor = request.url.params.get('cursor')
        calls.append(cursor)
        return httpx.Response(200, json=pages[cursor])
    _, a = adapter(handle, per_page=1)
    with a:
        res = a.search_work_items(project_id=SBX, query=None, timeout_s=5)
    assert res.status == 'SUCCESS' and len(res.data.items) == 3 and calls == [None, 'c-1', 'c-2']


@pytest.mark.parametrize('bad', [
    403, 429, 500, 302, 'network', 'invalid-json',
    {}, {'results': None, 'next_page_results': False}, {'results': {}, 'next_page_results': False},
    body([row(2)], more='false'), body([row(2)], more=True), body([], more=True, cursor='next'),
    body([row(2)], more=True, cursor='c-1'),                       # cursor lặp
    body([row(1)]),                                                # id trùng giữa các trang
    body([row(2)], total=7),                                       # total_count mâu thuẫn
    body([row(2), row(3)]),                                        # quá per_page
    body(['not-a-row']), body([{'name': 'không có id'}]),
])
def test_invalid_or_inconsistent_pages_fail_closed_without_partial_data_or_mcp_fallback(bad):
    def handle(request):
        if 'cursor' not in request.url.params:
            return httpx.Response(200, json=body([row(1)], more=True, cursor='c-1'))
        if bad == 'network':
            raise httpx.ConnectError('offline')
        if bad == 'invalid-json':
            return httpx.Response(200, content=b'invalid')
        if isinstance(bad, int):
            return httpx.Response(bad, headers={'Location': 'https://invalid.example/'})
        return httpx.Response(200, json=bad)
    session, a = adapter(handle, per_page=1)
    with a:
        res = a.search_work_items(project_id=SBX, query=None, timeout_s=5)
        got = a.get_work_item(project_id=SBX, work_item_id=row(1)['id'], timeout_s=5)
    assert res.status == 'INCOMPLETE' and res.data is None and not res.read_complete
    assert got.status == 'INCOMPLETE' and got.data is None                       # không kết luận NOT_FOUND/FOUND
    assert not [c for c in session.calls if c[0] in ('list_project_issues', 'get_issue_using_readable_identifier')]


@pytest.mark.parametrize('owner, code', [(DEV, 'SCOPE_VIOLATION'), ({'id': DEV}, 'SCOPE_VIOLATION'),
                                         (None, 'UPSTREAM_ERROR'), ('', 'UPSTREAM_ERROR'), (123, 'UPSTREAM_ERROR')])
def test_every_row_ownership_is_checked(owner, code):
    rows = [row(1), row(2, project=owner)]
    if owner is None:
        rows[1].pop('project')
    _, a = adapter(one_page(rows))
    with a:
        res = a.search_work_items(project_id=SBX, query=None, timeout_s=5)
        got = a.get_work_item(project_id=SBX, work_item_id=row(1)['id'], timeout_s=5)
    assert res.status == 'ERROR' and res.error_code.value == code and res.data is None
    assert got.status == 'ERROR' and got.error_code.value == code


def test_project_outside_allowlist_never_reaches_rest():
    calls = []
    _, a = adapter(lambda r: calls.append(r) or httpx.Response(200, json=body([])))
    with a:
        res = a.search_work_items(project_id=DEV, query=None, timeout_s=5)
    assert res.error_code.value == 'SCOPE_VIOLATION' and calls == []


# ------------------------------------------------------------------ get_work_item (cùng nguồn → nhất quán)


def test_get_work_item_from_same_rest_list_consistent_with_search_for_f07_f08():
    rows = [row(1), row(7, cycle_id=CYCLE)]
    _, a = adapter(one_page(rows))
    with a:
        by_uuid = a.get_work_item(project_id=SBX, work_item_id=rows[1]['id'], timeout_s=5)
        by_readable = a.get_work_item(project_id=SBX, work_item_id='SBX-7', timeout_s=5)
        listed = a.search_work_items(project_id=SBX, query=None, timeout_s=5)
    for res in (by_uuid, by_readable):
        assert res.status == 'SUCCESS' and res.data.work_item_id == rows[1]['id'] and res.data.cycle_id == CYCLE
        assert res.data.provenance.endswith(REST_WORK_ITEMS)
    in_list = next(i for i in listed.data.items if i.work_item_id == rows[1]['id'])
    # F07 before_state và F08 read-back dùng CÙNG fingerprint: hai đường đọc phải cho cùng trạng thái
    assert compute_work_item_fingerprint(by_uuid.data) == compute_work_item_fingerprint(in_list)


def test_get_work_item_not_found_only_after_complete_list_and_readable_scope_kept():
    _, a = adapter(one_page([row(1)]))
    with a:
        missing = a.get_work_item(project_id=SBX, work_item_id='00000000-0000-4000-8000-000000000099', timeout_s=5)
        wrong_prefix = a.get_work_item(project_id=SBX, work_item_id='DEV-1', timeout_s=5)
    assert missing.status == 'ERROR' and missing.error_code.value == 'NOT_FOUND'
    assert wrong_prefix.error_code.value == 'SCOPE_VIOLATION'


# ------------------------------------------------------------------ live factory: Cloud → REST, host khác → MCP


@pytest.mark.parametrize('host, expect_rest', [('https://api.plane.so', True), ('https://plane.example.internal', False)])
def test_connect_attaches_rest_source_only_for_plane_cloud(monkeypatch, host, expect_rest):
    @asynccontextmanager
    async def open_session():
        yield FakeSession({})
    monkeypatch.setattr(mcp, 'stdio_session_factory', lambda **kw: open_session)
    with mcp.PlaneMCPReadAdapter.connect(allowed_project_ids=[SBX], workspace_slug='unit-team', server_version='0.1.5',
                                         api_key='unit-read', api_host_url=host) as a:
        assert isinstance(a._work_item_source, CloudWorkItemList) is expect_rest
        assert (a._work_item_source is None) is (not expect_rest)


@pytest.mark.parametrize('rest_status, rest_ids, mcp_ids, expected', [
    (200, [SBX, DEV], [SBX, DEV], True),
    (200, [SBX, DEV], [DEV], False),
    (200, [DEV], [SBX], False),
    (500, [], [SBX], False),
])
def test_smoke_verifies_mcp_incomplete_against_rest_discovery(monkeypatch, rest_status, rest_ids, mcp_ids, expected):
    from plane.project_membership import CloudProjectMembership
    from plane.workspace_discovery import CloudWorkspaceProjects
    from scripts.smoke_live_read import run

    monkeypatch.setenv('PLANE_API_HOST_URL', 'https://api.plane.so')
    monkeypatch.setenv('PLANE_API_KEY', 'unit-read')
    monkeypatch.setenv('PLANE_WORKSPACE_SLUG', 'unit-team')
    monkeypatch.setenv('PLANE_MCP_SERVER_VERSION', '0.1.5')

    def rest_projects(request):
        assert request.method == 'GET' and request.url.path == '/api/v2/workspaces/unit-team/projects/'
        return httpx.Response(rest_status, json={
            'data': [{'id': pid, 'name': 'Project'} for pid in rest_ids], 'has_more': False, 'next_cursor': None})

    member_source = CloudProjectMembership(workspace_slug='unit-team', api_key='unit-read', transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={'data': [], 'has_more': False, 'next_cursor': None})))

    raw = FakeSession({'get_projects': [{'id': pid, 'name': 'Project'} for pid in mcp_ids],
                       'get_workspace_members': []})

    @asynccontextmanager
    async def open_session():
        yield raw

    monkeypatch.setattr('plane.workspace_discovery.CloudWorkspaceProjects',
                        lambda **kw: CloudWorkspaceProjects(**kw, transport=httpx.MockTransport(rest_projects)))
    monkeypatch.setattr(mcp, 'CloudWorkItemList', lambda **kw: source(one_page([row(1)])))
    monkeypatch.setattr(mcp, 'stdio_session_factory', lambda **kw: open_session)

    original_connect = mcp.PlaneMCPReadAdapter.connect
    monkeypatch.setattr(mcp.PlaneMCPReadAdapter, 'connect', lambda **kw: original_connect(
        **kw, project_member_source=member_source))

    steps = run(SBX, 5.0)['steps']
    assert all(step['ok'] for step in steps) is expected
    if rest_status == 200 and SBX in rest_ids:
        assert steps[0]['ok']
        assert steps[1]['status'] == 'INCOMPLETE' and steps[1]['complete'] is False
        assert steps[1]['expected_incomplete'] is expected
        assert all(step['ok'] for step in steps[2:])
    else:
        assert len(steps) == 1 and not raw.calls
