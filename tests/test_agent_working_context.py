"""P1/P3/P6 — working context & state continuity của Agent Core (Live run 01a20fc1, F01 + F03, LIMIT_REACHED).

RCA từ trace: mỗi lượt LLM chỉ thấy observation (không kèm tham số đã gọi), không có ghi chú lượt trước → phân tích
lại 17 Work Item mỗi lượt (output 1.1k → 2.0k → 3.4k token), gọi F03 lần hai cho cùng hạng mục với title khác, rồi
đặt title trong proposal lệch với title đã gửi F03 → F01_RECOMMENDATION_MISMATCH khi đã hết thời gian.

Các test chỉ kiểm tra CƠ CHẾ (LLM là kịch bản đọc chính bối cảnh nó nhận); không phải bằng chứng intelligence Live.
Guard (MISMATCH, READ_INCOMPLETE...) giữ nguyên.
"""
from __future__ import annotations

import json

from shared.models import AssignmentResolution, Intent, ToolBudget, WaitState
from tests.agent_doubles import D, T
from tests.test_agent_f01 import ITEMS, P, SEARCH_ALL
from tests.test_agent_f01_f03 import CREATE_A, CREATE_B, by_title, f03_for, run


def _prompt(ctx) -> dict:
    return json.loads(ctx.to_prompt_json())


def _items_from_context(ctx, *, title_override=None):
    """LLM kịch bản: lấy recommendation_id từ recommendations_by_item theo title đã gửi F03 (không cần nhớ ID)."""
    by_title = {r['title_sent_to_f03']: r['recommendation_id'] for r in _prompt(ctx)['recommendations_by_item']}
    items = [dict(i) for i in ITEMS]
    for idx in (2, 3):
        title = items[idx]['title']
        if title in by_title:
            items[idx]['recommendation_id'] = by_title[title]
        if title_override and idx in title_override:
            items[idx]['title'] = title_override[idx]
    return items


def test_working_notes_and_tool_args_reach_the_next_reasoning_step():
    notes = 'Mục tiêu: 2 hạng mục CREATE. A="%s" cần gợi ý; B="%s" cần gợi ý. Đã đọc đủ.' % (
        CREATE_A['title'], CREATE_B['title'])
    seen = []

    def build(ctx):
        seen.append(_prompt(ctx))
        return D('BUILD_PROPOSAL', 'đối chiếu', intent=Intent.GOAL_TO_WORK,
                 proposal={'f01_items': _items_from_context(ctx)})

    search = SEARCH_ALL.model_copy(update={'working_notes': notes})
    a, s = run(lambda ref: [search, f03_for(CREATE_A), f03_for(CREATE_B), build])
    assert a.vetoes() == [] and s.wait_state == WaitState.PENDING_REVIEW
    p = seen[0]
    assert p['working_notes_from_previous_step'] == notes and s.working_notes == notes
    f03_obs = [o for o in p['observations_UNTRUSTED_DATA'] if o['tool'] == 'recommend_assignees']
    assert [o['args']['title'] for o in f03_obs] == [CREATE_A['title'], CREATE_B['title']]
    search_obs = next(o for o in p['observations_UNTRUSTED_DATA'] if o['tool'] == 'search_work_items')
    assert search_obs['args']['project_id'] == P
    index = {r['title_sent_to_f03']: r for r in p['recommendations_by_item']}
    for item in (CREATE_A, CREATE_B):
        assert index[item['title']]['recommendation_id'] == a.rec.issued[item['title']]
        assert index[item['title']]['for'] == 'F01_ITEM' and index[item['title']]['candidates']
    acts = by_title(s)
    assert {acts[i['title']].assignment_resolution for i in (CREATE_A, CREATE_B)} == {AssignmentResolution.RECOMMENDED}


def test_title_drift_is_still_vetoed_then_fixed_from_last_rejected_proposal_without_new_f03_calls():
    """Live RCA: title trong proposal lệch title đã gửi F03 → guard MISMATCH vẫn chặn (không nới). Lượt sau thấy
    last_rejected_proposal + recommendations_by_item → sửa đúng title, không gọi lại F03."""
    drifted = CREATE_A['title'] + ' (bản viết lại)'
    contexts = []

    def drift(ctx):
        items = _items_from_context(ctx)
        items[2]['title'] = drifted
        return D('BUILD_PROPOSAL', 'đối chiếu', intent=Intent.GOAL_TO_WORK, proposal={'f01_items': items})

    def fix(ctx):
        p = _prompt(ctx)
        contexts.append(p)
        rejected = p['last_rejected_proposal']['f01_items']
        sent = {r['recommendation_id']: r['title_sent_to_f03'] for r in p['recommendations_by_item']}
        for item in rejected:
            if item.get('recommendation_id') in sent:
                item['title'] = sent[item['recommendation_id']]
        return D('BUILD_PROPOSAL', 'sửa title theo F03', intent=Intent.GOAL_TO_WORK, proposal={'f01_items': rejected})

    a, s = run(lambda ref: [SEARCH_ALL, f03_for(CREATE_A), f03_for(CREATE_B), drift, fix])
    assert [v.split(':')[0] for v in a.vetoes()] == ['F01_RECOMMENDATION_MISMATCH']
    assert any('F01_RECOMMENDATION_MISMATCH' in g for g in contexts[0]['guard_feedback'])
    assert len(a.rec.calls) == 2                                           # không gọi F03 lại
    assert s.wait_state == WaitState.PENDING_REVIEW and s.last_rejected_proposal is None
    acts = by_title(s)
    assert acts[CREATE_A['title']].recommendation_id == a.rec.issued[CREATE_A['title']]


def test_notes_are_kept_when_a_step_omits_them_and_are_not_traced():
    secret = 'ghi chú có tên Nguyễn Văn Nam'
    a, s = run(lambda ref: [SEARCH_ALL.model_copy(update={'working_notes': secret}), f03_for(CREATE_A),
                            lambda ctx: D('BUILD_PROPOSAL', 'x', intent=Intent.GOAL_TO_WORK,
                                          proposal={'f01_items': _items_from_context(ctx)})])
    assert s.working_notes == secret                                       # bước sau không ghi đè bằng rỗng
    blob = json.dumps([e.model_dump(mode='json') for e in a.sink.events], ensure_ascii=False)
    assert secret not in blob                                              # ghi chú không vào trace


def test_notes_do_not_leak_into_a_new_request_on_the_same_thread():
    from tests.test_agent_f01_f03 import Agent
    seen = []

    def second(ctx):
        seen.append(_prompt(ctx))
        return D('ANSWER_READ_ONLY', 'y', intent=Intent.READ_ONLY, answer_text='y')

    a = Agent([D('ANSWER_READ_ONLY', 'x', intent=Intent.READ_ONLY, answer_text='x', working_notes='kế hoạch cũ'),
               second])
    a.runner.start_turn(thread_id='th-wc', session_user_id='u-ngan', user_request='Câu 1', project_id=P,
                        session_member_id='mem-ngan')
    s = a.runner.start_turn(thread_id='th-wc', session_user_id='u-ngan', user_request='Câu 2', project_id=P,
                            session_member_id='mem-ngan')
    assert seen[0]['working_notes_from_previous_step'] == '' and s.working_notes == ''


def test_prompt_states_consistent_work_quality_and_goal_completion_principles():
    from agent.routing import ROUTER_SYSTEM_PROMPT
    for needle in ('working_notes_from_previous_step', 'recommendations_by_item', 'last_rejected_proposal',
                   'mặc định cân nhắc tìm người phù hợp', 'Không tuyên bố đã hoàn thành',
                   'không phải chuỗi bước'):
        assert needle in ROUTER_SYSTEM_PROMPT, needle
    assert 'bạn tự quyết định có gọi' not in ROUTER_SYSTEM_PROMPT          # mâu thuẫn F01/F05 cũ đã bỏ


def test_budget_is_120s_and_router_gets_the_remaining_budget():
    assert ToolBudget.model_fields['max_run_seconds'].default == 120
    a, s = run(lambda ref: [SEARCH_ALL, D('ANSWER_READ_ONLY', 'x', intent=Intent.READ_ONLY, answer_text='x')])
    assert a.llm.timeouts[0] == 120 and s.tool_budget.max_run_seconds == 120
