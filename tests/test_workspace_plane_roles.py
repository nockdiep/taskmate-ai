"""Phase 1B — workspace discovery + vai trò TaskMate theo PROJECT ROLE Plane (không khai báo member/project thủ công).

OFFLINE: Plane MOCK (MockPlaneWriteAdapter/PlaneMockAdapter) + roster REST v2 giả qua httpx.MockTransport với ĐÚNG
schema đã xác minh Live (data/has_more/next_cursor; role 'admin'|'contributor'), ScriptedLLM; F06/F07/F08 thật.
KHÔNG phải bằng chứng tích hợp Live.

Chính sách MVP: Project Admin (project role admin) và Workspace Owner (role_slug workspace = 'owner', trong mọi dự án
mình là admin/contributor) → OWNER nội bộ; Member/Guest (contributor không phải Workspace Owner, guest/commenter/viewer),
không rõ, bot, inactive, roster thiếu → không có vai trò, không đăng nhập (fail closed). Không dùng quyền service token.
Dữ liệu mock: OWNER_M (member_5) có role_slug workspace 'owner'; M4 chỉ là Project Admin của DEV; M1 là Member.
"""
from __future__ import annotations

import copy
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from executor import watch_approved as worker
from executor.agent_port import F08Executor
from executor.store import ExecutorStore
from executor.write_adapter import MockPlaneWriteAdapter
from observability.store import TraceStore
from plane.project_membership import CloudProjectMembership
from plane.workspace_discovery import CloudWorkspaceProjects, DiscoveredProject
from runtime import FreshPlaneRead, build_runtime
from runtime.wiring import F07ApprovalRevalidator, RequesterTrackingReviewService
from shared.models import ActionStatus, ApproverRole, ErrorCode, Intent, MemberSummary
from tests.agent_doubles import D, ScriptedLLM, T
from tests.test_workspace_multiproject import CHU, DEV, M1, M2, M3, M4, OWNER_M, SBX, snapshot
from ui.agent_backend import (AgentBackend, PlaneRoleDirectory, plane_actor_id, taskmate_role_from_plane)
from ui.demo_backend import BackendError

NEW_P = '0b7c6d1e-1111-4a2b-9c3d-000000000777'
NEW_M = '0b7c6d1e-2222-4a2b-9c3d-000000000888'
TITLE = 'Viết báo cáo kiểm thử UI'


def _propose(project_id, **proposal):
    return [D('RUN_F05_EXTRACTION', 'trích yêu cầu'),
            T('search_work_items', 'kiểm tra trùng', project_id=project_id, query='báo cáo'),
            D('BUILD_PROPOSAL', 'đề xuất tạo', intent=Intent.CHAT_TO_WORK,
              proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_UNAVAILABLE', **proposal})]


class PlaneState:
    """'Plane' giả: danh sách project (discovery) + roster v2 có role, phân trang per_page=1, lỗi theo yêu cầu."""

    def __init__(self):
        self.projects = {SBX: 'Sandbox', DEV: 'Development'}
        self.roles = {SBX: {OWNER_M: 'admin', M1: 'contributor', M3: 'guest'},
                      DEV: {OWNER_M: 'contributor', M4: 'admin'}}
        self.broken_roster: set[str] = set()
        self.discovery_ok = True
        self.requests: list[tuple[str, str | None]] = []

    def discovery(self):
        if not self.discovery_ok:
            return None
        return [DiscoveredProject(pid, name) for pid, name in self.projects.items()]

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.method == 'GET'
        pid = request.url.path.split('/')[-3]
        cursor = request.url.params.get('cursor')
        self.requests.append((pid, cursor))
        if pid in self.broken_roster:
            return httpx.Response(200, json={'data': [], 'has_more': True, 'next_cursor': None})   # mâu thuẫn
        members = sorted(self.roles.get(pid, {}).items())
        idx = int(cursor) if cursor else 0
        if idx >= len(members) and members:
            return httpx.Response(500)
        rows = [{'id': str(uuid.uuid4()), 'member_id': m, 'role': r} for m, r in members[idx:idx + 1]]
        more = idx + 1 < len(members)
        return httpx.Response(200, json={'data': rows, 'has_more': more, 'next_cursor': str(idx + 1) if more else None})

    def membership(self):
        return CloudProjectMembership(workspace_slug='unit-team', api_key='unit-read', per_page=1,
                                      transport=httpx.MockTransport(self.handler))


def plane_snapshot():
    snap = snapshot()
    snap['project_members'].pop(DEV, None)           # roster DEV chỉ đến từ REST v2 giả (có role)
    return snap


class Env:
    def __init__(self, tmp, llm, *, directory_cls=PlaneRoleDirectory):
        self.state = PlaneState()
        self.plane = MockPlaneWriteAdapter('read-back', snapshot=plane_snapshot(), id_factory=lambda: str(uuid.uuid4()))
        self.directory = directory_cls(self.state.discovery)
        self.read = FreshPlaneRead(lambda: self.plane.read_adapter(
            project_member_source=self.state.membership(), allowed_project_ids=self.directory.project_ids))
        self.directory.bind(self.read)
        self.data = tmp / 'ui'
        self.llm = llm
        self.backend = self.make_backend()

    def make_backend(self):
        rt = build_runtime(data_dir=self.data, llm=self.llm, sessions=self.directory, plane=self.read)
        return AgentBackend(rt, [], directory=self.directory, plane_live=True)

    def add_project(self, pid, name, roles):
        self.state.projects[pid] = name
        self.state.roles[pid] = roles
        snap = self.plane.snapshot
        snap['projects'].append({**copy.deepcopy(snap['projects'][0]), 'id': pid, 'name': name, 'identifier': 'NEW'})
        empty = {'results': [], 'total_count': 0, 'count': 0, 'next_page_results': False}
        for key in ('states', 'labels', 'cycles', 'project_issues'):
            snap[key][pid] = dict(empty)
        self.directory.refresh()

    def run_worker(self, **kw):
        review = RequesterTrackingReviewService(self.data / 'agent_review.sqlite3')
        trace = TraceStore(self.data / 'trace.sqlite3')
        store = ExecutorStore(self.data / 'executor.sqlite3')
        try:
            reval = F07ApprovalRevalidator(self.read, review, self.directory, trace_store=trace)
            executor = F08Executor(store=store, write_adapter=self.plane, read_adapter=self.read,
                                   revalidate=reval.revalidate_approved_action, now=lambda: datetime.now(timezone.utc))
            kw.setdefault('max_polls', 1)
            return worker.watch(review=review, plane=self.read, revalidator=reval, executor=executor,
                                project_ids=self.directory.project_ids, now=lambda: datetime.now(timezone.utc),
                                trace_store=trace, executor_store=store, log=lambda _l: None,
                                sleep=lambda _s: None, **kw)
        finally:
            store.close()
            trace.close()
            review.close()


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path, ScriptedLLM([*_propose(SBX), *_propose(SBX)],
                                  [{'title': TITLE, 'project_text': 'Sandbox'},
                                   {'title': TITLE + ' gấp', 'project_text': 'Sandbox', 'priority': 'high'}]))
    yield e
    e.backend.close()


def _roles(view):
    return {p.project_id: p.taskmate_role for p in view.projects}


def _scopes(view):
    return {p.project_id: p.scope for p in view.projects}


def _set_workspace_role(env, member_id, slug):
    """Đổi role_slug WORKSPACE của member trong 'Plane' mock (owner/admin = 20, member = 15)."""
    for m in env.plane.snapshot['workspace_members']:
        if m['id'] == member_id:
            m['role_slug'], m['role'] = slug, (20 if slug in ('owner', 'admin') else 15)


def _approve_pending(b, token):
    groups = [g for g in b.get_review_view(token).groups if g.review.status == 'PENDING']
    group = groups[0]
    a = group.actions[0].action
    body = {'review_request_id': group.review.review_request_id, 'submission_id': f's-{uuid.uuid4().hex[:6]}',
            'decisions': [{'action_id': a.action_id, 'decision': 'APPROVE', 'revision': a.revision,
                           'reviewed_payload_hash': a.payload_hash}]}
    assert b.submit_review_decisions(token, body).status == 'ACCEPTED'
    return a


# --------------------------------------------------------------------------- ánh xạ vai trò (đúng giá trị Live)


def _m(role, *, status='active', eligible=True):
    return MemberSummary(member_id=M1, project_id=SBX, display_name='x', status=status, role=role, eligible=eligible,
                         fetched_at=datetime.now(timezone.utc))


@pytest.mark.parametrize('role,expected', [
    ('project:admin', ApproverRole.OWNER), ('project:contributor', None),
    ('project:guest', None), ('project:commenter', None), ('project:viewer', None), ('project:Admin', None),
    ('project:20', None), ('project:15', None), ('project:owner', None),
    ('workspace:admin', None), ('workspace:owner', None), ('workspace:member', None), ('admin', None),
])
def test_role_mapping_uses_only_verified_project_roles(role, expected):
    assert taskmate_role_from_plane(_m(role)) == expected


@pytest.mark.parametrize('role,expected', [
    ('project:admin', ApproverRole.OWNER), ('project:contributor', ApproverRole.OWNER),
    ('project:guest', None), ('project:commenter', None), ('project:viewer', None), ('project:Contributor', None),
    ('workspace:owner', None), ('workspace:member', None),
])
def test_workspace_owner_needs_writable_project_membership(role, expected):
    assert taskmate_role_from_plane(_m(role), workspace_owner=True) == expected


def test_bot_inactive_or_missing_member_has_no_role():
    assert taskmate_role_from_plane(_m('project:admin', eligible=False)) is None          # bot
    assert taskmate_role_from_plane(_m('project:admin', status='inactive', eligible=False)) is None
    assert taskmate_role_from_plane(None) is None


# --------------------------------------------------------------------------- discovery REST v2 (schema Live)


def _discovery(pages):
    calls = []

    def handler(request):
        assert request.method == 'GET' and request.url.host == 'api.plane.so'
        assert request.url.path == '/api/v2/workspaces/unit-team/projects/'
        assert request.url.params['paginate'] == 'cursor' and request.headers['X-Api-Key'] == 'unit-read'
        cursor = request.url.params.get('cursor')
        calls.append(cursor)
        status, body = pages[cursor]
        return httpx.Response(status, json=body)
    return CloudWorkspaceProjects(workspace_slug='unit-team', api_key='unit-read', per_page=1,
                                  transport=httpx.MockTransport(handler)), calls


def _row(pid, name='P', **extra):
    return {'id': pid, 'name': name, 'archived_at': None, **extra}


def test_discovery_walks_cursor_pages_until_exhausted():
    src, calls = _discovery({None: (200, {'data': [_row(SBX, 'Sandbox')], 'has_more': True, 'next_cursor': 'c/1+='}),
                             'c/1+=': (200, {'data': [_row(DEV, 'Dev')], 'has_more': False, 'next_cursor': None})})
    assert [(p.project_id, p.name) for p in src()] == [(SBX, 'Sandbox'), (DEV, 'Dev')]
    assert calls == [None, 'c/1+=']


@pytest.mark.parametrize('pages', [
    {None: (500, {})},                                                                        # HTTP lỗi
    {None: (200, {'data': [_row(SBX)], 'has_more': True, 'next_cursor': None})},              # mâu thuẫn
    {None: (200, {'data': [_row(SBX)], 'has_more': True, 'next_cursor': 'a'}),
     'a': (200, {'data': [_row(DEV)], 'has_more': True, 'next_cursor': 'a'})},                # cursor lặp
    {None: (200, {'data': [_row(SBX)], 'has_more': True, 'next_cursor': 'a'}),
     'a': (200, {'data': [_row(SBX)], 'has_more': False, 'next_cursor': None})},              # trùng ID
    {None: (200, {'data': [_row(SBX), _row(DEV)], 'has_more': False, 'next_cursor': None})},  # trang > per_page
    {None: (200, {'data': [_row(SBX, archived_at='2026-01-01')], 'has_more': False, 'next_cursor': None})},
    {None: (200, {'data': [{'id': 'not-a-uuid', 'name': 'x'}], 'has_more': False, 'next_cursor': None})},
    {None: (200, {'results': [_row(SBX)], 'next_page_results': False})},                      # schema v1
    {None: (200, {'data': [_row(SBX)]})},                                                     # thiếu has_more
])
def test_discovery_never_returns_partial_or_inconsistent_lists(pages):
    src, _ = _discovery(pages)
    assert src() is None


# --------------------------------------------------------------------------- đăng nhập / dự án của tôi


def test_login_members_come_from_plane_rosters_with_project_roles(env):
    view = env.backend.list_login_members()
    ids = {m.member_id for m in view.members}
    assert ids == {OWNER_M, M4}          # M1 = Member, M3 = guest → không đăng nhập; M2 không trong dự án
    assert view.names_verified is True
    for member in (M1, M3):
        with pytest.raises(BackendError) as e:
            env.backend.login_member(member)
        assert e.value.error.code == ErrorCode.NOT_FOUND
    with pytest.raises(BackendError):
        env.backend.login_member(M2)


def test_login_list_labels_workspace_owner_and_project_admin(env):
    """Nhãn đăng nhập: Workspace Owner / Project Admin (không nhầm với OWNER nội bộ); chỉ là nhãn."""
    from ui.views.login import member_label
    view = env.backend.list_login_members()
    by_id = {m.member_id: m for m in view.members}
    assert {m: o.scope for m, o in by_id.items()} == {OWNER_M: 'WORKSPACE_OWNER', M4: 'PROJECT_ADMIN'}
    assert {m: o.role for m, o in by_id.items()} == {OWNER_M: ApproverRole.OWNER, M4: ApproverRole.OWNER}
    assert member_label(by_id[OWNER_M]) == f'{by_id[OWNER_M].full_name} (Workspace Owner)'
    assert member_label(by_id[M4]) == f'{by_id[M4].full_name} (Project Admin)'


def test_login_list_reports_missing_workspace_roles_and_stale_discovery(env, monkeypatch):
    assert env.backend.list_login_members().names_verified
    with monkeypatch.context() as patch:
        patch.setattr(env.read, 'workspace_member_roles', lambda **_: None)
        partial = env.backend.list_login_members()
        assert not partial.names_verified and M4 in {m.member_id for m in partial.members}
    env.state.discovery_ok = False
    env.directory.refresh()
    assert not env.backend.list_login_members().names_verified


def test_personnel_save_and_delete_recheck_owner_and_target(env, monkeypatch):
    from ui.services import personnel_store
    writes = []
    monkeypatch.setattr(personnel_store, 'save_skill', lambda *args: writes.append('save'))
    monkeypatch.setattr(personnel_store, 'delete_skill', lambda *args: writes.append('delete'))
    token = env.backend.login_member(OWNER_M)
    assert env.backend.personnel_view(token, project_id=DEV)[2] == {DEV}
    _set_workspace_role(env, OWNER_M, 'member')
    with pytest.raises(BackendError):
        env.backend.change_personnel_skill(token, DEV, M4, skill='SQL')
    _set_workspace_role(env, OWNER_M, 'owner')
    del env.state.roles[DEV][M4]
    with pytest.raises(BackendError):
        env.backend.change_personnel_skill(token, DEV, M4, skill_id='skill', delete=True)
    assert not writes


def test_member_in_many_projects_gets_role_per_project(env):
    b = env.backend
    m = b.login_member(OWNER_M)
    view = b.list_my_projects(m)
    # Workspace Owner: mọi dự án mình tham gia (admin ở SBX, contributor ở DEV) đều quản lý được.
    assert _roles(view) == {SBX: ApproverRole.OWNER, DEV: ApproverRole.OWNER}
    assert _scopes(view) == {SBX: 'WORKSPACE_OWNER', DEV: 'WORKSPACE_OWNER'}
    sbx, dev = b.whoami(b.select_project(m, SBX)), b.whoami(b.select_project(m, DEV))
    assert (sbx.taskmate_role, sbx.actor_id, sbx.plane_role) == (ApproverRole.OWNER, plane_actor_id(OWNER_M),
                                                                 'project:admin')
    assert (dev.taskmate_role, dev.actor_id, dev.plane_role, dev.scope) == (
        ApproverRole.OWNER, plane_actor_id(OWNER_M), 'project:contributor', 'WORKSPACE_OWNER')


def test_new_project_and_new_workspace_member_appear_after_refresh(env):
    b = env.backend
    m4 = b.login_member(M4)
    assert set(_roles(b.list_my_projects(m4))) == {DEV}
    # Plane: tạo dự án mới + thêm member mới của workspace vào dự án đó.
    env.plane.snapshot['workspace_members'].append({**copy.deepcopy(env.plane.snapshot['workspace_members'][0]),
                                                    'id': NEW_M, 'display_name': 'newbie', 'first_name': 'Người',
                                                    'last_name': 'Mới'})
    env.add_project(NEW_P, 'Dự án mới', {M4: 'contributor', NEW_M: 'admin'})
    assert _roles(b.list_my_projects(m4)) == {DEV: ApproverRole.OWNER}     # Admin ở DEV, Member ở NEW_P
    assert NEW_M in {x.member_id for x in b.list_login_members().members}
    new = b.login_member(NEW_M)
    assert [p.name for p in b.list_my_projects(new).projects] == ['Dự án mới']
    assert b.whoami(b.select_project(new, NEW_P)).taskmate_role == ApproverRole.OWNER


def test_membership_pagination_is_walked(env):
    env.state.requests.clear()
    env.backend.list_my_projects(env.backend.login_member(OWNER_M))
    sbx_calls = [c for p, c in env.state.requests if p == SBX]
    assert None in sbx_calls and '1' in sbx_calls and '2' in sbx_calls           # 3 trang (per_page=1)


def test_incomplete_discovery_or_roster_fails_closed(env):
    b = env.backend
    m = b.login_member(OWNER_M)
    env.state.broken_roster.add(DEV)
    view = b.list_my_projects(m)
    assert set(_roles(view)) == {SBX} and [p.project_id for p in view.unverified] == [DEV]
    with pytest.raises(BackendError) as e:
        b.select_project(m, DEV)
    assert e.value.error.code == ErrorCode.PAGINATION_INCOMPLETE
    assert env.directory.taskmate_role(session_user_id=plane_actor_id(OWNER_M), project_id=DEV) is None
    env.state.discovery_ok = False
    # Trong ân hạn: phạm vi đọc đủ gần nhất được giữ, quyền vẫn xác minh bằng roster mới (DEV roster hỏng vẫn chặn).
    view = b.list_my_projects(m)
    assert set(_roles(view)) == {SBX} and [p.project_id for p in view.unverified] == [DEV]
    # Lỗi kéo dài quá ân hạn → phạm vi rỗng, fail closed.
    env.directory._good_at -= PlaneRoleDirectory.STALE_GRACE_S + 1
    view = b.list_my_projects(m)
    assert view.projects == [] and view.directory_error
    with pytest.raises(BackendError) as e:
        b.select_project(m, SBX)
    assert e.value.error.code == ErrorCode.PAGINATION_INCOMPLETE
    assert env.directory.taskmate_role(session_user_id=plane_actor_id(OWNER_M), project_id=SBX) is None


def test_unknown_role_and_non_members_get_no_access_and_no_escalation(env):
    b = env.backend
    d = env.directory
    assert d.taskmate_role(session_user_id=plane_actor_id(M3), project_id=SBX) is None       # guest
    assert d.taskmate_role(session_user_id=plane_actor_id(M1), project_id=DEV) is None       # không là thành viên
    assert d.taskmate_role(session_user_id=plane_actor_id(M1), project_id=CHU) is None       # ngoài phạm vi
    assert d.taskmate_role(session_user_id='ws-owner-sbx', project_id=SBX) is None           # actor_id kiểu cũ
    assert d.taskmate_role(session_user_id='plane:not-a-uuid', project_id=SBX) is None
    env.state.roles[SBX][M1] = 'Contributor'                                                  # giá trị lạ
    assert d.taskmate_role(session_user_id=plane_actor_id(M1), project_id=SBX) is None
    m1 = b.login_member(OWNER_M)
    with pytest.raises(BackendError):
        b.select_project(m1, CHU)


# --------------------------------------------------------------------------- loại / hạ quyền, session, approval


def test_removed_member_is_blocked_but_session_data_is_kept_and_restored(env):
    b = env.backend
    m = b.login_member(OWNER_M)
    tok = b.select_project(m, SBX)
    b.send_chat(tok, f'Tạo task "{TITLE}"')
    [group] = b.get_review_view(tok).groups
    del env.state.roles[SBX][OWNER_M]                                    # bị loại khỏi dự án trên Plane
    with pytest.raises(BackendError) as e:
        b.select_project(m, SBX)
    assert e.value.error.code == ErrorCode.FORBIDDEN
    with pytest.raises(BackendError) as e:                               # phiên đang mở: quyết định bị chặn ở backend
        _approve_pending(b, tok)
    assert e.value.error.code == ErrorCode.FORBIDDEN
    env.state.roles[SBX][OWNER_M] = 'admin'                              # được thêm lại
    again = b.select_project(m, SBX)
    assert again == tok and [x['role'] for x in b.get_chat(tok)] == ['USER', 'ASSISTANT']
    assert b.get_review_view(tok).groups[0].actions[0].action == group.actions[0].action


def test_demotion_to_member_revokes_access_but_keeps_conversation(env):
    b = env.backend
    m = b.login_member(OWNER_M)
    tok = b.select_project(m, SBX)
    b.send_chat(tok, f'Tạo task "{TITLE}"')
    # Hạ thành Member: hết Workspace Owner VÀ hết Admin ở SBX → không còn quyền (kể cả với token đang mở).
    _set_workspace_role(env, OWNER_M, 'member')
    env.state.roles[SBX][OWNER_M] = 'contributor'
    with pytest.raises(BackendError) as e:
        b.select_project(m, SBX)
    assert e.value.error.code == ErrorCode.FORBIDDEN
    with pytest.raises(BackendError) as e:
        b.get_work_items_view(tok)
    assert e.value.error.code == ErrorCode.FORBIDDEN
    assert env.directory.taskmate_role(session_user_id=plane_actor_id(OWNER_M), project_id=SBX) is None
    env.state.roles[SBX][OWNER_M] = 'admin'                              # cấp lại Project Admin
    assert b.select_project(m, SBX) == tok
    assert b.whoami(tok).scope == 'PROJECT_ADMIN' and len(b.get_chat(tok)) == 2


def test_pending_approval_is_not_executed_after_removal_and_runs_after_restore(env):
    b = env.backend
    tok = b.select_project(b.login_member(OWNER_M), SBX)
    b.send_chat(tok, f'Tạo task "{TITLE}"')
    _approve_pending(b, tok)
    del env.state.roles[SBX][OWNER_M]
    results = env.run_worker()
    assert all(r.execution is None for r in results) and env.plane.requests == []   # F07 revalidate chặn trước claim
    env.state.roles[SBX][OWNER_M] = 'admin'
    assert [r.status for r in env.run_worker(retry_after_s=0)] == [ActionStatus.SUCCESS]
    assert [(r['step'], r['project_id']) for r in env.plane.requests] == [('CREATE', SBX)]
    assert env.run_worker(max_polls=2) == [] and len(env.plane.requests) == 1


def test_demoted_approver_cannot_execute_owner_level_approval(env):
    b = env.backend
    tok = b.select_project(b.login_member(OWNER_M), SBX)
    b.send_chat(tok, f'Tạo task "{TITLE}"')
    [group] = b.get_review_view(tok).groups
    original = group.actions[0].action
    # EDIT (không phải APPROVE): priority high → vai trò duyệt tối thiểu thành OWNER (quy tắc F07 hiện có).
    edited = original.payload.model_copy(update={'priority': 'high'}).model_dump(mode='json')
    rid = group.review.review_request_id
    assert b.submit_review_decisions(tok, {'review_request_id': rid, 'submission_id': 'e1', 'decisions': [
        {'action_id': original.action_id, 'decision': 'EDIT', 'revision': original.revision,
         'reviewed_payload_hash': original.payload_hash, 'edited_payload': edited}]}).status == 'ACCEPTED'
    [av] = b.get_review_view(tok).groups[0].actions
    assert av.required_role == ApproverRole.OWNER and av.action.revision == 2
    assert b.submit_review_decisions(tok, {'review_request_id': rid, 'submission_id': 'a1', 'decisions': [
        {'action_id': av.action.action_id, 'decision': 'APPROVE', 'revision': av.action.revision,
         'reviewed_payload_hash': av.action.payload_hash}]}).status == 'ACCEPTED'
    env.state.roles[SBX][OWNER_M] = 'contributor'                        # Admin → Contributor trước khi F08 chạy
    results = env.run_worker()
    assert env.plane.requests == [] and all(r.status != ActionStatus.SUCCESS for r in results)
    # Khôi phục Admin: KHÔNG tự cấp lại quyền cho approval cũ ngoài chính sách F07/F08 hiện hành.
    env.state.roles[SBX][OWNER_M] = 'admin'
    later = env.run_worker(retry_after_s=0)
    assert all(r.action_id == av.action.action_id for r in later)


def test_restart_keeps_reviews_and_worker_recovery(env):
    b = env.backend
    tok = b.select_project(b.login_member(OWNER_M), SBX)
    b.send_chat(tok, f'Tạo task "{TITLE}"')
    action = _approve_pending(b, tok)
    b.close()
    env.backend = env.make_backend()
    nb = env.backend
    tok = nb.select_project(nb.login_member(OWNER_M), SBX)
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
    assert [r.status for r in env.run_worker(approved_from=cutoff)] == [ActionStatus.SUCCESS]
    assert nb.get_result_view(tok).find(action.action_id).action.status == ActionStatus.SUCCESS


def test_scope_cache_ttl_and_retry(env):
    clock = {'t': 0.0}
    d = PlaneRoleDirectory(env.state.discovery, env.read, clock=lambda: clock['t'])
    assert d.project_ids() == {SBX, DEV}
    env.state.projects[NEW_P] = 'x'
    assert NEW_P not in d.project_ids()                                  # trong TTL: cache
    clock['t'] += PlaneRoleDirectory.SCOPE_TTL_S + 1
    assert NEW_P in d.project_ids()
    env.state.discovery_ok = False
    clock['t'] += PlaneRoleDirectory.SCOPE_TTL_S + 1
    # Lỗi tạm thời trong ân hạn: GIỮ phạm vi đọc đủ gần nhất (quyền vẫn xác minh bằng roster ở mỗi lần truy cập).
    assert NEW_P in d.project_ids() and d.error is None
    # Lỗi kéo dài quá ân hạn → phạm vi rỗng (fail closed).
    clock['t'] += PlaneRoleDirectory.STALE_GRACE_S + 1
    assert d.project_ids() == frozenset() and d.error
    env.state.discovery_ok = True
    assert d.project_ids() == frozenset()                                # chờ RETRY_S
    clock['t'] += PlaneRoleDirectory.RETRY_S + 1
    assert NEW_P in d.project_ids() and d.error is None


def test_transient_discovery_failure_does_not_block_access(env):
    """Repro review S1: một lần discovery lỗi không được biến thành 'không có quyền' cho người đang có quyền."""
    b = env.backend
    tok = b.select_project(b.login_member(OWNER_M), SBX)
    env.state.discovery_ok = False
    env.directory.refresh()
    env.directory.project_ids()                                          # lần đọc kế tiếp gặp discovery lỗi
    assert b.select_project(b.login_member(OWNER_M), SBX)
    assert b.get_work_items_view(tok).read_complete
    del env.state.roles[SBX][OWNER_M]                                    # nhưng quyền vẫn đọc lại roster mới
    with pytest.raises(BackendError) as e:
        b.get_work_items_view(tok)
    assert e.value.error.code == ErrorCode.FORBIDDEN


def test_discovery_does_not_hold_directory_lock_while_reading(env):
    import threading
    started, release = threading.Event(), threading.Event()
    d = PlaneRoleDirectory(env.state.discovery, env.read)
    assert d.project_ids()                                               # có phạm vi đủ
    d.refresh()

    def slow():
        started.set()
        release.wait(5)
        return env.state.discovery()

    d._discovery = slow
    worker = threading.Thread(target=d.project_ids)
    worker.start()
    assert started.wait(5)
    assert d.project_ids() == {SBX, DEV}                                 # không bị chặn bởi discovery đang chạy
    release.set()
    worker.join(5)
def test_review_page_reuses_workspace_roster(env):
    b = env.backend
    tok = b.select_project(b.login_member(OWNER_M), SBX)
    b.send_chat(tok, f'Tạo task "{TITLE}"')

    expected_pages = len(env.state.roles[SBX])

    # First render
    env.state.requests.clear()
    view = b.get_review_view(tok)

    assert len(env.state.requests) == expected_pages
    assert view.groups[0].actions[0].can_decide

    # Second render must read fresh data
    env.state.requests.clear()
    view = b.get_review_view(tok)

    assert len(env.state.requests) == expected_pages
    assert view.groups[0].actions[0].can_decide
def test_login_with_overview_reuses_roster(env):
    b = env.backend

    env.state.requests.clear()
    token, overview = b.login_member_with_overview(OWNER_M)

    assert token
    assert overview.member.member_id == OWNER_M
    assert overview.entries
    assert not overview.unverified

    # Mỗi trang roster chỉ được đọc một lần
    requests = env.state.requests
    assert len(requests) == len(set(requests))
def test_login_with_overview_rejects_removed_member(env):
    b = env.backend

    view = b.list_login_members()
    assert M4 in {m.member_id for m in view.members}

    # Thành viên bị loại sau khi màn hình đăng nhập đã tải.
    del env.state.roles[DEV][M4]

    with pytest.raises(BackendError) as e:
        b.login_member_with_overview(M4)

    assert e.value.error.code == ErrorCode.NOT_FOUND


def test_login_with_overview_excludes_incomplete_roster(env):
    b = env.backend

    env.state.broken_roster.add(DEV)

    token, overview = b.login_member_with_overview(OWNER_M)

    assert token
    assert {e.project.project_id for e in overview.entries} == {SBX}
    assert {p.project_id for p in overview.unverified} == {DEV}

    with pytest.raises(BackendError) as e:
        b.select_project(token, DEV)

    assert e.value.error.code == ErrorCode.PAGINATION_INCOMPLETE


def test_login_with_overview_revokes_session_on_error(env, monkeypatch):
    b = env.backend
    captured = {}

    def fail_overview(token, **kwargs):
        captured["token"] = token
        raise RuntimeError("Dashboard read failed")

    monkeypatch.setattr(
        b, "workspace_overview_views", fail_overview
    )

    with pytest.raises(RuntimeError, match="Dashboard read failed"):
        b.login_member_with_overview(OWNER_M)

    assert "token" in captured

    with pytest.raises(BackendError):
        b.whoami_member(captured["token"])
