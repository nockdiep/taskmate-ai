"""Workspace mode (không cần --project-id): đăng nhập theo member → "Dự án của tôi" → chọn / chuyển dự án.

OFFLINE: Plane MOCK (MockPlaneWriteAdapter + PlaneMockAdapter, snapshot tổng hợp 3 project), ScriptedLLM, F06/F07/F08
thật. KHÔNG phải bằng chứng tích hợp Plane Live.

Dữ liệu: SBX (roster đủ), DEV (roster đủ: owner + member_4), CHU (KHÔNG có dữ liệu membership → đọc thiếu).
Danh bạ phiên (phạm vi MVP: chỉ mục OWNER = Project Admin được đăng nhập): owner ∈ SBX+DEV · member_1 ∈ SBX ·
member_3 ∈ DEV trong danh bạ nhưng KHÔNG có trong roster DEV trên Plane · member_4 ∈ CHU (roster đọc thiếu) ·
member_2 ∈ SBX với vai trò MEMBER → không đăng nhập (dữ liệu vẫn có trong roster cho phân tích).
"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from executor import run_approved as core
from executor import watch_approved as worker
from executor.agent_port import F08Executor
from executor.store import ExecutorStore
from executor.write_adapter import MockPlaneWriteAdapter
from observability.store import TraceStore
from plane.mcp_read_adapter import PlaneMCPReadAdapter
from plane.mock_adapter import DEFAULT_SNAPSHOT, PlaneMockAdapter, load_fixture
from runtime import FreshPlaneRead, build_runtime
from runtime.wiring import F07ApprovalRevalidator, RequesterTrackingReviewService
from shared.models import ActionStatus, ApproverRole, ErrorCode, Intent, ReviewDecision
from tests.agent_doubles import D, ScriptedLLM, T
from ui.agent_backend import ActorDirectory, AgentBackend
from ui.demo_backend import BackendError

SBX = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'
DEV = '8e609f62-a4ab-4945-b48b-02440cfa0145'
CHU = 'a8c49e38-042c-4585-a5f8-ea9a67f38b66'
OWNER_M = 'bf4d48e5-667b-4bd1-89c5-c90b3f79f6b3'
M1 = '9fe4ed1e-ca35-4e32-908e-47a17e6aad96'
M2 = 'fd14a82b-8b78-491b-a8f3-2b90666b4a40'
M3 = '94b48640-ecd9-4cbd-ba5e-fcc17faa15e7'
M4 = '1c994749-4378-4c19-90ba-259c13c2a0ce'

ACTORS = [
    dict(actor_id='ws-owner-sbx', display_name='Owner (SBX)', project_id=SBX, plane_member_id=OWNER_M,
         taskmate_role='OWNER'),
    dict(actor_id='ws-owner-dev', display_name='Owner (DEV)', project_id=DEV, plane_member_id=OWNER_M,
         taskmate_role='OWNER'),
    dict(actor_id='ws-m1-sbx', display_name='Member 1', project_id=SBX, plane_member_id=M1, taskmate_role='OWNER'),
    dict(actor_id='ws-m3-dev', display_name='Member 3', project_id=DEV, plane_member_id=M3, taskmate_role='OWNER'),
    dict(actor_id='ws-m4-chu', display_name='Member 4', project_id=CHU, plane_member_id=M4, taskmate_role='OWNER'),
    dict(actor_id='ws-m2-sbx', display_name='Member 2', project_id=SBX, plane_member_id=M2, taskmate_role='MEMBER'),
]
NAMES = {SBX: 'Sandbox', DEV: 'Development', CHU: 'Chuyen de'}
TITLE_SBX, TITLE_DEV = 'Viết báo cáo kiểm thử UI', 'Viết tài liệu triển khai Dev'


def _propose(project_id: str):
    return [D('RUN_F05_EXTRACTION', 'trích yêu cầu'),
            T('search_work_items', 'kiểm tra trùng', project_id=project_id, query='báo cáo'),
            D('BUILD_PROPOSAL', 'đề xuất tạo', intent=Intent.CHAT_TO_WORK,
              proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_UNAVAILABLE'})]


def snapshot() -> dict:
    snap = load_fixture(DEFAULT_SNAPSHOT)
    snap['project_members'][DEV] = [OWNER_M, M4]            # member_3 KHÔNG là thành viên DEV trên Plane
    empty = {'results': [], 'total_count': 0, 'count': 0, 'next_page_results': False}
    for key in ('states', 'labels', 'cycles', 'project_issues'):
        snap[key][DEV] = dict(empty)
    return snap                                              # CHU: không có project_members → roster INCOMPLETE


def write_directory(path: Path, actors=ACTORS, names=NAMES) -> Path:
    path.write_text(json.dumps({'project_names': names, 'actors': actors}), encoding='utf-8')
    return path


class Env:
    def __init__(self, tmp: Path, llm: ScriptedLLM, *, plane_factory=None):
        self.tmp = tmp
        tmp.mkdir(parents=True, exist_ok=True)
        self.plane = MockPlaneWriteAdapter('read-back', snapshot=snapshot(), id_factory=lambda: str(uuid.uuid4()))
        self.read = FreshPlaneRead(plane_factory or self.plane.read_adapter)
        self.dir_path = write_directory(tmp / 'actors.json')
        self.directory = ActorDirectory(self.dir_path)
        self.data = tmp / 'ui'
        self.llm = llm
        self.backend = self.make_backend()

    def make_backend(self) -> AgentBackend:
        rt = build_runtime(data_dir=self.data, llm=self.llm, sessions=self.directory, plane=self.read)
        return AgentBackend(rt, [], directory=self.directory)

    def worker(self):
        review = RequesterTrackingReviewService(self.data / 'agent_review.sqlite3')
        trace = TraceStore(self.data / 'trace.sqlite3')
        store = ExecutorStore(self.data / 'executor.sqlite3')
        reval = F07ApprovalRevalidator(self.read, review, self.directory, trace_store=trace)
        executor = F08Executor(store=store, write_adapter=self.plane, read_adapter=self.plane.read_adapter,
                               revalidate=reval.revalidate_approved_action, now=lambda: datetime.now(timezone.utc))
        lines: list[str] = []

        def run(**kw):
            kw.setdefault('sleep', lambda _s: None)
            kw.setdefault('max_polls', 1)
            return worker.watch(review=review, plane=self.read, revalidator=reval, executor=executor,
                                project_ids=self.directory.project_ids, now=lambda: datetime.now(timezone.utc),
                                trace_store=trace, executor_store=store, log=lines.append, **kw)

        def close():
            store.close()
            trace.close()
            review.close()
        return run, close


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path, ScriptedLLM([*_propose(SBX), *_propose(DEV)], [{'title': TITLE_SBX, 'project_text': 'Sandbox'},
                                                                      {'title': TITLE_DEV}]))
    yield e
    e.backend.close()


def _ids(view):
    return [p.project_id for p in view.projects]


def _approve(b, token):
    [group] = [g for g in b.get_review_view(token).groups if g.review.status == 'PENDING']
    a = group.actions[0].action
    body = {'review_request_id': group.review.review_request_id, 'submission_id': f'sub-{uuid.uuid4().hex[:8]}',
            'decisions': [{'action_id': a.action_id, 'decision': 'APPROVE', 'revision': a.revision,
                           'reviewed_payload_hash': a.payload_hash}]}
    assert b.submit_review_decisions(token, body).status == 'ACCEPTED'
    return group, a


# --------------------------------------------------------------------------- 1–5: đăng nhập, dự án của tôi, quyền


def test_login_lists_directory_members_with_plane_full_names(env):
    view = env.backend.list_login_members()
    assert {m.member_id for m in view.members} == {OWNER_M, M1, M3, M4}      # member_2: MEMBER → không đăng nhập
    assert M2 not in {m.member_id for m in view.members}
    assert {m.scope for m in view.members} == {'PROJECT_ADMIN'}
    with pytest.raises(BackendError) as e:
        env.backend.login_member(M2)
    assert e.value.error.code == ErrorCode.NOT_FOUND
    # CHU đọc thiếu → không coi tên là đã xác minh đầy đủ
    assert view.names_verified is False


def test_1_member_in_single_project(env):
    b = env.backend
    view = b.list_my_projects(b.login_member(M1))
    assert _ids(view) == [SBX] and view.projects[0].taskmate_role == ApproverRole.OWNER
    assert view.projects[0].scope == 'PROJECT_ADMIN'
    assert view.projects[0].name == 'Sandbox' and view.projects[0].plane_role


def test_2_member_in_many_projects_with_roles(env):
    b = env.backend
    view = b.list_my_projects(b.login_member(OWNER_M))
    assert sorted(_ids(view)) == sorted([SBX, DEV])
    assert {p.taskmate_role for p in view.projects} == {ApproverRole.OWNER}
    assert view.unverified == []


def test_3_member_without_any_accessible_project(env):
    b = env.backend
    view = b.list_my_projects(b.login_member(M3))
    # member_3 có trong roster SBX trên Plane nhưng KHÔNG có vai trò TaskMate ở SBX; có vai trò ở DEV nhưng KHÔNG có
    # trong roster DEV → không thấy dự án nào (không mặc định thành viên workspace thấy mọi dự án).
    assert view.projects == [] and view.unverified == []


def test_4_access_to_unauthorized_project_is_refused_by_backend(env):
    b = env.backend
    m1 = b.login_member(M1)
    for pid in (DEV, CHU, 'not-a-project', ''):
        with pytest.raises(BackendError) as e:
            b.select_project(m1, pid)
        assert e.value.error.code == ErrorCode.FORBIDDEN
    with pytest.raises(BackendError) as e:                     # có vai trò trong danh bạ nhưng không ở roster Plane
        b.select_project(b.login_member(M3), DEV)
    assert e.value.error.code == ErrorCode.FORBIDDEN
    with pytest.raises(BackendError) as e:                     # đường đăng nhập cũ bị tắt ở workspace mode
        b.login_sandbox('ws-m1-sbx', SBX)
    assert e.value.error.code == ErrorCode.FORBIDDEN
    with pytest.raises(BackendError) as e:
        b.select_project('forged-token', SBX)
    assert e.value.error.code == ErrorCode.AUTH_FAILED


def test_5_incomplete_membership_or_project_list_fails_closed(env, tmp_path):
    b = env.backend
    m4 = b.login_member(M4)
    view = b.list_my_projects(m4)
    assert view.projects == [] and [p.project_id for p in view.unverified] == [CHU]
    with pytest.raises(BackendError) as e:
        b.select_project(m4, CHU)
    assert e.value.error.code == ErrorCode.PAGINATION_INCOMPLETE

    # Danh sách project (get_projects, list trần) KHÔNG được tin là đủ; roster vẫn xác minh từng project.
    untrusted = Env(tmp_path / 'u', ScriptedLLM([]), plane_factory=lambda: PlaneMockAdapter(
        'success', snapshot=snapshot(), trusted_full_list_tools={'get_workspace_members'}))
    try:
        v = untrusted.backend.list_my_projects(untrusted.backend.login_member(OWNER_M))
        assert v.names_complete is False and sorted(_ids(v)) == sorted([SBX, DEV])
    finally:
        untrusted.backend.close()
    # Workspace member list không đủ → roster không xác minh được → mọi project unverified (fail closed).
    partial = Env(tmp_path / 'p', ScriptedLLM([]), plane_factory=lambda: PlaneMockAdapter(
        'success', snapshot=snapshot(), trusted_full_list_tools=()))
    try:
        v = partial.backend.list_my_projects(partial.backend.login_member(OWNER_M))
        assert v.projects == [] and sorted(p.project_id for p in v.unverified) == sorted([SBX, DEV])
        with pytest.raises(BackendError):
            partial.backend.select_project(partial.backend.login_member(OWNER_M), SBX)
    finally:
        partial.backend.close()


# --------------------------------------------------------------------------- 6–8, 10: project context, chuyển dự án


def test_6_8_switch_a_to_b_and_back_preserves_state_and_project_context(env):
    b = env.backend
    m = b.login_member(OWNER_M)
    a_tok = b.select_project(m, SBX)
    assert b.whoami(a_tok).project_id == SBX and b.whoami(a_tok).actor_id == 'ws-owner-sbx'
    b.send_chat(a_tok, f'Tạo task "{TITLE_SBX}"')
    [ga] = b.get_review_view(a_tok).groups
    assert ga.actions[0].action.project_id == SBX                                  # 8: proposal đúng project

    b_tok = b.select_project(m, DEV)
    assert b_tok != a_tok and b.whoami(b_tok).project_id == DEV and b.whoami(b_tok).actor_id == 'ws-owner-dev'
    assert b.get_chat(b_tok) == [] and b.get_review_view(b_tok).groups == []       # không thấy dữ liệu của A
    b.send_chat(b_tok, f'Tạo task "{TITLE_DEV}"')
    [gb] = b.get_review_view(b_tok).groups
    assert gb.actions[0].action.project_id == DEV and env.llm.contexts              # 8: proposal đúng project B

    again = b.select_project(m, SBX)                                               # 6: quay lại A
    assert again == a_tok
    assert [x['role'] for x in b.get_chat(again)] == ['USER', 'ASSISTANT']
    assert b.session_proposal_ids(again) == [ga.actions[0].action.action_id]
    [ga2] = b.get_review_view(again).groups
    assert ga2.actions[0].action == ga.actions[0].action                           # 10: project/revision/hash giữ
    assert b.select_project(m, DEV) == b_tok


def test_7_two_concurrent_sessions_on_different_projects_are_isolated(env):
    b = env.backend
    s1, s2 = b.login_member(OWNER_M), b.login_member(OWNER_M)
    tokens: dict[str, str] = {}

    def pick(name, member_token, pid):
        tokens[name] = b.select_project(member_token, pid)
    threads = [threading.Thread(target=pick, args=('a', s1, SBX)), threading.Thread(target=pick, args=('b', s2, DEV))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert b.whoami(tokens['a']).project_id == SBX and b.whoami(tokens['b']).project_id == DEV
    b.send_chat(tokens['a'], f'Tạo task "{TITLE_SBX}"')
    [ga] = b.get_review_view(tokens['a']).groups
    assert b.get_review_view(tokens['b']).groups == []
    trace_a = ga.actions[0].trace_id
    with pytest.raises(BackendError):
        b.get_trace_view(tokens['b'], trace_a)                                     # trace của A không lộ sang B
    assert b.list_traces(tokens['b']) == []
    body = {'review_request_id': ga.review.review_request_id, 'submission_id': 'x',
            'decisions': [{'action_id': ga.actions[0].action.action_id, 'decision': 'APPROVE', 'revision': 1,
                           'reviewed_payload_hash': ga.actions[0].action.payload_hash}]}
    with pytest.raises(BackendError) as e:                                         # B không duyệt được review của A
        b.submit_review_decisions(tokens['b'], body)
    assert e.value.error.code == ErrorCode.NOT_FOUND
    b.logout_member(s2)                                                            # đăng xuất B không ảnh hưởng A
    with pytest.raises(BackendError):
        b.whoami(tokens['b'])
    assert b.whoami(tokens['a']).project_id == SBX


def test_10_edit_keeps_project_revision_hash_and_is_not_approval(env):
    b = env.backend
    m = b.login_member(OWNER_M)
    tok = b.select_project(m, SBX)
    b.send_chat(tok, f'Tạo task "{TITLE_SBX}"')
    [group] = b.get_review_view(tok).groups
    original = group.actions[0].action
    edited = original.payload.model_copy(update={'assignee_ids': [M1]}).model_dump(mode='json')
    body = {'review_request_id': group.review.review_request_id, 'submission_id': 'edit-1',
            'decisions': [{'action_id': original.action_id, 'decision': ReviewDecision.EDIT.value,
                           'revision': original.revision, 'reviewed_payload_hash': original.payload_hash,
                           'edited_payload': edited}]}
    assert b.submit_review_decisions(tok, body).status == 'ACCEPTED'
    b.select_project(m, DEV)
    tok = b.select_project(m, SBX)
    [av] = b.get_review_view(tok).groups[0].actions
    assert (av.action.project_id, av.action.revision) == (SBX, 2) and av.action.status == ActionStatus.PENDING_REVIEW
    assert av.action.payload_hash != original.payload_hash and av.action.hash_is_valid()
    run, close = env.worker()
    try:
        assert run() == [] and env.plane.requests == []                             # EDIT không phải APPROVE
    finally:
        close()


# --------------------------------------------------------------------------- 9: F03 trong phạm vi project


def test_9_f03_store_uses_only_members_and_evidence_of_the_requested_project(env):
    from f03.plane_source import load_store_from_plane
    now = datetime.now(timezone.utc)
    dev = load_store_from_plane(env.read, DEV, now=now, timeout_s=10)
    sbx = load_store_from_plane(env.read, SBX, now=now, timeout_s=10)
    assert set(dev.members) <= {OWNER_M, M4} and M1 not in dev.members and M3 not in dev.members
    assert dev.work_items == {} and sbx.work_items                                 # không mượn evidence của SBX
    assert all(w.get('project_id') == SBX for w in sbx.work_items.values())
    chu = load_store_from_plane(env.read, CHU, now=now, timeout_s=10)
    assert chu.data_complete is False and not chu.members                          # roster thiếu: không đoán ứng viên


# --------------------------------------------------------------------------- 11–13: F08 theo project của approval


def test_11_12_approval_of_a_is_executed_in_a_after_switch_and_logout_without_duplicates(env):
    b = env.backend
    m = b.login_member(OWNER_M)
    a_tok = b.select_project(m, SBX)
    b.send_chat(a_tok, f'Tạo task "{TITLE_SBX}"')
    _, action = _approve(b, a_tok)
    b.select_project(m, DEV)                                                       # người dùng sang B…
    b.logout_member(m)                                                             # …rồi đăng xuất
    run, close = env.worker()
    try:
        [res] = run(max_polls=3)
        assert res.status == ActionStatus.SUCCESS and res.action_id == action.action_id
        assert [(r['step'], r['project_id']) for r in env.plane.requests] == [('CREATE', SBX)]   # đúng project A
        assert res.execution.readback.confirmed is True
        written = env.plane.read_adapter().get_work_item(project_id=SBX, work_item_id=res.execution.plane_work_item_id,
                                                         timeout_s=5)
        assert written.status == 'SUCCESS' and written.data.project_id == SBX and written.data.title == TITLE_SBX
        assert run(max_polls=2) == [] and len(env.plane.requests) == 1                          # không ghi trùng
    finally:
        close()


def test_worker_follows_directory_changes_and_skips_projects_without_role(env):
    b = env.backend
    m = b.login_member(OWNER_M)
    tok = b.select_project(m, SBX)
    b.send_chat(tok, f'Tạo task "{TITLE_SBX}"')
    _approve(b, tok)
    # Gỡ SBX khỏi danh bạ trước khi worker chạy → không còn trong phạm vi, không ghi (fail closed).
    write_directory(env.dir_path, [a for a in ACTORS if a['project_id'] != SBX])
    run, close = env.worker()
    try:
        assert SBX not in env.directory.project_ids()
        assert run(max_polls=2) == [] and env.plane.requests == []
        write_directory(env.dir_path)                                              # khôi phục → worker xử lý
        assert [r.status for r in run(max_polls=1)] == [ActionStatus.SUCCESS]
    finally:
        close()


def test_13_restart_keeps_reviews_and_recovery(env):
    b = env.backend
    tok = b.select_project(b.login_member(OWNER_M), SBX)
    b.send_chat(tok, f'Tạo task "{TITLE_SBX}"')
    _, action = _approve(b, tok)
    b.close()
    env.backend = env.make_backend()                                               # restart UI/backend
    nb = env.backend
    tok = nb.select_project(nb.login_member(OWNER_M), SBX)
    run, close = env.worker()                                                      # worker khởi động lại cùng mốc
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
        assert [r.status for r in run(approved_from=cutoff)] == [ActionStatus.SUCCESS]
        assert run(approved_from=cutoff) == []
    finally:
        close()
    assert nb.get_result_view(tok).find(action.action_id).action.status == ActionStatus.SUCCESS
    assert [r['step'] for r in env.plane.requests] == ['CREATE']


# --------------------------------------------------------------------------- danh bạ / phạm vi động


def test_directory_reload_adds_new_project_without_restart_and_fails_closed_on_bad_file(env, tmp_path):
    b = env.backend
    m4 = b.login_member(M4)
    assert _ids(b.list_my_projects(m4)) == []
    write_directory(env.dir_path, [*ACTORS, dict(actor_id='ws-m4-dev', display_name='Member 4', project_id=DEV,
                                                 plane_member_id=M4, taskmate_role='MEMBER')])
    assert _ids(b.list_my_projects(m4)) == []                                      # MEMBER: không cấp quyền
    write_directory(env.dir_path, [*ACTORS, dict(actor_id='ws-m4-dev', display_name='Member 4', project_id=DEV,
                                                 plane_member_id=M4, taskmate_role='OWNER')])
    assert _ids(b.list_my_projects(m4)) == [DEV]                                   # làm mới → thấy dự án mới
    assert b.whoami(b.select_project(m4, DEV)).taskmate_role == ApproverRole.OWNER
    env.dir_path.write_text('{not json', encoding='utf-8')
    assert env.directory.project_ids() == frozenset() and env.directory.error
    assert env.directory.taskmate_role(session_user_id='ws-owner-sbx', project_id=SBX) is None
    with pytest.raises(BackendError):
        b.select_project(m4, DEV)
    dup = [*ACTORS, dict(ACTORS[0], actor_id='ws-owner-sbx-2', taskmate_role='MEMBER')]   # member trùng project
    write_directory(env.dir_path, dup)
    assert env.directory.actors() == [] and env.directory.error


def test_plane_adapter_dynamic_scope_is_read_per_call_and_fails_closed():
    scope = {'ids': {SBX}}
    with PlaneMockAdapter('success', snapshot=snapshot(), allowed_project_ids=lambda: scope['ids']) as a:
        assert a.list_states(project_id=SBX, timeout_s=5).status == 'SUCCESS'
        assert a.list_states(project_id=DEV, timeout_s=5).error_code == ErrorCode.SCOPE_VIOLATION
        scope['ids'] = {SBX, DEV}
        assert a.list_states(project_id=DEV, timeout_s=5).status == 'SUCCESS'
        scope['ids'] = set()
        assert a.list_states(project_id=SBX, timeout_s=5).error_code == ErrorCode.SCOPE_VIOLATION

        def broken():
            raise OSError('directory unreadable')
        scope_fn = broken
        a._allowed_source = scope_fn
        assert a.list_states(project_id=SBX, timeout_s=5).error_code == ErrorCode.SCOPE_VIOLATION
    with pytest.raises(ValueError):
        PlaneMCPReadAdapter(object(), allowed_project_ids=[])                      # danh sách cố định rỗng: vẫn cấm


# --------------------------------------------------------------------------- 14: launcher / CLI


def test_14_launcher_workspace_and_legacy_modes(monkeypatch, tmp_path):
    from unittest.mock import patch
    from runtime import launch
    monkeypatch.chdir(tmp_path)
    actors = write_directory(tmp_path / 'actors.json')
    (tmp_path / '.env').write_text('PLANE_API_HOST_URL=https://api.plane.so\nPLANE_API_TOKEN=read-test\n'
                                  'PLANE_WORKSPACE_SLUG=test\nLLM_API_KEY=llm-test\n')
    (tmp_path / '.env.executor').write_text('PLANE_WRITE_TOKEN=write-test')
    monkeypatch.setattr(launch.shutil, 'which', lambda name: name)
    with patch.dict(launch.os.environ, {}, clear=True):
        # Workspace + vai trò Plane (mặc định, Phase 1B): không cần project, không cần danh bạ.
        assert launch.prepare_config(None, None, 8501) == 'write-test'
        assert launch.os.environ['TASKMATE_ROLE_SOURCE'] == 'plane'
        assert 'TASKMATE_UI_ACTORS_FILE' not in launch.os.environ
        # Workspace + danh bạ (tương thích 1A).
        assert launch.prepare_config(None, actors, 8501, role_source='directory') == 'write-test'
        assert launch.os.environ['TASKMATE_ROLE_SOURCE'] == 'directory'
        assert launch.prepare_config(SBX, actors, 8501) == 'write-test'            # chế độ cũ vẫn chạy
        assert 'TASKMATE_ROLE_SOURCE' not in launch.os.environ
        with pytest.raises(RuntimeError, match='danh bạ thiếu actor'):
            launch.prepare_config('00000000-0000-4000-8000-000000000000', actors, 8501)
        with pytest.raises(RuntimeError, match='actors-file'):
            launch.prepare_config(SBX, None, 8501)                                 # chế độ cũ vẫn cần danh bạ
        bad = tmp_path / 'bad.json'
        bad.write_text('{}')
        with pytest.raises(RuntimeError, match='danh bạ'):
            launch.prepare_config(None, bad, 8501, role_source='directory')
        with pytest.raises(RuntimeError, match='role-source'):
            launch.prepare_config(None, None, 8501, role_source='workspace-admin')
    assert launch.child_scope_args(None) == ['--workspace']
    assert launch.child_scope_args(SBX) == ['--project-id', SBX]


def test_14_worker_cli_requires_exactly_one_scope(tmp_path, monkeypatch):
    (tmp_path / 'agent_review.sqlite3').touch()
    base = ['--data-dir', str(tmp_path), '--approved-from', '2026-11-26T00:00:00+00:00', '--live-write']
    with pytest.raises(SystemExit):
        worker.main(base)                                                          # thiếu phạm vi
    with pytest.raises(SystemExit):
        worker.main(['--workspace', '--project-id', SBX, *base])                   # cả hai
    monkeypatch.setenv('TASKMATE_PROCESS_ROLE', 'executor')
    monkeypatch.delenv('TASKMATE_UI_ACTORS_FILE', raising=False)
    monkeypatch.setattr('shared.config.load_dotenv', lambda *a, **k: None)
    monkeypatch.setenv('TASKMATE_ROLE_SOURCE', 'directory')
    with pytest.raises(SystemExit):
        worker.main(['--workspace', *base])                                        # nguồn danh bạ cần danh bạ phiên
    monkeypatch.setenv('TASKMATE_ROLE_SOURCE', 'guess')
    with pytest.raises(SystemExit):
        worker.main(['--workspace', *base])                                        # nguồn vai trò lạ: từ chối


def test_watch_requires_exactly_one_scope_argument(env):
    with pytest.raises(ValueError):
        worker.watch(review=None, plane=None, revalidator=None, executor=None, now=lambda: None, max_polls=1)
    with pytest.raises(ValueError):
        worker.watch(review=None, plane=None, revalidator=None, executor=None, now=lambda: None, max_polls=1,
                     project_id=SBX, project_ids=lambda: [SBX])


def test_find_candidates_never_crosses_projects(env):
    b = env.backend
    tok = b.select_project(b.login_member(OWNER_M), SBX)
    b.send_chat(tok, f'Tạo task "{TITLE_SBX}"')
    _approve(b, tok)
    review = RequesterTrackingReviewService(env.data / 'agent_review.sqlite3')
    try:
        now = datetime.now(timezone.utc)
        assert len(core.find_candidates(review, SBX, now=now)) == 1
        assert core.find_candidates(review, DEV, now=now) == []
    finally:
        review.close()


# --------------------------------------------------------------------------- UI (Streamlit AppTest, offline)

st_testing = pytest.importorskip('streamlit.testing.v1')
APP = str(Path(__file__).resolve().parents[1] / 'ui' / 'app.py')


@pytest.fixture
def ws_ui(env, monkeypatch):
    from ui.views import common
    monkeypatch.setenv(common.BACKEND_ENV, 'agent')
    monkeypatch.setattr(AgentBackend, 'from_env', classmethod(lambda cls: env.backend))
    common.get_backend.clear()
    yield env
    common.get_backend.clear()


def _click(at, label):
    next(b for b in at.button if b.label == label).click()
    return at.run()


def _selector(at):
    return next(s for s in at.sidebar.selectbox if s.label == 'Dự án')


def test_ui_member_login_lands_on_all_projects_dashboard_then_switch_and_return(ws_ui):
    """Luồng redesign: đăng nhập member → Dashboard 'Tất cả dự án' (không token dự án) → chọn dự án ở sidebar
    (select_project) → 'Tất cả dự án' → quay lại dự án cũ dùng lại ĐÚNG phiên cũ (giữ hội thoại)."""
    from ui.views import common
    b = ws_ui.backend
    at = st_testing.AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception
    assert not any(s.label == 'Project' for s in at.selectbox)                     # chỉ chọn member
    picker = next(s for s in at.selectbox if s.label == 'Thành viên')
    # Nhãn 'Họ tên (Project Admin)' (danh bạ phiên: OWNER nội bộ = Project Admin); giá trị chọn vẫn là member_id.
    assert picker.options and all(o.endswith(' (Project Admin)') for o in picker.options)
    assert not any('Member 2' in o for o in picker.options)                        # MEMBER không được đăng nhập
    picker.set_value(OWNER_M).run()
    _click(at, 'Đăng nhập')
    assert not at.exception and at.session_state[common.MEMBER_TOKEN_KEY]
    assert common.TOKEN_KEY not in at.session_state                                # phạm vi 'Tất cả dự án'
    assert [t.value for t in at.title] == ['Dashboard']
    assert _selector(at).value == '' and len(_selector(at).options) == 3          # Tất cả + SBX + DEV
    assert not any(x.label == 'Đổi dự án' for x in [*at.button, *at.sidebar.button])
    _selector(at).set_value(SBX).run()
    assert not at.exception
    sbx_token = at.session_state[common.TOKEN_KEY]
    assert b.whoami(sbx_token).project_id == SBX
    b.send_chat(sbx_token, 'Tạo task "Viết báo cáo kiểm thử UI"')
    _selector(at).set_value(DEV).run()
    dev_token = at.session_state[common.TOKEN_KEY]
    assert b.whoami(dev_token).project_id == DEV and dev_token != sbx_token
    _selector(at).set_value('').run()                                             # về 'Tất cả dự án'
    assert not at.exception and common.TOKEN_KEY not in at.session_state
    assert b.whoami(sbx_token).project_id == SBX                                  # phiên server vẫn còn
    _selector(at).set_value(SBX).run()
    assert at.session_state[common.TOKEN_KEY] == sbx_token                        # dùng lại đúng phiên cũ
    assert [m['role'] for m in b.get_chat(sbx_token)] == ['USER', 'ASSISTANT']
    next(x for x in at.sidebar.button if x.label == 'Đăng xuất').click().run()
    assert not at.exception and common.MEMBER_TOKEN_KEY not in at.session_state
    with pytest.raises(BackendError):
        b.whoami(sbx_token)


def test_ui_member_without_projects_sees_clear_message(ws_ui):
    at = st_testing.AppTest.from_file(APP, default_timeout=30).run()
    next(s for s in at.selectbox if s.label == 'Thành viên').set_value(M3).run()
    _click(at, 'Đăng nhập')
    assert not at.exception
    assert len(_selector(at).options) == 1                                        # chỉ 'Tất cả dự án'
    assert any('Chưa có dự án nào' in m.value for m in at.markdown)


def test_ui_work_page_in_all_scope_asks_to_choose_project(ws_ui):
    from ui.views import common

    def page():
        from ui.views import chat
        chat.render()
    b = ws_ui.backend
    view = st_testing.AppTest.from_function(page, default_timeout=30)
    view.session_state[common.MEMBER_TOKEN_KEY] = b.login_member(OWNER_M)
    view.run()
    assert not view.exception
    assert [t.value for t in view.title] == ['Chọn dự án']                        # không tự chọn ngầm dự án
    assert common.TOKEN_KEY not in view.session_state
