"""H2 — WAIT_USER interrupt/resume + SQLite checkpoint + restart (SPEC v7.2 §3, §6.1; docs/04; A15 phần Agent).

Quyết định MVP của Leader (không phải quy định gốc SPEC): cùng thread_id, run_id continuation mới, giữ ngữ cảnh,
ngân sách mới mỗi continuation, tối đa 3 lần làm rõ mỗi thread.
LLM/Plane/F03 là test double → MOCK PASS. Checkpoint SQLite là thật (file tạm), restart là process thật.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from datetime import timedelta
from pathlib import Path

import pytest

from agent.checkpoint import open_sqlite_checkpointer
from agent.graph import AgentDeps
from agent.ports import UserReply
from agent.runner import AgentRunner, ThreadBusyError
from shared.models import AssignmentResolution, ErrorCode, Intent, StopReason, ToolBudget, WaitState
from tests.agent_doubles import D, FakeClock, FakePlaneRead, FakeRecommender, InMemoryTraceSink, ScriptedLLM, T

ROOT = Path(__file__).resolve().parents[1]
REQ = 'Tạo task "API quên mật khẩu" trong TaskMate Web, giao cho Nam'

ASK_ROUND_1 = [D('RUN_F05_EXTRACTION', 'trích'), T('list_members', project_id='proj-web'),
               D('ASK_CLARIFY', 'trùng tên', clarification_question='Bạn muốn giao cho Nguyễn Văn Nam hay Trần Hoài Nam?',
                 missing_fields=['assignee'])]
AFTER_REPLY = [D('RUN_F05_EXTRACTION', 'trích lại với câu trả lời'), T('search_work_items', project_id='proj-web', query='mật khẩu'),
               D('BUILD_PROPOSAL', 'giao người đã chọn', intent=Intent.CHAT_TO_WORK,
                 proposal={'assignee_member_id': 'mem-nam-2', 'assignment_resolution': 'EXPLICIT_RESOLVED'})]
F05_NAM = {'title': 'API quên mật khẩu', 'assignee_text': 'Nam'}
F05_NAM2 = {'title': 'API quên mật khẩu', 'assignee_text': 'Trần Hoài Nam'}


def make_runner(llm, clock=None, checkpointer=None, sink=None):
    clock = clock or FakeClock()
    deps = AgentDeps(plane=FakePlaneRead(clock), llm=llm, clock=clock, recommender=FakeRecommender(clock))
    return AgentRunner(deps, trace_sink=sink or InMemoryTraceSink(), checkpointer=checkpointer), clock


def reply_for(state, text='Trần Hoài Nam', reply_id='rep-1', clock=None):
    return UserReply(clarification_id=state.pending_clarification_id, reply_id=reply_id, text=text,
                     received_at=(clock.now() if clock else FakeClock().now()))


def start(runner, thread='th-1', user='u-ngan', request=REQ):
    return runner.start_turn(thread_id=thread, session_user_id=user, user_request=request, project_id='proj-web')


# ============================================================================ interrupt + payload


def test_ask_clarify_interrupts_with_versioned_payload_and_ends_run_with_wait_state():
    runner, _ = make_runner(ScriptedLLM(ASK_ROUND_1, [F05_NAM]))
    s = start(runner)
    assert s.wait_state == WaitState.WAIT_USER and s.stop_reason is None and s.pending_clarification_id
    snap = runner.graph.get_state({'configurable': {'thread_id': 'th-1'}})
    assert snap.next == ('wait_user',)
    payload = snap.tasks[0].interrupts[0].value
    assert payload['schema'] == 'wi09.wait_user.v1' and payload['kind'] == 'WAIT_USER'
    assert payload['clarification_id'] == s.pending_clarification_id and payload['run_id'] == s.run_id
    assert payload['missing_fields'] == ['assignee'] and payload['clarification_round'] == 1
    finished = runner.sink.of('agent.run.finished')
    assert len(finished) == 1 and finished[0].payload['wait_state'] == 'WAIT_USER' and 'stop_reason' not in finished[0].payload


# ============================================================================ resume


def test_resume_continues_same_thread_new_run_keeps_context_new_budget():
    llm = ScriptedLLM(ASK_ROUND_1, [F05_NAM])
    runner, clock = make_runner(llm)
    s1 = start(runner)
    clock.advance(10_000)  # thời gian chờ người dùng không tính vào ngân sách Agent
    llm.extend(AFTER_REPLY, [F05_NAM2])
    res = runner.resume_user_reply(thread_id='th-1', session_user_id='u-ngan', reply=reply_for(s1, clock=clock))
    s2 = res.state
    assert res.status == 'RESUMED'
    assert s2.thread_id == s1.thread_id and s2.run_id != s1.run_id and s2.parent_run_id == s1.run_id
    assert s2.tool_budget.run_id == s2.run_id and s2.tool_budget.used_tool_calls == 1  # chỉ search ở run mới
    assert s2.active_elapsed_ms < 60_000
    assert any(r.source_id == 'mem-nam-2' for r in s2.observed_records.values())  # ngữ cảnh run trước còn nguyên
    assert [t.text for t in s2.user_turns] == ['Trần Hoài Nam'] and s2.messages[-1].content_ref == 'user_turn:rep-1'
    assert 'Trần Hoài Nam' in llm.f05_inputs[-1] and REQ in llm.f05_inputs[-1]
    a = s2.draft_actions[0]
    assert a.payload.assignee_ids == ['mem-nam-2'] and a.assignment_resolution == AssignmentResolution.EXPLICIT_RESOLVED
    assert s2.stop_reason == StopReason.BLOCKED and s2.wait_state == WaitState.NONE  # fail closed (F07 chưa nối)
    started = runner.sink.of('agent.run.started')
    assert [e.payload['trigger'] for e in started] == ['USER_REQUEST', 'USER_REPLY']
    assert started[1].payload['continuation_of'] == s1.run_id and started[1].run_id == s2.run_id
    assert len({e.event_id for e in runner.sink.events}) == len(runner.sink.events)


def test_duplicate_reply_is_idempotent_and_not_rerun():
    llm = ScriptedLLM(ASK_ROUND_1, [F05_NAM])
    runner, clock = make_runner(llm)
    s1 = start(runner)
    llm.extend(AFTER_REPLY, [F05_NAM2])
    reply = reply_for(s1, clock=clock)
    first = runner.resume_user_reply(thread_id='th-1', session_user_id='u-ngan', reply=reply)
    calls_after_first = len(llm.contexts)
    n_events = len(runner.sink.events)
    again = runner.resume_user_reply(thread_id='th-1', session_user_id='u-ngan', reply=reply)
    assert first.status == 'RESUMED' and again.status == 'ALREADY_PROCESSED'
    assert len(llm.contexts) == calls_after_first and len(runner.sink.events) == n_events
    assert again.state.draft_actions[0].action_id == first.state.draft_actions[0].action_id


@pytest.mark.parametrize('mutate,reason', [
    (lambda r: r.model_copy(update={'clarification_id': '018f0000-0000-7000-8000-000000000000'}), 'clarification_id'),
])
def test_resume_rejected_when_clarification_id_mismatch(mutate, reason):
    runner, clock = make_runner(ScriptedLLM(ASK_ROUND_1, [F05_NAM]))
    s1 = start(runner)
    res = runner.resume_user_reply(thread_id='th-1', session_user_id='u-ngan', reply=mutate(reply_for(s1, clock=clock)))
    assert res.status == 'REJECTED' and reason in res.reason
    assert runner.get_state('th-1').wait_state == WaitState.WAIT_USER  # vẫn chờ, không mất câu hỏi


def test_resume_rejected_for_other_actor_unknown_thread_and_non_waiting_thread():
    runner, clock = make_runner(ScriptedLLM(ASK_ROUND_1 + [D('ANSWER_READ_ONLY', 'x', answer_text='x')], [F05_NAM]))
    s1 = start(runner)
    assert runner.resume_user_reply(thread_id='th-1', session_user_id='u-khac', reply=reply_for(s1, clock=clock)).status == 'REJECTED'
    assert runner.resume_user_reply(thread_id='th-none', session_user_id='u-ngan', reply=reply_for(s1, clock=clock)).status == 'REJECTED'
    start(runner, thread='th-2', request='Xin chào')
    res = runner.resume_user_reply(thread_id='th-2', session_user_id='u-ngan', reply=reply_for(s1, reply_id='rep-x', clock=clock))
    assert res.status == 'REJECTED' and 'WAIT_USER' in res.reason


def test_start_turn_on_waiting_thread_is_refused():
    runner, _ = make_runner(ScriptedLLM(ASK_ROUND_1, [F05_NAM]))
    start(runner)
    with pytest.raises(ThreadBusyError):
        start(runner)


def test_max_three_clarifications_per_thread_then_limit_reached():
    ask = D('ASK_CLARIFY', 'hỏi', clarification_question='Bạn nói rõ hơn?')
    llm = ScriptedLLM([ask])
    runner, clock = make_runner(llm)
    s = start(runner, request='Làm cái đó')
    for i in range(3):
        llm.extend([ask])
        res = runner.resume_user_reply(thread_id='th-1', session_user_id='u-ngan',
                                       reply=reply_for(s, text=f'trả lời {i}', reply_id=f'rep-{i}', clock=clock))
        s = res.state
    assert s.clarification_rounds == 3
    assert s.stop_reason == StopReason.LIMIT_REACHED and s.limit_kind == 'clarification_rounds'
    assert s.wait_state == WaitState.NONE


# ============================================================================ Codex vòng 2 — A1: actor trước mọi thứ


def test_A1_wrong_actor_gets_no_state_and_no_events_for_new_reply():
    runner, clock = make_runner(ScriptedLLM(ASK_ROUND_1, [F05_NAM]))
    s1 = start(runner)
    calls_before = runner.sink.emit_calls
    res = runner.resume_user_reply(thread_id='th-1', session_user_id='u-khac', reply=reply_for(s1, clock=clock))
    assert res.status == 'REJECTED' and res.state is None
    assert runner.sink.emit_calls == calls_before


def test_A1_wrong_actor_gets_no_state_and_no_events_for_processed_reply():
    llm = ScriptedLLM(ASK_ROUND_1, [F05_NAM])
    runner, clock = make_runner(llm)
    s1 = start(runner)
    llm.extend(AFTER_REPLY, [F05_NAM2])
    reply = reply_for(s1, clock=clock)
    assert runner.resume_user_reply(thread_id='th-1', session_user_id='u-ngan', reply=reply).status == 'RESUMED'
    calls_before = runner.sink.emit_calls
    res = runner.resume_user_reply(thread_id='th-1', session_user_id='u-khac', reply=reply)  # reply_id đã xử lý
    assert res.status == 'REJECTED' and res.state is None and res.reason == 'actor không có quyền với thread'
    assert runner.sink.emit_calls == calls_before


# ============================================================================ Codex vòng 2 — A4: crash giữa wait_user và continuation


_CRASH_PHASE = textwrap.dedent('''
    import json, os, sys
    sys.path.insert(0, {root!r})
    import agent.trace as tr
    from agent.checkpoint import open_sqlite_checkpointer
    from agent.graph import AgentDeps
    from agent.ports import UserReply
    from agent.runner import AgentRunner
    from tests.agent_doubles import FakeClock, FakePlaneRead, FakeRecommender, InMemoryTraceSink, ScriptedLLM
    from tests.test_agent_resume_sqlite import AFTER_REPLY, F05_NAM2
    db, cid = sys.argv[1], sys.argv[2]
    real = tr.run_started
    def crash(*a, **kw):
        if kw.get('trigger') == 'USER_REPLY':
            os._exit(3)  # process chết NGAY sau khi wait_user đã lưu reply, trước khi continuation hoàn tất
        return real(*a, **kw)
    tr.run_started = crash
    clock = FakeClock()
    deps = AgentDeps(plane=FakePlaneRead(clock), llm=ScriptedLLM(AFTER_REPLY, [F05_NAM2]), clock=clock,
                     recommender=FakeRecommender(clock))
    runner = AgentRunner(deps, trace_sink=InMemoryTraceSink(), checkpointer=open_sqlite_checkpointer(db))
    runner.resume_user_reply(thread_id='th-restart', session_user_id='u-ngan',
                             reply=UserReply(clarification_id=cid, reply_id='rep-restart', text='Trần Hoài Nam',
                                             received_at=clock.now()))
    print('NOT CRASHED')
''')


def test_A4_crash_between_wait_user_and_continuation_recovers_once(tmp_path):
    db = str(tmp_path / 'agent_checkpoints.sqlite3')
    p1 = _run_phase(tmp_path, '1', db)
    crash_script = tmp_path / 'crash.py'
    crash_script.write_text(_CRASH_PHASE.format(root=str(ROOT)), encoding='utf-8')
    proc = subprocess.run([sys.executable, str(crash_script), db, p1['clarification_id']], cwd=str(ROOT), capture_output=True,
                          text=True, encoding='utf-8', env={**os.environ, 'PYTHONIOENCODING': 'utf-8'}, timeout=120)
    assert proc.returncode == 3, proc.stdout + proc.stderr
    p2 = _run_phase(tmp_path, '2', db, p1['clarification_id'], p1['run_id'])  # gửi lại CÙNG reply sau restart
    assert p2['status'] == 'RESUMED' and p2['assignee_ids'] == ['mem-nam-2'] and p2['stop_reason'] == 'BLOCKED'
    assert p2['user_turns'] == 1 and p2['continuations'] == 1 and p2['parent_run_id'] == p1['run_id']
    p3 = _run_phase(tmp_path, '2', db, p1['clarification_id'], p1['run_id'])  # lần nữa: đã hoàn tất → không chạy lại
    assert p3['status'] == 'ALREADY_PROCESSED' and p3['run_id'] == p2['run_id']


# ============================================================================ B3 vòng 2: lời làm rõ thay đổi ý định để trống assignee


def test_B3r2_clarification_reply_overrides_earlier_leave_unassigned():
    leave_claim = {'title': 'Task X', 'assignee_directive': 'LEAVE_UNASSIGNED',
                   'field_evidence': [{'field': 'assignee_directive', 'quote': 'để trống người thực hiện'}]}
    skip = D('BUILD_PROPOSAL', 'để trống', intent=Intent.CHAT_TO_WORK,
             proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'USER_REQUESTED_UNASSIGNED'})
    llm = ScriptedLLM([D('RUN_F05_EXTRACTION', 'trích'),
                       D('ASK_CLARIFY', 'hỏi hạn', clarification_question='Hạn của task là khi nào?', missing_fields=['due_date'])],
                      [leave_claim])
    runner, clock = make_runner(llm)
    s1 = start(runner, request='Tạo task X, tạm để trống người thực hiện')
    assert s1.f05_extraction.assignee_directive == 'LEAVE_UNASSIGNED'
    llm.extend([T('search_work_items', project_id='proj-web', query='task'),
                skip,                                             # dùng kết quả F05 CŨ sau khi có lời làm rõ → bị chặn
                D('RUN_F05_EXTRACTION', 'trích lại'),
                skip,                                             # LLM vẫn khai để trống → lời làm rõ mới đã đổi ý
                T('recommend_assignees', project_id='proj-web'),
                D('BUILD_PROPOSAL', 'gợi ý', intent=Intent.CHAT_TO_WORK, proposal={'assignment_resolution': 'RECOMMENDED'})],
               [leave_claim])
    res = runner.resume_user_reply(thread_id='th-1', session_user_id='u-ngan',
                                   reply=reply_for(s1, text='À thôi, gợi ý người phù hợp giúp mình nhé', clock=clock))
    s2 = res.state
    rejected = [e.payload['guard_reason'] for e in runner.sink.of('agent.step')
                if e.run_id == s2.run_id and not e.payload['accepted']]
    # lần 1: F05 cũ (trước lời làm rõ) → PROPOSAL_F05_STALE; lần 2: F05 mới nhưng ý định đã đổi → F03_SKIP_REASON_INVALID
    assert rejected == ['PROPOSAL_F05_STALE', 'F03_SKIP_REASON_INVALID']
    assert s2.f05_extraction.assignee_directive != 'LEAVE_UNASSIGNED'
    assert s2.draft_actions[0].assignment_resolution == AssignmentResolution.RECOMMENDED


# ============================================================================ B1 vòng 3: thu hồi deadline qua WAIT_USER


def test_B1r3_no_deadline_reply_clears_previous_deadline_after_resume():
    with_deadline = {'title': 'Task X', 'due_date': '2026-11-30',
                     'field_evidence': [{'field': 'due_date', 'quote': 'hạn 30/11/2026'}]}
    llm = ScriptedLLM([D('RUN_F05_EXTRACTION', 'trích'),
                       D('ASK_CLARIFY', 'hỏi thêm', clarification_question='Bạn muốn thêm gì không?', missing_fields=['description'])],
                      [with_deadline])
    runner, clock = make_runner(llm)
    s1 = start(runner, request='Tạo task X hạn 30/11/2026, tạm để trống người thực hiện')
    assert s1.f05_extraction.due_date is not None
    propose = D('BUILD_PROPOSAL', 'đề xuất', intent=Intent.CHAT_TO_WORK,
                proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_FAILED'})
    llm.extend([T('search_work_items', project_id='proj-web', query='task'),
                propose,                                           # F05 CŨ (còn deadline) → bị chặn: F05 chưa cập nhật
                D('RUN_F05_EXTRACTION', 'trích lại'),
                T('recommend_assignees', project_id='proj-web'),
                D('BUILD_PROPOSAL', 'đề xuất', intent=Intent.CHAT_TO_WORK, proposal={'assignment_resolution': 'RECOMMENDED'})],
               [with_deadline])                                    # LLM vẫn khai deadline cũ
    res = runner.resume_user_reply(thread_id='th-1', session_user_id='u-ngan',
                                   reply=reply_for(s1, text='No deadline please.', clock=clock))
    s2 = res.state
    rejected = [e.payload['guard_reason'] for e in runner.sink.of('agent.step') if e.run_id == s2.run_id and not e.payload['accepted']]
    assert rejected == ['PROPOSAL_F05_STALE']
    assert s2.f05_extraction.due_date is None and 'due_date' in s2.f05_extraction.dropped_fields
    assert s2.draft_actions[0].payload.due_date is None and s2.f05_result.extracted_draft.due_date is None


# ============================================================================ SELF-REVIEW SR3: recommendation F03 cũ sau lời làm rõ


def test_SR3_recommendation_for_old_draft_not_used_after_clarification():
    llm = ScriptedLLM([D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', project_id='proj-web', query='api'),
                       T('recommend_assignees', project_id='proj-web'),
                       D('ASK_CLARIFY', 'hỏi', clarification_question='Task cụ thể là gì?', missing_fields=['title'])],
                      [{'title': 'API đăng nhập'}])
    runner, clock = make_runner(llm)
    s1 = start(runner, request='Tạo task API')
    recommend = D('BUILD_PROPOSAL', 'gợi ý', intent=Intent.CHAT_TO_WORK, proposal={'assignment_resolution': 'RECOMMENDED'})
    llm.extend([D('RUN_F05_EXTRACTION', 'trích lại'),
                T('search_work_items', project_id='proj-web', query='mobile'),  # C3: kiểm tra trùng cho draft mới
                recommend,                                         # recommendation cũ → bị chặn
                T('recommend_assignees', project_id='proj-web'),   # được phép gọi lại F03 với draft mới
                recommend],
               [{'title': 'Thiết kế giao diện mobile'}])
    res = runner.resume_user_reply(thread_id='th-1', session_user_id='u-ngan',
                                   reply=reply_for(s1, text='À, task là thiết kế giao diện mobile', clock=clock))
    s2 = res.state
    rejected = [e.payload['guard_reason'] for e in runner.sink.of('agent.step') if e.run_id == s2.run_id and not e.payload['accepted']]
    assert rejected == ['F03_REQUIRED']
    calls = runner.deps.recommender.calls
    assert [c.work_item_draft.title for c in calls] == ['API đăng nhập', 'Thiết kế giao diện mobile']
    a = s2.draft_actions[0]
    assert a.payload.title == 'Thiết kế giao diện mobile' and a.recommendation_id == s2.recommendation.recommendation_id
    assert s2.f03_outcome.recommendation_id == a.recommendation_id


# ============================================================================ Codex PR-gate: C1–C4 (graph + resume)


def _resume(runner, s1, clock, text):
    res = runner.resume_user_reply(thread_id='th-1', session_user_id='u-ngan', reply=reply_for(s1, text=text, clock=clock))
    s2 = res.state
    rejected = [e.payload['guard_reason'] for e in runner.sink.of('agent.step') if e.run_id == s2.run_id and not e.payload['accepted']]
    return s2, rejected


RECOMMENDED = D('BUILD_PROPOSAL', 'gợi ý', intent=Intent.CHAT_TO_WORK, proposal={'assignment_resolution': 'RECOMMENDED'})
ASK = D('ASK_CLARIFY', 'hỏi', clarification_question='Còn gì cần chỉnh không?', missing_fields=['description'])


def test_C1_leave_priority_deadline_blank_after_wait_user():
    v1 = {'title': 'Task X', 'priority': 'high', 'due_date': '2026-11-30',
          'field_evidence': [{'field': 'priority', 'quote': 'ưu tiên cao'}, {'field': 'due_date', 'quote': 'hạn 30/11/2026'}]}
    llm = ScriptedLLM([D('RUN_F05_EXTRACTION', 'trích'), ASK], [v1])
    runner, clock = make_runner(llm)
    s1 = start(runner, request='Tạo task X ưu tiên cao, hạn 30/11/2026')
    assert s1.f05_extraction.priority is not None and s1.f05_extraction.due_date is not None
    llm.extend([D('RUN_F05_EXTRACTION', 'trích lại'), T('search_work_items', project_id='proj-web', query='task'),
                T('recommend_assignees', project_id='proj-web'), RECOMMENDED], [v1])  # LLM vẫn khai giá trị cũ
    s2, _ = _resume(runner, s1, clock, 'Please leave the priority/deadline blank.')
    ex, a = s2.f05_extraction, s2.draft_actions[0]
    assert ex.priority is None and ex.due_date is None and {'priority', 'due_date'} <= set(ex.dropped_fields)
    assert a.payload.priority is None and a.payload.due_date is None
    assert runner.deps.recommender.calls[-1].work_item_draft.priority is None  # F03 nhận draft đã thu hồi


def test_C2_unassign_linh_after_wait_user_never_assigns_linh():
    v1 = {'title': 'Task X', 'assignee_text': 'Linh'}
    llm = ScriptedLLM([D('RUN_F05_EXTRACTION', 'trích'), T('list_members', project_id='proj-web'), ASK], [v1])
    runner, clock = make_runner(llm)
    s1 = start(runner, request='Tạo task X, giao cho Linh')
    keep_linh = D('BUILD_PROPOSAL', 'giao Linh', intent=Intent.CHAT_TO_WORK,
                  proposal={'assignee_member_id': 'mem-linh', 'assignment_resolution': 'EXPLICIT_RESOLVED'})
    llm.extend([D('RUN_F05_EXTRACTION', 'trích lại'), T('search_work_items', project_id='proj-web', query='task'), keep_linh,
                T('recommend_assignees', project_id='proj-web'), RECOMMENDED], [v1])  # LLM vẫn khai Linh
    s2, rejected = _resume(runner, s1, clock, 'Actually, unassign Linh from this task.')
    assert rejected == ['ASSIGNEE_MUST_BE_EMPTY']
    a = s2.draft_actions[0]
    assert a.payload.assignee_ids is None and a.assignment_resolution == AssignmentResolution.RECOMMENDED
    assert s2.f05_extraction.assignee_text is None and s2.f03_outcome.status == 'RECOMMENDED'


def test_C3_duplicate_search_of_old_draft_not_reused_after_title_change():
    llm = ScriptedLLM([D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', project_id='proj-web', query='đăng nhập'), ASK],
                      [{'title': 'API đăng nhập JWT'}])
    runner, clock = make_runner(llm)
    s1 = start(runner, request='Tạo task API đăng nhập JWT')
    llm.extend([D('RUN_F05_EXTRACTION', 'trích lại'), T('recommend_assignees', project_id='proj-web'),
                RECOMMENDED,                                                          # dùng search của draft cũ → bị chặn
                T('search_work_items', project_id='proj-web', query='đăng nhập'),     # cùng tham số, draft mới → được phép
                RECOMMENDED],
               [{'title': 'Thiết kế giao diện mobile', 'description': 'màn hình đăng nhập mobile'}])
    s2, rejected = _resume(runner, s1, clock, 'À, task là thiết kế giao diện mobile cho màn hình đăng nhập')
    assert rejected == ['PROPOSAL_NO_DUP_CHECK']
    a = s2.draft_actions[0]
    assert a.payload.title == 'Thiết kế giao diện mobile' and a.read_complete is True
    searches = [c for c in s2.tool_calls if c.tool_contract == 'search_work_items']
    assert len(searches) == 2 and searches[0].draft_fp != searches[1].draft_fp


def test_C3_scope_deadline_only_change_keeps_duplicate_evidence_but_refreshes_f03():
    v1 = {'title': 'API đăng nhập JWT'}
    v2 = {'title': 'API đăng nhập JWT', 'due_date': '2026-11-30', 'field_evidence': [{'field': 'due_date', 'quote': 'hạn 30/11/2026'}]}
    llm = ScriptedLLM([D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', project_id='proj-web', query='đăng nhập'),
                       T('recommend_assignees', project_id='proj-web'), ASK], [v1])
    runner, clock = make_runner(llm)
    s1 = start(runner, request='Tạo task API đăng nhập JWT')
    llm.extend([D('RUN_F05_EXTRACTION', 'trích lại'), RECOMMENDED,           # search cũ vẫn hợp lệ; gợi ý F03 cũ thì không
                T('recommend_assignees', project_id='proj-web'), RECOMMENDED], [v2])
    s2, rejected = _resume(runner, s1, clock, 'Thêm hạn 30/11/2026 nhé')
    assert rejected == ['F03_REQUIRED']  # không có PROPOSAL_NO_DUP_CHECK: tiêu đề/mô tả không đổi
    assert s2.draft_actions[0].read_complete is True and s2.draft_actions[0].payload.due_date is not None
    assert runner.deps.recommender.calls[-1].work_item_draft.due_date is not None


def test_C3_duplicate_candidate_must_come_from_current_draft_evidence_sqlite(tmp_path):
    from tests.agent_doubles import load_fixture
    db = tmp_path / 'agent_checkpoints.sqlite3'
    llm1 = ScriptedLLM([D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', project_id='proj-web', query=None), ASK],
                       [{'title': 'API đăng nhập JWT'}])
    runner1, clock = make_runner(llm1, checkpointer=open_sqlite_checkpointer(db))
    s1 = start(runner1, request='Tạo task API đăng nhập JWT')
    assert 'WORK_ITEM:wi-101' in s1.observed_records  # draft v1 đã đọc thấy wi-101

    data = load_fixture()
    data['work_items']['proj-web'] = [w for w in data['work_items']['proj-web'] if w['work_item_id'] != 'wi-101']  # wi-101 bị xóa
    dup = lambda ids: D('BUILD_PROPOSAL', 'đề xuất', intent=Intent.CHAT_TO_WORK, proposal={
        'assignment_resolution': 'RECOMMENDED', 'duplicate_candidates': [{'work_item_id': i, 'match_basis': 'giống'} for i in ids]})
    llm2 = ScriptedLLM([D('RUN_F05_EXTRACTION', 'trích lại'),
                        T('search_work_items', project_id='proj-web', query=None),   # READ toàn project cho draft v2: đầy đủ
                        T('recommend_assignees', project_id='proj-web'),
                        dup(['wi-101']),                                             # chỉ có trong evidence của v1 → bác
                        dup(['wi-102'])],                                            # có trong evidence của v2 → nhận
                       [{'title': 'API đăng nhập JWT', 'description': 'thêm refresh token'}])
    deps = AgentDeps(plane=FakePlaneRead(clock, data), llm=llm2, clock=clock, recommender=FakeRecommender(clock, data))
    runner2 = AgentRunner(deps, trace_sink=InMemoryTraceSink(), checkpointer=open_sqlite_checkpointer(db))
    res = runner2.resume_user_reply(thread_id='th-1', session_user_id='u-ngan',
                                    reply=reply_for(s1, text='Thêm phần refresh token vào mô tả', clock=clock))
    s2 = res.state
    rejected = [e.payload['guard_reason'] for e in runner2.sink.of('agent.step') if e.run_id == s2.run_id and not e.payload['accepted']]
    assert rejected == ['DUPLICATE_UNOBSERVED']
    a = s2.draft_actions[0]
    assert [d.work_item_id for d in a.duplicate_candidates] == ['wi-102']
    assert [d.work_item_id for d in s2.f05_result.duplicate_candidates] == ['wi-102']
    assert a.read_complete is True


def test_C4_f03_failure_of_old_draft_is_not_a_skip_reason_for_new_draft():
    clock = FakeClock()
    rec = FakeRecommender(clock, error=ErrorCode.TIMEOUT)
    llm = ScriptedLLM([D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', project_id='proj-web', query='api'),
                       T('recommend_assignees', project_id='proj-web'), ASK], [{'title': 'API đăng nhập'}])
    deps = AgentDeps(plane=FakePlaneRead(clock), llm=llm, clock=clock, recommender=rec)
    runner = AgentRunner(deps, trace_sink=InMemoryTraceSink())
    s1 = start(runner, request='Tạo task API')
    skip_failed = D('BUILD_PROPOSAL', 'F03 lỗi', intent=Intent.CHAT_TO_WORK,
                    proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_FAILED'})
    llm.extend([D('RUN_F05_EXTRACTION', 'trích lại'), T('search_work_items', project_id='proj-web', query='mobile'),
                skip_failed,                                          # lỗi F03 của draft v1 → không phải căn cứ cho v2
                T('recommend_assignees', project_id='proj-web'),       # gọi lại cho draft v2 (vẫn lỗi)
                skip_failed],                                         # lỗi của CHÍNH draft v2 → hợp lệ
               [{'title': 'Thiết kế giao diện mobile'}])
    s2, rejected = _resume(runner, s1, clock, 'À, task là thiết kế giao diện mobile')
    assert rejected == ['F03_SKIP_REASON_INVALID']
    # TIMEOUT là lỗi retryable → mỗi lời gọi logic có 2 lần thử vật lý; F03 đã chạy cho CẢ draft v1 và v2
    assert list(dict.fromkeys(c.work_item_draft.title for c in rec.calls)) == ['API đăng nhập', 'Thiết kế giao diện mobile']
    o = s2.f03_outcome
    assert o.status == 'FAILED' and o.error_code == ErrorCode.TIMEOUT and o.skip_reason == 'F03_FAILED'
    assert s2.draft_actions[0].assignment_resolution == AssignmentResolution.UNASSIGNED


# ============================================================================ SQLite checkpoint


def test_sqlite_checkpoint_restores_typed_state_in_new_runner(tmp_path):
    db = tmp_path / 'agent_checkpoints.sqlite3'
    llm = ScriptedLLM(ASK_ROUND_1, [F05_NAM])
    runner1, clock = make_runner(llm, checkpointer=open_sqlite_checkpointer(db))
    s1 = start(runner1)
    llm2 = ScriptedLLM(AFTER_REPLY, [F05_NAM2])
    runner2, _ = make_runner(llm2, clock=clock, checkpointer=open_sqlite_checkpointer(db))  # runner/kết nối mới
    restored = runner2.get_state('th-1')
    assert isinstance(restored.tool_budget, ToolBudget) and restored.wait_state == WaitState.WAIT_USER
    assert restored.pending_clarification_id == s1.pending_clarification_id and restored.f05_extraction.assignee_text == 'Nam'
    res = runner2.resume_user_reply(thread_id='th-1', session_user_id='u-ngan', reply=reply_for(s1, clock=clock))
    assert res.status == 'RESUMED' and res.state.draft_actions[0].payload.assignee_ids == ['mem-nam-2']


_PHASE = textwrap.dedent('''
    import json, sys
    sys.path.insert(0, {root!r})
    from agent.checkpoint import open_sqlite_checkpointer
    from agent.graph import AgentDeps
    from agent.ports import UserReply
    from agent.runner import AgentRunner
    from tests.agent_doubles import FakeClock, FakePlaneRead, FakeRecommender, InMemoryTraceSink, ScriptedLLM
    from tests.test_agent_resume_sqlite import AFTER_REPLY, ASK_ROUND_1, F05_NAM, F05_NAM2, REQ
    phase, db = sys.argv[1], sys.argv[2]
    clock = FakeClock()
    llm = ScriptedLLM(ASK_ROUND_1, [F05_NAM]) if phase == '1' else ScriptedLLM(AFTER_REPLY, [F05_NAM2])
    deps = AgentDeps(plane=FakePlaneRead(clock), llm=llm, clock=clock, recommender=FakeRecommender(clock))
    sink = InMemoryTraceSink()
    runner = AgentRunner(deps, trace_sink=sink, checkpointer=open_sqlite_checkpointer(db))
    if phase == '1':
        s = runner.start_turn(thread_id='th-restart', session_user_id='u-ngan', user_request=REQ, project_id='proj-web')
        print(json.dumps({{'wait_state': s.wait_state.value, 'clarification_id': s.pending_clarification_id, 'run_id': s.run_id}}))
    else:
        cid, run1 = sys.argv[3], sys.argv[4]
        res = runner.resume_user_reply(thread_id='th-restart', session_user_id='u-ngan',
                                       reply=UserReply(clarification_id=cid, reply_id='rep-restart', text='Trần Hoài Nam',
                                                       received_at=clock.now()))
        s = res.state
        conts = [e for e in s.trace_outbox if e.event_type.value == 'agent.run.started' and e.payload.get('trigger') == 'USER_REPLY']
        print(json.dumps({{'status': res.status, 'stop_reason': s.stop_reason.value, 'parent_run_id': s.parent_run_id,
                          'run_id': s.run_id, 'assignee_ids': s.draft_actions[0].payload.assignee_ids,
                          'resend_events': len(sink.events), 'user_turns': len(s.user_turns), 'continuations': len(conts)}}))
''')


def _run_phase(tmp_path: Path, *args: str) -> dict:
    script = tmp_path / 'phase.py'
    script.write_text(_PHASE.format(root=str(ROOT)), encoding='utf-8')
    env = {**os.environ, 'LANGGRAPH_STRICT_MSGPACK': 'true', 'PYTHONIOENCODING': 'utf-8'}
    proc = subprocess.run([sys.executable, str(script), *args], cwd=str(ROOT), capture_output=True, text=True,
                          encoding='utf-8', env=env, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert 'Blocked deserialization' not in proc.stderr and 'unregistered type' not in proc.stderr, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_restart_between_processes_resumes_from_sqlite_checkpoint(tmp_path):
    db = str(tmp_path / 'agent_checkpoints.sqlite3')
    p1 = _run_phase(tmp_path, '1', db)  # process 1 dừng ở WAIT_USER rồi thoát
    assert p1['wait_state'] == 'WAIT_USER'
    p2 = _run_phase(tmp_path, '2', db, p1['clarification_id'], p1['run_id'])  # process 2 mới hoàn toàn
    assert p2['status'] == 'RESUMED' and p2['parent_run_id'] == p1['run_id'] and p2['run_id'] != p1['run_id']
    assert p2['assignee_ids'] == ['mem-nam-2'] and p2['stop_reason'] == 'BLOCKED'
    assert p2['resend_events'] > 0  # outbox được đẩy lại sau restart; sink bỏ trùng theo event_id
