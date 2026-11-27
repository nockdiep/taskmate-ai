import json
from contextlib import asynccontextmanager

import httpx

from plane.mcp_read_adapter import PlaneMCPReadAdapter
from shared.models import Intent, WaitState
from tests.agent_doubles import D, FakeClock, PolicyLLM, T
from tests.test_agent_f01 import P, _f01
from tests.test_agent_f02_meeting_recovery import PROPOSE, Run, _unowned_fixture
from tests.test_agent_p0_observation_timeout import Agent, ROUTE_S
from tests.test_plane_work_item_rest import SBX, adapter, body, row


def test_full_table_reaches_router_without_losing_fields_or_extra_detail_reads():
    def policy(ctx):
        if not ctx.observations:
            return T('search_work_items', project_id=P, view='table')
        data = json.loads(ctx.to_prompt_json())['observations_UNTRUSTED_DATA'][0]['data']
        rows = [dict(zip(data['columns'], values, strict=True)) for values in data['rows']]
        assert len(rows) == 34
        assert rows[-1]['description'] == agent.plane.data['work_items'][P][-1]['description']
        return _f01()

    agent = Agent(PolicyLLM(policy, clock=FakeClock(), think_s=ROUTE_S), n_items=34)
    state = agent.goal()
    assert state.wait_state == WaitState.PENDING_REVIEW and state.f01_result.read_complete
    assert state.reasoning_steps == 2 and state.tool_budget.used_tool_calls == 1


def test_batch_resolves_meeting_refs_and_charges_each_recommendation():
    text, quotes, extraction = _unowned_fixture(3)

    def recommend(ctx):
        items = ctx.f02_extraction['items']
        return T('recommend_assignees', batch=[{'extract_id': i['extract_id'], 'project_id': P,
                                                'candidate_member_ids': None} for i in items])

    run = Run([D('RUN_F02_EXTRACTION', intent=Intent.MEETING_TO_WORK), T('search_work_items', project_id=P),
               recommend, PROPOSE], f02=extraction, text=text)
    state = run.state
    assert state.wait_state == WaitState.PENDING_REVIEW and len(state.draft_actions) == 3
    assert [req.work_item_draft.description for req in run.rec.calls] == quotes
    assert all(a.recommendation_id == run.rec.issued[a.payload.title] and not a.payload.assignee_ids
               for a in state.draft_actions)
    assert state.reasoning_steps == 4 and state.tool_budget.used_tool_calls == 4
    assert not state.queued_reads and not run.vetoes()


def test_bad_batch_member_rejects_entire_selection_before_dispatch():
    def policy(ctx):
        if ctx.guard_feedback:
            return D('ASK_CLARIFY', clarification_question='Kiểm tra lại dự án?')
        return T('get_work_item', batch=[{'project_id': P, 'work_item_id': 'a'},
                                         {'project_id': 'other', 'work_item_id': 'b'}])
    agent = Agent(PolicyLLM(policy, clock=FakeClock()), n_items=1)
    assert agent.goal().tool_budget.used_tool_calls == 0 and agent.plane.calls == []


def test_rest_retry_reuses_only_complete_scope_and_uuid_needs_no_mcp():
    calls = []
    def handle(request):
        calls.append(request.url)
        if len(calls) == 1:
            raise httpx.ReadTimeout('timeout')
        return httpx.Response(200, json=body([row(1, name=f'v{len(calls)}')]))

    session, plane = adapter(handle)
    with plane:
        with plane.read_snapshot_scope('run|alice'):
            result = plane.search_work_items(project_id=SBX, timeout_s=2)
            assert result.read_complete and result.data.items[0].title == 'v2'
            assert plane.get_work_item(project_id=SBX, work_item_id=row(1)['id'], timeout_s=2).data.title == 'v2'
        with plane.read_snapshot_scope('run|bob'):
            assert plane.get_work_item(project_id=SBX, work_item_id=row(1)['id'], timeout_s=2).data.title == 'v3'
        assert plane.get_work_item(project_id=SBX, work_item_id=row(1)['id'], timeout_s=2).data.title == 'v4'
    assert len(calls) == 4 and not session.calls


def test_disconnected_mcp_reopens_once_and_closes_both_owners():
    from tests.test_plane_read_adapter import FakeSession, SNAP
    opened, closed = [], []

    @asynccontextmanager
    async def factory():
        session = FakeSession({'get_projects': SNAP['projects'] if opened else BrokenPipeError('disconnected')})
        opened.append(session)
        try:
            yield session
        finally:
            closed.append(session)

    with PlaneMCPReadAdapter.connect(allowed_project_ids=[SBX], actor_projects=lambda _: [SBX],
                                     trusted_full_list_tools=['get_projects'], session_factory=factory) as plane:
        result = plane.list_projects(actor_scope='actor', timeout_s=2)
        assert result.read_complete and all(p.project_id == SBX for p in result.data.items)
    assert len(opened) == 2 and opened == closed


def test_followup_reaches_f05_and_new_conversation_starts_clean(tmp_path):
    from tests.agent_doubles import ScriptedLLM
    from tests.test_workspace_multiproject import Env, OWNER_M, SBX, _propose

    topic = 'Nhóm hỗ trợ thiếu hướng dẫn khôi phục tài khoản.'
    followup = 'Ghi việc đó lại cho nhóm nhé.'
    answer = D('ANSWER_READ_ONLY', answer_text='Đã hiểu chủ đề.')
    llm = ScriptedLLM([answer, *_propose(SBX), answer], f05=[{'title': 'Soạn hướng dẫn khôi phục tài khoản'}])
    backend = Env(tmp_path, llm).backend
    try:
        token = backend.select_project(backend.login_member(OWNER_M), SBX)
        backend.send_chat(token, topic)
        backend.send_chat(token, followup)
        sent = json.loads(llm.f05_inputs[-1])
        assert sent['current_request'] == followup
        assert sent['previous_exchange_UNTRUSTED_DATA'][0] == {'role': 'USER', 'content': topic}
        backend.create_conversation(token)
        backend.send_chat(token, 'Chào bạn')
        assert llm.contexts[-1].previous_exchange == []
    finally:
        backend.close()
