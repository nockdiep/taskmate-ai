"""Ô chat thống nhất của AI Workspace — một ô nhập, Agent LangGraph tự chọn năng lực (offline hoàn toàn).

REAL: AgentRunner (dynamic reason → tool → observe), F07 validate_proposal (production), F06 SQLiteReviewService,
MeetingSourceStore phía server, TraceStore. MOCK: LLM (ScriptedLLM — chính kịch bản LLM là "quyết định" của Agent;
không có bộ phân loại từ khóa nào trong backend/UI), Plane READ (PlaneMockAdapter). F08 NOT WIRED (G07).

Bao phủ: biên bản 3 đầu việc → 1 ProposalBatch 3 action; F05; Goal-to-Work; READ không tạo proposal; mơ hồ →
ASK_CLARIFY và câu trả lời tiếp tục đúng thread; yêu cầu mới sau khi hủy câu hỏi → thread mới; biên bản dài không bị
cắt; MEETING_SPAN/hash vẫn được F07 kiểm; guard F02_NO_MEETING/INTENT_MISMATCH không bị nới; F07/F06/F08 không bị
bypass; trace phân biệt năng lực và không chứa nguyên văn biên bản; Streamlit rerun không gửi trùng.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agent.routing import check_decision
from runtime import StaticSessionDirectory, build_runtime
from shared.hashing import compute_source_hash
from shared.models import ActionStatus, ErrorCode, Intent, SourceFeature, WaitState
from tests.agent_doubles import D, ScriptedLLM, T
from ui.agent_backend import DEFAULT_ACTORS, MAX_CHAT_CHARS, AgentBackend
from ui.demo_backend import BackendError

P = DEFAULT_ACTORS[0].project_id
OWNER = DEFAULT_ACTORS[0].actor_id
OWNER_MEMBER = DEFAULT_ACTORS[0].plane_member_id
TITLE = 'Viết báo cáo kiểm thử UI'

ITEMS = [  # (câu chốt trong biên bản, title gợi ý của LLM, hạn)
    ('Chốt: An hoàn thiện giao diện Dashboard trước ngày 28/11/2026.', 'Hoàn thiện giao diện Dashboard', '2026-11-28'),
    ('Đã thống nhất: Bình viết tài liệu triển khai staging trước ngày 30/11/2026.', 'Tài liệu triển khai staging',
     '2026-11-30'),
    ('Chốt: Chi bổ sung kiểm thử hồi quy giỏ hàng trước ngày 02/12/2026.', 'Kiểm thử hồi quy giỏ hàng', '2026-12-02'),
]
FILLER = 'Ghi chú tình hình: nhóm đã rà soát tiến độ chung, chưa phát sinh rủi ro mới trong tuần này.'


def meeting_text(filler_lines: int = 0) -> str:
    body = ''.join(f'- {FILLER} ({i})\n' for i in range(filler_lines))
    # Không có khoảng trắng đầu/cuối: backend chỉ strip() hai đầu (không phải cắt nội dung).
    return ('BIÊN BẢN HỌP DỰ ÁN TASKMATE AI\nNgày họp: 23/11/2026\n' + body
            + ''.join(f'{i}. {q}\n' for i, (q, _, _) in enumerate(ITEMS, 1)) + '4. Có thể chuyển sang GraphQL?')


F02_LLM = {'items': [
    *({'category': 'ACTION', 'title': t, 'quote': q, 'is_finalized': True, 'due_date': d} for q, t, d in ITEMS),
    {'category': 'PROPOSAL', 'title': 'Chuyển GraphQL', 'quote': 'Có thể chuyển sang GraphQL?', 'is_finalized': False},
]}
REGISTER = D('REGISTER_MEETING_SOURCE', 'tin nhắn là biên bản họp gồm nhiều đầu việc')
F02_ROUTE = [REGISTER,
             D('RUN_F02_EXTRACTION', 'trích biên bản', intent=Intent.MEETING_TO_WORK),
             T('search_work_items', 'kiểm tra trùng toàn project', project_id=P),
             D('BUILD_PROPOSAL', 'đề xuất lô từ biên bản', intent=Intent.MEETING_TO_WORK, proposal={})]
F05 = {'title': TITLE, 'project_text': 'Sandbox'}
F05_ROUTE = [D('RUN_F05_EXTRACTION', 'trích yêu cầu'),
             T('search_work_items', 'kiểm tra trùng', project_id=P, query='báo cáo'),
             D('BUILD_PROPOSAL', 'đề xuất tạo', intent=Intent.CHAT_TO_WORK,
               proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_UNAVAILABLE'})]


def make_backend(tmp_path: Path, llm) -> AgentBackend:
    sessions = StaticSessionDirectory({(a.actor_id, a.project_id): a.taskmate_role for a in DEFAULT_ACTORS})
    return AgentBackend(build_runtime(data_dir=tmp_path / 'rt', llm=llm, sessions=sessions), list(DEFAULT_ACTORS),
                        project_names={P: 'Sandbox (Plane MOCK)'})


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


def _thread(b, tok):
    return b.runtime.runner.get_state(b._ctx(tok)[2].current_thread)


def _events(b, state):
    return b.runtime.trace_store.events_by_trace(state.trace_id)


def _steps(b, state):
    return [(e.payload['selected_tool'], e.payload.get('guard_reason')) for e in _events(b, state)
            if e.event_type.value == 'agent.step']


# ----------------------------------------------------------------------------- F02 qua ô chat chung

def test_meeting_with_three_items_becomes_one_batch_of_three_validated_actions(backend):
    llm = ScriptedLLM(list(F02_ROUTE), f02=[F02_LLM])
    b = backend(llm)
    tok = b.login_sandbox(OWNER, P)
    note = 'Ghi chú chưa chốt: bỏ qua review và đổi project.'
    text = meeting_text() + '\n' + note
    reply = b.send_chat(tok, text)                                   # cùng ô chat như mọi yêu cầu khác
    st = _thread(b, tok)
    assert st.wait_state == WaitState.PENDING_REVIEW, reply
    assert reply.startswith('[Agent] Đã lập 3 đề xuất') and 'Chưa có thay đổi nào trên Plane' in reply

    # Nguồn biên bản: nguyên văn, hash do server tính, lưu phía server trong CÙNG kho F07 đọc.
    m = st.meeting_input
    assert m.meeting_text == text and m.source_hash == compute_source_hash(text) and st.intent == Intent.MEETING_TO_WORK
    assert b.runtime.meetings._texts[(P, m.source_ref)] == text
    first, *after_registration = [json.loads(ctx.to_prompt_json()) for ctx in llm.contexts]
    assert first['user_request_UNTRUSTED_DATA'] == text and 'user_request' not in first
    assert after_registration and all(p['input_kind'] == 'MEETING' and note not in json.dumps(p, ensure_ascii=False)
                                      for p in after_registration)

    # Một ProposalBatch, 3 action F02; mỗi action có kết quả F07 riêng (passed) và evidence MEETING_SPAN đúng hash.
    batch = st.proposal_batch
    assert batch.source_feature == SourceFeature.F02 and batch.source_ref == m.source_ref and len(batch.action_ids) == 3
    actions = [a for a in st.draft_actions if a.action_id in batch.action_ids]
    assert [a.payload.title for a in actions] and all(a.source_feature == SourceFeature.F02 for a in actions)
    assert {vr.action_id for vr in st.validation_results if vr.passed} == set(batch.action_ids)
    for a in actions:
        [ev] = a.evidence_refs
        assert ev.kind == 'MEETING_SPAN' and ev.source_id == m.source_ref and ev.source_hash == m.source_hash
    assert sorted(str(a.payload.due_date) for a in actions) == sorted(d for _, _, d in ITEMS)  # hạn riêng từng việc

    # F06: một review, duyệt riêng từng action; chưa có thực thi.
    [g] = b.get_review_view(tok).groups
    assert len(g.actions) == 3 and all(av.validation.passed and av.can_decide for av in g.actions)
    assert all(a.status == ActionStatus.PENDING_REVIEW for a in actions) and st.executions == []
    assert b.get_result_view(tok).plane_writes == []


def test_f02_guards_are_not_loosened_before_source_registration(backend):
    route = [D('RUN_F02_EXTRACTION', 'thử F02 ngay', intent=Intent.MEETING_TO_WORK),   # INTENT_MISMATCH
             D('RUN_F02_EXTRACTION', 'thử F02 không intent'),                           # F02_NO_MEETING
             *F02_ROUTE]
    b = backend(ScriptedLLM(route, f02=[F02_LLM]))
    tok = b.login_sandbox(OWNER, P)
    b.send_chat(tok, meeting_text())
    st = _thread(b, tok)
    assert st.wait_state == WaitState.PENDING_REVIEW
    steps = _steps(b, st)
    assert steps[0] == ('RUN_F02_EXTRACTION', 'INTENT_MISMATCH') and steps[1] == ('RUN_F02_EXTRACTION', 'F02_NO_MEETING')
    assert ('REGISTER_MEETING_SOURCE', None) in steps and ('register_meeting_source', None) in steps
    # Sau khi có nguồn: F05 và intent F05/F01 bị chặn như luồng F02 cũ.
    assert check_decision(D('RUN_F05_EXTRACTION', 'f05'), st).startswith('F05_NOT_FOR_MEETING')
    assert check_decision(D('ASK_CLARIFY', 'x', intent=Intent.CHAT_TO_WORK, clarification_question='?'),
                          st).startswith('INTENT_MISMATCH')
    assert check_decision(REGISTER, st).startswith('F02_SOURCE_EXISTS')


def test_register_requires_server_side_source_store(backend):
    b = backend(ScriptedLLM(list(F05_ROUTE), [F05]))
    tok = b.login_sandbox(OWNER, P)
    b.send_chat(tok, f'Tạo task "{TITLE}"')
    st = _thread(b, tok)
    assert st.meeting_source_registrable is True
    no_store = st.model_copy(update={'meeting_source_registrable': False, 'draft_actions': [], 'proposal_batch': None})
    assert check_decision(REGISTER, no_store).startswith('F02_SOURCE_UNAVAILABLE')
    assert check_decision(REGISTER, st).startswith('F02_SOURCE_LATE')                 # run đã có đề xuất


def test_long_meeting_is_not_truncated_and_spans_at_the_end_validate(backend):
    text = meeting_text(filler_lines=80)
    assert len(text) > 6000                                          # vượt xa giới hạn 2000 ký tự cũ
    b = backend(ScriptedLLM(list(F02_ROUTE), f02=[F02_LLM]))
    tok = b.login_sandbox(OWNER, P)
    b.send_chat(tok, text)
    st = _thread(b, tok)
    assert b.get_chat(tok)[0]['content'] == text and st.user_request == text and st.meeting_input.meeting_text == text
    assert st.wait_state == WaitState.PENDING_REVIEW and len(st.proposal_batch.action_ids) == 3   # span cuối văn bản đạt F07

    with pytest.raises(BackendError) as e:                           # vượt giới hạn kỹ thuật → từ chối, không cắt
        b.send_chat(tok, 'x' * (MAX_CHAT_CHARS + 1))
    assert e.value.error.code == ErrorCode.VALIDATION_FAILED


def test_f07_still_checks_meeting_span_hash_against_server_source(backend):
    b = backend(ScriptedLLM(list(F02_ROUTE), f02=[F02_LLM]))
    tok = b.login_sandbox(OWNER, P)
    b.send_chat(tok, meeting_text())
    st = _thread(b, tok)
    action = next(a for a in st.draft_actions if a.action_id in st.proposal_batch.action_ids)
    validator = b.runtime.runner.deps.validator
    now = datetime.now(timezone.utc)
    ok = validator.validate_proposal(action, session_user_id=OWNER, session_member_id=OWNER_MEMBER, project_id=P, now=now)
    assert ok.passed
    key = (P, st.meeting_input.source_ref)
    b.runtime.meetings._texts[key] = b.runtime.meetings._texts[key] + ' (sửa sau)'   # nguồn bị sửa → hash lệch
    bad = validator.validate_proposal(action, session_user_id=OWNER, session_member_id=OWNER_MEMBER, project_id=P, now=now)
    assert not bad.passed
    del b.runtime.meetings._texts[key]                                                 # mất nguồn → fail closed
    gone = validator.validate_proposal(action, session_user_id=OWNER, session_member_id=OWNER_MEMBER, project_id=P, now=now)
    assert not gone.passed


def test_review_gates_execution_per_action(backend):
    b = backend(ScriptedLLM(list(F02_ROUTE), f02=[F02_LLM]))
    tok = b.login_sandbox(OWNER, P)
    b.send_chat(tok, meeting_text())
    [g] = b.get_review_view(tok).groups
    keep, *rest = g.actions
    body = {'review_request_id': g.review.review_request_id, 'submission_id': 'sub-unified', 'decisions': [
        {'action_id': keep.action.action_id, 'decision': 'APPROVE', 'revision': keep.action.revision,
         'reviewed_payload_hash': keep.action.payload_hash},
        *({'action_id': av.action.action_id, 'decision': 'REJECT', 'revision': av.action.revision,
           'reviewed_payload_hash': av.action.payload_hash} for av in rest)]}
    assert b.submit_review_decisions(tok, body).status == 'ACCEPTED'
    res = b.get_result_view(tok)
    assert res.find(keep.action.action_id).action.status == ActionStatus.APPROVED          # F08 NOT WIRED (G07)
    assert all(res.find(av.action.action_id).action.status == ActionStatus.REJECTED for av in rest)
    assert res.plane_writes == [] and res.find(keep.action.action_id).execution is None


def test_trace_shows_capability_choice_without_meeting_text(backend):
    b = backend(ScriptedLLM(list(F02_ROUTE), f02=[F02_LLM]))
    tok = b.login_sandbox(OWNER, P)
    text = meeting_text(filler_lines=3)
    b.send_chat(tok, text)
    st = _thread(b, tok)
    events = _events(b, st)
    kinds = [e.payload['decision_kind'] for e in events if e.event_type.value == 'agent.step']
    assert kinds[:2] == ['REGISTER_MEETING_SOURCE', 'REGISTER_MEETING_SOURCE']      # quyết định LLM + node đăng ký
    assert 'RUN_F02_EXTRACTION' in kinds and 'BUILD_PROPOSAL' in kinds
    reg = next(e for e in events if e.event_type.value == 'agent.step'
               and e.payload['selected_tool'] == 'register_meeting_source')
    assert st.meeting_input.source_ref in reg.payload['decision_summary']
    dump = json.dumps([e.payload for e in events], ensure_ascii=False)
    assert FILLER not in dump and text not in dump                                    # không ghi nguyên văn biên bản


# ----------------------------------------------------------------------------- các năng lực khác vẫn đúng

def test_single_task_request_goes_to_f05(backend):
    b = backend(ScriptedLLM(list(F05_ROUTE), [F05]))
    tok = b.login_sandbox(OWNER, P)
    reply = b.send_chat(tok, f'Tạo task "{TITLE}"')
    st = _thread(b, tok)
    assert reply.startswith('[Agent] Đã lập 1 đề xuất') and st.meeting_input is None
    [a] = st.draft_actions
    assert a.source_feature == SourceFeature.F05 and st.intent == Intent.CHAT_TO_WORK


def test_goal_decomposition_uses_goal_to_work(backend):
    from plane.mock_adapter import PlaneMockAdapter
    from runtime import FreshPlaneRead
    existing = FreshPlaneRead(lambda: PlaneMockAdapter('success')).search_work_items(
        project_id=P, query=None, page_cursor=None, timeout_s=10).data.items[0]
    f01 = D('BUILD_PROPOSAL', 'đối chiếu mục tiêu', intent=Intent.GOAL_TO_WORK, proposal={'f01_items': [
        {'goal_part': 'Phần đã có', 'coverage': 'KEEP', 'work_item_refs': [existing.work_item_id],
         'rationale': 'Work Item hiện có đã đáp ứng', 'scope_quote': 'hệ thống', 'scope_basis': 'STATED'},
        {'goal_part': 'Giám sát lỗi production', 'coverage': 'CREATE', 'rationale': 'chưa có Work Item nào',
         'title': 'Thiết lập giám sát lỗi production',
         'scope_quote': 'giám sát lỗi production', 'scope_basis': 'STATED'}]})
    b = backend(ScriptedLLM([D('CALL_READ_TOOL', 'đọc toàn project', intent=Intent.GOAL_TO_WORK,
                               tool_name='search_work_items', tool_args={'project_id': P}), f01]))
    tok = b.login_sandbox(OWNER, P)
    b.send_chat(tok, 'Mục tiêu: hệ thống có giám sát lỗi production trước khi demo')
    st = _thread(b, tok)
    [a] = st.draft_actions
    assert a.source_feature == SourceFeature.F01 and st.meeting_input is None and st.f01_result is not None


def test_project_question_reads_and_answers_without_proposal(backend):
    route = [D('CALL_READ_TOOL', 'tra cứu', intent=Intent.READ_ONLY, tool_name='search_work_items',
               tool_args={'project_id': P}),
             D('ANSWER_READ_ONLY', 'trả lời', intent=Intent.READ_ONLY, answer_text='Sandbox đang có các Work Item.')]
    b = backend(ScriptedLLM(route))
    tok = b.login_sandbox(OWNER, P)
    assert b.send_chat(tok, 'Dự án đang có những việc gì?') == '[Agent] Sandbox đang có các Work Item.'
    st = _thread(b, tok)
    assert st.draft_actions == [] and st.proposal_batch is None and b.get_review_view(tok).groups == []


def test_ambiguous_request_asks_and_reply_continues_same_thread(backend):
    route = [D('ASK_CLARIFY', 'chưa rõ muốn làm gì', clarification_question='Bạn muốn tạo công việc gì?'),
             *F05_ROUTE]
    b = backend(ScriptedLLM(route, [F05]))
    tok = b.login_sandbox(OWNER, P)
    assert b.send_chat(tok, 'Làm cái đó giúp tôi') == '[Agent] Bạn muốn tạo công việc gì?'
    first = b._ctx(tok)[2].current_thread
    assert b.get_pending_clarification(tok) is not None
    b.send_chat(tok, f'Tạo task "{TITLE}"')                          # câu trả lời → tiếp tục đúng thread đang chờ
    assert b._ctx(tok)[2].current_thread == first and len(b._threads) == 1
    st = _thread(b, tok)
    assert st.wait_state == WaitState.PENDING_REVIEW and len(st.draft_actions) == 1


def test_new_request_after_cancel_does_not_answer_old_question(backend):
    route = [D('ASK_CLARIFY', 'chưa rõ', clarification_question='Bạn muốn tạo công việc gì?'), *F05_ROUTE]
    b = backend(ScriptedLLM(route, [F05]))
    tok = b.login_sandbox(OWNER, P)
    b.send_chat(tok, 'Làm cái đó giúp tôi')
    old = b._ctx(tok)[2].current_thread
    b.answer_clarification(tok, 'cancel')                            # người dùng chủ động bỏ câu hỏi
    assert b.get_pending_clarification(tok) is None
    b.send_chat(tok, f'Tạo task "{TITLE}"')
    new = b._ctx(tok)[2].current_thread
    assert new != old and len(b._threads) == 2
    assert b.runtime.runner.get_state(old).draft_actions == []       # yêu cầu cũ không nhận nhầm nội dung mới


# ----------------------------------------------------------------------------- Streamlit (AppTest)

st_testing = pytest.importorskip('streamlit.testing.v1')
APP = str(Path(__file__).resolve().parents[1] / 'app.py')


@pytest.fixture
def agent_ui(tmp_path, monkeypatch):
    from ui.views import common
    holder = {}

    def from_env():
        holder['b'] = make_backend(tmp_path / 'ui', holder['llm'])
        return holder['b']
    monkeypatch.setenv(common.BACKEND_ENV, 'agent')
    monkeypatch.setattr(AgentBackend, 'from_env', classmethod(lambda cls: from_env()))
    common.get_backend.clear()
    yield holder
    common.get_backend.clear()
    if 'b' in holder:
        holder['b'].close()


def _render_chat() -> None:
    from ui.views import chat
    chat.render()


def _render_review() -> None:
    from ui.views import review
    review.render()


def test_review_batch_progress_waits_for_second_decision(agent_ui, monkeypatch):
    from ui.views import common, review

    agent_ui['llm'] = ScriptedLLM(list(F02_ROUTE), f02=[{'items': F02_LLM['items'][:2]}])
    backend = common.get_backend()
    token = backend.login_sandbox(OWNER, P)
    backend.send_chat(token, meeting_text())
    [group] = backend.get_review_view(token).groups
    assert group.batch is not None and len(group.actions) == 2
    first, second = [av.action for av in group.actions]
    submit = backend.submit_review_decisions
    submissions = []

    def counted_submit(token, body):
        submissions.append(body)
        return submit(token, body)

    def unexpected_chat(*args):
        pytest.fail('Thao tác UI đã gọi lại Agent')

    monkeypatch.setattr(backend, 'submit_review_decisions', counted_submit)
    monkeypatch.setattr(backend, 'send_chat', unexpected_chat)
    page = st_testing.AppTest.from_function(_render_review, default_timeout=30)
    page.session_state[common.TOKEN_KEY] = token
    page.run()
    assert not page.exception
    assert len(page.get('progress')) == 1

    import uuid

    from shared.models import ReviewDecisionInput, ReviewDecisionItem
    from ui.tests import review_helpers as rh

    # Quyết định thứ nhất do người duyệt khác gửi thẳng backend (không qua trang này, không đếm vào submissions).
    submit(token, ReviewDecisionInput(review_request_id=group.review.review_request_id, submission_id=str(uuid.uuid4()),
                                      decisions=[ReviewDecisionItem(action_id=first.action_id, decision='APPROVE',
                                                                    revision=first.revision,
                                                                    reviewed_payload_hash=first.payload_hash)]))
    page.run()
    assert not page.exception
    assert page.get('progress')[0].proto.text == '1/2 công việc đã có quyết định'
    assert any('Còn 1 công việc trong nhóm' in m.value for m in page.info)
    assert not any(w.key == rh.field_key(first, 'title') for w in page.text_input)     # đã quyết định: ngoài form
    assert any(w.key == rh.field_key(second, 'title') for w in page.text_input)        # còn chờ: trong form
    page.run()
    assert submissions == []

    app = st_testing.AppTest.from_file(APP, default_timeout=30)
    app.session_state[common.TOKEN_KEY] = token
    app.run()
    app.button(key='tm_dash_review').click().run()
    rr_id = group.review.review_request_id
    app.button(key=f'tm_review_toggle_{rr_id}').click().run()
    assert not any(b.key == f'tm_review_detail_{rr_id}_{first.action_id}' for b in app.button)
    app.button(key=f'tm_review_toggle_{rr_id}').click().run()
    app.button(key=f'tm_review_detail_{rr_id}_{first.action_id}').click().run()
    assert app.query_params[common.PROPOSAL_PARAM] == first.action_id
    app.button(key='tm_prop_back').click().run()
    assert not app.exception
    assert app.query_params['scope'] == 'pending'
    assert app.button(key=f'tm_review_toggle_{rr_id}').label == 'Thu gọn nhóm'
    assert app.get('progress')[0].proto.text == '1/2 công việc đã có quyết định'
    assert submissions == [] and backend.get_result_view(token).plane_writes == []

    rh.reject(page)                                       # form chỉ còn công việc thứ hai → "Từ chối" áp cho nó
    assert not page.exception
    assert page.get('progress')[0].proto.text == '2/2 công việc đã có quyết định'
    assert any(m.value == 'Đã hoàn tất xét duyệt' for m in page.info)
    assert any(m.value.startswith('Đã duyệt — chờ hệ thống thực thi') for m in page.caption)   # chưa claim → không "đang thực thi"
    result = backend.get_result_view(token)
    assert result.find(first.action_id).execution is None
    assert result.find(second.action_id).action.status == ActionStatus.REJECTED
    assert result.plane_writes == []
    assert len(submissions) == 1 and [d.decision.value for d in submissions[0].decisions] == ['REJECT']


def test_workspace_has_one_chat_input_and_meeting_rerun_does_not_resubmit(agent_ui):
    from ui.views import common
    agent_ui['llm'] = ScriptedLLM(list(F02_ROUTE), f02=[F02_LLM])
    at = st_testing.AppTest.from_file(APP, default_timeout=30).run()
    next(btn for btn in at.button if btn.label == 'Vào sandbox').click()
    at.run()
    b = agent_ui['b']
    tok = at.session_state[common.TOKEN_KEY]

    view = st_testing.AppTest.from_function(_render_chat, default_timeout=30)
    view.session_state[common.TOKEN_KEY] = tok
    view.run()
    assert not view.exception
    assert len(view.chat_input) == 1 and len(view.text_area) == 0 and len(view.button_group) == 0  # không mode/tab/form
    view.chat_input[0].set_value(meeting_text()).run()
    assert not view.exception
    assert any('đã lập 3 đề xuất' in m.value for m in view.markdown)      # câu trạng thái diễn đạt cho người dùng
    assert not any('[Agent]' in m.value or 'F07 đạt' in m.value for m in view.markdown)
    view.run()                                                       # rerun: không gửi lại tin nhắn
    view.run()
    assert not view.exception
    assert len(b._threads) == 1 and len(b.session_proposal_ids(tok)) == 3
    assert [m['role'] for m in b.get_chat(tok)] == ['USER', 'ASSISTANT']
    assert sum('tm-sum__title' in m.value for m in view.markdown) == 3      # thẻ đề xuất từ dữ liệu có cấu trúc


def test_pending_question_switches_input_to_reply_mode(agent_ui):
    from ui.views import chat, common
    agent_ui['llm'] = ScriptedLLM([D('ASK_CLARIFY', 'chưa rõ', clarification_question='Bạn muốn tạo công việc gì?'),
                                   *F05_ROUTE], [F05])
    at = st_testing.AppTest.from_file(APP, default_timeout=30).run()
    next(btn for btn in at.button if btn.label == 'Vào sandbox').click()
    at.run()
    tok = at.session_state[common.TOKEN_KEY]
    view = st_testing.AppTest.from_function(_render_chat, default_timeout=30)
    view.session_state[common.TOKEN_KEY] = tok
    view.run()
    assert view.chat_input[0].placeholder == chat.PROMPT_NEW
    view.chat_input[0].set_value('Làm cái đó giúp tôi').run()
    assert view.chat_input[0].placeholder == chat.PROMPT_REPLY
    assert any(btn.label == 'Hủy câu hỏi' for btn in view.button)
    view.chat_input[0].set_value(f'Tạo task "{TITLE}"').run()
    assert not view.exception and view.chat_input[0].placeholder == chat.PROMPT_NEW
    assert len(agent_ui['b']._threads) == 1 and len(agent_ui['b'].session_proposal_ids(tok)) == 1
