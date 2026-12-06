"""Phạm vi MVP TaskMate AI: chỉ Workspace Owner và Project Admin đăng nhập / quản lý dự án.

- Workspace Owner = role_slug WORKSPACE 'owner' trên Plane (MCP get_workspace_members) → mọi dự án mà Plane thực sự cho
  quyền ghi (có trong roster với project role admin/contributor).
- Project Admin = project role 'admin' → chỉ các dự án đó.
- Member/Guest không đăng nhập nhưng dữ liệu vẫn có cho phân tích (roster, F03).
- Kiểm lại quyền ở MỌI truy cập backend, khi phê duyệt và khi F08 thực thi; không đọc được → fail closed.

OFFLINE: harness của test_workspace_plane_roles (Plane MOCK + roster REST v2 giả, ScriptedLLM, F06/F07/F08 thật).
Dữ liệu: SBX {OWNER_M admin, M1 contributor, M3 guest}; DEV {OWNER_M contributor, M4 admin}; OWNER_M là Workspace Owner.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

from shared.models import ActionStatus, ApproverRole, ErrorCode
from tests.agent_doubles import ScriptedLLM
from tests.test_workspace_multiproject import DEV, M1, M3, M4, OWNER_M, SBX
from tests.test_workspace_plane_roles import (NEW_P, TITLE, Env, _approve_pending, _propose, _roles, _scopes,
                                              _set_workspace_role)
from ui.agent_backend import AgentBackend, PlaneRoleDirectory, plane_actor_id, scope_label
from ui.demo_backend import BackendError

DEV_TITLE = 'Viết tài liệu triển khai Dev'


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path, ScriptedLLM([*_propose(SBX), *_propose(DEV)],
                                  [{'title': TITLE, 'project_text': 'Sandbox'}, {'title': DEV_TITLE}]))
    yield e
    e.backend.close()


@pytest.fixture
def dev_env(tmp_path):
    e = Env(tmp_path, ScriptedLLM([*_propose(DEV)], [{'title': DEV_TITLE, 'project_text': 'Development'}]))
    yield e
    e.backend.close()


def _role(env, member, pid):
    return env.directory.taskmate_role(session_user_id=plane_actor_id(member), project_id=pid)


def _code(fn, *a):
    with pytest.raises(BackendError) as e:
        fn(*a)
    return e.value.error.code


# --------------------------------------------------------------------------- Workspace Owner vs Project Admin


def test_workspace_owner_manages_every_project_they_belong_to(env):
    b = env.backend
    m = b.login_member(OWNER_M)
    view = b.list_my_projects(m)
    assert _roles(view) == {SBX: ApproverRole.OWNER, DEV: ApproverRole.OWNER}
    assert _scopes(view) == {SBX: 'WORKSPACE_OWNER', DEV: 'WORKSPACE_OWNER'}
    assert b.whoami(b.select_project(m, DEV)).scope == 'WORKSPACE_OWNER'
    assert _role(env, OWNER_M, DEV) == ApproverRole.OWNER                 # F07/F08 SessionDirectory


def test_workspace_owner_is_not_granted_projects_without_plane_membership(env):
    """'Theo quyền thực tế trên Plane': dự án Owner chưa tham gia không mở được (F07/F08 đòi approver trong roster)."""
    env.add_project(NEW_P, 'Dự án mới', {M4: 'admin'})
    b = env.backend
    m = b.login_member(OWNER_M)
    assert set(_roles(b.list_my_projects(m))) == {SBX, DEV}
    assert _code(b.select_project, m, NEW_P) == ErrorCode.FORBIDDEN
    assert _role(env, OWNER_M, NEW_P) is None


def test_project_admin_of_many_projects(env):
    env.add_project(NEW_P, 'Dự án mới', {M4: 'admin', M1: 'contributor'})
    b = env.backend
    m4 = b.login_member(M4)
    view = b.list_my_projects(m4)
    assert _roles(view) == {DEV: ApproverRole.OWNER, NEW_P: ApproverRole.OWNER}
    assert _scopes(view) == {DEV: 'PROJECT_ADMIN', NEW_P: 'PROJECT_ADMIN'}
    for pid in (DEV, NEW_P):
        assert b.whoami(b.select_project(m4, pid)).scope == 'PROJECT_ADMIN'


def test_admin_in_a_but_member_in_b_only_manages_a(env):
    env.state.roles[SBX][M4] = 'contributor'                              # M4: Admin ở DEV, Member ở SBX
    b = env.backend
    m4 = b.login_member(M4)
    assert _roles(b.list_my_projects(m4)) == {DEV: ApproverRole.OWNER}
    assert _code(b.select_project, m4, SBX) == ErrorCode.FORBIDDEN
    assert _role(env, M4, SBX) is None and _role(env, M4, DEV) == ApproverRole.OWNER
    dev_tok = b.select_project(m4, DEV)
    assert all(p == DEV for p in [b.whoami(dev_tok).project_id])           # token gắn đúng một dự án
    by_id = {o.member_id: o for o in b.list_login_members().members}
    assert by_id[M4].scope == 'PROJECT_ADMIN'


# --------------------------------------------------------------------------- Member / Guest


def test_member_and_guest_cannot_login_but_their_data_stays_available(env):
    from f03.plane_source import load_store_from_plane
    from runtime.wiring import PlaneReadSnapshotBridge
    b = env.backend
    ids = {o.member_id for o in b.list_login_members().members}
    assert M1 not in ids and M3 not in ids
    for member in (M1, M3):
        assert _code(b.login_member, member) == ErrorCode.NOT_FOUND
        assert _code(b.login_member_with_overview, member) == ErrorCode.NOT_FOUND
        assert _role(env, member, SBX) is None
    # Dữ liệu không bị lọc: roster và ứng viên F03 vẫn có Member.
    roster = {m.member_id for m in PlaneReadSnapshotBridge(env.read, SBX).list_members().items}
    assert {M1, M3} <= roster
    store = load_store_from_plane(env.read, SBX, now=datetime.now(timezone.utc), timeout_s=10)
    assert M1 in store.members


# --------------------------------------------------------------------------- thu hồi quyền


def test_revoking_workspace_owner_keeps_only_project_admin_projects(env):
    b = env.backend
    m = b.login_member(OWNER_M)
    dev_tok = b.select_project(m, DEV)
    _set_workspace_role(env, OWNER_M, 'member')                           # hết Workspace Owner trên Plane
    view = b.list_my_projects(m)
    assert _scopes(view) == {SBX: 'PROJECT_ADMIN'}                        # vẫn Admin ở SBX
    assert _code(b.select_project, m, DEV) == ErrorCode.FORBIDDEN
    assert _code(b.get_work_items_view, dev_tok) == ErrorCode.FORBIDDEN    # token đang mở cũng bị chặn
    assert _code(b.get_review_view, dev_tok) == ErrorCode.FORBIDDEN
    assert _role(env, OWNER_M, DEV) is None
    _set_workspace_role(env, OWNER_M, 'owner')                            # cấp lại
    assert b.select_project(m, DEV) == dev_tok


def test_owner_approval_is_not_executed_after_workspace_owner_is_revoked(dev_env):
    """Plane project role KHÔNG đổi (contributor) — chỉ vai trò Workspace Owner bị thu hồi: F07 revalidate chặn F08."""
    env = dev_env
    b = env.backend
    tok = b.select_project(b.login_member(OWNER_M), DEV)
    b.send_chat(tok, f'Tạo task "{DEV_TITLE}"')
    _approve_pending(b, tok)
    _set_workspace_role(env, OWNER_M, 'member')
    results = env.run_worker()
    assert all(r.execution is None and r.status != ActionStatus.SUCCESS for r in results)
    assert env.plane.requests == []
    _set_workspace_role(env, OWNER_M, 'owner')
    assert [r.status for r in env.run_worker(retry_after_s=0)] == [ActionStatus.SUCCESS]
    assert [(r['step'], r['project_id']) for r in env.plane.requests] == [('CREATE', DEV)]


def test_decision_after_revocation_is_refused(dev_env):
    env = dev_env
    b = env.backend
    tok = b.select_project(b.login_member(OWNER_M), DEV)
    b.send_chat(tok, f'Tạo task "{DEV_TITLE}"')
    [group] = b.get_review_view(tok).groups
    a = group.actions[0].action
    _set_workspace_role(env, OWNER_M, 'admin')                            # Workspace Admin ≠ Workspace Owner
    body = {'review_request_id': group.review.review_request_id, 'submission_id': f's-{uuid.uuid4().hex[:6]}',
            'decisions': [{'action_id': a.action_id, 'decision': 'APPROVE', 'revision': a.revision,
                           'reviewed_payload_hash': a.payload_hash}]}
    assert _code(b.submit_review_decisions, tok, body) == ErrorCode.FORBIDDEN
    assert env.run_worker() == [] and env.plane.requests == []


# --------------------------------------------------------------------------- UNKNOWN / truy cập trái phép


@pytest.mark.parametrize('slug', ['admin', 'Owner', ' owner', 'OWNER', '', None, 20])
def test_unknown_or_non_owner_workspace_role_is_not_workspace_owner(env, slug):
    for m in env.plane.snapshot['workspace_members']:
        if m['id'] == OWNER_M:
            m['role_slug'], m['role'] = slug, 20
    assert _role(env, OWNER_M, DEV) is None                               # contributor ở DEV: không đủ
    assert _role(env, OWNER_M, SBX) == ApproverRole.OWNER                 # Admin ở SBX: không phụ thuộc workspace


def test_workspace_role_read_failure_fails_closed(env, monkeypatch):
    def broken(**_):
        raise RuntimeError('mcp down')
    monkeypatch.setattr(env.read, 'workspace_member_roles', broken, raising=False)
    assert env.directory.workspace_owners() == frozenset()
    assert _role(env, OWNER_M, DEV) is None and _role(env, OWNER_M, SBX) == ApproverRole.OWNER
    monkeypatch.setattr(env.read, 'workspace_member_roles',
                        lambda **_: NS(status='ERROR', data=None), raising=False)
    assert env.directory.workspace_owners() == frozenset()
    # Adapter không hỗ trợ đọc vai trò workspace → không ai là Workspace Owner.
    bare = PlaneRoleDirectory(env.state.discovery, NS())
    assert bare.workspace_owners() == frozenset()


def test_unauthorized_direct_backend_access_is_refused(env):
    b = env.backend
    m4 = b.login_member(M4)
    dev_tok = b.select_project(m4, DEV)
    for pid in (SBX, 'not-a-project', ''):
        assert _code(b.select_project, m4, pid) == ErrorCode.FORBIDDEN
    assert _code(b.select_project, 'forged-token', DEV) == ErrorCode.AUTH_FAILED
    assert _code(b.get_work_items_view, 'forged-token') == ErrorCode.AUTH_FAILED
    assert _code(b.login_member, '') == ErrorCode.NOT_FOUND
    # Actor id kiểu cũ / giả → không có vai trò ở F07/F08.
    assert env.directory.taskmate_role(session_user_id='ws-owner-sbx', project_id=SBX) is None
    assert env.directory.taskmate_role(session_user_id=f'plane:{M1}', project_id=SBX) is None
    # Bị loại khỏi DEV khi đang mở → mọi lời gọi bằng token cũ bị chặn.
    del env.state.roles[DEV][M4]
    assert _code(b.get_work_items_view, dev_tok) == ErrorCode.FORBIDDEN
    assert _code(b.get_review_view, dev_tok) == ErrorCode.FORBIDDEN


# --------------------------------------------------------------------------- nhãn + Proactive (roster đồng bộ)


def test_labels_never_show_internal_owner_as_workspace_owner():
    from ui.components.sidebar import role_label
    assert scope_label('WORKSPACE_OWNER') == 'Workspace Owner'
    assert scope_label('PROJECT_ADMIN') == 'Project Admin'
    assert scope_label(None, ApproverRole.OWNER) == 'Project Admin'
    assert role_label(NS(scope='WORKSPACE_OWNER', taskmate_role=ApproverRole.OWNER)) == 'Workspace Owner'
    assert role_label(NS(scope='PROJECT_ADMIN', taskmate_role=ApproverRole.OWNER)) == 'Project Admin'


def test_synced_roster_revocation_respects_workspace_owner_scope():
    """Proactive (alert_activity): roster ĐỒNG BỘ chỉ có thể BỚT quyền; contributor chỉ OK nếu lần kiểm live gần nhất
    xác nhận phạm vi Workspace Owner cho dự án đó."""
    rows = {'admin': {'member_id': 'm', 'status': 'active', 'eligible': True, 'role': 'project:admin'},
            'contrib': {'member_id': 'm', 'status': 'active', 'eligible': True, 'role': 'project:contributor'}}

    def fake(row, owner_pids):
        return NS(v3=NS(workspace='w', sync_store=NS(entities=lambda *_: ([row], {'observed_at': 'x'}))),
                  _owner_scopes={'m': frozenset(owner_pids)})
    assert AgentBackend._synced_access(fake(rows['admin'], ()), 'm', 'p') == 'OK'
    assert AgentBackend._synced_access(fake(rows['contrib'], ()), 'm', 'p') == 'REVOKED'
    assert AgentBackend._synced_access(fake(rows['contrib'], {'p'}), 'm', 'p') == 'OK'
    assert AgentBackend._synced_access(fake(rows['contrib'], {'other'}), 'm', 'p') == 'REVOKED'


def test_directory_mode_rechecks_scope_on_every_backend_call(tmp_path):
    """Danh bạ phiên + Plane MOCK (không live): token dự án đang mở mất quyền ngay khi mục danh bạ bị hạ xuống MEMBER."""
    from tests.test_workspace_multiproject import ACTORS, Env as DirEnv, write_directory
    e = DirEnv(tmp_path, ScriptedLLM([]))
    try:
        b = e.backend
        m = b.login_member(OWNER_M)
        tok = b.select_project(m, SBX)
        assert b.get_work_items_view(tok).read_complete
        demoted = [dict(a, taskmate_role='MEMBER') if a['actor_id'] == 'ws-owner-sbx' else a for a in ACTORS]
        write_directory(e.dir_path, demoted)
        assert _code(b.get_work_items_view, tok) == ErrorCode.FORBIDDEN
        assert _code(b.select_project, m, SBX) == ErrorCode.FORBIDDEN
        assert e.directory.taskmate_role(session_user_id='ws-owner-sbx', project_id=SBX) is None
        assert b.whoami(b.select_project(m, DEV)).scope == 'PROJECT_ADMIN'   # vẫn Admin ở DEV
    finally:
        e.backend.close()
