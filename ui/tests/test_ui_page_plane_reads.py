"""Hiệu năng Phase 1 (P0-1, P1-4): một lần dựng trang đọc Plane MỘT lần cho mỗi danh sách; thẻ tóm tắt ở AI Workspace
không đọc Plane. Đường quyết định (submit / authorization) vẫn đọc Plane mới, không dùng bản đọc của màn hình.

MOCK: LLM (ScriptedLLM), Plane READ (PlaneMockAdapter qua FreshPlaneRead). REAL: AgentRunner, F07, F06 SQLite, trace.
"""
from __future__ import annotations

import collections

import pytest

from runtime.wiring import PlaneReadSnapshotBridge
from shared.models import ActionStatus
from tests.agent_doubles import ScriptedLLM
from ui.tests.test_ui_agent_backend import (  # noqa: F401 — agent_ui/backend là fixture dùng lại
    F05,
    F05_ROUTE,
    OTHER_PROJECT,
    OWNER,
    P,
    _body,
    _propose,
    _view,
    agent_ui,
    backend,
)


class CountingPlane:
    """PlaneReadPort bọc lại để đếm lời gọi theo contract; mọi thứ khác đi thẳng xuống port thật."""

    def __init__(self, inner):
        self.inner = inner
        self.calls: collections.Counter[str] = collections.Counter()

    def __getattr__(self, name):
        attr = getattr(self.inner, name)
        if not callable(attr):
            return attr

        def wrapped(*a, **k):
            self.calls[name] += 1
            return attr(*a, **k)
        return wrapped


def _counting(b) -> CountingPlane:
    counter = CountingPlane(b.runtime.plane)
    b.runtime.plane = counter          # bridge của view model và Runtime.reviewer đọc self.runtime.plane lúc gọi
    return counter


def _with_pending_proposal(backend):
    b = backend(ScriptedLLM(list(F05_ROUTE), [F05]))
    tok, _ = _propose(b)
    return b, tok


def test_dashboard_views_read_each_plane_list_once_and_match_separate_views(backend):
    b, tok = _with_pending_proposal(backend)
    plane = _counting(b)
    wi, res, rv = b.dashboard_views(tok)
    assert dict(plane.calls) == {'search_work_items': 1, 'list_members': 1, 'list_cycles': 1,
                                 'list_labels': 1, 'list_states': 1}       # trước: list_members 5, list_cycles 3

    # Cùng nội dung với ba view gọi riêng (chỉ khác số lần đọc Plane).
    wi2, res2, rv2 = b.get_work_items_view(tok), b.get_result_view(tok), b.get_review_view(tok)
    assert [i.work_item_id for i in wi.items] == [i.work_item_id for i in wi2.items]
    assert (wi.members, wi.cycles, wi.read_complete) == (wi2.members, wi2.cycles, wi2.read_complete)
    assert [(v.action.action_id, v.action.status, v.can_decide, v.assignee_names) for v in res.actions] == \
        [(v.action.action_id, v.action.status, v.can_decide, v.assignee_names) for v in res2.actions]
    assert [(g.review.review_request_id, g.decidable_ids) for g in rv.groups] == \
        [(g.review.review_request_id, g.decidable_ids) for g in rv2.groups]
    assert rv.groups[0].decidable_ids                                   # reviewer vẫn được dựng (vai trò Plane)


def test_result_review_and_trace_views_read_roster_once_per_render(backend):
    b, tok = _with_pending_proposal(backend)
    plane = _counting(b)
    b.get_result_view(tok)
    assert plane.calls['list_members'] == 1 and plane.calls['list_cycles'] == 1      # trước: list_members 2
    plane.calls.clear()
    rv = b.get_review_view(tok)
    assert plane.calls['list_members'] == 1 and rv.groups[0].actions[0].can_decide
    plane.calls.clear()
    trace_id = b.list_traces(tok)[0].trace_id
    b.get_trace_view(tok, trace_id)
    assert plane.calls['list_members'] == 1
    plane.calls.clear()
    b.get_review_view(tok)
    assert plane.calls['list_members'] == 1        # lần dựng sau đọc lại Plane (không cache qua lần dựng)


def test_submit_decision_builds_reviewer_from_fresh_plane_read_not_page_snapshot(backend):
    b, tok = _with_pending_proposal(backend)
    group = b.get_review_view(tok).groups[0]
    seen = []
    real = b.runtime.reviewer

    def spy(**kw):
        seen.append(kw.get('snapshot'))
        return real(**kw)
    b.runtime.reviewer = spy
    plane = _counting(b)
    resp = b.submit_review_decisions(tok, _body(group))
    assert resp.status == 'ACCEPTED'
    assert seen and all(s is None for s in seen)     # authorization: không nhận bản đọc của màn hình
    assert plane.calls['list_members'] >= 1          # vai trò Plane đọc lại ngay khi quyết định


def test_runtime_reviewer_rejects_snapshot_of_another_project(backend):
    b, tok = _with_pending_proposal(backend)
    actor = b.whoami(tok)
    other = PlaneReadSnapshotBridge(b.runtime.plane, OTHER_PROJECT)
    with pytest.raises(ValueError):
        b.runtime.reviewer(session_user_id=actor.actor_id, project_id=P, plane_member_id=actor.plane_member_id,
                           snapshot=other)


def test_session_proposal_views_need_no_plane_read_and_follow_durable_status(backend):
    b, tok = _with_pending_proposal(backend)
    plane = _counting(b)
    views = b.session_proposal_views(tok)
    assert sum(plane.calls.values()) == 0                                   # thẻ tóm tắt không đọc Plane
    assert [v.action.action_id for v in views] == b.session_proposal_ids(tok)
    assert views[0].action.status == ActionStatus.PENDING_REVIEW
    assert not views[0].can_decide                                          # chỉ hiển thị, không cấp quyền duyệt

    group = b.get_review_view(tok).groups[0]
    assert b.submit_review_decisions(tok, _body(group)).status == 'ACCEPTED'
    after = b.session_proposal_views(tok)[0]
    assert after.action.status == ActionStatus.APPROVED == b.get_result_view(tok).find(after.action.action_id).action.status
    assert after.action.payload_hash == group.actions[0].action.payload_hash   # revision/hash giữ nguyên

    other_session = b.login_sandbox(OWNER, P)                               # phiên khác: không thấy đề xuất của phiên này
    assert b.session_proposal_views(other_session) == []


def test_chat_page_renders_workspace_proposal_without_result_view(agent_ui):
    from ui.views import common
    b = common.get_backend()
    tok, _ = _propose(b)
    plane = _counting(b)
    b.get_result_view = lambda *_a, **_k: pytest.fail('AI Workspace không được dựng result view (đọc Plane)')
    chat = _view('chat', tok)
    assert not chat.exception
    assert any('Tạo Work Item' in m.value for m in chat.markdown)           # thẻ đề xuất vẫn hiển thị
    assert plane.calls == {
        'list_members': 3,
        'list_cycles': 3,
        'list_labels': 1,
        'list_states': 1,
        'search_work_items': 1,
    }                                                                       # panel đề xuất + ngữ cảnh người phụ trách


def test_dashboard_page_uses_one_plane_read_per_list(agent_ui):
    from ui.views import common
    b = common.get_backend()
    tok, _ = _propose(b)
    plane = _counting(b)
    dash = _view('dashboard', tok)
    assert not dash.exception
    assert plane.calls['list_members'] == 1 and plane.calls['list_cycles'] == 1
    assert plane.calls['search_work_items'] == 1

