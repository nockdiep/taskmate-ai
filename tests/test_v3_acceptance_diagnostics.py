"""Nghiệm thu V3 — chẩn đoán an toàn (không đổi hành vi fail-closed) và mô tả tool F03 rõ theo luồng.

- Roster REST v2 / discovery dự án: status khác 200, response lạ, ngoại lệ → vẫn trả None (fail closed) nhưng nay có
  log WARNING nêu lý do (status, có Retry-After, loại lỗi) — không body, không token.
- Mô tả tool recommend_assignees: luồng F05 không truyền title/description (khớp guard F03_ITEM_DRAFT_F01_ONLY).
"""
from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

from plane.project_membership import CloudProjectMembership
from plane.workspace_discovery import CloudWorkspaceProjects

PID = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'
SECRET = 'plane-key-SECRET'


def _roster(handler):
    src = CloudProjectMembership(workspace_slug='ws', api_key=SECRET, transport=httpx.MockTransport(handler))
    return asyncio.run(src(PID))


@pytest.mark.parametrize('status,headers', [(429, {'Retry-After': '30'}), (401, {}), (503, {'Retry-After': '5'})])
def test_roster_http_failure_is_logged_and_still_fails_closed(caplog, status, headers):
    caplog.set_level(logging.WARNING, logger='plane.project_membership')
    assert _roster(lambda req: httpx.Response(status, headers=headers, text='upstream body SECRET')) is None
    [msg] = [r.getMessage() for r in caplog.records]
    assert f'status={status}' in msg and f'retry_after={"Retry-After" in headers}' in msg and PID in msg
    assert 'SECRET' not in msg and 'body' not in msg


def test_roster_malformed_and_network_errors_are_logged(caplog):
    caplog.set_level(logging.WARNING, logger='plane.project_membership')
    assert _roster(lambda req: httpx.Response(200, json={'unexpected': True})) is None

    def boom(req):
        raise httpx.ConnectError('dns failure')
    assert _roster(boom) is None
    reasons = [r.getMessage() for r in caplog.records]
    assert any('reason=malformed_page' in m for m in reasons)
    assert any('reason=exception' in m and 'type=ConnectError' in m for m in reasons)


def test_complete_roster_is_unchanged_and_not_logged(caplog):
    caplog.set_level(logging.WARNING, logger='plane.project_membership')
    page = {'data': [{'member_id': '9fe4ed1e-ca35-4e32-908e-47a17e6aad96', 'role': 'admin'}],
            'has_more': False, 'next_cursor': None}
    assert _roster(lambda req: httpx.Response(200, json=page)) == (
        {'9fe4ed1e-ca35-4e32-908e-47a17e6aad96': 'admin'}, True)
    assert caplog.records == []


def test_discovery_http_failure_is_logged_and_still_returns_none(caplog):
    caplog.set_level(logging.WARNING, logger='plane.workspace_discovery')
    d = CloudWorkspaceProjects(workspace_slug='ws', api_key=SECRET,
                               transport=httpx.MockTransport(lambda req: httpx.Response(429, text='SECRET')))
    assert d() is None
    [msg] = [r.getMessage() for r in caplog.records]
    assert 'reason=http_status' in msg and 'status=429' in msg and 'SECRET' not in msg


def test_discovery_complete_list_is_unchanged():
    page = {'data': [{'id': PID, 'name': 'Sandbox'}], 'has_more': False, 'next_cursor': None}
    d = CloudWorkspaceProjects(workspace_slug='ws', api_key=SECRET,
                               transport=httpx.MockTransport(lambda req: httpx.Response(200, json=page)))
    [p] = d()
    assert (p.project_id, p.name) == (PID, 'Sandbox')


def test_recommend_assignees_description_states_per_flow_arguments():
    from agent.tools import tool_catalog
    [spec] = [t for t in tool_catalog() if t['name'] == 'recommend_assignees']
    desc = spec['description']
    assert 'F05' in desc and 'KHÔNG truyền' in desc and 'title/description' in desc
    assert 'F01 CREATE' in desc and 'F02' in desc and 'quote' in desc
    assert 'không tự giao việc' in desc


# ------------------------------------------------------------------ roster: thử lại MỘT lần khi TIMEOUT, trong ngân sách


class _RosterPlane:
    """PlaneReadPort giả cho list_members: kịch bản lỗi theo từng lần gọi; ghi timeout_s mỗi lần."""

    def __init__(self, script):
        self.script = list(script)
        self.timeouts = []

    def list_members(self, *, project_id, page_cursor=None, timeout_s):
        from datetime import datetime, timezone

        from shared.contracts import ToolResult
        from shared.models import ErrorCode, MemberSummary, PaginatedResult
        self.timeouts.append(timeout_s)
        step = self.script.pop(0)
        now = datetime.now(timezone.utc)
        if step != 'OK':
            return ToolResult(tool_name='list_members', call_id='c', status='ERROR', data=None, read_complete=False,
                              error_code=ErrorCode[step], provenance='test', observed_at=now)
        m = MemberSummary(member_id='9fe4ed1e-ca35-4e32-908e-47a17e6aad96', project_id=PID, display_name='a',
                          status='active', role='project:admin', eligible=True, fetched_at=now)
        page = PaginatedResult[MemberSummary](items=[m], next_cursor=None, complete=True, fetched_at=now,
                                              provenance='test')
        return ToolResult(tool_name='list_members', call_id='c', status='SUCCESS', data=page, read_complete=True,
                          provenance='test', observed_at=now)


def test_roster_timeout_is_retried_once_within_the_same_budget(caplog, monkeypatch):
    import runtime.wiring as wiring
    from runtime.wiring import ROSTER_FIRST_ATTEMPT_SHARE, PlaneReadSnapshotBridge
    caplog.set_level(logging.WARNING, logger='runtime.wiring')
    clock = {'t': 1000.0}
    monkeypatch.setattr(wiring.time, 'monotonic', lambda: clock['t'])

    class Timed(_RosterPlane):                     # TIMEOUT thật chỉ xảy ra khi đã tiêu hết ngân sách của lần thử
        def list_members(self, *, project_id, page_cursor=None, timeout_s):
            if self.script[0] == 'TIMEOUT':
                clock['t'] += timeout_s
            return super().list_members(project_id=project_id, page_cursor=page_cursor, timeout_s=timeout_s)
    plane = Timed(['TIMEOUT', 'OK'])
    page = PlaneReadSnapshotBridge(plane, PID, timeout_s=10.0).list_members()
    assert page.complete and [m.member_id for m in page.items] == ['9fe4ed1e-ca35-4e32-908e-47a17e6aad96']
    first, second = plane.timeouts
    assert first == pytest.approx(10.0 * ROSTER_FIRST_ATTEMPT_SHARE, abs=0.2)
    assert first + second <= 10.0 + 0.2                                 # không kéo dài ngân sách
    assert any('retry once after TIMEOUT' in r.getMessage() for r in caplog.records)


def test_roster_failing_twice_still_fails_closed():
    from runtime.wiring import PlaneReadSnapshotBridge
    plane = _RosterPlane(['TIMEOUT', 'TIMEOUT'])
    page = PlaneReadSnapshotBridge(plane, PID, timeout_s=10.0).list_members()
    assert not page.complete and page.items == [] and len(plane.timeouts) == 2


def test_non_retryable_roster_error_is_not_retried():
    from runtime.wiring import PlaneReadSnapshotBridge
    plane = _RosterPlane(['FORBIDDEN', 'OK'])
    assert not PlaneReadSnapshotBridge(plane, PID, timeout_s=10.0).list_members().complete
    assert len(plane.timeouts) == 1


def test_other_reads_keep_full_budget_on_first_attempt():
    from runtime.wiring import PlaneReadSnapshotBridge

    class Plane(_RosterPlane):
        def list_cycles(self, *, project_id, page_cursor=None, timeout_s):
            self.timeouts.append(timeout_s)
            return None
    plane = Plane([])
    PlaneReadSnapshotBridge(plane, PID, timeout_s=10.0).list_cycles()
    assert plane.timeouts[0] == pytest.approx(10.0, abs=0.2)
