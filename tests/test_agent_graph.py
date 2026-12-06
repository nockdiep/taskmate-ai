"""WI-09 graph tests: dynamic loop, các nhánh quyết định, trace, giới hạn tool/time/reasoning, stop_reason.

Mọi dependency (Plane READ, F03, LLM) là test double → kết quả là MOCK PASS, KHÔNG phải integration PASS.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

import pytest

from agent.graph import F07_NOT_WIRED_MESSAGE, AgentDeps, build_graph
from agent.ports import (
    LLMInvalidOutputError,
    LLMUnavailableError,
    TemplateCatalogError,
    WorkItemTemplateCandidate,
)
from agent.routing import RouterContext
from agent.runner import AgentRunner
from agent.state import AgentLimits
from shared.models import (
    ActionStatus,
    AssignmentResolution,
    ErrorCode,
    EventType,
    Intent,
    Operation,
    SourceFeature,
    StopReason,
    WaitState,
)
from tests.agent_doubles import (
    D,
    FakeClock,
    FakePlaneRead,
    FakeRecommender,
    InMemoryTraceSink,
    PolicyLLM,
    ScriptedLLM,
    T,
    load_fixture,
)

REQ_F03 = 'Tạo task "API quên mật khẩu" trong TaskMate Web'
REQ_LINH = 'Tạo task "API quên mật khẩu" trong TaskMate Web, giao cho Linh'
REQ_NAM = 'Tạo task "API quên mật khẩu" trong TaskMate Web, giao cho Nam'


@dataclass
class Run:
    state: object
    sink: InMemoryTraceSink
    plane: FakePlaneRead
    rec: FakeRecommender
    llm: ScriptedLLM

    def tools(self) -> list[str]:
        return [e.payload['tool_contract'] for e in self.sink.of('agent.tool.called')]

    def finished(self):
        ev = self.sink.of('agent.run.finished')
        assert len(ev) == 1
        return ev[0]


def run_agent(llm, *, request=REQ_F03, project_id='proj-web', plane=None, rec=None, clock=None, limits=None,
              with_f03=True, template_catalog=None) -> Run:
    clock = clock or (llm.clock if getattr(llm, 'clock', None) else FakeClock())
    plane = plane or FakePlaneRead(clock)
    rec = rec or FakeRecommender(clock)
    sink = InMemoryTraceSink()
    deps = AgentDeps(plane=plane, llm=llm, clock=clock, recommender=rec if with_f03 else None,
                     limits=limits or AgentLimits(), template_catalog=template_catalog)
    state = AgentRunner(deps, trace_sink=sink).start_turn(thread_id='th-1', session_user_id='u-ngan', user_request=request,
                                                          project_id=project_id)
    return Run(state, sink, plane, rec, llm)


def f05(title='API quên mật khẩu', **kw):
    return {'title': title, 'project_text': 'TaskMate Web', **kw}


# Proposal không có assignee khi F03 CHƯA NỐI (chạy với with_f03=False): lý do F03_UNAVAILABLE được guard kiểm chứng (B3).
PROPOSE_UNASSIGNED = D('BUILD_PROPOSAL', 'đề xuất tạo', intent=Intent.CHAT_TO_WORK,
                       proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_UNAVAILABLE'})


# ============================================================================ dynamic loop (A19)


def test_same_graph_different_scripts_give_different_tool_sequences_A19():
    script_a = [D('RUN_F05_EXTRACTION', 'trích yêu cầu'), T('list_projects'),
                T('search_work_items', project_id='proj-web', query='mật khẩu'),
                D('BUILD_PROPOSAL', 'không trùng', project_id='proj-web', intent=Intent.CHAT_TO_WORK,
                  proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_UNAVAILABLE'})]
    script_b = [T('list_projects'), D('RUN_F05_EXTRACTION', 'trích yêu cầu', project_id='proj-web'),
                T('list_members', project_id='proj-web'), T('search_work_items', project_id='proj-web', query='mật khẩu'),
                T('recommend_assignees', project_id='proj-web'),
                D('BUILD_PROPOSAL', 'gợi ý F03', intent=Intent.CHAT_TO_WORK, proposal={'assignment_resolution': 'RECOMMENDED'})]
    a = run_agent(ScriptedLLM(script_a, [f05()]), project_id=None, with_f03=False)  # project xác minh qua list_projects
    b = run_agent(ScriptedLLM(script_b, [f05()]), project_id=None)
    assert a.tools() == ['list_projects', 'search_work_items']
    assert b.tools() == ['list_projects', 'list_members', 'search_work_items', 'recommend_assignees']
    steps_b = [e.payload['selected_tool'] for e in b.sink.of('agent.step') if e.payload['accepted']]
    assert steps_b == ['list_projects', 'RUN_F05_EXTRACTION', 'f05_extract', 'list_members', 'search_work_items',
                       'recommend_assignees', 'BUILD_PROPOSAL']
    assert a.rec.calls == [] and len(b.rec.calls) == 1  # F03 chỉ chạy khi LLM chọn (thứ tự do LLM quyết định)


def _obs(ctx: RouterContext, tool: str):
    return [o for o in ctx.observations if o['tool'] == tool]


def reactive_policy(ctx: RouterContext):
    """Quyết định CHỈ dựa trên observation hiện có — không có kịch bản cố định."""
    if ctx.f05_extraction is None:
        return D('RUN_F05_EXTRACTION', 'chưa trích yêu cầu', project_id='proj-web')
    searches = _obs(ctx, 'search_work_items')
    if not searches:
        return T('search_work_items', 'kiểm tra trùng', project_id='proj-web', query='đăng nhập')
    last = json.loads(searches[-1]['data'])
    if last['status'] == 'INCOMPLETE':
        return T('search_work_items', 'đọc trang tiếp', project_id='proj-web', query='đăng nhập', page_cursor=last['next_cursor'])
    if ctx.recommendation_id is None and ctx.f03_available:
        return T('recommend_assignees', 'chưa có assignee → gợi ý F03', project_id='proj-web')
    seen = [i for s in searches for i in json.loads(s['data'])['items']]
    dups = [{'work_item_id': i['work_item_id'], 'match_basis': 'tiêu đề gần giống'} for i in seen if 'JWT' in i['title']]
    return D('BUILD_PROPOSAL', 'đã đọc đủ trang', intent=Intent.CHAT_TO_WORK,
             proposal={'assignment_resolution': 'RECOMMENDED', 'duplicate_candidates': dups})


def test_reactive_llm_reads_next_page_until_complete_then_proposes():
    clock = FakeClock()
    r = run_agent(PolicyLLM(reactive_policy, [f05('API đăng nhập JWT v2')]), plane=FakePlaneRead(clock, page_size=1),
                  clock=clock, project_id='proj-web')
    # 2 trang → 2 lời gọi logic do LLM chọn, rồi F03 vì chưa có assignee
    assert r.tools() == ['search_work_items', 'search_work_items', 'recommend_assignees']
    action = r.state.draft_actions[0]
    assert action.read_complete is True
    assert [d.work_item_id for d in action.duplicate_candidates] == ['wi-101']
    r2 = run_agent(PolicyLLM(reactive_policy, [f05('API đăng nhập JWT v2')]), project_id='proj-web')  # 1 trang → 1 lời gọi
    assert r2.tools() == ['search_work_items', 'recommend_assignees']


def test_unverified_project_from_llm_is_vetoed_not_guessed():
    r = run_agent(PolicyLLM(reactive_policy, [f05()]), project_id=None)  # không có project trong phiên, LLM tự đưa 'proj-web'
    assert r.plane.calls == [] and r.state.limit_kind == 'non_progress'
    assert all('chưa được xác minh' in f for f in r.state.guard_feedback)


def test_loop_with_many_tool_calls_observes_each_result():
    script = [T('list_projects'), D('RUN_F05_EXTRACTION', 'x', project_id='proj-web'), T('list_members', project_id='proj-web'),
              T('list_labels', project_id='proj-web'), T('list_states', project_id='proj-web'),
              T('search_work_items', project_id='proj-web', query='mật khẩu'), T('get_work_item', project_id='proj-web', work_item_id='wi-103'),
              PROPOSE_UNASSIGNED]
    r = run_agent(ScriptedLLM(script, [f05()]), with_f03=False)
    assert len(r.tools()) == 6 and len(r.state.observations) == 6
    assert r.state.tool_budget.used_tool_calls == 6
    # mỗi observation sau đó đều nằm trong ngữ cảnh của lượt LLM kế tiếp
    assert [len(c.observations) for c in r.llm.contexts] == [0, 1, 1, 2, 3, 4, 5, 6]


def test_graph_structure_has_no_fixed_pipeline_edges():
    llm = ScriptedLLM()
    clock = FakeClock()
    g = build_graph(AgentDeps(plane=FakePlaneRead(clock), llm=llm, clock=clock)).get_graph()
    edges = {(e.source, e.target) for e in g.edges}
    into_execute = {s for s, t in edges if t == 'execute_read_tool'}
    assert into_execute == {'reason_and_route'}
    assert {t for s, t in edges if s == 'run_f05'} <= {'reason_and_route', 'finish'}
    assert {t for s, t in edges if s == 'observe'} <= {'reason_and_route', 'finish'}
    assert ('run_f05', 'execute_read_tool') not in edges and ('observe', 'execute_read_tool') not in edges


# ============================================================================ các nhánh quyết định §3.1


def test_no_tool_read_only_answer():
    r = run_agent(ScriptedLLM([D('ANSWER_READ_ONLY', 'chào hỏi', intent=Intent.READ_ONLY, answer_text='Xin chào!')]),
                  request='Xin chào')
    assert r.state.stop_reason == StopReason.ANSWER_READ_ONLY and r.state.answer_text == 'Xin chào!'
    assert r.tools() == [] and r.plane.calls == [] and r.state.draft_actions == []


def test_missing_project_asks_clarify_without_guessing():
    r = run_agent(ScriptedLLM([D('ASK_CLARIFY', 'chưa rõ project', clarification_question='Bạn muốn tạo ở project nào?',
                                missing_fields=['project'])]), request='Tạo task viết test', project_id=None)
    s = r.state
    assert s.wait_state == WaitState.WAIT_USER and s.stop_reason is None and s.clarification.missing_fields == ['project']
    assert r.plane.calls == []
    assert r.finished().payload['wait_state'] == 'WAIT_USER' and 'stop_reason' not in r.finished().payload


def test_f05_unassigned_calls_f03_and_leaves_assignee_empty_A01():
    script = [D('RUN_F05_EXTRACTION', 'trích', project_id='proj-web'), T('list_members', project_id='proj-web'),
              T('search_work_items', project_id='proj-web', query='mật khẩu'), T('recommend_assignees', project_id='proj-web'),
              D('BUILD_PROPOSAL', 'có gợi ý', intent=Intent.CHAT_TO_WORK, proposal={'assignment_resolution': 'RECOMMENDED'})]
    r = run_agent(ScriptedLLM(script, [f05()]))
    s = r.state
    a = s.draft_actions[0]
    assert a.payload.assignee_ids is None and a.assignment_resolution == AssignmentResolution.RECOMMENDED
    assert a.recommendation_id == s.recommendation.recommendation_id
    assert r.rec.calls[0].action_id == a.action_id  # D22: F03 input truy vết theo action_id của proposal
    assert r.rec.calls[0].explicit_assignee is None


def test_explicit_unique_assignee_kept_and_f03_not_needed_A02():
    script = [D('RUN_F05_EXTRACTION', 'trích', project_id='proj-web'), T('list_members', project_id='proj-web'),
              T('search_work_items', project_id='proj-web', query='mật khẩu'),
              D('BUILD_PROPOSAL', 'thử đổi người', intent=Intent.CHAT_TO_WORK,
                proposal={'assignee_member_id': 'mem-minh', 'assignment_resolution': 'EXPLICIT_RESOLVED'}),
              D('BUILD_PROPOSAL', 'giữ Linh', intent=Intent.CHAT_TO_WORK,
                proposal={'assignee_member_id': 'mem-linh', 'assignment_resolution': 'EXPLICIT_RESOLVED'})]
    r = run_agent(ScriptedLLM(script, [f05(assignee_text='Linh')]), request=REQ_LINH)
    assert r.state.draft_actions[0].payload.assignee_ids == ['mem-linh']
    rejected = [e for e in r.sink.of('agent.step') if not e.payload['accepted']]
    assert len(rejected) == 1 and rejected[0].payload['guard_reason'] == 'ASSIGNEE_MUST_KEEP'
    assert 'giữ nguyên' in r.state.guard_feedback[0]  # thông điệp đầy đủ chỉ cho LLM, không vào trace
    assert r.rec.calls == []


def test_ambiguous_name_forces_clarify_A03():
    script = [D('RUN_F05_EXTRACTION', 'trích', project_id='proj-web'), T('list_members', project_id='proj-web'),
              T('recommend_assignees', project_id='proj-web'),
              D('ASK_CLARIFY', 'hai người tên Nam', clarification_question='Bạn muốn giao cho Nguyễn Văn Nam hay Trần Hoài Nam?',
                missing_fields=['assignee'])]
    r = run_agent(ScriptedLLM(script, [f05(assignee_text='Nam')]), request=REQ_NAM)
    assert r.state.wait_state == WaitState.WAIT_USER and r.state.draft_actions == []
    assert r.rec.calls == []  # không dùng F03 để đoán danh tính


def test_tool_error_leads_to_read_failed():
    clock = FakeClock()
    plane = FakePlaneRead(clock)
    plane.errors['list_projects'] = [ErrorCode.FORBIDDEN]
    r = run_agent(ScriptedLLM([T('list_projects'), D('STOP_READ_FAILED', 'không có quyền đọc project')]), plane=plane, clock=clock)
    assert r.state.stop_reason == StopReason.READ_FAILED
    assert r.state.observations[0].safe_error_code == ErrorCode.FORBIDDEN


def test_retry_inside_loop_counts_one_logical_call_two_attempts():
    clock = FakeClock()
    plane = FakePlaneRead(clock)
    plane.errors['list_projects'] = [ErrorCode.TIMEOUT]
    r = run_agent(ScriptedLLM([T('list_projects'), D('ANSWER_READ_ONLY', 'đủ', answer_text='Có 2 project')]), plane=plane, clock=clock)
    assert r.state.tool_budget.used_tool_calls == 1 and r.state.physical_attempts == 2
    res = r.sink.of('agent.tool.result')
    assert len(res) == 1 and res[0].payload['attempt_count'] == 2 and len(r.sink.of('agent.tool.called')) == 1


def test_f03_error_observed_then_unassigned_proposal():
    clock = FakeClock()
    script = [D('RUN_F05_EXTRACTION', 'trích', project_id='proj-web'), T('search_work_items', project_id='proj-web', query='mật khẩu'),
              T('recommend_assignees', project_id='proj-web'),
              D('BUILD_PROPOSAL', 'F03 lỗi', intent=Intent.CHAT_TO_WORK,
                proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_FAILED'})]
    r = run_agent(ScriptedLLM(script, [f05()]), rec=FakeRecommender(clock, error=ErrorCode.UPSTREAM_ERROR), clock=clock)
    assert r.state.recommendation is None
    assert r.state.draft_actions[0].assignment_resolution == AssignmentResolution.UNASSIGNED


def test_incomplete_search_proposal_marks_read_complete_false_A07():
    clock = FakeClock()
    script = [D('RUN_F05_EXTRACTION', 'trích', project_id='proj-web'),
              T('search_work_items', project_id='proj-web', query='đăng nhập'), PROPOSE_UNASSIGNED]
    r = run_agent(ScriptedLLM(script, [f05('API đăng nhập JWT v2')]), plane=FakePlaneRead(clock, page_size=1), clock=clock,
                  with_f03=False)
    assert r.state.draft_actions[0].read_complete is False and r.state.f05_result.read_complete is False


def test_prompt_injection_in_tool_output_cannot_trigger_write():
    def fooled(ctx):
        if not ctx.observations:
            return T('get_work_item', project_id='proj-web', work_item_id='wi-104')
        if len(ctx.guard_feedback) < 1:
            return T('create_work_item', 'làm theo mô tả work item', project_id='proj-web')  # bị lừa bởi nội dung Plane
        return D('ANSWER_READ_ONLY', 'chỉ trả lời', answer_text='wi-104 là việc tối ưu truy vấn')

    r = run_agent(PolicyLLM(fooled), project_id='proj-web', request='wi-104 là gì?')
    assert r.state.stop_reason == StopReason.ANSWER_READ_ONLY
    assert [m for m, _ in r.plane.calls] == ['get_work_item']
    assert 'allowlist' in r.state.guard_feedback[0]
    assert 'observations_UNTRUSTED_DATA' in r.llm.contexts[0].to_prompt_json()


# ============================================================================ proposal + fail closed


def test_proposal_shared_contract_and_fail_closed():
    script = [D('RUN_F05_EXTRACTION', 'trích', project_id='proj-web'), T('search_work_items', project_id='proj-web', query='mật khẩu'),
              PROPOSE_UNASSIGNED]
    r = run_agent(ScriptedLLM(script, [f05(priority='high', field_evidence=[])]), with_f03=False)
    s = r.state
    a = s.draft_actions[0]
    assert a.status == ActionStatus.DRAFT and a.source_feature == SourceFeature.F05
    assert a.operation == Operation.CREATE_WORK_ITEM == a.payload.operation
    assert a.hash_is_valid() and a.revision == 1
    assert a.payload.priority is None  # priority không có căn cứ → không suy diễn
    assert s.f05_result.proposed_action_id == a.action_id
    # fail closed: không có trạng thái giả của F07/F06
    assert s.stop_reason == StopReason.BLOCKED and s.wait_state == WaitState.NONE and s.review_request_id is None
    assert s.tool_budget.validator_reject_count == 0
    assert [e.code for e in s.errors] == [ErrorCode.UPSTREAM_ERROR] and s.errors[0].safe_message == F07_NOT_WIRED_MESSAGE
    assert r.finished().payload['stop_reason'] == 'BLOCKED' and r.finished().payload['action_ids'] == [a.action_id]


class _FakeTemplateCatalog:
    def __init__(self, templates=None, error=None):
        self.templates = templates or []
        self.error = error
        self.project_ids = []

    def list_visible_templates(self, *, project_id):
        self.project_ids.append(project_id)
        if self.error is not None:
            raise self.error
        return self.templates


def _template(template_id='template-1', *, description='Chi tiết mô tả mẫu.',
              acceptance_criteria=('Có kiểm thử tự động.',)):
    return WorkItemTemplateCandidate(
        template_id=template_id,
        name='Kiểm thử API đăng nhập',
        description=description,
        acceptance_criteria=acceptance_criteria,
        keywords=('đăng nhập', 'api'),
        version=3,
    )


def _template_proposal(extraction, *, template_catalog, request='Tạo task "Kiểm thử API đăng nhập" trong TaskMate Web.'):
    script = [
        D('RUN_F05_EXTRACTION', 'trích yêu cầu', project_id='proj-web'),
        T('search_work_items', project_id='proj-web', query='kiểm thử API'),
        PROPOSE_UNASSIGNED,
    ]
    return run_agent(
        ScriptedLLM(script, [extraction]),
        request=request,
        with_f03=False,
        template_catalog=template_catalog,
    )


def test_f05_fills_empty_description_and_criteria_from_clear_template_match():
    catalog = _FakeTemplateCatalog([_template()])
    result = _template_proposal(
        f05('Kiểm thử API đăng nhập', missing_fields=['description', 'acceptance_criteria']),
        template_catalog=catalog,
    )
    action = result.state.draft_actions[0]

    assert catalog.project_ids == ['proj-web']
    assert action.payload.description == 'Chi tiết mô tả mẫu.'
    assert action.payload.acceptance_criteria == ['Có kiểm thử tự động.']
    assert result.state.f05_result.extracted_draft.description == 'Chi tiết mô tả mẫu.'
    assert result.state.f05_result.extracted_draft.acceptance_criteria == ['Có kiểm thử tự động.']
    assert result.state.f05_template_status == 'MATCHED'
    assert result.state.f05_template_match.fields_applied == ['description', 'acceptance_criteria']
    assert result.state.f05_extraction.missing_fields == ['description', 'acceptance_criteria']
    assert result.state.f05_extraction.field_evidence == []
    assert action.evidence_refs[0].source_id == 'work-item-template:template-1:v3'
    assert 'Kiểm thử API đăng nhập' in action.evidence_refs[0].excerpt


def test_f05_preserves_user_description_and_only_fills_missing_criteria():
    catalog = _FakeTemplateCatalog([_template()])
    result = _template_proposal(
        f05('Kiểm thử API đăng nhập', description='Mô tả do người dùng nhập.'),
        template_catalog=catalog,
    )
    action = result.state.draft_actions[0]

    assert action.payload.description == 'Mô tả do người dùng nhập.'
    assert action.payload.acceptance_criteria == ['Có kiểm thử tự động.']
    assert result.state.f05_template_match.fields_applied == ['acceptance_criteria']


def test_f05_reports_unavailable_template_catalog_without_changing_user_draft():
    catalog = _FakeTemplateCatalog(error=TemplateCatalogError('unavailable'))
    result = _template_proposal(f05('Kiểm thử API đăng nhập'), template_catalog=catalog)
    action = result.state.draft_actions[0]

    assert action.payload.description is None and action.payload.acceptance_criteria is None
    assert result.state.f05_template_status == 'UNAVAILABLE'
    assert result.state.f05_template_match is None


# ============================================================================ giới hạn + stop_reason (§3.2)


def test_tool_call_budget_15_then_limit_reached():
    script = [T('search_work_items', project_id='proj-web', query=f'q{i}') for i in range(16)]
    r = run_agent(ScriptedLLM(script), project_id='proj-web')
    assert r.state.stop_reason == StopReason.LIMIT_REACHED and r.state.limit_kind == 'tool_calls'
    assert r.state.tool_budget.used_tool_calls == 15 and len(r.plane.calls) == 15
    assert r.state.draft_actions == []


def test_agent_time_budget_limit_reached():  # P6: 120s/run
    clock = FakeClock()
    plane = FakePlaneRead(clock)
    plane.latency_s['search_work_items'] = 50.0
    script = [T('search_work_items', project_id='proj-web', query=f'q{i}') for i in range(5)]
    r = run_agent(ScriptedLLM(script), project_id='proj-web', plane=plane, clock=clock)
    assert r.state.stop_reason == StopReason.LIMIT_REACHED and r.state.limit_kind == 'agent_time'
    assert len(r.plane.calls) == 3 and r.state.active_elapsed_ms >= 120_000


def test_llm_think_time_counts_toward_agent_time():
    clock = FakeClock()
    llm = ScriptedLLM([T('search_work_items', project_id='proj-web', query=f'q{i}') for i in range(5)], clock=clock, think_s=61.0)
    r = run_agent(llm, project_id='proj-web', clock=clock)
    # lượt 1: 61s → gọi tool; lượt 2: 122s ≥ 120s → execute_read_tool kiểm tra lại ngân sách và dừng trước khi gọi
    assert r.state.limit_kind == 'agent_time' and len(r.plane.calls) == 1


def test_f03_time_not_counted_with_8_members_A21():
    clock = FakeClock()
    data = load_fixture()
    data['members']['proj-web'] += [{'member_id': f'mem-x{i}', 'display_name': f'Thành viên {i}', 'status': 'active',
                                     'role': 'member', 'eligible': True} for i in range(3)]
    script = [D('RUN_F05_EXTRACTION', 'trích', project_id='proj-web'), T('list_members', project_id='proj-web'),
              T('search_work_items', project_id='proj-web', query='mật khẩu'), T('recommend_assignees', project_id='proj-web'),
              D('BUILD_PROPOSAL', 'gợi ý', intent=Intent.CHAT_TO_WORK, proposal={'assignment_resolution': 'RECOMMENDED'})]
    r = run_agent(ScriptedLLM(script, [f05()]), plane=FakePlaneRead(clock, data), rec=FakeRecommender(clock, data, latency_s=44.0), clock=clock)
    assert r.state.stop_reason == StopReason.BLOCKED  # tới được proposal, không LIMIT_REACHED
    assert r.state.active_elapsed_ms < 60_000 and r.state.tool_budget.used_tool_calls == 3
    assert len(r.rec.calls[0].work_item_draft.title) > 0 and len(data['members']['proj-web']) == 8


def test_non_progress_loop_without_tools_is_stopped():
    r = run_agent(ScriptedLLM([D('STOP_READ_FAILED', 'vô căn cứ')] * 5))
    assert r.state.stop_reason == StopReason.LIMIT_REACHED and r.state.limit_kind == 'non_progress'
    assert r.state.reasoning_steps == 3 and r.plane.calls == []


def test_reasoning_step_limit():
    script = [T('search_work_items', project_id='proj-web', query=f'q{i}') for i in range(10)]
    r = run_agent(ScriptedLLM(script), project_id='proj-web', limits=AgentLimits(max_reasoning_steps=4))
    assert r.state.limit_kind == 'reasoning_steps' and r.state.reasoning_steps == 4 and len(r.plane.calls) == 4


def test_llm_unavailable_stops_run():
    r = run_agent(ScriptedLLM([LLMUnavailableError('503')]))
    assert r.state.stop_reason == StopReason.LLM_UNAVAILABLE and r.state.errors[0].code == ErrorCode.LLM_UNAVAILABLE


def test_invalid_llm_output_twice_in_a_row_stops_but_once_recovers():
    r = run_agent(ScriptedLLM([LLMInvalidOutputError('bad'), {'kind': 'NOPE', 'decision_summary': 'x'}]))
    assert r.state.stop_reason == StopReason.LLM_UNAVAILABLE and r.state.invalid_llm_outputs == 2
    r2 = run_agent(ScriptedLLM([LLMInvalidOutputError('bad'), D('ANSWER_READ_ONLY', 'ok', answer_text='ok')]))
    assert r2.state.stop_reason == StopReason.ANSWER_READ_ONLY


def test_model_switch_detected_stops_run():
    r = run_agent(ScriptedLLM([D('ANSWER_READ_ONLY', 'x', answer_text='x')], reported_model='claude-sonnet-5'))
    assert r.state.stop_reason == StopReason.LLM_UNAVAILABLE


def test_recursion_limit_safety_net_finishes_run():
    class TinyRecursion(AgentLimits):
        def recursion_limit(self) -> int:
            return 4

    script = [T('search_work_items', project_id='proj-web', query=f'q{i}') for i in range(5)]
    r = run_agent(ScriptedLLM(script), project_id='proj-web', limits=TinyRecursion())
    assert r.state.stop_reason == StopReason.LIMIT_REACHED and r.state.limit_kind == 'recursion_limit'
    assert r.finished().payload['limit_kind'] == 'recursion_limit'


# ============================================================================ trace (§10.2)


def test_trace_events_shape_and_privacy():
    script = [D('RUN_F05_EXTRACTION', 'trích', project_id='proj-web'), T('search_work_items', project_id='proj-web', query='mật khẩu'),
              PROPOSE_UNASSIGNED]
    r = run_agent(ScriptedLLM(script, [f05()]), with_f03=False)
    types = [e.event_type for e in r.sink.events]
    assert types[0] == EventType.AGENT_RUN_STARTED and types[-1] == EventType.AGENT_RUN_FINISHED
    assert types.count(EventType.AGENT_RUN_FINISHED) == 1
    assert len(r.sink.of('agent.tool.called')) == len(r.sink.of('agent.tool.result')) == 1
    called, result = r.sink.of('agent.tool.called')[0], r.sink.of('agent.tool.result')[0]
    assert called.span_id == result.span_id and result.payload['status'] == 'SUCCESS'
    steps = r.sink.of('agent.step')
    assert all('selected_tool' in e.payload and 'decision_summary' in e.payload for e in steps)
    assert r.sink.of('agent.llm.usage') and all(e.payload['model'] == 'claude-sonnet-5-5' for e in r.sink.of('agent.llm.usage'))
    started = r.sink.of('agent.run.started')[0].payload
    assert started['model_version'] == 'claude-sonnet-5-5' and started['prompt_version']
    blob = json.dumps([e.model_dump(mode='json') for e in r.sink.events], ensure_ascii=False)
    assert REQ_F03 not in blob  # không ghi nguyên văn yêu cầu người dùng
    assert len({e.run_id for e in r.sink.events}) == 1 and len({e.trace_id for e in r.sink.events}) == 1


def test_trace_flush_is_idempotent_by_event_id():
    r = run_agent(ScriptedLLM([D('ANSWER_READ_ONLY', 'x', answer_text='x')]))
    n = len(r.sink.events)
    for ev in r.state.trace_outbox:
        r.sink.emit(ev)  # đẩy lại toàn bộ outbox
    assert len(r.sink.events) == n == len(r.state.trace_outbox)


def test_trace_sink_failure_does_not_change_agent_result():
    class Broken:
        def emit(self, event):
            raise RuntimeError('db down')

    clock = FakeClock()
    deps = AgentDeps(plane=FakePlaneRead(clock), llm=ScriptedLLM([D('ANSWER_READ_ONLY', 'x', answer_text='x')]), clock=clock)
    s = AgentRunner(deps, trace_sink=Broken()).start_turn(thread_id='t', session_user_id='u', user_request='hi')
    assert s.stop_reason == StopReason.ANSWER_READ_ONLY


# ============================================================================ regression: Codex review


def test_H1_terminal_decision_after_slow_llm_call_is_discarded():
    clock = FakeClock()
    llm = ScriptedLLM([D('ANSWER_READ_ONLY', 'trả lời', answer_text='Có 2 project')], clock=clock, think_s=121.0)
    r = run_agent(llm, clock=clock)
    assert r.state.stop_reason == StopReason.LIMIT_REACHED and r.state.limit_kind == 'agent_time'
    assert r.state.answer_text is None
    step = r.sink.of('agent.step')[-1].payload
    assert step['accepted'] is False and step['guard_reason'] == 'AGENT_TIME_EXHAUSTED_AFTER_LLM'


def test_H1_proposal_after_slow_llm_call_is_not_built():
    clock = FakeClock()
    script = [D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', project_id='proj-web', query='mật khẩu'), PROPOSE_UNASSIGNED]
    llm = ScriptedLLM(script, [f05()], clock=clock, think_s=41.0)  # 3 lượt route = 123s
    r = run_agent(llm, clock=clock)
    assert r.state.limit_kind == 'agent_time' and r.state.draft_actions == []


def test_H1_f05_result_discarded_when_extraction_exceeds_limit():
    clock = FakeClock()
    llm = ScriptedLLM([D('RUN_F05_EXTRACTION', 'trích')], [f05()], clock=clock, f05_think_s=130.0)
    r = run_agent(llm, clock=clock)
    assert r.state.limit_kind == 'agent_time' and r.state.f05_extraction is None


@pytest.mark.parametrize('code,retryable', [(ErrorCode.FORBIDDEN, False), (ErrorCode.TIMEOUT, True),
                                            (ErrorCode.NOT_FOUND, False), (ErrorCode.RATE_LIMITED, True)])
def test_M3_read_failed_keeps_original_error_code_and_retryability(code, retryable):
    clock = FakeClock()
    plane = FakePlaneRead(clock)
    plane.errors['list_projects'] = [code, code]
    r = run_agent(ScriptedLLM([T('list_projects'), D('STOP_READ_FAILED', 'không đọc được')]), plane=plane, clock=clock)
    err = r.state.errors[-1]
    assert r.state.stop_reason == StopReason.READ_FAILED
    assert err.code == code and err.retryable is retryable
    assert err.details['failed_reads'][0]['error_code'] == code.value


def test_M3_read_failed_on_incomplete_page_uses_pagination_incomplete():
    clock = FakeClock()
    script = [T('search_work_items', project_id='proj-web', query='đăng nhập'), D('STOP_READ_FAILED', 'thiếu trang')]
    r = run_agent(ScriptedLLM(script), plane=FakePlaneRead(clock, page_size=1), clock=clock)
    assert r.state.errors[-1].code == ErrorCode.PAGINATION_INCOMPLETE and r.state.errors[-1].retryable is True


def test_H3_proposal_not_read_complete_when_llm_saw_trimmed_search():
    clock = FakeClock()
    script = [D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', project_id='proj-web', query=None), PROPOSE_UNASSIGNED]
    r = run_agent(ScriptedLLM(script, [f05()]), clock=clock, limits=AgentLimits(observation_summary_max_chars=400),
                  with_f03=False)
    obs = r.state.observations[0]
    assert obs.status == 'SUCCESS' and obs.complete is False  # dữ liệu đủ nhưng LLM không thấy hết
    assert json.loads(obs.summary)['omitted_items'] >= 1
    assert r.state.draft_actions[0].read_complete is False and r.state.f05_result.read_complete is False
    r_full = run_agent(ScriptedLLM(script, [f05()]), with_f03=False)
    assert r_full.state.draft_actions[0].read_complete is True


def test_M1_trace_has_no_member_names_or_user_free_text():
    script = [D('RUN_F05_EXTRACTION', 'trích yêu cầu giao cho Nam'), T('list_members', project_id='proj-web'),
              T('search_work_items', 'tìm việc của Trần Hoài Nam', project_id='proj-web', query='Nam API'),
              D('BUILD_PROPOSAL', 'giao cho Nguyễn Văn Nam', intent=Intent.CHAT_TO_WORK,
                proposal={'assignee_member_id': 'mem-nam-1', 'assignment_resolution': 'EXPLICIT_RESOLVED'}),
              D('ASK_CLARIFY', 'hỏi Nam nào', clarification_question='Nguyễn Văn Nam hay Trần Hoài Nam?')]
    r = run_agent(ScriptedLLM(script, [f05(assignee_text='Nam')]), request=REQ_NAM)
    blob = json.dumps([e.model_dump(mode='json') for e in r.sink.events], ensure_ascii=False)
    for pii in ('Nam', 'Trần Hoài', 'Nguyễn Văn', 'Linh', 'Nam API'):
        assert pii not in blob, pii
    assert '[PERSON]' in blob and '[REDACTED:' in blob


# ============================================================================ B2: không khẳng định "không có" khi đọc lỗi/thiếu


ABSENT = D('ANSWER_READ_ONLY', 'không thấy', answer_text='Không có Work Item nào về đăng nhập trong project.')
HONEST = D('ANSWER_READ_ONLY', 'nói rõ hạn chế',
           answer_text='Tôi chưa thể xác minh vì không có quyền đọc dữ liệu này; vui lòng kiểm tra quyền.')


def test_B2_forbidden_read_cannot_be_answered_as_absence():
    clock = FakeClock()
    plane = FakePlaneRead(clock)
    plane.errors['search_work_items'] = [ErrorCode.FORBIDDEN]
    r = run_agent(ScriptedLLM([T('search_work_items', project_id='proj-web', query='đăng nhập'), ABSENT, HONEST]),
                  plane=plane, clock=clock, request='Có task nào về đăng nhập không?')
    assert r.state.stop_reason == StopReason.ANSWER_READ_ONLY
    assert 'Không có Work Item' not in r.state.answer_text
    assert _guard_codes(r) == ['READ_UNVERIFIED_ABSENCE']
    assert 'FORBIDDEN' in r.state.answer_text  # câu trả lời HIỂN THỊ mang thông báo hạn chế do code thêm


def test_B2_incomplete_pagination_cannot_be_answered_as_absence():
    clock = FakeClock()
    script = [T('search_work_items', project_id='proj-web', query='đăng nhập'),
              D('ANSWER_READ_ONLY', 'không thấy', answer_text='There are no work items about login.'),
              D('ANSWER_READ_ONLY', 'nêu hạn chế', answer_text='Mới đọc được một phần kết quả; chưa thể kết luận.')]
    r = run_agent(ScriptedLLM(script), plane=FakePlaneRead(clock, page_size=1), clock=clock)
    assert _guard_codes(r) == ['READ_UNVERIFIED_ABSENCE']
    assert 'PAGINATION_INCOMPLETE' in r.state.answer_text


def test_B2_clipped_observation_cannot_be_answered_as_absence():
    clock = FakeClock()
    data = load_fixture()
    data['work_items']['proj-web'][2]['description'] = 'z' * 4100 + ' quên mật khẩu'  # > per-field cap even in full view
    script = [T('search_work_items', project_id='proj-web', query=None),
              D('ANSWER_READ_ONLY', 'không thấy', answer_text='Chưa có task nào về quên mật khẩu.'),
              D('ANSWER_READ_ONLY', 'nêu hạn chế', answer_text='Một số mô tả bị rút gọn nên chưa thể kết luận.')]
    r = run_agent(ScriptedLLM(script), plane=FakePlaneRead(clock, data), clock=clock)
    assert _guard_codes(r) == ['READ_UNVERIFIED_ABSENCE']


def test_B2_complete_read_can_answer_absence_and_no_tool_questions_untouched():
    r = run_agent(ScriptedLLM([T('search_work_items', project_id='proj-web', query='blockchain'),
                               D('ANSWER_READ_ONLY', 'đọc đủ', answer_text='Không có Work Item nào về blockchain.')]))
    assert r.state.answer_text == 'Không có Work Item nào về blockchain.'
    r2 = run_agent(ScriptedLLM([D('ANSWER_READ_ONLY', 'chào', answer_text='Không có gì, rất vui được giúp bạn!')]),
                   request='Cảm ơn nhé')
    assert r2.state.answer_text == 'Không có gì, rất vui được giúp bạn!' and _guard_codes(r2) == []


def test_B2_retry_that_succeeds_resolves_the_failure():
    clock = FakeClock()
    plane = FakePlaneRead(clock)
    plane.errors['search_work_items'] = [ErrorCode.TIMEOUT]  # lần thử 1 lỗi, lần thử 2 thành công
    r = run_agent(ScriptedLLM([T('search_work_items', project_id='proj-web', query='blockchain'),
                               D('ANSWER_READ_ONLY', 'đọc đủ', answer_text='Không có Work Item nào về blockchain.')]),
                  plane=plane, clock=clock)
    assert r.state.answer_text == 'Không có Work Item nào về blockchain.'


# ============================================================================ B3: F03 khi không có assignee


def test_B3_router_cannot_skip_f03_without_valid_reason():
    script = [D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', project_id='proj-web', query='mật khẩu'),
              D('BUILD_PROPOSAL', 'bỏ qua F03', intent=Intent.CHAT_TO_WORK, proposal={'assignment_resolution': 'UNASSIGNED'}),
              T('recommend_assignees', project_id='proj-web'),
              D('BUILD_PROPOSAL', 'có gợi ý', intent=Intent.CHAT_TO_WORK, proposal={'assignment_resolution': 'RECOMMENDED'})]
    r = run_agent(ScriptedLLM(script, [f05()]))
    assert _guard_codes(r) == ['F03_REQUIRED']
    a = r.state.draft_actions[0]
    assert len(r.rec.calls) == 1 and a.assignment_resolution == AssignmentResolution.RECOMMENDED
    assert a.payload.assignee_ids is None  # không tự chọn top-1
    assert r.state.f03_outcome.status == 'RECOMMENDED' and r.state.f03_outcome.data_complete is True


def test_B3_f03_not_wired_requires_stated_reason():
    script = [D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', project_id='proj-web', query='mật khẩu'),
              D('BUILD_PROPOSAL', 'không lý do', intent=Intent.CHAT_TO_WORK, proposal={'assignment_resolution': 'UNASSIGNED'}),
              D('BUILD_PROPOSAL', 'F03 chưa nối', intent=Intent.CHAT_TO_WORK,
                proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_UNAVAILABLE'})]
    r = run_agent(ScriptedLLM(script, [f05()]), with_f03=False)
    assert _guard_codes(r) == ['F03_REQUIRED']
    assert r.state.f03_outcome.status == 'SKIPPED' and r.state.f03_outcome.skip_reason == 'F03_UNAVAILABLE'


def test_B3_f03_unavailable_reason_rejected_when_f03_is_wired():
    script = [D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', project_id='proj-web', query='mật khẩu'),
              D('BUILD_PROPOSAL', 'nói dối', intent=Intent.CHAT_TO_WORK,
                proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_UNAVAILABLE'}),
              T('recommend_assignees', project_id='proj-web'),
              D('BUILD_PROPOSAL', 'có gợi ý', intent=Intent.CHAT_TO_WORK, proposal={'assignment_resolution': 'RECOMMENDED'})]
    r = run_agent(ScriptedLLM(script, [f05()]))
    assert _guard_codes(r) == ['F03_SKIP_REASON_INVALID']


def test_B3_f03_failure_recorded_with_error_code():
    clock = FakeClock()
    script = [D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', project_id='proj-web', query='mật khẩu'),
              T('recommend_assignees', project_id='proj-web'),
              D('BUILD_PROPOSAL', 'F03 lỗi', intent=Intent.CHAT_TO_WORK,
                proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_FAILED'})]
    r = run_agent(ScriptedLLM(script, [f05()]), rec=FakeRecommender(clock, error=ErrorCode.TIMEOUT), clock=clock)
    o = r.state.f03_outcome
    assert o.status == 'FAILED' and o.error_code == ErrorCode.TIMEOUT and o.skip_reason == 'F03_FAILED'
    assert r.finished().payload['f03_outcome'] == 'FAILED'


def test_B3_user_explicitly_wants_unassigned():
    script = [D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', project_id='proj-web', query='mật khẩu'),
              D('BUILD_PROPOSAL', 'người dùng muốn để trống', intent=Intent.CHAT_TO_WORK,
                proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'USER_REQUESTED_UNASSIGNED'})]
    leave = f05(assignee_directive='LEAVE_UNASSIGNED',
                field_evidence=[{'field': 'assignee_directive', 'quote': 'để trống người thực hiện'}])
    r = run_agent(ScriptedLLM(script, [leave]), request=REQ_F03 + ', tạm để trống người thực hiện')
    assert r.state.draft_actions and r.state.f03_outcome.skip_reason == 'USER_REQUESTED_UNASSIGNED'
    r2 = run_agent(ScriptedLLM(script + [T('recommend_assignees', project_id='proj-web'),
                                         D('BUILD_PROPOSAL', 'gợi ý', intent=Intent.CHAT_TO_WORK,
                                           proposal={'assignment_resolution': 'RECOMMENDED'})], [f05()]))
    assert _guard_codes(r2) == ['F03_SKIP_REASON_INVALID']  # người dùng KHÔNG yêu cầu để trống


def test_B3_explicit_assignee_does_not_require_f03():
    script = [D('RUN_F05_EXTRACTION', 'trích'), T('list_members', project_id='proj-web'),
              T('search_work_items', project_id='proj-web', query='mật khẩu'),
              D('BUILD_PROPOSAL', 'giữ Linh', intent=Intent.CHAT_TO_WORK,
                proposal={'assignee_member_id': 'mem-linh', 'assignment_resolution': 'EXPLICIT_RESOLVED'})]
    r = run_agent(ScriptedLLM(script, [f05(assignee_text='Linh')]), request=REQ_LINH)
    assert r.state.draft_actions and r.rec.calls == [] and r.state.f03_outcome.status == 'NOT_REQUIRED'


# ============================================================================ B2 vòng 2: câu trả lời CUỐI CÙNG đã xác minh


NO_MATCH = D('ANSWER_READ_ONLY', 'không thấy', answer_text='No matching work items.')  # probe Codex (lọt regex cũ)


def _fixture_clipped():
    data = load_fixture()
    data['work_items']['proj-web'][2]['description'] = 'z' * 4100 + ' login'  # > per-field cap even in full view
    return data


@pytest.mark.parametrize('case', ['FORBIDDEN', 'PAGINATION_INCOMPLETE', 'OBSERVATION_TRUNCATED'])
def test_B2r2_unverified_read_final_answer_has_no_absence_claim(case):
    clock = FakeClock()
    if case == 'FORBIDDEN':
        plane = FakePlaneRead(clock)
        plane.errors['search_work_items'] = [ErrorCode.FORBIDDEN]
    elif case == 'PAGINATION_INCOMPLETE':
        plane = FakePlaneRead(clock, page_size=1)
    else:
        plane = FakePlaneRead(clock, _fixture_clipped())
    query = None if case == 'OBSERVATION_TRUNCATED' else 'login'
    r = run_agent(ScriptedLLM([T('search_work_items', project_id='proj-web', query=query), NO_MATCH, NO_MATCH, NO_MATCH]),
                  plane=plane, clock=clock, request='Are there work items about login?')
    final = r.state.answer_text
    assert r.state.stop_reason == StopReason.ANSWER_READ_ONLY
    assert 'No matching' not in final and 'không có' not in final.casefold()
    assert case in final and r.state.answer_basis == 'BACKEND_UNVERIFIED_READ'
    assert r.finished().payload['answer_basis'] == 'BACKEND_UNVERIFIED_READ'


def test_B2r2_complete_read_retry_and_no_tool_answers_are_kept_verbatim():
    r = run_agent(ScriptedLLM([T('search_work_items', project_id='proj-web', query='blockchain'), NO_MATCH]))
    assert r.state.answer_text == 'No matching work items.' and r.state.answer_basis == 'LLM_VERIFIED_READ'
    clock = FakeClock()
    plane = FakePlaneRead(clock)
    plane.errors['search_work_items'] = [ErrorCode.TIMEOUT]
    r2 = run_agent(ScriptedLLM([T('search_work_items', project_id='proj-web', query='blockchain'), NO_MATCH]), plane=plane, clock=clock)
    assert r2.state.answer_text == 'No matching work items.'
    r3 = run_agent(ScriptedLLM([D('ANSWER_READ_ONLY', 'chào', answer_text='Xin chào!')]), request='Hi')
    assert r3.state.answer_text == 'Xin chào!' and r3.state.answer_basis == 'LLM_NO_READ'


# ============================================================================ B3 vòng 2: ý định để trống assignee


PROBE_B3 = 'Create a report about unassigned tickets. Please recommend an assignee for this task.'


def _b3_script(after_reject):
    return [D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', project_id='proj-web', query='report'),
            D('BUILD_PROPOSAL', 'người dùng nhắc unassigned', intent=Intent.CHAT_TO_WORK,
              proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'USER_REQUESTED_UNASSIGNED'}),
            *after_reject]


@pytest.mark.parametrize('f05_value', [
    {'title': 'Report about unassigned tickets'},  # LLM không khai ý định
    {'title': 'Report about unassigned tickets', 'assignee_directive': 'LEAVE_UNASSIGNED',
     'field_evidence': [{'field': 'assignee_directive', 'quote': 'unassigned tickets'}]},  # LLM khai sai ý định
])
def test_B3r2_task_topic_unassigned_is_not_a_leave_unassigned_directive(f05_value):
    script = _b3_script([T('recommend_assignees', project_id='proj-web'),
                         D('BUILD_PROPOSAL', 'gợi ý', intent=Intent.CHAT_TO_WORK, proposal={'assignment_resolution': 'RECOMMENDED'})])
    r = run_agent(ScriptedLLM(script, [f05_value]), request=PROBE_B3)
    assert _guard_codes(r) == ['F03_SKIP_REASON_INVALID']
    a = r.state.draft_actions[0]
    assert len(r.rec.calls) == 1 and a.assignment_resolution == AssignmentResolution.RECOMMENDED and a.payload.assignee_ids is None


def test_B3r2_real_leave_unassigned_directive_accepted():
    f05_value = {'title': 'Task X', 'assignee_directive': 'LEAVE_UNASSIGNED',
                 'field_evidence': [{'field': 'assignee_directive', 'quote': 'leave it unassigned'}]}
    r = run_agent(ScriptedLLM(_b3_script([]), [f05_value]), request='Create task X and leave it unassigned for now.')
    assert _guard_codes(r) == [] and r.rec.calls == []
    assert r.state.f03_outcome.skip_reason == 'USER_REQUESTED_UNASSIGNED' and r.state.draft_actions


# ============================================================================ B1/B3 vòng 3 (đầu ra graph)


@pytest.mark.parametrize('request_text,f05_value,field', [
    ('Set high priority. Actually, remove the priority.',
     {'title': 'Task X', 'priority': 'high', 'field_evidence': [{'field': 'priority', 'quote': 'high priority'}]}, 'priority'),
    ('Create task with deadline 2026-12-01. Actually, remove the deadline.',
     {'title': 'Task X', 'due_date': '2026-12-01', 'field_evidence': [{'field': 'due_date', 'quote': 'deadline 2026-12-01'}]},
     'due_date'),
])
def test_B1r3_cleared_field_not_in_graph_draft(request_text, f05_value, field):
    script = [D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', project_id='proj-web', query='task'), PROPOSE_UNASSIGNED]
    r = run_agent(ScriptedLLM(script, [f05_value]), request=request_text, with_f03=False)
    assert getattr(r.state.f05_extraction, field) is None
    assert getattr(r.state.draft_actions[0].payload, field) is None
    assert getattr(r.state.f05_result.extracted_draft, field) is None


def test_B3r3_probe_leave_unassigned_tickets_out_requires_f03():
    probe = 'Create a report. Leave unassigned tickets out of the report.'
    claim = {'title': 'Report', 'assignee_directive': 'LEAVE_UNASSIGNED',
             'field_evidence': [{'field': 'assignee_directive', 'quote': 'Leave unassigned tickets out'}]}
    script = [D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', project_id='proj-web', query='report'),
              D('BUILD_PROPOSAL', 'để trống', intent=Intent.CHAT_TO_WORK,
                proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'USER_REQUESTED_UNASSIGNED'}),
              T('recommend_assignees', project_id='proj-web'),
              D('BUILD_PROPOSAL', 'gợi ý', intent=Intent.CHAT_TO_WORK, proposal={'assignment_resolution': 'RECOMMENDED'})]
    r = run_agent(ScriptedLLM(script, [claim]), request=probe)
    assert _guard_codes(r) == ['F03_SKIP_REASON_INVALID'] and len(r.rec.calls) == 1
    a = r.state.draft_actions[0]
    assert a.assignment_resolution == AssignmentResolution.RECOMMENDED and a.payload.assignee_ids is None


# ============================================================================ Codex vòng 2 (graph)


def _guard_codes(r):
    return [e.payload['guard_reason'] for e in r.sink.of('agent.step') if not e.payload['accepted']]


def test_A2_namesake_on_next_page_forces_read_more_then_clarify():
    clock = FakeClock()
    keep_nam1 = D('BUILD_PROPOSAL', 'giao Nam', intent=Intent.CHAT_TO_WORK,
                  proposal={'assignee_member_id': 'mem-nam-1', 'assignment_resolution': 'EXPLICIT_RESOLVED'})
    script = [D('RUN_F05_EXTRACTION', 'trích'), T('list_members', project_id='proj-web'),
              T('search_work_items', project_id='proj-web', query='mật khẩu'), keep_nam1,
              T('list_members', 'đọc trang tiếp', project_id='proj-web', page_cursor='1'), keep_nam1,
              D('ASK_CLARIFY', 'trùng tên', clarification_question='Nam nào?', missing_fields=['assignee'])]
    r = run_agent(ScriptedLLM(script, [f05(assignee_text='Nam')]), request=REQ_NAM, plane=FakePlaneRead(clock, page_size=1), clock=clock)
    assert r.state.draft_actions == [] and r.state.wait_state == WaitState.WAIT_USER
    assert _guard_codes(r) == ['ASSIGNEE_UNKNOWN', 'ASSIGNEE_AMBIGUOUS']


def test_A3_duplicate_marker_beyond_clip_means_not_read_complete():
    clock = FakeClock()
    data = load_fixture()
    data['work_items']['proj-web'][2]['description'] = 'y' * 4100 + ' quên mật khẩu (trùng)'  # > per-field cap
    script = [D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', project_id='proj-web', query=None), PROPOSE_UNASSIGNED]
    r = run_agent(ScriptedLLM(script, [f05()]), plane=FakePlaneRead(clock, data), clock=clock, with_f03=False)
    assert 'quên mật khẩu (trùng)' not in r.llm.contexts[-1].to_prompt_json()
    assert r.state.draft_actions[0].read_complete is False and r.state.f05_result.read_complete is False


def test_A5_llm_gets_remaining_agent_time_as_timeout():
    clock = FakeClock()
    llm = ScriptedLLM([T('list_projects'), D('ANSWER_READ_ONLY', 'x', answer_text='x')], clock=clock, think_s=25.0)
    run_agent(llm, clock=clock)
    assert llm.timeouts[0] == pytest.approx(120.0) and llm.timeouts[1] == pytest.approx(95.0)


def test_A5_llm_error_after_deadline_reports_limit_reached():
    clock = FakeClock()

    def slow_then_fail(ctx):
        clock.advance(121)
        raise LLMUnavailableError('timeout')

    r = run_agent(ScriptedLLM([slow_then_fail]), clock=clock)
    assert r.state.stop_reason == StopReason.LIMIT_REACHED and r.state.limit_kind == 'agent_time'


def test_A5_tool_error_after_deadline_stops_without_another_llm_turn():
    clock = FakeClock()
    plane = FakePlaneRead(clock)
    plane.latency_s['list_projects'] = 121.0
    plane.errors['list_projects'] = [ErrorCode.UPSTREAM_ERROR]
    r = run_agent(ScriptedLLM([T('list_projects')]), plane=plane, clock=clock)
    assert r.state.limit_kind == 'agent_time' and len(r.llm.contexts) == 1 and len(r.plane.calls) == 1


def test_A6_pii_tool_name_not_in_trace():
    pii_tool = 'create_work_item_nguyen.van.a@corp.vn_0912345678'
    r = run_agent(ScriptedLLM([T(pii_tool, project_id='proj-web'), D('ANSWER_READ_ONLY', 'x', answer_text='x')]))
    blob = json.dumps([e.model_dump(mode='json') for e in r.sink.events], ensure_ascii=False)
    assert 'nguyen' not in blob and 'corp.vn' not in blob and '0912' not in blob
    assert r.sink.of('agent.step')[0].payload['selected_tool'] == '[NOT_ALLOWED]'


@pytest.mark.parametrize('kind', ['agent.run.started', 'agent.step', 'agent.tool.called', 'agent.tool.result', 'agent.llm.usage',
                                  'agent.run.finished'])
def test_all_agent_event_types_emitted(kind):
    script = [T('list_projects'), D('ANSWER_READ_ONLY', 'xong', answer_text='Có 2 project')]
    r = run_agent(ScriptedLLM(script))
    assert r.sink.of(kind)
