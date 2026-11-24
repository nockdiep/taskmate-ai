"""Tổng hợp dự án (Dashboard nhiều project), danh bạ actor nhiều project và phiên AI Workspace của bản demo."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from scripts.discover_plane_projects import build_actor_file
from shared.models import WorkItemSummary
from ui import agent_backend
from ui.demo_backend import ActorContext, DemoBackend, WorkItemsView
from ui.project_overview import ProjectHistoryStore, build_overview, project_status

NOW = datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc)
TODAY = date(2026, 11, 24)
P1 = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'
P2 = '8e609f62-a4ab-4945-b48b-02440cfa0145'


def _counts(**kw):
    return {g: kw.get(g, 0) for g in ('completed', 'started', 'unstarted', 'backlog', 'cancelled')}


@pytest.mark.parametrize('counts,total,unknown,expected', [
    (_counts(), 0, 0, 'empty'),
    (_counts(started=1, backlog=3), 4, 0, 'in_progress'),
    (_counts(completed=3, cancelled=1), 4, 0, 'done'),
    (_counts(cancelled=2), 2, 0, 'cancelled'),
    (_counts(backlog=2, completed=1), 3, 0, 'paused'),          # chỉ còn Backlog, không có việc đang làm
    (_counts(unstarted=2, completed=1), 3, 0, 'in_progress'),   # đã có tiến độ, còn Todo
    (_counts(unstarted=2), 2, 0, 'not_started'),
    (_counts(), 3, 3, 'unknown'),
])
def test_project_status_rules(counts, total, unknown, expected):
    assert project_status(counts, total, unknown) == expected


def _item(wid, state, *, due=None, cycle=None, assignees=(), group=None):
    return WorkItemSummary(work_item_id=wid, project_id=P1, title=f'Việc {wid}', state_id=state, cycle_id=cycle,
                           due_date=due, assignee_ids=list(assignees), created_at=NOW, updated_at=NOW,
                           state_group=group)


def _view(items, *, complete=True):
    actor = ActorContext('a', 'An', P1, 'Dự án 1', 'm1', 'OWNER', 'admin')
    return WorkItemsView(actor=actor, items=items, states=[('s-todo', 'Todo'), ('s-doing', 'In Progress'),
                                                           ('s-done', 'Done'), ('s-x', 'Cancelled')],
                         done_state_ids=frozenset({'s-done', 's-x'}), members={'m1': 'An'},
                         assignable_members=[('m1', 'An')], cycles=[('c1', 'Sprint 1'), ('c2', 'Sprint 2')], labels={},
                         read_complete=complete, provenance='test', fetched_at=NOW)


def test_build_overview_progress_deadline_cycles_and_overdue():
    items = [
        _item('1', 's-done', due=TODAY - timedelta(days=3), cycle='c1', assignees=['m1']),
        _item('2', 's-doing', due=TODAY - timedelta(days=1), cycle='c1', assignees=['m1']),
        _item('3', 's-todo', due=TODAY + timedelta(days=5), cycle='c2'),
        _item('4', 's-x', due=TODAY + timedelta(days=40)),               # việc hủy không tính vào hạn dự án
    ]
    o = build_overview(_view(items), today=TODAY)
    assert o.counts['completed'] == 1 and o.counts['started'] == 1 and o.counts['cancelled'] == 1
    assert o.progress == pytest.approx(1 / 3) and o.status == 'in_progress'
    assert o.deadline == TODAY + timedelta(days=5) and o.next_due == TODAY + timedelta(days=5)
    assert o.overdue == 1
    assert [(c.name, c.total, c.completed) for c in o.cycles] == [('Sprint 1', 2, 1), ('Sprint 2', 1, 0)]
    [load] = o.members
    assert (load.open_count, load.overdue, load.completed) == (1, 1, 1)


def test_history_store_only_records_complete_reads(tmp_path):
    store = ProjectHistoryStore(tmp_path / 'h.sqlite3')
    done = build_overview(_view([_item('1', 's-done'), _item('2', 's-todo')]), today=TODAY)
    partial = build_overview(_view([_item('1', 's-done')], complete=False), today=TODAY + timedelta(days=1))
    store.record([done])
    store.record([partial])                                           # đọc thiếu trang → không ghi
    later = build_overview(_view([_item('1', 's-done'), _item('2', 's-done')]), today=TODAY + timedelta(days=2))
    store.record([later])
    series = store.series([P1], days=10, today=TODAY + timedelta(days=2))
    assert [(p.day, p.completed, p.total) for p in series] == [(TODAY, 1, 2), (TODAY + timedelta(days=2), 2, 2)]


# ----------------------------------------------------------------------------- danh bạ actor nhiều project

def _actors_file(tmp_path, data) -> str:
    path = tmp_path / 'actors.json'
    path.write_text(json.dumps(data), encoding='utf-8')
    return str(path)


def test_actor_file_v2_expands_projects_with_role_override(tmp_path, monkeypatch):
    monkeypatch.delenv('TASKMATE_PLANE_PROJECT_IDS', raising=False)
    path = _actors_file(tmp_path, {'project_names': {P1: 'Một', P2: 'Hai'}, 'actors': [
        {'actor_id': 'an', 'display_name': 'An', 'plane_member_id': 'm-an', 'taskmate_role': 'OWNER',
         'projects': [P1, {'project_id': P2, 'taskmate_role': 'MEMBER'}]},
        {'actor_id': 'binh', 'display_name': 'Bình', 'project_id': P1, 'plane_member_id': 'm-b',
         'taskmate_role': 'MEMBER'},                                   # định dạng v1 vẫn đọc được
    ]})
    actors, names = agent_backend._load_actors(path)
    assert {(a.actor_id, a.project_id, a.taskmate_role.value) for a in actors} == {
        ('an', P1, 'OWNER'), ('an', P2, 'MEMBER'), ('binh', P1, 'MEMBER')}
    assert names == {P1: 'Một', P2: 'Hai'}


def test_actor_file_star_uses_env_allowlist_and_fails_closed_without_it(tmp_path, monkeypatch):
    path = _actors_file(tmp_path, {'actors': [{'actor_id': 'an', 'display_name': 'An', 'plane_member_id': 'm',
                                               'taskmate_role': 'OWNER', 'projects': '*'}]})
    monkeypatch.setenv('TASKMATE_PLANE_PROJECT_IDS', f'{P1}, {P2}')
    assert [a.project_id for a in agent_backend._load_actors(path)[0]] == [P1, P2]
    monkeypatch.delenv('TASKMATE_PLANE_PROJECT_IDS')
    with pytest.raises(ValueError, match='TASKMATE_PLANE_PROJECT_IDS'):
        agent_backend._load_actors(path)


def test_actor_file_rejects_duplicates_and_missing_projects(tmp_path):
    dup = _actors_file(tmp_path, {'actors': [{'actor_id': 'an', 'display_name': 'An', 'plane_member_id': 'm',
                                              'taskmate_role': 'OWNER', 'projects': [P1, P1]}]})
    with pytest.raises(ValueError, match='trùng'):
        agent_backend._load_actors(dup)
    empty = _actors_file(tmp_path, {'actors': [{'actor_id': 'an', 'display_name': 'An', 'plane_member_id': 'm',
                                                'taskmate_role': 'OWNER'}]})
    with pytest.raises(ValueError, match='projects'):
        agent_backend._load_actors(empty)


def test_discovery_builds_v2_file_from_plane_rosters():
    directory = {'actors': [
        {'actor_id': 'an', 'display_name': 'An', 'project_id': P1, 'plane_member_id': 'm-an', 'taskmate_role': 'OWNER'},
        {'actor_id': 'binh', 'display_name': 'Bình', 'project_id': P1, 'plane_member_id': 'm-b',
         'taskmate_role': 'MEMBER'}]}
    projects = [{'project_id': P1, 'name': 'Một'}, {'project_id': P2, 'name': 'Hai'}]
    out = build_actor_file(directory, projects, {P1: {'m-an', 'm-b'}, P2: {'m-an'}})
    assert out['project_names'] == {P1: 'Một', P2: 'Hai'}
    assert {a['actor_id']: a['projects'] for a in out['actors']} == {'an': [P1, P2], 'binh': [P1]}


# ----------------------------------------------------------------------------- phiên AI Workspace (demo)

def test_demo_workspace_sessions_keep_chat_and_proposals_separate():
    b = DemoBackend.from_fixture()
    tok = b.login_sandbox('demo-user-binh', 'proj-taskmate-demo')
    b.send_chat(tok, 'Tạo task viết API xuất báo cáo eval, ưu tiên thấp')
    first = b.session_proposal_ids(tok)
    assert len(first) == 1
    new_id = b.create_workspace_session(tok)
    assert b.get_chat(tok) == [] and b.session_proposal_ids(tok) == []
    sessions = b.list_workspace_sessions(tok)
    assert [s.session_id for s in sessions if s.is_active] == [new_id] and len(sessions) == 2
    old = next(s for s in sessions if not s.is_active)
    b.select_workspace_session(tok, old.session_id)
    assert b.session_proposal_ids(tok) == first and b.get_chat(tok)
    other = b.login_sandbox('demo-user-binh', 'proj-taskmate-demo')    # phiên đăng nhập khác không thấy phiên này
    assert all(s.session_id not in {new_id, old.session_id} for s in b.list_workspace_sessions(other))
