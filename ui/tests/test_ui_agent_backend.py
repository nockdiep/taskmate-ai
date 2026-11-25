"""UI ↔ Agent runtime THẬT qua ui.agent_backend.AgentBackend.

REAL: AgentRunner LangGraph, F07 validate_proposal, F06 SQLiteReviewService, observability TraceStore, runtime/.
MOCK: LLM (ScriptedLLM — không có LLM_API_KEY), Plane READ (PlaneMockAdapter, snapshot tổng hợp; Gate PENDING).
NOT WIRED trong process UI: F08 (G07) → approval dừng ở APPROVED, không ghi Plane.
"""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from runtime import StaticSessionDirectory, build_runtime
from plane.mock_adapter import DEFAULT_SNAPSHOT, PlaneMockAdapter, load_fixture
from shared.models import ActionStatus, ErrorCode, Intent
from tests.agent_doubles import D, FakeClock, ScriptedLLM, T
from ui.agent_backend import DEFAULT_ACTORS, AgentActor, AgentBackend, UnavailableLLM
from ui.demo_backend import BackendError

P = DEFAULT_ACTORS[0].project_id
OWNER, MEMBER = DEFAULT_ACTORS[0].actor_id, DEFAULT_ACTORS[1].actor_id
TITLE = 'Viết báo cáo kiểm thử UI'
PROPOSE = D('BUILD_PROPOSAL', 'đề xuất tạo', intent=Intent.CHAT_TO_WORK,
            proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_UNAVAILABLE'})
F05_ROUTE = [D('RUN_F05_EXTRACTION', 'trích yêu cầu'),
             T('search_work_items', 'kiểm tra trùng', project_id=P, query='báo cáo'), PROPOSE]
F05 = {'title': TITLE, 'project_text': 'Sandbox'}
OTHER_PROJECT = '8e609f62-a4ab-4945-b48b-02440cfa0145'
ACTORS = [*DEFAULT_ACTORS, AgentActor('dev-owner', 'Dev owner', OTHER_PROJECT, 'bf4d48e5-667b-4bd1-89c5-c90b3f79f6b3',
                                      DEFAULT_ACTORS[0].taskmate_role),
          AgentActor('sbx-member-2', 'member_2', P, 'fd14a82b-8b78-491b-a8f3-2b90666b4a40',
                     DEFAULT_ACTORS[1].taskmate_role)]


def make_backend(tmp_path: Path, llm) -> AgentBackend:
    sessions = StaticSessionDirectory({(a.actor_id, a.project_id): a.taskmate_role for a in ACTORS})
    return AgentBackend(build_runtime(data_dir=tmp_path / 'rt', llm=llm, sessions=sessions), ACTORS,
                        project_names={P: 'Sandbox (Plane MOCK)'}, llm_configured=not isinstance(llm, UnavailableLLM))


@pytest.fixture
def backend(tmp_path):
    made = []

    def _make(llm):
        b = make_backend(tmp_path / f'b{len(made)}', llm)
        made.append(b)
        return b
    yield _make
    for b in made:
        b.close()


def _propose(b, actor=OWNER):
    tok = b.login_sandbox(actor, P)
    reply = b.send_chat(tok, f'Tạo task "{TITLE}"')
    return tok, reply


def _body(group, decision='APPROVE', **extra):
    a = group.actions[0].action
    return {'review_request_id': group.review.review_request_id, 'submission_id': 'sub-ui-1', **extra,
            'decisions': [{'action_id': a.action_id, 'decision': decision, 'revision': a.revision,
                           'reviewed_payload_hash': a.payload_hash}]}


def test_from_env_rejects_unknown_plane_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(AgentBackend, '_runtime_hook', None)
    monkeypatch.setenv('TASKMATE_PLANE_MODE', 'real')
    monkeypatch.setenv('USE_MOCK_PLANE', 'true')
    monkeypatch.setenv('TASKMATE_UI_DATA_DIR', str(tmp_path / 'runtime'))
    monkeypatch.delenv('LLM_API_KEY', raising=False)

    with pytest.raises(ValueError, match='TASKMATE_PLANE_MODE'):
        AgentBackend.from_env()


def test_live_from_env_requires_actor_mapping_before_connect(tmp_path, monkeypatch):
    monkeypatch.setattr(AgentBackend, '_runtime_hook', None)
    monkeypatch.setenv('TASKMATE_PLANE_MODE', 'live')
    monkeypatch.setenv('USE_MOCK_PLANE', 'false')
    monkeypatch.setenv('TASKMATE_PLANE_PROJECT_IDS', OTHER_PROJECT)
    monkeypatch.delenv('TASKMATE_UI_ACTORS_FILE', raising=False)
    monkeypatch.setenv('TASKMATE_UI_DATA_DIR', str(tmp_path / 'runtime'))
    monkeypatch.delenv('LLM_API_KEY', raising=False)

    with pytest.raises(ValueError, match='TASKMATE_UI_ACTORS_FILE'):
        AgentBackend.from_env()


def test_live_from_env_rejects_actor_outside_project_allowlist(tmp_path, monkeypatch):
    actor_file = tmp_path / 'actors.json'
    actor_file.write_text(
        '{"actors":[{"actor_id":"actor","display_name":"Actor","project_id":"%s",'
        '"plane_member_id":"member","taskmate_role":"OWNER"}]}' % P,
        encoding='utf-8',
    )
    monkeypatch.setattr(AgentBackend, '_runtime_hook', None)
    monkeypatch.setenv('TASKMATE_PLANE_MODE', 'live')
    monkeypatch.setenv('USE_MOCK_PLANE', 'false')
    monkeypatch.setenv('TASKMATE_PLANE_PROJECT_IDS', OTHER_PROJECT)
    monkeypatch.setenv('TASKMATE_UI_ACTORS_FILE', str(actor_file))
    monkeypatch.setenv('TASKMATE_UI_DATA_DIR', str(tmp_path / 'runtime'))
    monkeypatch.delenv('LLM_API_KEY', raising=False)

    with pytest.raises(ValueError, match='ngoài TASKMATE_PLANE_PROJECT_IDS'):
        AgentBackend.from_env()


def test_login_uses_server_side_directory_and_plane_role(backend):
    b = backend(ScriptedLLM([]))
    assert {o.project.project_id for o in b.list_login_options()} == {P, OTHER_PROJECT}
    tok = b.login_sandbox(OWNER, P)
    me = b.whoami(tok)
    assert (me.actor_id, me.project_id, me.plane_role) == (OWNER, P, 'workspace:owner')
    with pytest.raises(BackendError):
        b.login_sandbox(OWNER, OTHER_PROJECT)                         # không có trong danh bạ project đó
    b.logout(tok)
    with pytest.raises(BackendError) as e:
        b.whoami(tok)
    assert e.value.error.code == ErrorCode.AUTH_FAILED


def test_actor_can_switch_between_explicitly_mapped_projects(tmp_path):
    actor_id = 'multi-project-owner'
    actors = [
        AgentActor(actor_id, 'Owner', P, DEFAULT_ACTORS[0].plane_member_id, DEFAULT_ACTORS[0].taskmate_role),
        AgentActor(actor_id, 'Owner', OTHER_PROJECT, DEFAULT_ACTORS[0].plane_member_id,
                   DEFAULT_ACTORS[0].taskmate_role),
    ]
    sessions = StaticSessionDirectory({(a.actor_id, a.project_id): a.taskmate_role for a in actors})
    backend = AgentBackend(build_runtime(data_dir=tmp_path / 'runtime', llm=ScriptedLLM([]), sessions=sessions),
                           actors, project_names={P: 'Sandbox', OTHER_PROJECT: 'Development'})
    try:
        token = backend.login_sandbox(actor_id, P)
        assert {project.project_id for project in backend.list_accessible_projects(token)} == {P, OTHER_PROJECT}

        switched = backend.switch_project(token, OTHER_PROJECT)
        actor = backend.whoami(switched)
        assert (actor.actor_id, actor.project_id, actor.project_name) == (actor_id, OTHER_PROJECT, 'Development')
        with pytest.raises(BackendError):
            backend.whoami(token)
    finally:
        backend.close()


def _live_backend(tmp_path, plane, actors):
    sessions = StaticSessionDirectory({(a.actor_id, a.project_id): a.taskmate_role for a in actors})
    return AgentBackend(build_runtime(data_dir=tmp_path, llm=ScriptedLLM([]), sessions=sessions, plane=plane),
                        actors, project_names={P: 'Plane Sandbox'}, plane_live=True)


def test_live_login_intersects_allowlist_with_fresh_plane_roster_and_uses_full_name(tmp_path):
    snapshot = load_fixture(DEFAULT_SNAPSHOT)
    owner_row = next(m for m in snapshot['workspace_members'] if m['id'] == DEFAULT_ACTORS[0].plane_member_id)
    owner_row.update({'display_name': 'member_5', 'first_name': 'Nguyễn Ngọc', 'last_name': 'Diệp'})
    plane = PlaneMockAdapter('success', snapshot=snapshot)
    unauthorized = AgentActor('configured-but-absent', 'Old name', P, '00000000-0000-4000-8000-000000000099',
                              DEFAULT_ACTORS[0].taskmate_role)
    b = _live_backend(tmp_path, plane, [DEFAULT_ACTORS[0], unauthorized])
    try:
        [option] = b.list_login_options()
        assert option.actors == [(DEFAULT_ACTORS[0].actor_id, 'Nguyễn Ngọc Diệp',
                                  DEFAULT_ACTORS[0].taskmate_role)]
        token = b.login_sandbox(DEFAULT_ACTORS[0].actor_id, P)
        actor = b.whoami(token)
        assert actor.display_name == 'Nguyễn Ngọc Diệp'
        assert actor.plane_member_id == DEFAULT_ACTORS[0].plane_member_id
        assert actor.taskmate_role == DEFAULT_ACTORS[0].taskmate_role  # never inferred from Plane role
    finally:
        b.close()


def test_live_login_fails_closed_for_incomplete_roster(tmp_path):
    plane = PlaneMockAdapter('timeout')
    b = _live_backend(tmp_path, plane, [DEFAULT_ACTORS[0]])
    try:
        with pytest.raises(BackendError) as exc:
            b.list_login_options()
        assert exc.value.error.code == ErrorCode.PAGINATION_INCOMPLETE
    finally:
        b.close()


def test_live_login_rechecks_membership_after_option_was_rendered(tmp_path):
    snapshot = load_fixture(DEFAULT_SNAPSHOT)
    plane = PlaneMockAdapter('success', snapshot=snapshot)
    b = _live_backend(tmp_path, plane, [DEFAULT_ACTORS[0]])
    try:
        assert b.list_login_options()[0].actors
        # Replace the live source between render and submit: the second read must not trust the stale option.
        removed = load_fixture(DEFAULT_SNAPSHOT)
        removed['project_members'][P] = [mid for mid in removed['project_members'][P]
                                         if mid != DEFAULT_ACTORS[0].plane_member_id]
        b.runtime.plane = PlaneMockAdapter('success', snapshot=removed)
        with pytest.raises(BackendError) as exc:
            b.login_sandbox(DEFAULT_ACTORS[0].actor_id, P)
        assert exc.value.error.code == ErrorCode.FORBIDDEN
    finally:
        b.close()


def test_chat_runs_real_agent_and_f07_then_pending_review(backend):
    b = backend(ScriptedLLM(list(F05_ROUTE), [F05]))
    tok, reply = _propose(b)
    assert reply.startswith('[Agent]') and 'chờ phê duyệt' in reply
    rv = b.get_review_view(tok)
    [g] = rv.groups
    av = g.actions[0]
    assert g.review.status == 'PENDING' and av.action.status == ActionStatus.PENDING_REVIEW
    assert av.validation is not None and av.validation.passed           # F07 production đã chạy
    assert av.can_decide and g.decidable_ids == [av.action.action_id]
    assert b.session_proposal_ids(tok) == [av.action.action_id]
    assert b.get_chat(tok)[-1]['role'] == 'ASSISTANT'


def test_workspace_sessions_keep_transcripts_and_proposals_separate(backend):
    b = backend(ScriptedLLM(list(F05_ROUTE), [F05]))
    tok, _ = _propose(b)
    [original] = b.list_workspace_sessions(tok)
    original_chat = b.get_chat(tok)
    assert original.is_active is True and original_chat

    new_id = b.create_workspace_session(tok)
    assert b.get_chat(tok) == []
    assert b.session_proposal_views(tok) == []
    assert len(b.list_workspace_sessions(tok)) == 2

    b.select_workspace_session(tok, original.session_id)
    assert b.get_chat(tok) == original_chat
    assert len(b.session_proposal_views(tok)) == 1
    with pytest.raises(BackendError):
        b.select_workspace_session(tok, 'not-this-session')
    assert new_id != original.session_id


def test_owner_approval_stays_approved_until_f08_worker_runs(backend):
    b = backend(ScriptedLLM(list(F05_ROUTE), [F05]))
    tok, _ = _propose(b)
    g = b.get_review_view(tok).groups[0]
    resp = b.submit_review_decisions(tok, _body(g))
    assert (resp.status, resp.resume_status) == ('ACCEPTED', 'RESUMED')
    res = b.get_result_view(tok)
    av = res.find(g.actions[0].action.action_id)
    assert av.action.status == ActionStatus.APPROVED and av.execution is None
    assert 'F08 worker chưa chạy' in (av.note or '') and res.plane_writes == []
    assert av.approvals and av.approvals[0].decision.value == 'APPROVE'
    assert b.get_review_view(tok).groups[0].review.status == 'COMPLETED'
    again = b.submit_review_decisions(tok, _body(g))
    assert again.status == 'ALREADY_PROCESSED'                            # idempotency D25 của F06 thật


def test_reject_and_forged_actor_id(backend):
    b = backend(ScriptedLLM(list(F05_ROUTE), [F05]))
    tok, _ = _propose(b)
    g = b.get_review_view(tok).groups[0]
    with pytest.raises(BackendError) as e:
        b.submit_review_decisions(tok, _body(g, actor_id='sbx-member'))     # client chèn danh tính
    assert e.value.error.code == ErrorCode.VALIDATION_FAILED
    resp = b.submit_review_decisions(tok, _body(g, 'REJECT'))
    assert resp.status == 'ACCEPTED'
    assert b.get_result_view(tok).actions[0].action.status == ActionStatus.REJECTED


def test_member_cannot_approve_another_members_proposal(backend):
    b = backend(ScriptedLLM(list(F05_ROUTE), [F05]))
    owner_token, _ = _propose(b, actor=MEMBER)
    group = b.get_review_view(owner_token).groups[0]
    other = b.login_sandbox('sbx-member-2', P)
    with pytest.raises(BackendError) as exc:
        b.submit_review_decisions(other, _body(group))
    assert exc.value.error.code == ErrorCode.FORBIDDEN
    assert b.get_result_view(owner_token).find(group.actions[0].action.action_id).action.status == \
        ActionStatus.PENDING_REVIEW


def test_llm_unavailable_is_reported_not_faked(backend):
    b = backend(UnavailableLLM())
    tok, reply = _propose(b)
    assert 'LLM_UNAVAILABLE' in reply
    assert b.get_review_view(tok).groups == [] and b.session_proposal_ids(tok) == []
    assert 'NOT CONFIGURED' in b.wiring_info()['llm']


MEETING = ('Biên bản họp Sandbox\n'
           '1. Chốt: viết tài liệu triển khai staging.\n'
           '2. Đã thống nhất: bổ sung kiểm thử hồi quy cho giỏ hàng.\n'
           '3. Có thể chuyển sang GraphQL?\n')
F02_LLM = {'items': [
    {'category': 'ACTION', 'title': 'Viết tài liệu triển khai staging',
     'quote': 'Chốt: viết tài liệu triển khai staging.', 'is_finalized': True},
    {'category': 'DECISION', 'title': 'Kiểm thử hồi quy giỏ hàng',
     'quote': 'Đã thống nhất: bổ sung kiểm thử hồi quy cho giỏ hàng.', 'is_finalized': True},
    {'category': 'PROPOSAL', 'title': 'Chuyển GraphQL', 'quote': 'Có thể chuyển sang GraphQL?', 'is_finalized': False},
]}
F02_ROUTE = [D('RUN_F02_EXTRACTION', 'trích biên bản', intent=Intent.MEETING_TO_WORK),
             T('search_work_items', 'kiểm tra trùng toàn project', project_id=P),
             D('BUILD_PROPOSAL', 'đề xuất lô từ biên bản', intent=Intent.MEETING_TO_WORK, proposal={})]


def test_f02_meeting_from_ui_runs_real_f07_and_per_action_review(backend):
    b = backend(ScriptedLLM(list(F02_ROUTE), f02=[F02_LLM]))
    tok = b.login_sandbox(OWNER, P)
    reply = b.submit_meeting(tok, MEETING)
    assert reply.startswith('[Agent] Đã lập 2 đề xuất') and 'Chưa có thay đổi nào trên Plane' in reply
    [g] = b.get_review_view(tok).groups
    assert len(g.actions) == 2 and all(av.validation.passed and av.can_decide for av in g.actions)
    assert all(ev.kind == 'MEETING_SPAN' for av in g.actions for ev in av.action.evidence_refs)
    keep, drop = g.actions
    body = {'review_request_id': g.review.review_request_id, 'submission_id': 'sub-f02', 'decisions': [
        {'action_id': keep.action.action_id, 'decision': 'APPROVE', 'revision': keep.action.revision,
         'reviewed_payload_hash': keep.action.payload_hash},
        {'action_id': drop.action.action_id, 'decision': 'REJECT', 'revision': drop.action.revision,
         'reviewed_payload_hash': drop.action.payload_hash}]}
    assert b.submit_review_decisions(tok, body).status == 'ACCEPTED'
    res = b.get_result_view(tok)
    assert res.find(keep.action.action_id).action.status == ActionStatus.APPROVED   # F08 NOT WIRED (G07)
    assert res.find(drop.action.action_id).action.status == ActionStatus.REJECTED
    assert res.plane_writes == [] and res.find(keep.action.action_id).execution is None
    assert sorted(b.session_proposal_ids(tok)) == sorted([keep.action.action_id, drop.action.action_id])


def test_f01_goal_via_chat_runs_real_f07_f06_and_keeps_existing_items(backend):
    """F01 qua đường chat của UI → AgentRunner thật → F07 production (mục CREATE) → F06 chờ duyệt; KEEP chỉ trong kết quả."""
    from plane.mock_adapter import PlaneMockAdapter
    from runtime import FreshPlaneRead
    items = FreshPlaneRead(lambda: PlaneMockAdapter('success')).search_work_items(
        project_id=P, query=None, page_cursor=None, timeout_s=10).data.items
    existing = items[0]
    f01 = D('BUILD_PROPOSAL', 'đối chiếu mục tiêu', intent=Intent.GOAL_TO_WORK, proposal={'f01_items': [
        {'goal_part': 'Phần đã có', 'coverage': 'KEEP', 'work_item_refs': [existing.work_item_id],
         'rationale': 'Work Item hiện có đã đáp ứng'},
        {'goal_part': 'Giám sát lỗi production', 'coverage': 'CREATE', 'rationale': 'chưa có Work Item nào',
         'title': 'Thiết lập giám sát lỗi production', 'description': 'Cảnh báo lỗi 5xx cho môi trường production'}]})
    b = backend(ScriptedLLM([_read('search_work_items', project_id=P), f01]))
    tok = b.login_sandbox(OWNER, P)
    reply = b.send_chat(tok, 'Mục tiêu: hệ thống có giám sát lỗi production và giữ các việc đang có')
    assert reply.startswith('[Agent] Đã lập 1 đề xuất') and 'Chưa có thay đổi nào trên Plane' in reply
    [g] = b.get_review_view(tok).groups
    [av] = g.actions
    assert av.action.source_feature.value == 'F01' and av.action.payload.title == 'Thiết lập giám sát lỗi production'
    assert av.validation.passed and av.can_decide                           # F07 production + F06 thật
    assert [e.kind for e in av.action.evidence_refs] == ['GOAL_REFERENCE']
    assert b.get_result_view(tok).plane_writes == []


def test_f02_input_rules_and_overlap_guard(backend):
    from ui.agent_backend import MAX_MEETING_CHARS
    b = backend(ScriptedLLM([]))
    tok = b.login_sandbox(OWNER, P)
    for bad in ('   ', 'x' * (MAX_MEETING_CHARS + 1)):                       # không cắt bằng chứng: từ chối
        with pytest.raises(BackendError) as e:
            b.submit_meeting(tok, bad)
        assert e.value.error.code == ErrorCode.VALIDATION_FAILED
    b._active_workspace(b._ctx(tok)[2]).processing_chat = True
    with pytest.raises(BackendError):
        b.submit_meeting(tok, MEETING)
    assert b.get_chat(tok) == [] and b.list_traces(tok) == []


def _read(tool, **args):
    return D('CALL_READ_TOOL', 'tra cứu', intent=Intent.READ_ONLY, tool_name=tool, tool_args=args)


def test_read_only_question_uses_plane_read_tool_then_answers(backend):
    route = [_read('search_work_items', project_id=P),
             D('ANSWER_READ_ONLY', 'trả lời', intent=Intent.READ_ONLY, answer_text='Sandbox đang có các Work Item.')]
    b = backend(ScriptedLLM(route))
    tok = b.login_sandbox(OWNER, P)
    reply = b.send_chat(tok, 'Kiểm tra công việc hiện tại của dự án')
    assert reply == '[Agent] Sandbox đang có các Work Item.'
    [summary] = b.list_traces(tok)
    events = b.runtime.trace_store.events_by_trace(summary.trace_id)
    called = [e.payload['tool_contract'] for e in events if e.event_type.value == 'agent.tool.called']
    assert called == ['search_work_items']
    assert b.get_review_view(tok).groups == []                              # chỉ đọc: không có review


class _SearchForbidden:
    """Plane READ thật của mock, riêng search_work_items trả 403 (G08) — để kiểm nhánh đọc lỗi."""
    def __init__(self):
        from plane.mock_adapter import PlaneMockAdapter
        from runtime import FreshPlaneRead
        self._ok = FreshPlaneRead(lambda: PlaneMockAdapter('success'))
        self._bad = FreshPlaneRead(lambda: PlaneMockAdapter('forbidden'))

    def search_work_items(self, **kw):
        return self._bad.search_work_items(**kw)

    def __getattr__(self, name):
        return getattr(self._ok, name)


def test_read_failure_blocks_absence_claim_and_stops_read_failed(tmp_path):
    route = [_read('search_work_items', project_id=P),
             D('ANSWER_READ_ONLY', 'kết luận', intent=Intent.READ_ONLY, answer_text='Không có công việc nào.',
               asserts_absence=True),
             D('STOP_READ_FAILED', 'không đọc được')]
    llm = ScriptedLLM(route)
    sessions = StaticSessionDirectory({(a.actor_id, a.project_id): a.taskmate_role for a in ACTORS})
    b = AgentBackend(build_runtime(data_dir=tmp_path / 'rt', llm=llm, sessions=sessions, plane=_SearchForbidden()),
                     ACTORS, project_names={P: 'Sandbox'}, llm_configured=True)
    try:
        tok = b.login_sandbox(OWNER, P)
        reply = b.send_chat(tok, 'Dự án còn việc nào chưa xong không?')
        assert reply.startswith('[Agent] Dừng (READ_FAILED)')
        assert 'Không có công việc nào' not in reply                        # guard B2 chặn khẳng định vắng mặt
        [summary] = b.list_traces(tok)
        steps = [e.payload for e in b.runtime.trace_store.events_by_trace(summary.trace_id)
                 if e.event_type.value == 'agent.step']
        assert any(s['decision_kind'] == 'ANSWER_READ_ONLY' and not s['accepted'] for s in steps)
    finally:
        b.close()


def test_slow_llm_error_past_budget_reports_limit_kind_not_bare_limit_reached(tmp_path):
    """Regression trace UI 2026-11-22: 1 lời gọi llm.route ~61.8s rồi LLMUnavailableError → graph dừng
    LIMIT_REACHED/agent_time (§3.2 ưu tiên hạn 60s), errors rỗng → UI từng chỉ hiện "Dừng (LIMIT_REACHED)."."""
    from agent.ports import LLMUnavailableError
    from tests.agent_doubles import FakeClock

    clock = FakeClock()

    class SlowFailingLLM(ScriptedLLM):
        def route(self, context, *, timeout_s=None):
            self.contexts.append(context)
            clock.advance(61.8)
            raise LLMUnavailableError('Claude API lỗi: APITimeoutError (1 lần thử, 61.8s)')

    llm = SlowFailingLLM([])
    sessions = StaticSessionDirectory({(a.actor_id, a.project_id): a.taskmate_role for a in ACTORS})
    b = AgentBackend(build_runtime(data_dir=tmp_path / 'rt', llm=llm, sessions=sessions, clock=clock), ACTORS,
                     project_names={P: 'Sandbox (Plane MOCK)'}, llm_configured=True)
    try:
        tok = b.login_sandbox(OWNER, P)
        reply = b.send_chat(tok, 'Kiểm tra công việc hiện tại của tôi')
        assert reply.startswith('[Agent] Dừng (LIMIT_REACHED · agent_time): hết ngân sách thời gian')
        assert len(llm.contexts) == 1                                        # một lời gọi LLM, không vòng lặp
        [summary] = b.list_traces(tok)
        events = b.runtime.trace_store.events_by_trace(summary.trace_id)
        steps = [e.payload for e in events if e.event_type.value == 'agent.step']
        assert [(s['selected_tool'], s['error']) for s in steps] == [('llm.route', 'LLM_UNAVAILABLE')]
        assert not any(e.event_type.value == 'agent.tool.called' for e in events)
        [fin] = [e.payload for e in events if e.event_type.value == 'agent.run.finished']
        assert (fin['stop_reason'], fin['limit_kind'], fin['tool_calls']) == ('LIMIT_REACHED', 'agent_time', 0)
        assert [m['role'] for m in b.get_chat(tok)] == ['USER', 'ASSISTANT']   # một lượt, không nhân đôi
    finally:
        b.close()


def test_same_ui_session_cannot_start_overlapping_agent_turns(backend):
    """A queued/double Streamlit submit must not create a second thread or LLM call."""
    entered = threading.Event()
    release = threading.Event()

    class BlockingLLM(ScriptedLLM):
        def route(self, context, *, timeout_s=None):
            entered.set()
            assert release.wait(5), 'test did not release the blocked LLM'
            return super().route(context, timeout_s=timeout_s)

    llm = BlockingLLM([D('ANSWER_READ_ONLY', 'done', intent=Intent.READ_ONLY, answer_text='Done')])
    b = backend(llm)
    tok = b.login_sandbox(OWNER, P)
    result: list[str] = []
    first = threading.Thread(target=lambda: result.append(b.send_chat(tok, 'Tình hình?')))
    first.start()
    assert entered.wait(5), 'first turn did not reach the LLM'

    with pytest.raises(BackendError) as exc:
        b.send_chat(tok, 'Tình hình?')
    assert exc.value.error.code == ErrorCode.VALIDATION_FAILED

    release.set()
    first.join(5)
    assert not first.is_alive() and result == ['[Agent] Done']
    assert len(llm.contexts) == 1
    assert [m['role'] for m in b.get_chat(tok)] == ['USER', 'ASSISTANT']


def test_clarification_question_is_answered_through_chat(backend):
    route = [D('RUN_F05_EXTRACTION', 'trích'),
             D('ASK_CLARIFY', 'hỏi', clarification_question='Có deadline không?', missing_fields=['due_date']),
             D('RUN_F05_EXTRACTION', 'trích lại'), *F05_ROUTE[1:]]
    b = backend(ScriptedLLM(route, [F05, F05]))
    tok, reply = _propose(b)
    q = b.get_pending_clarification(tok)
    assert q is not None and q.question == 'Có deadline không?' and q.options == []
    assert reply == '[Agent] Có deadline không?'
    reply2 = b.send_chat(tok, 'Không cần deadline')                     # resume_user_reply cùng thread
    assert 'chờ phê duyệt' in reply2 and b.get_pending_clarification(tok) is None
    assert len(b.get_review_view(tok).groups) == 1


def test_project_scope_and_trace_isolation(backend):
    b = backend(ScriptedLLM(list(F05_ROUTE), [F05]))
    tok, _ = _propose(b)
    g = b.get_review_view(tok).groups[0]
    traces = b.list_traces(tok)
    assert traces and b.get_trace_view(tok, traces[0].trace_id).trace_id == traces[0].trace_id
    assert b.trace_for_action(tok, g.actions[0].action.action_id) == traces[0].trace_id
    other = b.login_sandbox('dev-owner', OTHER_PROJECT)
    assert b.get_review_view(other).groups == [] and b.list_traces(other) == []
    with pytest.raises(BackendError) as e:
        b.get_trace_view(other, traces[0].trace_id)
    assert e.value.error.code == ErrorCode.NOT_FOUND
    with pytest.raises(BackendError) as e:
        b.submit_review_decisions(other, _body(g))
    assert e.value.error.code == ErrorCode.NOT_FOUND


def test_result_view_carries_real_trace_and_work_items_from_plane_read(backend):
    b = backend(ScriptedLLM(list(F05_ROUTE), [F05]))
    tok, _ = _propose(b)
    kinds = {e.event_type.value for e in b.get_result_view(tok).trace_events}
    assert {'agent.run.started', 'agent.tool.called', 'f07.validation'} <= kinds
    assert 'f06.review' not in kinds                     # Agent chỉ ghi f06.review khi áp dụng quyết định
    b.submit_review_decisions(tok, _body(b.get_review_view(tok).groups[0]))
    kinds = {e.event_type.value for e in b.get_result_view(tok).trace_events}
    assert 'f06.review' in kinds
    wi = b.get_work_items_view(tok)
    assert wi.items and wi.read_complete and wi.done_state_ids == frozenset() and not wi.done_states_known
    assert not b.describe_reset(tok).allowed
    with pytest.raises(BackendError):
        b.reset_project(tok)


def test_agent_backend_does_not_use_ui_mock_services():
    """Agent không bị thay bằng ui/services/mock_*. (Cô lập F08/credential do scanner G07 của
    tests/test_executor_f08.py kiểm cho mọi module ngoài executor/, gồm ui/agent_backend.py.)"""
    import ast
    src = Path('ui/agent_backend.py').read_text(encoding='utf-8')
    mods = {n.module for n in ast.walk(ast.parse(src)) if isinstance(n, ast.ImportFrom) and n.module}
    mods |= {a.name for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Import) for a in n.names}
    assert not any(m.startswith('ui.services.mock_') for m in mods)


# ------------------------------------------------------------------ Streamlit (AppTest) ở chế độ agent

st_testing = pytest.importorskip('streamlit.testing.v1')
APP = str(Path(__file__).resolve().parents[1] / 'app.py')


@pytest.fixture
def agent_ui(tmp_path, monkeypatch):
    from ui.views import common
    holder = {}

    def from_env():
        holder['b'] = make_backend(tmp_path / 'ui', holder.get('llm') or ScriptedLLM(list(F05_ROUTE), [F05]))
        return holder['b']
    monkeypatch.setenv(common.BACKEND_ENV, 'agent')
    monkeypatch.setattr(AgentBackend, 'from_env', classmethod(lambda cls: from_env()))
    common.get_backend.clear()
    yield holder
    common.get_backend.clear()
    if 'b' in holder:
        holder['b'].close()


def _render_view(name: str) -> None:
    import importlib
    importlib.import_module(f'ui.views.{name}').render()


def _view(name, token, **qp):
    from ui.views import common
    at = st_testing.AppTest.from_function(_render_view, args=(name,), default_timeout=30)
    at.session_state[common.TOKEN_KEY] = token
    for k, v in qp.items():
        at.query_params[k] = v
    return at.run()


def test_streamlit_pages_render_against_agent_backend(agent_ui):
    from ui.views import common
    at = st_testing.AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception
    assert any('Agent runtime' in m.value for m in at.sidebar.markdown)            # nhãn chế độ đúng
    b = agent_ui['b']
    assert not any(s.label == 'Project' for s in at.selectbox)                      # chỉ chọn tài khoản
    next(btn for btn in at.button if btn.label == 'Vào sandbox').click()
    at.run()
    assert not at.exception
    tok = at.session_state[common.TOKEN_KEY]
    assert b.whoami(tok).project_id == P
    assert b.whoami(tok).actor_id == OWNER

    chat = _view('chat', tok)
    chat.chat_input[0].set_value(f'Tạo task "{TITLE}"').run()
    assert not chat.exception
    rendered = ' '.join(m.value for m in chat.markdown)
    assert 'Chưa có gì được ghi vào Plane' in rendered
    assert 'Kiểm tra hợp lệ' in rendered
    # Prompt hiển thị tạm trước lời gọi Agent được rerun thay bằng transcript — không nhân đôi.
    assert sum(TITLE in m.value for msg in chat.chat_message if msg.name == 'user' for m in msg.markdown) == 1
    assert [m['role'] for m in b.get_chat(tok)] == ['USER', 'ASSISTANT']
    aid = b.session_proposal_ids(tok)[0]
    chat = _view('chat', tok)
    assert any('Tạo Work Item' in m.value for m in chat.markdown)                   # thẻ đề xuất từ dữ liệu thật

    for page in ('dashboard', 'review', 'trace', 'work_items', 'settings'):
        v = _view(page, tok)
        assert not v.exception, (page, v.exception)
    assert not _view('proposal', tok, **{common.PROPOSAL_PARAM: aid}).exception
    settings = _view('settings', tok)
    assert any('AGENT' in m.value for m in settings.markdown)

    review = _view('review', tok)
    next(btn for btn in review.button if btn.key == f'tm_approve_{aid}_1').click().run()
    assert not review.exception
    assert b.get_result_view(tok).find(aid).action.status == ActionStatus.APPROVED


def test_agent_mode_never_falls_back_to_demo_backend(agent_ui, monkeypatch):
    """TASKMATE_UI_BACKEND=agent: UI dùng AgentBackend; dựng lỗi → báo lỗi, KHÔNG âm thầm chạy DemoBackend (mock)."""
    from ui.demo_backend import DemoBackend
    from ui.views import common
    assert common.backend_mode() == 'agent' and isinstance(common.get_backend(), AgentBackend)
    common.get_backend.clear()

    def broken(cls):
        raise RuntimeError('runtime không dựng được')
    monkeypatch.setattr(AgentBackend, 'from_env', classmethod(broken))
    monkeypatch.setattr(DemoBackend, 'from_fixture', classmethod(lambda cls: pytest.fail('fallback sang DemoBackend')))
    with pytest.raises(RuntimeError):
        common.get_backend()
    at = st_testing.AppTest.from_file(APP, default_timeout=30).run()
    assert at.exception                                                     # lỗi hiện ra, không giả là đang chạy


# Ô chat thống nhất (không còn chế độ F02/F01 riêng): xem ui/tests/test_ui_unified_chat.py.


def test_chat_view_shows_prompt_immediately_and_rejects_overlapping_submit(agent_ui):
    """Lượt gửi chồng (fastReruns khi lượt trước còn chờ LLM): prompt vẫn hiện ngay cho người dùng, backend từ chối,
    không gọi Agent, không ghi transcript."""
    from ui.views import common
    at = st_testing.AppTest.from_file(APP, default_timeout=30).run()
    next(btn for btn in at.button if btn.label == 'Vào sandbox').click()
    at.run()
    b = agent_ui['b']
    tok = at.session_state[common.TOKEN_KEY]
    b._active_workspace(b._ctx(tok)[2]).processing_chat = True  # lượt trước của CÙNG phiên đang xử lý
    chat = _view('chat', tok)
    chat.chat_input[0].set_value('Kiểm tra công việc hiện tại').run()
    assert not chat.exception
    assert sum('Kiểm tra công việc hiện tại' in m.value
               for msg in chat.chat_message if msg.name == 'user' for m in msg.markdown) == 1
    assert b.get_chat(tok) == [] and b.list_traces(tok) == []                # không thread/run mới
    assert any('đang xử lý tin nhắn trước' in e.value for e in [*chat.error, *chat.warning, *chat.toast]) or \
        any('đang xử lý tin nhắn trước' in m.value for m in chat.markdown)
