"""GM-01: REST cursor walk, project isolation and the live adapter factory. No network."""
import asyncio
from contextlib import asynccontextmanager
from uuid import UUID

import httpx
import pytest

from plane import mcp_read_adapter as mcp
from plane.project_membership import CloudProjectMembership
from tests.test_plane_read_adapter import FakeSession


P, Q, A, B, C, ROW = [str(UUID(int=n)) for n in range(1, 7)]


def page(ids, *, more=False, cursor=None):
    return {'data': [{'member_id': member, 'id': ROW, 'role': 'guest' if member == B else 'contributor'}
                     for member in ids],
            'has_more': more, 'next_cursor': cursor}


def roster(handler):
    return CloudProjectMembership(workspace_slug='unit-team', api_key='unit-read', per_page=1,
                                  transport=httpx.MockTransport(handler))


def test_live_factory_connects_project_roster_to_list_members(monkeypatch):
    profiles = [{'id': mid, 'display_name': mid, 'is_active': True, 'is_bot': False, 'role': 15}
                for mid in [A, B, C]]
    session = FakeSession({'get_workspace_members': profiles})

    @asynccontextmanager
    async def open_session():
        yield session

    monkeypatch.setattr(mcp, 'stdio_session_factory', lambda **kw: open_session)
    calls = []

    async def handle(_transport, request):
        assert request.method == 'GET' and request.url.host == 'api.plane.so'
        assert request.headers['X-Api-Key'] == 'unit-read'
        assert request.url.params['paginate'] == 'cursor'
        pid = request.url.path.split('/')[-3]
        assert request.url.path == f'/api/v2/workspaces/unit-team/projects/{pid}/members/'
        cursor = request.url.params.get('cursor')
        calls.append((pid, cursor))
        pages = {(P, None): page([A], more=True, cursor='opaque/+='), (P, 'opaque/+='): page([B]),
                 (Q, None): page([C])}
        return httpx.Response(200, json=pages[pid, cursor])

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', handle)
    with mcp.PlaneMCPReadAdapter.connect(allowed_project_ids=[P, Q], workspace_slug='unit-team',
                                         server_version='0.1.5', api_key='unit-read',
                                         api_host_url='https://api.plane.so') as adapter:
        for pid, expected in [(P, {A}), (Q, {C})]:
            res = adapter.list_members(project_id=pid, timeout_s=3)
            assert res.status == 'SUCCESS' and res.read_complete and res.data.complete
            assert {(m.project_id, m.member_id) for m in res.data.items if m.eligible} == {
                (pid, mid) for mid in expected}
            if pid == P:
                assert next(m for m in res.data.items if m.member_id == B).role == 'project:guest'
        outside = adapter.list_members(project_id=ROW, timeout_s=3)
        assert outside.error_code.value == 'SCOPE_VIOLATION'
    assert calls == [(P, None), (P, 'opaque/+='), (Q, None)]


@pytest.mark.parametrize('bad', [
    403, 429, 302, 'network', 'invalid-json',
    {}, {'data': [], 'next_cursor': None}, {'data': {}, 'has_more': False, 'next_cursor': None},
    page([B], more='false'), page([B], more=True), page([], more=True, cursor='another'),
    page([B], cursor='contradiction'), page([B], more=True, cursor='next'), page([A]), page(['invalid-id']),
    {'data': [{'id': ROW}], 'has_more': False, 'next_cursor': None},
    {'data': [{'member_id': B, 'project_id': Q}], 'has_more': False, 'next_cursor': None},
])
def test_invalid_second_page_exposes_no_partial_members(bad):
    def handle(request):
        if 'cursor' not in request.url.params:
            return httpx.Response(200, json=page([A], more=True, cursor='next'))
        assert request.url.params['cursor'] == 'next'
        if bad == 'network':
            raise httpx.ConnectError('offline')
        if bad == 'invalid-json':
            return httpx.Response(200, content=b'invalid')
        if isinstance(bad, int):
            return httpx.Response(bad, headers={'Location': 'https://invalid.example/'})
        return httpx.Response(200, json=bad)

    session = FakeSession({})
    with mcp.PlaneMCPReadAdapter(session, allowed_project_ids=[P], project_member_source=roster(handle)) as adapter:
        res = adapter.list_members(project_id=P, timeout_s=3)
    assert res.status == 'INCOMPLETE' and res.data is None and not res.read_complete
    assert session.calls == []


@pytest.mark.parametrize('profiles', [[], [{'id': A, 'is_active': True}], {'results': None},
                                      ConnectionError('offline')])
def test_missing_workspace_profile_or_eligibility_is_incomplete(profiles):
    source = roster(lambda req: httpx.Response(200, json=page([A])))
    session = FakeSession({'get_workspace_members': profiles})
    with mcp.PlaneMCPReadAdapter(session, allowed_project_ids=[P], project_member_source=source) as adapter:
        res = adapter.list_members(project_id=P, timeout_s=3)
    assert res.status == 'INCOMPLETE' and res.data is None and not res.read_complete


def test_explicit_empty_final_page_is_complete():
    source = roster(lambda req: httpx.Response(200, json=page([])))
    assert asyncio.run(source(P)) == ({}, True)

