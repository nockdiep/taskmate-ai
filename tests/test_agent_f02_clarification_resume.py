"""Offline regression tests for F02 multi-target clarification/resume.

Scripted LLM output verifies state/grounding/guard behavior, not live-model language quality.
"""
from __future__ import annotations

from agent.graph import AgentDeps
from agent.checkpoint import open_sqlite_checkpointer
from agent.llm_wire import RouterDecisionWire, router_from_wire
from agent.ports import UserReply
from agent.routing import RouterDecision, validate_f02_assignee_selections
from agent.runner import AgentRunner
from agent.state import AgentGraphState, AgentLimits
from shared.models import Intent, WaitState
from tests.agent_doubles import D, FakeClock, FakePlaneRead, InMemoryTraceSink, ScriptedLLM, T, load_fixture
from tests.test_agent_day3 import KNOWN_MEMBERS, InMemoryReviewService, MockProposalValidator, item

P = 'proj-web'
TEXT = ('Biên bản: Phương xử lý lỗi đăng nhập. Bảo Anh bổ sung kiểm thử chống tạo trùng. '
        'Hai đầu việc đã được thống nhất thực hiện.')
F02 = {'items': [
    item('ACTION', 'Xử lý lỗi đăng nhập', 'Phương xử lý lỗi đăng nhập.', assignee_text='Phương'),
    item('ACTION', 'Bổ sung kiểm thử chống tạo trùng', 'Bảo Anh bổ sung kiểm thử chống tạo trùng.',
         assignee_text='Bảo Anh'),
]}


def _ask_all(ctx):
    ids = [row['extract_id'] for row in ctx.f02_extraction['items'] if row['is_action_candidate']]
    return D('ASK_CLARIFY', 'hai assignee chưa rõ', intent=Intent.MEETING_TO_WORK,
             clarification_question='Ai phụ trách từng việc?',
             missing_fields=[f'assignee:{extract_id}' for extract_id in ids])


def _runner(route, *, plane=None, checkpointer=None):
    clock = FakeClock()
    llm = ScriptedLLM(route, f02=[F02])
    sink = InMemoryTraceSink()
    runner = AgentRunner(
        AgentDeps(plane=plane or FakePlaneRead(clock), llm=llm, clock=clock, limits=AgentLimits(),
                  review=InMemoryReviewService(), validator=MockProposalValidator(known_member_ids=KNOWN_MEMBERS)),
        trace_sink=sink, checkpointer=checkpointer)
    return runner, llm, sink, clock


def _start(route=None, **kw):
    head = [D('RUN_F02_EXTRACTION', 'extract', intent=Intent.MEETING_TO_WORK),
            T('list_members', project_id=P), T('search_work_items', project_id=P), _ask_all]
    runner, llm, sink, clock = _runner(route or head, **kw)
    state = runner.start_meeting(thread_id='th-multi', session_user_id='u-ngan', project_id=P,
                                 source_ref='meeting-multi', meeting_text=TEXT, session_member_id='mem-ngan')
    return runner, llm, sink, clock, state


def _reply(runner, state, clock, text, reply_id='reply-1'):
    return runner.resume_user_reply(
        thread_id=state.thread_id, session_user_id='u-ngan',
        reply=UserReply(clarification_id=state.pending_clarification_id, reply_id=reply_id,
                        text=text, received_at=clock.now()))


def _selections(ctx, *, first=('mem-linh', 'Lê Thùy Linh'), second=('mem-minh', 'Phạm Quang Minh')):
    targets = ctx.f02_assignee_clarification['targets']
    return [
        {'extract_id': targets[0]['extract_id'], 'member_id': first[0], 'evidence_quote': first[1]},
        {'extract_id': targets[1]['extract_id'], 'member_id': second[0], 'evidence_quote': second[1]},
    ]


def test_numbered_multi_target_reply_resumes_to_pending_review_without_write():
    runner, llm, _, clock, waiting = _start()
    assert waiting.wait_state == WaitState.WAIT_USER
    assert len(waiting.pending_f02_assignee_targets) == 2
    llm.extend([lambda ctx: D('BUILD_PROPOSAL', 'mapped', intent=Intent.MEETING_TO_WORK, proposal={},
                              f02_assignee_selections=_selections(ctx))])
    result = _reply(runner, waiting, clock, '1. Lê Thùy Linh 2. Phạm Quang Minh')
    state = result.state
    assert result.status == 'RESUMED' and state.wait_state == WaitState.PENDING_REVIEW
    by_title = {a.payload.title: a.payload.assignee_ids for a in state.draft_actions}
    assert by_title == {'Xử lý lỗi đăng nhập': ['mem-linh'],
                        'Bổ sung kiểm thử chống tạo trùng': ['mem-minh']}
    assert len(state.f02_grounded_assignees) == 2 and state.executions == []


def test_natural_language_reverse_order_is_mapped_by_structured_llm_output():
    runner, llm, _, clock, waiting = _start()
    llm.extend([lambda ctx: D('BUILD_PROPOSAL', 'semantic mapping', intent=Intent.MEETING_TO_WORK, proposal={},
                              f02_assignee_selections=_selections(ctx))])
    result = _reply(runner, waiting, clock,
                    'Phạm Quang Minh làm phần kiểm thử, còn Lê Thùy Linh sửa đăng nhập.')
    assert result.state.wait_state == WaitState.PENDING_REVIEW


def test_partial_resolution_is_kept_and_only_unresolved_target_is_asked_again():
    runner, llm, _, clock, waiting = _start()

    def partial(ctx):
        targets = ctx.f02_assignee_clarification['targets']
        return D('ASK_CLARIFY', 'còn việc test', intent=Intent.MEETING_TO_WORK,
                 clarification_question='Ai làm phần kiểm thử?',
                 missing_fields=[f"assignee:{targets[1]['extract_id']}"],
                 f02_assignee_selections=[{'extract_id': targets[0]['extract_id'], 'member_id': 'mem-linh',
                                           'evidence_quote': 'Lê Thùy Linh'}])

    llm.extend([partial])
    second_wait = _reply(runner, waiting, clock, 'Việc đăng nhập giao Lê Thùy Linh; phần test tôi chưa rõ.').state
    assert second_wait.wait_state == WaitState.WAIT_USER
    assert len(second_wait.f02_grounded_assignees) == 1
    assert len(second_wait.pending_f02_assignee_targets) == 1
    remaining = second_wait.pending_f02_assignee_targets[0].extract_id
    llm.extend([lambda ctx: D('BUILD_PROPOSAL', 'complete', intent=Intent.MEETING_TO_WORK, proposal={},
                              f02_assignee_selections=[{'extract_id': remaining, 'member_id': 'mem-minh',
                                                       'evidence_quote': 'Phạm Quang Minh'}])])
    done = _reply(runner, second_wait, clock, 'Phạm Quang Minh phụ trách phần còn lại.', 'reply-2').state
    assert done.wait_state == WaitState.PENDING_REVIEW and len(done.f02_grounded_assignees) == 2


def test_swapped_member_id_is_rejected_when_quote_identifies_the_other_member():
    runner, llm, sink, clock, waiting = _start()

    def swapped(ctx):
        rows = _selections(ctx)
        rows[0]['member_id'] = 'mem-minh'
        rows[1]['member_id'] = 'mem-linh'
        return D('BUILD_PROPOSAL', 'wrong mapping', intent=Intent.MEETING_TO_WORK, proposal={},
                 f02_assignee_selections=rows)

    llm.extend([swapped, lambda ctx: D('BUILD_PROPOSAL', 'fixed', intent=Intent.MEETING_TO_WORK, proposal={},
                                       f02_assignee_selections=_selections(ctx))])
    state = _reply(runner, waiting, clock, 'Lê Thùy Linh sửa đăng nhập, Phạm Quang Minh làm test.').state
    rejected = [e.payload['guard_reason'] for e in sink.of('agent.step') if not e.payload['accepted']]
    assert 'F02_SELECTION_UNSUPPORTED' in rejected and state.wait_state == WaitState.PENDING_REVIEW


def test_unrelated_reply_does_not_auto_resolve_any_target():
    runner, llm, _, clock, waiting = _start()
    llm.extend([lambda ctx: D('ASK_CLARIFY', 'reply unrelated', intent=Intent.MEETING_TO_WORK,
                              clarification_question='Bạn vui lòng xác nhận người phụ trách.',
                              missing_fields=[f"assignee:{t['extract_id']}"
                                              for t in ctx.f02_assignee_clarification['targets']])])
    state = _reply(runner, waiting, clock, 'Tôi sẽ xem lại deadline sau.').state
    assert state.wait_state == WaitState.WAIT_USER and state.f02_grounded_assignees == {}
    assert len(state.pending_f02_assignee_targets) == 2


def test_old_state_and_waiting_checkpoint_shape_get_safe_defaults():
    _, _, _, _, waiting = _start()
    raw = waiting.model_dump(mode='json')
    raw.pop('pending_f02_assignee_targets')
    raw.pop('f02_grounded_assignees')
    restored = AgentGraphState.model_validate(raw)
    assert restored.pending_f02_assignee_targets == [] and restored.f02_grounded_assignees == {}
    assert restored.pending_f02_assignee_extract_id is None  # multi-target old state cannot invent an association


def test_selection_guard_accepts_member_outside_original_candidates_but_rejects_bad_ids_and_ambiguity():
    runner, _, _, clock, waiting = _start()
    # Produce a resumed state without running a continuation LLM by validating a synthetic turn shape.
    raw = waiting.model_dump()
    targets = raw['pending_f02_assignee_targets']
    raw['user_turns'] = [{
        'reply_id': 'reply-unit', 'clarification_id': raw['pending_clarification_id'],
        'text': 'Chọn Lê Thùy Linh.', 'received_at': clock.now(),
        'f02_assignee_extract_id': None, 'f02_assignee_targets': targets,
    }]
    state = AgentGraphState.model_validate(raw)
    eid = state.pending_f02_assignee_targets[0].extract_id
    ok = D('ASK_CLARIFY', clarification_question='còn lại?', missing_fields=[],
           f02_assignee_selections=[{'extract_id': eid, 'member_id': 'mem-linh',
                                     'evidence_quote': 'Lê Thùy Linh'}])
    assert validate_f02_assignee_selections(ok, state)[0] is None
    bad_extract = D('ASK_CLARIFY', clarification_question='x', f02_assignee_selections=[
        {'extract_id': '018f0000-0000-7000-8000-000000000000', 'member_id': 'mem-linh',
         'evidence_quote': 'Lê Thùy Linh'}])
    assert validate_f02_assignee_selections(bad_extract, state)[0].startswith('F02_SELECTION_NOT_PENDING')
    bad_member = D('ASK_CLARIFY', clarification_question='x', f02_assignee_selections=[
        {'extract_id': eid, 'member_id': 'mem-missing', 'evidence_quote': 'Lê Thùy Linh'}])
    assert validate_f02_assignee_selections(bad_member, state)[0].startswith('F02_SELECTION_UNSUPPORTED')
    conflict = D('ASK_CLARIFY', clarification_question='x', f02_assignee_selections=[
        {'extract_id': eid, 'member_id': 'mem-linh', 'evidence_quote': 'Lê Thùy Linh'},
        {'extract_id': eid, 'member_id': 'mem-linh', 'evidence_quote': 'Lê Thùy Linh'}])
    assert validate_f02_assignee_selections(conflict, state)[0].startswith('F02_SELECTION_CONFLICT')
    fake = '018f0000-0000-7000-8000-000000000002'
    altered = state.model_dump()
    altered['user_turns'][0]['f02_assignee_targets'][0]['extract_id'] = fake
    unknown_state = AgentGraphState.model_validate(altered)
    unknown_extract = D('ASK_CLARIFY', clarification_question='x', f02_assignee_selections=[
        {'extract_id': fake, 'member_id': 'mem-linh', 'evidence_quote': 'Lê Thùy Linh'}])
    assert validate_f02_assignee_selections(unknown_extract, unknown_state)[0].startswith(
        'F02_SELECTION_UNKNOWN_EXTRACT')


def test_accentless_unique_name_is_grounded_but_duplicate_short_name_is_not():
    _, _, _, clock, waiting = _start()
    raw = waiting.model_dump()
    eid = waiting.pending_f02_assignee_targets[0].extract_id
    raw['user_turns'] = [{'reply_id': 'r', 'clarification_id': waiting.pending_clarification_id,
                          'text': 'Le Thuy Linh', 'received_at': clock.now(),
                          'f02_assignee_targets': raw['pending_f02_assignee_targets']}]
    state = AgentGraphState.model_validate(raw)
    accentless = D('ASK_CLARIFY', clarification_question='x', f02_assignee_selections=[
        {'extract_id': eid, 'member_id': 'mem-linh', 'evidence_quote': 'Le Thuy Linh'}])
    assert validate_f02_assignee_selections(accentless, state)[0] is None
    raw['user_turns'][0]['text'] = 'Nam'
    ambiguous_state = AgentGraphState.model_validate(raw)
    ambiguous = D('ASK_CLARIFY', clarification_question='x', f02_assignee_selections=[
        {'extract_id': eid, 'member_id': 'mem-nam-1', 'evidence_quote': 'Nam'}])
    assert validate_f02_assignee_selections(ambiguous, ambiguous_state)[0].startswith('F02_SELECTION_UNSUPPORTED')


def test_ineligible_member_is_rejected():
    data = load_fixture()
    data['members'][P] = [dict(member) for member in data['members'][P]]
    next(m for m in data['members'][P] if m['member_id'] == 'mem-linh')['eligible'] = False
    clock = FakeClock()
    plane = FakePlaneRead(clock, data=data)
    runner, llm, _, runner_clock, waiting = _start(plane=plane)
    llm.extend([lambda ctx: D('BUILD_PROPOSAL', 'bad eligibility', intent=Intent.MEETING_TO_WORK, proposal={},
                              f02_assignee_selections=_selections(ctx)),
                lambda ctx: D('ASK_CLARIFY', 'ask again', intent=Intent.MEETING_TO_WORK,
                              clarification_question='Chọn người khác',
                              missing_fields=[f"assignee:{ctx.f02_assignee_clarification['targets'][0]['extract_id']}"])])
    state = _reply(runner, waiting, runner_clock, 'Lê Thùy Linh và Phạm Quang Minh.').state
    assert state.wait_state == WaitState.WAIT_USER
    assert all(row.member_id != 'mem-linh' for row in state.f02_grounded_assignees.values())


def test_single_target_clarification_still_resumes():
    one = {'items': [F02['items'][0]]}

    def ask_one(ctx):
        eid = next(row['extract_id'] for row in ctx.f02_extraction['items'] if row['is_action_candidate'])
        return D('ASK_CLARIFY', clarification_question='Ai sửa đăng nhập?',
                 missing_fields=[f'assignee:{eid}'], intent=Intent.MEETING_TO_WORK)

    clock = FakeClock()
    llm = ScriptedLLM([D('RUN_F02_EXTRACTION', intent=Intent.MEETING_TO_WORK), T('list_members', project_id=P),
                       T('search_work_items', project_id=P), ask_one], f02=[one])
    runner = AgentRunner(AgentDeps(plane=FakePlaneRead(clock), llm=llm, clock=clock, limits=AgentLimits(),
                                   review=InMemoryReviewService(),
                                   validator=MockProposalValidator(known_member_ids=KNOWN_MEMBERS)),
                         trace_sink=InMemoryTraceSink())
    waiting = runner.start_meeting(thread_id='th-single', session_user_id='u-ngan', project_id=P,
                                   source_ref='single', meeting_text=TEXT, session_member_id='mem-ngan')
    assert len(waiting.pending_f02_assignee_targets) == 1
    llm.extend([lambda ctx: D('BUILD_PROPOSAL', intent=Intent.MEETING_TO_WORK, proposal={},
                              f02_assignee_selections=[{
                                  'extract_id': ctx.f02_assignee_clarification['targets'][0]['extract_id'],
                                  'member_id': 'mem-linh', 'evidence_quote': 'Linh'}])])
    done = _reply(runner, waiting, clock, 'Linh').state
    assert done.wait_state == WaitState.PENDING_REVIEW
    assert done.draft_actions[0].payload.assignee_ids == ['mem-linh']


def test_structured_output_wire_decodes_f02_mapping_and_rejects_non_array():
    mapping_json = ('{"f02_assignee_selections":[{"extract_id":"018f0000-0000-7000-8000-000000000001",'
                    '"member_id":"mem-linh","evidence_quote":"Linh"}]}')
    base = dict(kind='ASK_CLARIFY', decision_summary='map reply', intent='MEETING_TO_WORK', project_id=P,
                tool_name='', tool_args_json=mapping_json, clarification_question='Còn ai?', missing_fields=[],
                answer_text='', asserts_absence=False, proposal_json='', working_notes='')
    wire = RouterDecisionWire(**base)
    decision = router_from_wire(wire)
    assert decision.f02_assignee_selections[0].member_id == 'mem-linh'
    bad = RouterDecisionWire(**{**base, 'tool_args_json': '{"f02_assignee_selections":{}}'})
    try:
        router_from_wire(bad)
    except ValueError as exc:
        assert 'JSON array' in str(exc)
    else:  # pragma: no cover - explicit fail keeps this independent from pytest.raises
        raise AssertionError('non-array mapping must be rejected')


def test_sqlite_restart_preserves_multi_targets_and_grounded_resume(tmp_path):
    db = tmp_path / 'f02-multi.sqlite3'
    runner1, llm, _, clock, waiting = _start(checkpointer=open_sqlite_checkpointer(db))
    target_ids = [target.extract_id for target in waiting.pending_f02_assignee_targets]
    llm.extend([lambda ctx: D('BUILD_PROPOSAL', intent=Intent.MEETING_TO_WORK, proposal={},
                              f02_assignee_selections=_selections(ctx))])
    runner2 = AgentRunner(
        AgentDeps(plane=runner1.deps.plane, llm=llm, clock=clock, limits=AgentLimits(),
                  review=InMemoryReviewService(), validator=MockProposalValidator(known_member_ids=KNOWN_MEMBERS)),
        trace_sink=InMemoryTraceSink(), checkpointer=open_sqlite_checkpointer(db))
    restored = runner2.get_state('th-multi')
    assert [target.extract_id for target in restored.pending_f02_assignee_targets] == target_ids
    done = _reply(runner2, restored, clock, 'Lê Thùy Linh sửa đăng nhập; Phạm Quang Minh làm test.').state
    assert done.wait_state == WaitState.PENDING_REVIEW and len(done.f02_grounded_assignees) == 2
