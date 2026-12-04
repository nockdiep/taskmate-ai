"""V3.2 §13.1 — Planning/Replanning chi phối vòng lặp Agent (LLM giả, Plane giả; không gọi API thật)."""
from __future__ import annotations

import json

from agent.graph import AgentDeps
from agent.llm_wire import RouterDecisionPlanningWire, RouterDecisionWire, router_from_wire, router_output_model
from agent.planning import MAX_REPLANS, PlanStep
from agent.runner import AgentRunner
from agent.state import AgentLimits
from shared.models import ErrorCode, EventType, Intent, StopReason
from tests.agent_doubles import D, FakeClock, FakePlaneRead, FakeRecommender, InMemoryTraceSink, ScriptedLLM, T


def _run(llm, *, plane=None, planning=True, read_only=False, request='Có bao nhiêu project?', project_id=None,
         **limits):
    clock = FakeClock()
    plane = plane or FakePlaneRead(clock)
    sink = InMemoryTraceSink()
    deps = AgentDeps(plane=plane, llm=llm, clock=clock, recommender=FakeRecommender(clock),
                     limits=AgentLimits(planning_enabled=planning, read_only=read_only, **limits))
    state = AgentRunner(deps, trace_sink=sink).start_turn(thread_id='th-p', session_user_id='u-1', user_request=request,
                                                          project_id=project_id)
    return state, sink, plane


def P(*steps):
    return [PlanStep(step_id=s[0], goal=s[1], kind=s[2], status=s[3] if len(s) > 3 else 'TODO') for s in steps]


READ_PLAN = P(('s1', 'đọc danh sách project', 'READ'), ('s2', 'trả lời', 'ANSWER'))


def test_planning_off_keeps_v2_context_and_schema():
    llm = ScriptedLLM([D('ANSWER_READ_ONLY', 'x', intent=Intent.READ_ONLY, answer_text='Xin chào')])
    state, _, _ = _run(llm, planning=False, request='Xin chào')
    assert state.stop_reason == StopReason.ANSWER_READ_ONLY
    assert llm.contexts[0].planning is None and 'planning' not in json.loads(llm.contexts[0].to_prompt_json())
    assert router_output_model(llm.contexts[0]).__name__ == 'RouterDecision'


def test_simple_answer_needs_no_plan_when_enabled():
    llm = ScriptedLLM([D('ANSWER_READ_ONLY', 'x', intent=Intent.READ_ONLY, answer_text='Xin chào')])
    state, _, _ = _run(llm, request='Xin chào')
    assert state.stop_reason == StopReason.ANSWER_READ_ONLY
    assert llm.contexts[0].planning['policy'] and router_output_model(llm.contexts[0]).__name__ == 'RouterDecisionPlanned'


def test_tool_call_without_plan_is_rejected_then_planned_run_succeeds():
    llm = ScriptedLLM([
        T('list_projects'),                                                         # không có kế hoạch → bị chặn
        D('CALL_READ_TOOL', 'đọc', tool_name='list_projects', plan=READ_PLAN, plan_step_id='s1'),
        D('ANSWER_READ_ONLY', 'xong', intent=Intent.READ_ONLY, answer_text='Có 2 project',
          plan=P(('s1', 'đọc danh sách project', 'READ', 'DONE'), ('s2', 'trả lời', 'ANSWER', 'DOING'))),
    ])
    state, sink, plane = _run(llm)
    assert state.stop_reason == StopReason.ANSWER_READ_ONLY
    assert [m for m, _ in plane.calls] == ['list_projects']                       # đúng một lần đọc, sau khi có plan
    steps = sink.of('agent.step')
    assert steps[0].payload['guard_reason'] == 'PLAN_REQUIRED' and steps[0].payload['accepted'] is False
    assert steps[1].payload['plan'] == {'plan_step_id': 's1', 'plan_version': 1, 'replanned': False, 'plan_steps': 2}
    assert state.attempted_plan_steps == ['s1'] and state.plan_version == 1


def test_answer_blocked_while_tool_steps_open_and_done_must_be_real():
    llm = ScriptedLLM([
        D('ANSWER_READ_ONLY', 'đoán', intent=Intent.READ_ONLY, answer_text='Có 2 project', plan=READ_PLAN),
        D('ANSWER_READ_ONLY', 'đoán', intent=Intent.READ_ONLY, answer_text='Có 2 project',
          plan=P(('s1', 'đọc danh sách project', 'READ', 'DONE'), ('s2', 'trả lời', 'ANSWER'))),
        D('CALL_READ_TOOL', 'đọc', tool_name='list_projects', plan_step_id='s1'),
        D('ANSWER_READ_ONLY', 'xong', intent=Intent.READ_ONLY, answer_text='Có 2 project',
          plan=P(('s1', 'đọc danh sách project', 'READ', 'DONE'), ('s2', 'trả lời', 'ANSWER', 'DONE'))),
    ])
    state, sink, plane = _run(llm, max_non_progress_streak=5)
    codes = [e.payload['guard_reason'] for e in sink.of('agent.step')]
    assert codes[:3] == ['PLAN_INCOMPLETE', 'PLAN_DONE_UNVERIFIED', None]          # không kết luận khi chưa đọc;
    assert state.stop_reason == StopReason.ANSWER_READ_ONLY and len(plane.calls) == 1  # plan bước 1 được giữ lại


def test_plan_rejections_count_as_non_progress_under_v2_limit():
    llm = ScriptedLLM([T('list_projects')] * 3)                                     # cứ đi ngoài kế hoạch
    state, _, plane = _run(llm)
    assert state.stop_reason == StopReason.LIMIT_REACHED and state.limit_kind == 'non_progress'
    assert plane.calls == []                                                        # không bước nào ngoài kế hoạch chạy


def test_unexpected_observation_forces_replan_before_continuing():
    clock = FakeClock()
    plane = FakePlaneRead(clock)
    plane.errors['list_projects'] = [ErrorCode.TIMEOUT, ErrorCode.TIMEOUT]       # cả 2 lần thử lỗi → observation ERROR
    replanned = P(('s1', 'đọc danh sách project', 'READ', 'SKIPPED'), ('s3', 'nêu giới hạn', 'ANSWER'))

    def after_error(ctx):
        assert ctx.planning['replan_required'] and 'list_projects' in ctx.planning['replan_required']
        assert ctx.planning['plan'][0]['status'] == 'BLOCKED'
        return D('ANSWER_READ_ONLY', 'bỏ qua', intent=Intent.READ_ONLY, answer_text='Chưa đọc được dữ liệu.')

    llm = ScriptedLLM([
        D('CALL_READ_TOOL', 'đọc', tool_name='list_projects', plan=READ_PLAN, plan_step_id='s1'),
        after_error,                                                                 # tiếp tục không replan → chặn
        D('ANSWER_READ_ONLY', 'đổi kế hoạch', intent=Intent.READ_ONLY, answer_text='Chưa đọc được dữ liệu project.',
          plan=replanned, replan_reason='list_projects timeout sau retry; trả lời giới hạn thay vì đoán'),
    ])
    state, sink, _ = _run(llm, plane=plane)
    codes = [e.payload['guard_reason'] for e in sink.of('agent.step')]
    assert codes[1] == 'REPLAN_REQUIRED'
    assert state.stop_reason == StopReason.ANSWER_READ_ONLY and state.replan_count == 1
    assert state.replan_required is None and state.plan_version == 2
    assert sink.of('agent.step')[-1].payload['plan']['replanned'] is True


def test_off_plan_tool_needs_replan_and_replan_limit_stops():
    plan_b = lambda i: P((f'b{i}', f'đọc project lần {i}', 'READ'), ('z', 'trả lời', 'ANSWER'))  # noqa: E731
    script = [D('CALL_READ_TOOL', 'đọc', tool_name='list_projects', plan=READ_PLAN, plan_step_id='s2')]  # sai loại bước
    script += [D('CALL_READ_TOOL', 'đổi', tool_name='list_projects', plan=plan_b(i), plan_step_id=f'b{i}',
                 replan_reason=f'lý do {i}') for i in range(MAX_REPLANS + 2)]
    llm = ScriptedLLM(script)
    state, sink, _ = _run(llm, max_non_progress_streak=50)
    codes = [e.payload['guard_reason'] for e in sink.of('agent.step')]
    assert codes[0] == 'PLAN_STEP_MISMATCH'
    assert state.stop_reason == StopReason.LIMIT_REACHED and state.limit_kind == 'replan'
    assert state.replan_count == MAX_REPLANS


def test_read_only_entrypoint_blocks_proposal_and_ask():
    llm = ScriptedLLM([
        D('ASK_CLARIFY', 'hỏi', clarification_question='Project nào?'),
        D('BUILD_PROPOSAL', 'tạo', intent=Intent.CHAT_TO_WORK, project_id='proj-web',
          proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_UNAVAILABLE'}),
        D('ANSWER_READ_ONLY', 'phân tích', intent=Intent.READ_ONLY, answer_text='Không đủ bằng chứng (abstain).'),
    ])
    state, sink, plane = _run(llm, planning=False, read_only=True)
    codes = [e.payload['guard_reason'] for e in sink.of('agent.step')]
    assert codes[:2] == ['READ_ONLY_ENTRYPOINT', 'READ_ONLY_ENTRYPOINT']
    assert state.stop_reason == StopReason.ANSWER_READ_ONLY and state.draft_actions == []
    assert llm.contexts[0].read_only_entrypoint is True


def test_planning_wire_roundtrip_and_v2_wire_unchanged():
    base = dict(kind='CALL_READ_TOOL', decision_summary='đọc', intent='', project_id='', tool_name='list_projects',
                tool_args_json='{}', clarification_question='', missing_fields=[], answer_text='',
                asserts_absence=False, proposal_json='', working_notes='')
    assert 'plan_json' not in RouterDecisionWire.model_json_schema()['properties']
    w = RouterDecisionPlanningWire(**base, plan_json=json.dumps([s.model_dump() for s in READ_PLAN]),
                                   plan_step_id='s1', replan_reason='')
    d = router_from_wire(w)
    assert [s.step_id for s in d.plan] == ['s1', 's2'] and d.plan_step_id == 's1'
    schema = RouterDecisionPlanningWire.model_json_schema()
    assert set(schema['required']) == set(schema['properties'])                    # 0 optional
    assert router_from_wire(RouterDecisionWire(**base)).plan == []
    assert EventType.AGENT_STEP  # enum không đổi


def test_failed_tool_cannot_be_marked_done():
    clock = FakeClock()
    plane = FakePlaneRead(clock)
    plane.errors['list_projects'] = [
        ErrorCode.TIMEOUT, ErrorCode.TIMEOUT
    ]

    llm = ScriptedLLM([
        D('CALL_READ_TOOL', 'read',
          tool_name='list_projects',
          plan=READ_PLAN, plan_step_id='s1'),
        D('ANSWER_READ_ONLY', 'finish',
          intent=Intent.READ_ONLY,
          answer_text='Read failed.',
          plan=P(
              ('s1', 'doc project', 'READ', 'DONE'),
              ('s2', 'answer', 'ANSWER')
          ),
          replan_reason='Read timed out'),
        D('ANSWER_READ_ONLY', 'recover',
          intent=Intent.READ_ONLY,
          answer_text='Cannot verify projects.',
          plan=P(
              ('s1', 'doc project', 'READ', 'SKIPPED'),
              ('s2', 'answer', 'ANSWER')
          ),
          replan_reason='Read failed; report limitation')
    ])

    state, sink, _ = _run(llm, plane=plane)
    codes = [
        e.payload['guard_reason']
        for e in sink.of('agent.step')
    ]
    assert codes[1] == 'PLAN_DONE_UNVERIFIED'
    assert state.stop_reason == StopReason.ANSWER_READ_ONLY


def test_plan_checkpoint_roundtrip():
    from agent.checkpoint import checkpoint_allowlist, make_serializer

    assert PlanStep in checkpoint_allowlist()

    serde = make_serializer()
    restored = serde.loads_typed(
        serde.dumps_typed(READ_PLAN)
    )

    assert restored == READ_PLAN
    assert all(isinstance(s, PlanStep) for s in restored)


def test_pagination_needs_no_replan():
    plane = FakePlaneRead(FakeClock(), page_size=1)

    def next_page(ctx):
        assert not ctx.planning['replan_required']
        assert ctx.planning['plan'][0]['status'] == 'DOING'
        return D(
            'CALL_READ_TOOL', 'next page',
            tool_name='list_projects',
            tool_args={'page_cursor': '1'},
            plan_step_id='s1'
        )

    llm = ScriptedLLM([
        D('CALL_READ_TOOL', 'first page',
          tool_name='list_projects',
          plan=READ_PLAN, plan_step_id='s1'),
        next_page,
        D('ANSWER_READ_ONLY', 'finish',
          intent=Intent.READ_ONLY,
          answer_text='Co 2 project',
          plan=[
              READ_PLAN[0].model_copy(update={'status': 'DONE'}),
              READ_PLAN[1].model_copy(update={'status': 'DONE'})
          ])
    ])

    state, sink, _ = _run(llm, plane=plane)

    assert state.stop_reason == StopReason.ANSWER_READ_ONLY
    assert state.replan_count == 0
    assert len(plane.calls) == 2
    assert plane.calls[1][1]['page_cursor'] == '1'


def _batch_case(planning=True, fail=False):
    plane = FakePlaneRead(FakeClock())
    pid = 'proj-web'
    ids = [
        w['work_item_id']
        for w in plane.data['work_items'][pid][:2]
    ]
    assert len(ids) == 2

    plan = P(
        ('s1', 'Read two work items', 'READ'),
        ('s2', 'Answer', 'ANSWER')
    )

    if fail:
        plane.errors['get_work_item'] = [
            ErrorCode.TIMEOUT, ErrorCode.TIMEOUT
        ]

    def finish(ctx):
        if planning:
            assert bool(ctx.planning['replan_required']) == fail

        expected = [ids[0], ids[0]] if fail else ids
        actual = [
            args['work_item_id']
            for name, args in plane.calls
            if name == 'get_work_item'
        ]
        assert actual == expected

        if planning:
            final_plan = [
                plan[0].model_copy(update={
                    'status': 'SKIPPED' if fail else 'DONE'
                }),
                plan[1]
            ]
        else:
            final_plan = []

        return D(
            'ANSWER_READ_ONLY', 'finish',
            intent=Intent.READ_ONLY,
            answer_text='Read failed' if fail else 'Read complete',
            plan=final_plan,
            replan_reason='Read timed out' if fail else ''
        )

    llm = ScriptedLLM([
        D(
            'CALL_READ_TOOL', 'batch',
            tool_name='get_work_item',
            tool_args={'batch': [
                {'project_id': pid, 'work_item_id': i}
                for i in ids
            ]},
            plan=plan if planning else [],
            plan_step_id='s1' if planning else None
        ),
        finish
    ])

    state, _, _ = _run(
        llm, plane=plane,
        planning=planning, project_id=pid
    )

    assert state.stop_reason == StopReason.ANSWER_READ_ONLY
    assert len(llm.contexts) == 2
    assert not state.queued_reads
    assert state.tool_budget.used_tool_calls == (1 if fail else 2)


def test_batch_planning_success():
    _batch_case()


def test_batch_planning_timeout():
    _batch_case(fail=True)


def test_batch_planning_disabled():
    _batch_case(planning=False)


def test_same_structure_replan_counts():
    plane = FakePlaneRead(FakeClock())
    plane.errors['list_projects'] = [
        ErrorCode.TIMEOUT, ErrorCode.TIMEOUT
    ]

    def recover(ctx):
        assert ctx.planning['replan_required']

        return D(
            'ANSWER_READ_ONLY', 'recover',
            intent=Intent.READ_ONLY,
            answer_text='Cannot verify projects.',
            plan=[
                READ_PLAN[0].model_copy(
                    update={'status': 'SKIPPED'}
                ),
                READ_PLAN[1]
            ],
            replan_reason='Read failed; report limitation'
        )

    llm = ScriptedLLM([
        D(
            'CALL_READ_TOOL', 'read',
            tool_name='list_projects',
            plan=READ_PLAN,
            plan_step_id='s1'
        ),
        recover
    ])

    state, _, _ = _run(llm, plane=plane)

    assert state.stop_reason == StopReason.ANSWER_READ_ONLY
    assert state.replan_required is None
    assert state.replan_count == 1


def _f03_observation_case(status, record_mode):
    from agent.planning import observe_for_replan
    from agent.state import ObservedRecord, ToolCallRecord
    from shared.models import ToolObservation, Recommendation

    llm = ScriptedLLM([
        D('ANSWER_READ_ONLY', 'finish',
          intent=Intent.READ_ONLY, answer_text='Ready')
    ])
    state, _, _ = _run(llm)

    now = FakeClock().now()
    tool = 'recommend_assignees'
    call_id = 'f03-test-call'

    rec = Recommendation(
        recommendation_id='f03-test-rec',
        project_id='proj-web',
        requirements=['Python'],
        candidates=[],
        eligible_member_ids=[],
        evaluated_member_ids=[],
        data_complete=False,
        retrieval_coverage={
            'read_complete': False,
            'members_with_evidence': 0,
            'members_attempted': 0
        },
        limitations=['History unavailable'],
        model_version='mock',
        prompt_version='mock',
        embedding_model='mock',
        evidence_snapshot_at=now
    )

    obs = ToolObservation(
        tool_contract=tool,
        call_id=call_id,
        status=status,
        observed_at=now,
        complete=False,
        safe_error_code=(
            ErrorCode.TIMEOUT if status == 'ERROR' else None
        ),
        summary='F03 test observation'
    )

    call = ToolCallRecord(
        call_id=call_id,
        tool_contract=tool,
        args_key='f03-test',
        status=status,
        complete=False
    )

    records = {}
    if record_mode != 'missing':
        records[rec.recommendation_id] = ObservedRecord(
            kind='RECOMMENDATION',
            source_id=rec.recommendation_id,
            project_id=rec.project_id,
            call_id=(
                call_id if record_mode == 'valid'
                else 'old-call'
            ),
            tool_contract=tool,
            observed_at=now,
            attrs={'data_complete': False}
        )

    state = state.model_copy(update={
        'plan': P(('s1', 'Recommend members', 'F03', 'DOING')),
        'active_plan_step': 's1',
        'observations': [obs],
        'tool_calls': [call],
        'observed_records': records,
        'plan_observations_seen': 0,
        'replan_required': None
    })

    upd = observe_for_replan(state)
    expected_replan = (
        status == 'ERROR' or record_mode != 'valid'
    )

    assert bool(upd.get('replan_required')) == expected_replan
    assert upd['plan_observations_seen'] == 1

    if expected_replan:
        assert upd['plan'][0].status == 'BLOCKED'


def test_f03_incomplete_valid():
    _f03_observation_case('INCOMPLETE', 'valid')


def test_f03_incomplete_missing():
    _f03_observation_case('INCOMPLETE', 'missing')


def test_f03_incomplete_old_record():
    _f03_observation_case('INCOMPLETE', 'old')


def test_f03_error_requires_replan():
    _f03_observation_case('ERROR', 'missing')


def test_proposal_requires_matching_plan_step():
    from agent.planning import check_plan

    llm = ScriptedLLM([
        D('ANSWER_READ_ONLY', 'finish',
          intent=Intent.READ_ONLY, answer_text='Ready')
    ])
    state, _, _ = _run(llm)

    plan = P(('s1', 'Answer user', 'ANSWER'))

    decision = D(
        'ANSWER_READ_ONLY', 'finish',
        intent=Intent.READ_ONLY,
        answer_text='Ready',
        plan=plan,
        plan_step_id='s1'
    ).model_copy(update={'kind': 'BUILD_PROPOSAL'})

    reason, _, _ = check_plan(decision, state)
    assert reason is not None
    assert reason.startswith('PLAN_STEP_MISMATCH')


def test_proposal_matching_plan_step_allowed():
    from agent.planning import check_plan

    llm = ScriptedLLM([
        D('ANSWER_READ_ONLY', 'finish',
          intent=Intent.READ_ONLY, answer_text='Ready')
    ])
    state, _, _ = _run(llm)

    plan = P(('s1', 'Build proposal', 'PROPOSE'))

    decision = D(
        'ANSWER_READ_ONLY', 'finish',
        intent=Intent.READ_ONLY,
        answer_text='Ready',
        plan=plan,
        plan_step_id='s1'
    ).model_copy(update={'kind': 'BUILD_PROPOSAL'})

    reason, adopt, _ = check_plan(decision, state)

    assert reason is None
    assert adopt['plan'] == plan


def test_continuation_resets_replan_budget():
    from agent.graph import _Nodes, AgentDeps
    from agent.state import AgentLimits

    llm = ScriptedLLM([
        D('ANSWER_READ_ONLY', 'finish',
          intent=Intent.READ_ONLY, answer_text='Ready')
    ])
    state, _, plane = _run(llm)

    state = state.model_copy(update={
        'plan': READ_PLAN,
        'plan_version': 5,
        'replan_count': 4,
        'replan_required': 'Read failed'
    })

    nodes = _Nodes(AgentDeps(
        plane=plane,
        llm=llm,
        clock=FakeClock(),
        limits=AgentLimits(planning_enabled=True)
    ))

    upd = nodes.start_continuation(state)
    resumed = state.model_copy(update=upd)

    assert resumed.run_id != state.run_id
    assert resumed.parent_run_id == state.run_id
    assert resumed.plan == state.plan
    assert resumed.plan_version == 5
    assert resumed.replan_required == 'Read failed'
    assert resumed.replan_count == 0


def test_planning_interrupt_resume():
    from agent.ports import UserReply
    from agent.ids import new_id
    from shared.models import WaitState

    clock = FakeClock()
    plane = FakePlaneRead(clock)

    plan = P(
        ('s1', 'Clarify request', 'ASK'),
        ('s2', 'Answer user', 'ANSWER')
    )

    revised = P(
        ('s1', 'Clarify project', 'ASK'),
        ('s2', 'Answer user', 'ANSWER')
    )

    def finish(ctx):
        assert ctx.planning['replans_used'] == 0
        assert ctx.planning['plan_version'] == 2
        assert ctx.planning['plan'][0]['goal'] == 'Clarify project'

        return D(
            'ANSWER_READ_ONLY', 'finish',
            intent=Intent.READ_ONLY,
            answer_text='Understood'
        )

    llm = ScriptedLLM([
        D(
            'CALL_READ_TOOL', 'invalid step',
            tool_name='list_projects',
            plan=plan, plan_step_id='s1'
        ),
        D(
            'ASK_CLARIFY', 'clarify',
            clarification_question='Which project?',
            plan=revised,
            replan_reason='Need project clarification'
        ),
        finish
    ])

    runner = AgentRunner(AgentDeps(
        plane=plane, llm=llm, clock=clock,
        limits=AgentLimits(planning_enabled=True)
    ))

    before = runner.start_turn(
        thread_id='th-resume-plan',
        session_user_id='u-1',
        user_request='Help me with a project'
    )

    assert before.wait_state == WaitState.WAIT_USER
    assert before.replan_count == 1

    reply = UserReply(
        reply_id=new_id(),
        clarification_id=before.pending_clarification_id,
        text='Web project',
        received_at=clock.now()
    )

    result = runner.resume_user_reply(
        thread_id=before.thread_id,
        session_user_id='u-1',
        reply=reply
    )

    assert result.status == 'RESUMED'

    after = result.state
    assert after.thread_id == before.thread_id
    assert after.run_id != before.run_id
    assert after.parent_run_id == before.run_id
    assert after.plan == before.plan
    assert after.replan_count == 0
    assert after.stop_reason == StopReason.ANSWER_READ_ONLY
    assert after.user_turns[-1].text == 'Web project'
    assert not plane.calls



def test_verified_read_auto_done_without_resending_plan():
    def finish(ctx):
        assert ctx.planning["plan"][0]["status"] == "DONE"
        assert ctx.planning["plan"][0]["goal"] == READ_PLAN[0].goal
        assert ctx.planning["plan_version"] == 1
        assert ctx.planning["replans_used"] == 0
        assert "s1" in ctx.planning["verified_steps"]

        return D(
            "ANSWER_READ_ONLY", "finish",
            intent=Intent.READ_ONLY,
            answer_text="There are 2 projects."
        )

    llm = ScriptedLLM([
        D(
            "CALL_READ_TOOL", "read",
            tool_name="list_projects",
            plan=READ_PLAN, plan_step_id="s1"
        ),
        finish
    ])

    state, sink, plane = _run(llm)

    assert state.stop_reason == StopReason.ANSWER_READ_ONLY
    assert state.plan[0].status == "DONE"
    assert state.replan_count == 0
    assert len(llm.contexts) == 2
    assert len(plane.calls) == 1
    assert all(
        e.payload["accepted"]
        for e in sink.of("agent.step")
    )


def test_verified_read_auto_done_only_after_final_page():
    plane = FakePlaneRead(FakeClock(), page_size=1)

    def next_page(ctx):
        assert ctx.planning["plan"][0]["status"] == "DOING"
        assert "s1" not in ctx.planning["verified_steps"]

        return D(
            "CALL_READ_TOOL", "next page",
            tool_name="list_projects",
            tool_args={"page_cursor": "1"},
            plan_step_id="s1"
        )

    def finish(ctx):
        assert ctx.planning["plan"][0]["status"] == "DONE"
        assert "s1" in ctx.planning["verified_steps"]

        return D(
            "ANSWER_READ_ONLY", "finish",
            intent=Intent.READ_ONLY,
            answer_text="There are 2 projects."
        )

    llm = ScriptedLLM([
        D(
            "CALL_READ_TOOL", "read",
            tool_name="list_projects",
            plan=READ_PLAN, plan_step_id="s1"
        ),
        next_page,
        finish
    ])

    state, _, _ = _run(llm, plane=plane)

    assert state.stop_reason == StopReason.ANSWER_READ_ONLY
    assert state.replan_count == 0
    assert len(plane.calls) == 2
    assert len(llm.contexts) == 3


def test_premature_proposal_done_not_adopted():
    from agent.planning import check_plan

    llm = ScriptedLLM([
        D('ANSWER_READ_ONLY', 'finish',
          intent=Intent.READ_ONLY, answer_text='Ready')
    ])
    state, _, _ = _run(llm)

    plan = P(
        ('s1', 'Read project', 'READ', 'DONE'),
        ('s2', 'Analyze', 'ANALYZE', 'DONE'),
        ('s3', 'Build proposal', 'PROPOSE', 'TODO')
    )

    state = state.model_copy(update={
        'plan': plan,
        'plan_version': 1,
        'verified_plan_steps': {
            's1': ['READ', 'Read project']
        }
    })

    premature = [
        *plan[:2],
        plan[2].model_copy(update={'status': 'DONE'})
    ]

    decision = D(
        'BUILD_PROPOSAL', 'propose',
        intent=Intent.CHAT_TO_WORK,
        project_id='proj-web',
        proposal={
            'assignment_resolution': 'UNASSIGNED',
            'f03_skip_reason': 'F03_UNAVAILABLE'
        },
        plan=premature,
        plan_step_id='s3'
    )

    reason, adopt, execute = check_plan(decision, state)

    assert reason is not None
    assert adopt == {}
    assert execute == {}
    assert state.plan[2].status == 'TODO'

    corrected = decision.model_copy(update={'plan': []})
    reason, _, _ = check_plan(corrected, state)

    assert reason is None
