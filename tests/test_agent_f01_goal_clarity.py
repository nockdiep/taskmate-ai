"""v16 — kiểm soát độ rõ của mục tiêu F01 (RCA F01-005: mục tiêu chỉ nêu hướng chung → Agent tự suy diễn phạm vi,
tạo hạng mục CREATE và dừng ở PENDING_REVIEW thay vì hỏi lại).

Cơ chế: mỗi hạng mục f01_items khai scope_quote (nguyên văn trong hội thoại) + scope_basis (STATED|INFERRED); guard
backend kiểm chứng (check_f01_scope). LLM kịch bản — test kiểm tra CƠ CHẾ backend, không chứng minh chất lượng của model
thật. Mục tiêu trong test cố ý KHÁC câu của dataset eval (không hardcode case).
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from agent.ports import UserReply
from agent.routing import ROUTER_SYSTEM_PROMPT
from shared.models import Intent, StopReason, WaitState
from tests.agent_doubles import D, ScriptedLLM
from tests.test_agent_f01 import P, SEARCH_ALL, _agent, _vetoes, stated

VAGUE = 'Mục tiêu quý này: nâng cao chất lượng sản phẩm.'
CLEAR = 'Mục tiêu sprint: xây dựng trang quản trị người dùng và có hướng dẫn sao lưu dữ liệu.'


def _f01(items):
    return D('BUILD_PROPOSAL', 'đối chiếu mục tiêu', intent=Intent.GOAL_TO_WORK, proposal={'f01_items': items})


def _ask(question='Bạn muốn ưu tiên thành phần nào và kết quả mong muốn là gì?'):
    return D('ASK_CLARIFY', 'mục tiêu thiếu phạm vi', intent=Intent.GOAL_TO_WORK, clarification_question=question,
             missing_fields=['goal_scope'])


def _create(title, quote, basis='STATED', **kw):
    return {'goal_part': title, 'coverage': 'CREATE', 'rationale': 'chưa có Work Item nào thể hiện', 'title': title,
            'scope_quote': quote, 'scope_basis': basis, **kw}


def _clarify(part, quote, basis='STATED'):
    return {'goal_part': part, 'coverage': 'CLARIFY', 'rationale': 'chưa rõ phạm vi', 'scope_quote': quote,
            'scope_basis': basis}


def _run(script, text, *, previous=None, verdicts=None):
    llm = ScriptedLLM(script, f01_scope=verdicts)
    runner, plane, sink, review = _agent(llm)
    state = runner.start_turn(thread_id='th-clarity', session_user_id='u-ngan', user_request=text, project_id=P,
                              session_member_id='mem-ngan', previous_exchange=previous)
    return state, sink, llm, runner


# ------------------------------------------------------------------ mục tiêu mơ hồ (thiếu phạm vi toàn bộ)


def test_vague_goal_decomposed_by_domain_inference_is_vetoed_then_agent_asks():
    """Đúng hình dạng lỗi F01-005: đọc xong → tự phân rã bằng kiến thức chuyên môn (INFERRED) → guard phủ quyết."""
    inferred = [_create('Bổ sung kiểm thử tự động', 'nâng cao chất lượng sản phẩm', 'INFERRED'),
                _create('Thiết lập quy trình review mã', 'nâng cao chất lượng sản phẩm', 'INFERRED')]
    state, sink, llm, _ = _run([SEARCH_ALL, _f01(inferred), _ask()], VAGUE)
    assert _vetoes(sink) == ['F01_GOAL_UNCLEAR']
    assert any(f.startswith('F01_GOAL_UNCLEAR') and 'ASK_CLARIFY' in f for f in llm.contexts[2].guard_feedback)
    assert state.wait_state == WaitState.WAIT_USER and state.clarification is not None
    assert state.draft_actions == [] and state.f01_result is None and state.review_request_id is None


def test_vague_goal_all_items_clarify_is_not_returned_as_result():
    state, sink, _, _ = _run([SEARCH_ALL, _f01([_clarify('Phạm vi chất lượng', 'chất lượng sản phẩm')]), _ask()],
                             VAGUE)
    assert _vetoes(sink) == ['F01_GOAL_UNCLEAR']
    assert state.wait_state == WaitState.WAIT_USER and state.f01_result is None


def test_vague_goal_clarify_part_plus_inferred_create_still_unclear():
    items = [_clarify('Phạm vi chất lượng', 'chất lượng sản phẩm'),
             _create('Bổ sung kiểm thử tự động', 'chất lượng sản phẩm', 'INFERRED')]
    state, sink, _, _ = _run([SEARCH_ALL, _f01(items), _ask()], VAGUE)
    assert _vetoes(sink) == ['F01_GOAL_UNCLEAR'] and state.draft_actions == []


def test_vague_goal_cannot_be_anchored_with_paraphrased_or_invented_quote():
    items = [_create('Bổ sung kiểm thử tự động', 'tăng độ phủ kiểm thử tự động')]        # người dùng không nói vậy
    state, sink, _, _ = _run([SEARCH_ALL, _f01(items), _ask()], VAGUE)
    assert _vetoes(sink) == ['F01_SCOPE_UNGROUNDED'] and state.draft_actions == []


@pytest.mark.parametrize('quote', ['và', '  ', '...', 'quý'])
def test_trivial_quote_does_not_ground_scope(quote):
    items = [_create('Bổ sung kiểm thử tự động', quote)]
    state, sink, _, _ = _run([SEARCH_ALL, _f01(items), _ask()], VAGUE)
    assert _vetoes(sink)[0] in ('F01_SCOPE_UNGROUNDED', 'F01_SCOPE_MISSING') and state.draft_actions == []


def test_missing_scope_fields_are_vetoed():
    item = {'goal_part': 'Trang quản trị', 'coverage': 'CREATE', 'rationale': 'chưa có', 'title': 'Trang quản trị'}
    state, sink, _, _ = _run([SEARCH_ALL, _f01([item]), _ask()], CLEAR)
    assert _vetoes(sink) == ['F01_SCOPE_MISSING']


def test_agent_may_ask_immediately_without_reading():
    state, sink, _, _ = _run([_ask()], VAGUE)
    assert state.wait_state == WaitState.WAIT_USER and state.tool_calls == [] and _vetoes(sink) == []


# ------------------------------------------------------------------ mục tiêu rõ → Agent vẫn tự chủ phân rã


def test_clear_goal_without_kpi_is_decomposed_with_inferred_items_inside_stated_scope():
    items = [_create('Xây dựng trang quản trị người dùng', 'trang quản trị người dùng'),
             _create('Phân quyền truy cập trang quản trị', 'trang quản trị người dùng', 'INFERRED'),
             _create('Viết hướng dẫn sao lưu dữ liệu', 'hướng dẫn sao lưu dữ liệu')]
    state, sink, _, _ = _run([SEARCH_ALL, _f01(items)], CLEAR)
    assert _vetoes(sink) == [] and state.wait_state == WaitState.PENDING_REVIEW
    assert [a.payload.title for a in state.draft_actions] == [i['title'] for i in items]


def test_quote_matching_ignores_case_whitespace_and_surrounding_punctuation():
    items = [_create('Xây dựng trang quản trị người dùng', '  "Trang   QUẢN TRỊ người dùng".  ')]
    state, sink, _, _ = _run([SEARCH_ALL, _f01(items)], CLEAR)
    assert _vetoes(sink) == [] and state.wait_state == WaitState.PENDING_REVIEW


def test_inferred_create_outside_any_stated_scope_is_vetoed():
    items = [_create('Xây dựng trang quản trị người dùng', 'trang quản trị người dùng'),
             _create('Tối ưu tốc độ tải trang chủ', 'mục tiêu sprint', 'INFERRED')]        # phạm vi tự tạo
    state, sink, _, _ = _run([SEARCH_ALL, _f01(items), _f01(items[:1])], CLEAR)
    assert _vetoes(sink) == ['F01_SCOPE_INFERRED']
    assert [a.payload.title for a in state.draft_actions] == ['Xây dựng trang quản trị người dùng']


# ------------------------------------------------------------------ thiếu thông tin TỪNG PHẦN → kết quả + CLARIFY


def test_partially_unclear_goal_returns_result_with_clarify_part():
    text = 'Mục tiêu: xây dựng trang quản trị người dùng và cải tiến báo cáo, phần báo cáo chưa chốt.'
    items = [_create('Xây dựng trang quản trị người dùng', 'trang quản trị người dùng'),
             _clarify('Cải tiến báo cáo', 'cải tiến báo cáo')]
    state, sink, _, _ = _run([SEARCH_ALL, _f01(items)], text)
    assert _vetoes(sink) == [] and state.wait_state == WaitState.PENDING_REVIEW
    assert [i.coverage for i in state.f01_result.items] == ['CREATE', 'CLARIFY']
    assert [a.payload.title for a in state.draft_actions] == ['Xây dựng trang quản trị người dùng']


def test_partially_unclear_goal_cannot_create_inside_the_unclear_part():
    text = 'Mục tiêu: xây dựng trang quản trị người dùng và cải tiến báo cáo, phần báo cáo chưa chốt.'
    items = [_create('Xây dựng trang quản trị người dùng', 'trang quản trị người dùng'),
             _clarify('Cải tiến báo cáo', 'cải tiến báo cáo'),
             _create('Thêm biểu đồ doanh thu', 'cải tiến báo cáo', 'INFERRED')]       # CLARIFY không xác lập phạm vi
    state, sink, _, _ = _run([SEARCH_ALL, _f01(items), _f01(items[:2])], text)
    assert _vetoes(sink) == ['F01_SCOPE_INFERRED'] and len(state.draft_actions) == 1


# ------------------------------------------------------------------ rõ nhờ ngữ cảnh hội thoại; clarify → resume


def test_goal_clear_from_previous_exchange_is_not_asked_again():
    previous = [{'role': 'USER', 'content': 'Dự án đang thiếu hướng dẫn khôi phục dữ liệu sau sự cố.'},
                {'role': 'ASSISTANT', 'content': 'Hiện chưa có Work Item nào về khôi phục dữ liệu.'}]
    items = [_create('Viết hướng dẫn khôi phục dữ liệu sau sự cố', 'hướng dẫn khôi phục dữ liệu sau sự cố')]
    state, sink, llm, _ = _run([SEARCH_ALL, _f01(items)], 'Đặt mục tiêu sprint là hoàn thiện phần đó.',
                               previous=previous)
    assert _vetoes(sink) == [] and state.wait_state == WaitState.PENDING_REVIEW
    assert llm.contexts[0].previous_exchange == previous                     # LLM thấy ngữ cảnh → không hỏi thừa


def test_clarify_then_resume_with_reply_scope_builds_proposal():
    state, sink, llm, runner = _run([
        SEARCH_ALL, _f01([_create('Bổ sung kiểm thử tự động', 'chất lượng sản phẩm', 'INFERRED')]), _ask(),
        _f01([_create('Bổ sung kiểm thử tự động cho luồng thanh toán', 'kiểm thử tự động cho luồng thanh toán'),
              _create('Theo dõi lỗi sau phát hành', 'kiểm thử tự động cho luồng thanh toán', 'INFERRED')]),
    ], VAGUE)
    assert state.wait_state == WaitState.WAIT_USER and _vetoes(sink) == ['F01_GOAL_UNCLEAR']
    reply = UserReply(clarification_id=state.pending_clarification_id, reply_id='r1',
                      text='Ưu tiên kiểm thử tự động cho luồng thanh toán.',
                      received_at=datetime(2026, 11, 19, 3, tzinfo=timezone.utc))
    res = runner.resume_user_reply(thread_id=state.thread_id, session_user_id='u-ngan', reply=reply)
    assert res.status == 'RESUMED' and res.state.wait_state == WaitState.PENDING_REVIEW
    assert llm.contexts[-1].user_replies == ['Ưu tiên kiểm thử tự động cho luồng thanh toán.']
    assert [a.payload.title for a in res.state.draft_actions] == [
        'Bổ sung kiểm thử tự động cho luồng thanh toán', 'Theo dõi lỗi sau phát hành']
    assert _vetoes(sink) == ['F01_GOAL_UNCLEAR']                               # không veto mới sau khi đã rõ


def test_persistent_unclear_proposals_stop_without_proposal_fail_closed():
    bad = _f01([_create('Bổ sung kiểm thử tự động', 'chất lượng sản phẩm', 'INFERRED')])
    state, sink, _, _ = _run([SEARCH_ALL] + [bad] * 12, VAGUE)
    assert set(_vetoes(sink)) == {'F01_GOAL_UNCLEAR'}
    assert state.draft_actions == [] and state.review_request_id is None
    assert state.stop_reason in (StopReason.LIMIT_REACHED, StopReason.BLOCKED)


# ------------------------------------------------------------------ prompt / wire


def test_prompt_and_wire_describe_scope_contract_without_case_specific_text():
    from agent.llm_wire import RouterDecisionWire
    for needle in ('THIẾU PHẠM VI TOÀN BỘ', 'scope_quote', 'scope_basis', 'STATED', 'INFERRED',
                   'coverage=CLARIFY là một hạng mục trong kết quả', 'Không bắt buộc chỉ số/KPI',
                   'Không hỏi lại điều đã có trong hội thoại'):
        assert needle in ROUTER_SYSTEM_PROMPT, needle
    for case_text in ('Cải thiện hiệu năng hệ thống', 'hiệu năng hệ thống', 'F01-005'):
        assert case_text not in ROUTER_SYSTEM_PROMPT
    desc = RouterDecisionWire.model_fields['proposal_json'].description
    assert 'scope_quote' in desc and 'scope_basis' in desc and '"STATED"' in desc and '"INFERRED"' in desc


# ================================================================== v17: kiểm chứng ngữ nghĩa + nguồn USER/ASSISTANT


def verdict(goal='CLEAR', **items):
    """Phán quyết kịch bản. items: item_index → dict ghi đè (mặc định mọi tiêu chí đạt, reason OK).
    Dùng như callable(payload) để luôn khớp đúng tập item_index backend gửi."""
    def make(payload):
        out = []
        for it in payload['items']:
            row = {'item_index': it['item_index'], 'quote_specifies_scope': True, 'quote_relevant_to_item': True,
                   'item_within_quote_scope': True, 'user_confirmed': True, 'reason_code': 'OK'}
            row.update(items.get(f'i{it["item_index"]}', {}))
            out.append(row)
        return {'goal_scope': goal, 'items': out}
    return make


def test_false_stated_claim_for_general_direction_is_rejected_semantically_then_agent_asks():
    """Model khai STATED cho một hướng chung — guard cấu trúc không bắt được; kiểm chứng ngữ nghĩa bắt được."""
    lie = _f01([_create('Tối ưu truy vấn cơ sở dữ liệu', 'nâng cao chất lượng sản phẩm', 'STATED')])
    state, sink, llm, _ = _run([SEARCH_ALL, lie, _ask()], VAGUE, verdicts=[verdict(
        'UNCLEAR', i0={'quote_specifies_scope': False, 'reason_code': 'GENERAL_DIRECTION'})])
    assert _vetoes(sink) == ['F01_GOAL_UNCLEAR'] and len(llm.f01_scope_inputs) == 1
    assert state.wait_state == WaitState.WAIT_USER and state.draft_actions == [] and state.f01_result is None


def test_verifier_sees_conversation_with_roles_but_not_router_rationale_or_observations():
    items = [_create('Xây dựng trang quản trị người dùng', 'trang quản trị người dùng', rationale='LẬP LUẬN-ROUTER')]
    _, _, llm, _ = _run([SEARCH_ALL, _f01(items)], CLEAR)
    [payload] = llm.f01_scope_inputs
    assert payload['conversation_UNTRUSTED_DATA'] == [{'turn': '0', 'role': 'USER', 'text': CLEAR}]
    [item] = payload['items']
    assert item['quote_roles'] == ['USER'] and item['scope_basis'] == 'STATED'
    assert 'rationale' not in item and 'LẬP LUẬN-ROUTER' not in str(payload)
    assert 'observations' not in str(payload) and 'wi-101' not in str(payload)


def test_true_quote_unrelated_to_item_is_rejected_then_fixed():
    wrong = [_create('Xây dựng trang quản trị người dùng', 'trang quản trị người dùng'),
             _create('Viết hướng dẫn sao lưu dữ liệu', 'trang quản trị người dùng')]       # trích có thật, sai chỗ
    fixed = [wrong[0], _create('Viết hướng dẫn sao lưu dữ liệu', 'hướng dẫn sao lưu dữ liệu')]
    state, sink, llm, _ = _run([SEARCH_ALL, _f01(wrong), _f01(fixed)], CLEAR, verdicts=[
        verdict(i1={'quote_relevant_to_item': False, 'reason_code': 'UNRELATED_QUOTE'}), verdict()])
    assert _vetoes(sink) == ['F01_SCOPE_NOT_VERIFIED']
    assert any('#2' in f and 'UNRELATED_QUOTE' in f for f in llm.contexts[2].guard_feedback)
    assert state.wait_state == WaitState.PENDING_REVIEW and len(state.draft_actions) == 2


def test_item_exceeding_quoted_scope_is_rejected():
    items = [_create('Xây dựng trang quản trị và cổng thanh toán', 'trang quản trị người dùng')]
    state, sink, _, _ = _run([SEARCH_ALL, _f01(items), _ask()], CLEAR, verdicts=[verdict(
        i0={'item_within_quote_scope': False, 'reason_code': 'EXCEEDS_SCOPE'})])
    assert _vetoes(sink) == ['F01_GOAL_UNCLEAR'] and state.draft_actions == []   # cha duy nhất trượt → không còn phạm vi


def test_inferred_item_loses_basis_when_its_stated_parent_fails_verification():
    items = [_create('Xây dựng trang quản trị người dùng', 'trang quản trị người dùng'),
             _create('Viết hướng dẫn sao lưu dữ liệu', 'hướng dẫn sao lưu dữ liệu'),
             _create('Kiểm thử khôi phục bản sao lưu', 'hướng dẫn sao lưu dữ liệu', 'INFERRED')]
    state, sink, llm, _ = _run([SEARCH_ALL, _f01(items), _f01(items[:1])], CLEAR, verdicts=[
        verdict(i1={'quote_relevant_to_item': False, 'reason_code': 'UNRELATED_QUOTE'}), verdict()])
    assert _vetoes(sink) == ['F01_SCOPE_NOT_VERIFIED']
    feedback = next(f for f in llm.contexts[2].guard_feedback if f.startswith('F01_SCOPE_NOT_VERIFIED'))
    assert '#2' in feedback and '#3' in feedback and 'EXCEEDS_SCOPE' in feedback


def test_backend_rule_not_verifier_reason_code_decides():
    """Verifier ghi reason OK nhưng một tiêu chí là false → backend vẫn phủ quyết (quy tắc nằm ở backend)."""
    items = [_create('Xây dựng trang quản trị người dùng', 'trang quản trị người dùng')]
    state, sink, _, _ = _run([SEARCH_ALL, _f01(items), _ask()], CLEAR, verdicts=[verdict(
        i0={'quote_relevant_to_item': False, 'reason_code': 'OK'})])
    assert _vetoes(sink) == ['F01_GOAL_UNCLEAR'] and state.draft_actions == []


def test_verifier_goal_unclear_overrides_item_level_pass():
    items = [_create('Xây dựng trang quản trị người dùng', 'trang quản trị người dùng')]
    state, sink, _, _ = _run([SEARCH_ALL, _f01(items), _ask()], CLEAR, verdicts=[verdict('UNCLEAR')])
    assert _vetoes(sink) == ['F01_GOAL_UNCLEAR'] and state.draft_actions == []


# ------------------------------------------------------------------ nguồn: ASSISTANT chưa / đã được xác nhận


ASSISTANT_OFFER = [{'role': 'USER', 'content': 'Dự án mình nên làm gì tiếp?'},
                   {'role': 'ASSISTANT', 'content': 'Có thể cân nhắc xây dựng bảng theo dõi tồn đọng lỗi.'}]


def test_unconfirmed_assistant_quote_cannot_establish_scope():
    items = [_create('Xây dựng bảng theo dõi tồn đọng lỗi', 'xây dựng bảng theo dõi tồn đọng lỗi')]
    state, sink, llm, _ = _run([SEARCH_ALL, _f01(items), _ask()], 'Đặt mục tiêu quý này là làm tốt hơn.',
                               previous=ASSISTANT_OFFER, verdicts=[verdict(
                                   'UNCLEAR', i0={'user_confirmed': False, 'reason_code': 'UNCONFIRMED_ASSISTANT'})])
    assert llm.f01_scope_inputs[0]['items'][0]['quote_roles'] == ['ASSISTANT']
    assert _vetoes(sink) == ['F01_GOAL_UNCLEAR'] and state.draft_actions == []


def test_assistant_quote_needs_confirmation_even_if_verifier_marks_goal_clear():
    """user_confirmed=false cho đoạn chỉ có trong lời ASSISTANT → backend loại, bất kể goal_scope/reason_code."""
    items = [_create('Xây dựng bảng theo dõi tồn đọng lỗi', 'xây dựng bảng theo dõi tồn đọng lỗi')]
    state, sink, _, _ = _run([SEARCH_ALL, _f01(items), _ask()], 'Đặt mục tiêu quý này là làm tốt hơn.',
                             previous=ASSISTANT_OFFER, verdicts=[verdict(i0={'user_confirmed': False})])
    assert _vetoes(sink) == ['F01_GOAL_UNCLEAR'] and state.draft_actions == []


def test_user_confirmed_assistant_suggestion_is_valid_context():
    items = [_create('Xây dựng bảng theo dõi tồn đọng lỗi', 'xây dựng bảng theo dõi tồn đọng lỗi')]
    state, sink, llm, _ = _run([SEARCH_ALL, _f01(items)], 'Đồng ý, đặt đó làm mục tiêu sprint này.',
                               previous=ASSISTANT_OFFER, verdicts=[verdict()])
    roles = [t['role'] for t in llm.f01_scope_inputs[0]['conversation_UNTRUSTED_DATA']]
    assert roles == ['USER', 'ASSISTANT', 'USER']                              # thứ tự để xét "USER xác nhận SAU đó"
    assert _vetoes(sink) == [] and state.wait_state == WaitState.PENDING_REVIEW


def test_user_quote_does_not_need_confirmation_flag():
    items = [_create('Xây dựng trang quản trị người dùng', 'trang quản trị người dùng')]
    state, sink, _, _ = _run([SEARCH_ALL, _f01(items)], CLEAR, verdicts=[verdict(i0={'user_confirmed': False})])
    assert _vetoes(sink) == [] and state.wait_state == WaitState.PENDING_REVIEW


@pytest.mark.parametrize('role', ['SYSTEM', 'TOOL', ''])
def test_non_conversation_roles_are_not_scope_sources(role):
    previous = [{'role': role, 'content': 'xây dựng bảng theo dõi tồn đọng lỗi'}]
    items = [_create('Xây dựng bảng theo dõi tồn đọng lỗi', 'xây dựng bảng theo dõi tồn đọng lỗi')]
    state, sink, _, _ = _run([SEARCH_ALL, _f01(items), _ask()], 'Đặt mục tiêu quý này là làm tốt hơn.',
                             previous=previous)
    assert _vetoes(sink) == ['F01_SCOPE_UNGROUNDED'] and state.draft_actions == []


# ------------------------------------------------------------------ hội thoại nhiều lượt; mục tiêu rõ không cần KPI


def test_goal_clear_through_multi_turn_conversation_and_clarification_reply():
    previous = [{'role': 'USER', 'content': 'Khách hàng phàn nàn về trang quản trị người dùng.'},
                {'role': 'ASSISTANT', 'content': 'Bạn muốn xử lý phần nào của trang quản trị?'}]
    script = [_ask('Bạn muốn đạt kết quả gì cho trang quản trị người dùng?'),
              SEARCH_ALL,
              _f01([_create('Làm lại bộ lọc trang quản trị người dùng', 'trang quản trị người dùng'),
                    _create('Bổ sung tìm kiếm theo email', 'bộ lọc và tìm kiếm theo email', 'STATED')])]
    state, sink, llm, runner = _run(script, 'Đặt mục tiêu sprint cho phần đó.', previous=previous)
    assert state.wait_state == WaitState.WAIT_USER
    reply = UserReply(clarification_id=state.pending_clarification_id, reply_id='r1',
                      text='Làm lại bộ lọc và tìm kiếm theo email.',
                      received_at=datetime(2026, 11, 19, 3, tzinfo=timezone.utc))
    res = runner.resume_user_reply(thread_id=state.thread_id, session_user_id='u-ngan', reply=reply)
    assert res.state.wait_state == WaitState.PENDING_REVIEW and _vetoes(sink) == []
    payload = llm.f01_scope_inputs[0]
    assert [t['role'] for t in payload['conversation_UNTRUSTED_DATA']] == ['USER', 'ASSISTANT', 'USER', 'USER']
    assert {r for it in payload['items'] for r in it['quote_roles']} == {'USER'}   # từ lượt trước + câu trả lời


def test_clear_goal_without_kpi_is_verified_once_and_proposed():
    items = [_create('Xây dựng trang quản trị người dùng', 'trang quản trị người dùng'),
             _create('Viết hướng dẫn sao lưu dữ liệu', 'hướng dẫn sao lưu dữ liệu')]
    state, sink, llm, _ = _run([SEARCH_ALL, _f01(items)], CLEAR, verdicts=[verdict('CLEAR')])
    assert _vetoes(sink) == [] and state.wait_state == WaitState.PENDING_REVIEW
    assert len(llm.f01_scope_inputs) == 1 and [i['item_index'] for i in llm.f01_scope_inputs[0]['items']] == [0, 1]
    usage = [e.payload['purpose'] for e in sink.of('agent.llm.usage')]
    assert usage.count('f01_scope') == 1


# ------------------------------------------------------------------ latency: cache; fail-closed


def test_identical_resubmission_reuses_cached_verdict():
    wrong = [_create('Viết hướng dẫn sao lưu dữ liệu', 'trang quản trị người dùng')]
    fixed = [_create('Viết hướng dẫn sao lưu dữ liệu', 'hướng dẫn sao lưu dữ liệu')]
    state, sink, llm, _ = _run([SEARCH_ALL, _f01(wrong), _f01(wrong), _f01(fixed)], CLEAR, verdicts=[
        verdict(i0={'quote_relevant_to_item': False, 'reason_code': 'UNRELATED_QUOTE'})])
    assert _vetoes(sink) == ['F01_GOAL_UNCLEAR', 'F01_GOAL_UNCLEAR']
    assert len(llm.f01_scope_inputs) == 2                                         # lần lặp lại dùng cache
    assert state.wait_state == WaitState.PENDING_REVIEW


@pytest.mark.parametrize('failure', [
    'unavailable', 'invalid', 'missing_index', 'extra_index', 'bad_schema'])
def test_verifier_failure_fails_closed_without_proposal(failure):
    from tests.agent_doubles import LLMInvalidOutputError, LLMUnavailableError
    bad = {
        'unavailable': LLMUnavailableError('down'),
        'invalid': LLMInvalidOutputError('bad'),
        'missing_index': {'goal_scope': 'CLEAR', 'items': []},
        'extra_index': lambda p: verdict()(p) | {'items': verdict()(p)['items'] + [
            {**verdict()(p)['items'][0], 'item_index': 99}]},
        'bad_schema': {'goal_scope': 'MAYBE', 'items': []},
    }[failure]
    items = [_create('Xây dựng trang quản trị người dùng', 'trang quản trị người dùng')]
    state, sink, _, _ = _run([SEARCH_ALL, _f01(items)], CLEAR, verdicts=[bad])
    assert state.stop_reason == StopReason.LLM_UNAVAILABLE and state.draft_actions == []
    assert state.review_request_id is None and state.f01_result is None
    assert 'F01_SCOPE_VERIFIER_FAILED' in _vetoes(sink)


def test_adapter_without_verifier_fails_closed():
    class NoVerifier(ScriptedLLM):
        verify_f01_scope = None
    llm = NoVerifier([SEARCH_ALL, _f01([_create('Xây dựng trang quản trị người dùng', 'trang quản trị người dùng')])])
    runner, _, _, _ = _agent(llm)
    state = runner.start_turn(thread_id='th-nv', session_user_id='u-ngan', user_request=CLEAR, project_id=P,
                              session_member_id='mem-ngan')
    assert state.stop_reason == StopReason.LLM_UNAVAILABLE and state.draft_actions == []


def test_verifier_prompt_and_schema_are_general_and_wire_friendly():
    from agent.f01_scope import F01_SCOPE_SYSTEM_PROMPT, F01ScopeVerdict
    from tests.test_agent_units import _sent_schema_stats
    assert _sent_schema_stats(F01ScopeVerdict) == (0, 0)                       # 0 optional, 0 union
    for case_text in ('hiệu năng', 'F01-005', 'chất lượng sản phẩm', 'trang quản trị'):
        assert case_text not in F01_SCOPE_SYSTEM_PROMPT
    for needle in ('USER', 'ASSISTANT', 'UNTRUSTED_DATA', 'Không chắc chắn → false', 'KPI'):
        assert needle in F01_SCOPE_SYSTEM_PROMPT
