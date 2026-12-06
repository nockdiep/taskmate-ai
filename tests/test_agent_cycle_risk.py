"""Yêu cầu: "Kiểm tra Cycle hiện tại và lập phương án xử lý công việc có nguy cơ làm chậm tiến độ" (OFFLINE).

LLM theo chính sách (PolicyLLM): mỗi bước quyết định dựa trên observation đã có — test kiểm CƠ CHẾ: Agent tự chọn đọc
Cycle rồi Work Item, nhận trạng thái hạn/hoàn thành do backend tính, câu trả lời có căn cứ được giữ, câu khẳng định
không có căn cứ bị thay. KHÔNG chứng minh chất lượng suy luận của model thật (cần nghiệm thu bằng LLM thật).
"""
from __future__ import annotations

import json

from agent.graph import AgentDeps
from agent.runner import AgentRunner
from agent.state import AgentLimits
from shared.models import Intent
from tests.agent_doubles import D, FakeClock, FakePlaneRead, InMemoryTraceSink, PolicyLLM, T, load_fixture
from tests.test_agent_business_date import VN_MIDNIGHT_PLUS

P = 'proj-web'
ASK = 'Kiểm tra Cycle hiện tại và lập phương án xử lý công việc có nguy cơ làm chậm tiến độ.'
GROUPS = {'wi-101': 'started', 'wi-102': 'started', 'wi-103': 'unstarted', 'wi-104': 'completed'}


class Plane(FakePlaneRead):
    def _summary(self, project_id, w, cls=None, **extra):
        from shared.models import WorkItemSummary
        item = super()._summary(project_id, w, cls or WorkItemSummary, **extra)
        return item.model_copy(update={'state_group': GROUPS.get(item.work_item_id)})


def _data():
    data = load_fixture()
    for w in data['work_items'][P]:
        w['cycle_id'] = 'cyc-12'
        w['due_date'] = {'wi-101': '2026-11-20', 'wi-102': '2026-11-24', 'wi-103': '2026-12-01'}.get(w['work_item_id'])
    return data


def _run(final_answer):
    seen = []

    def policy(ctx):
        tools = [o['tool'] for o in ctx.observations]
        seen.append(tools)
        if 'list_cycles' not in tools:
            return T('list_cycles', 'xác định Cycle hiện tại', project_id=P)
        if 'search_work_items' not in tools:
            return T('search_work_items', 'đọc công việc của Cycle', project_id=P)
        due = {r['work_item_id']: r for r in json.loads(ctx.to_prompt_json())['work_item_due_status_COMPUTED']}
        return D('ANSWER_READ_ONLY', 'lập phương án', intent=Intent.READ_ONLY, answer_text=final_answer(due))
    clock = FakeClock(VN_MIDNIGHT_PLUS)
    sink = InMemoryTraceSink()
    runner = AgentRunner(AgentDeps(plane=Plane(clock, _data()), llm=PolicyLLM(policy), clock=clock, recommender=None,
                                   limits=AgentLimits()), trace_sink=sink)
    state = runner.start_turn(thread_id='th-cycle', session_user_id='u-ngan', user_request=ASK, project_id=P,
                              session_member_id='mem-ngan')
    return state, sink, seen


def test_agent_reads_cycle_then_items_and_grounded_plan_is_kept():
    def answer(due):
        assert due['wi-101']['due_status'] == 'DATE_PASSED' and due['wi-101']['completion_status'] == 'NOT_COMPLETED'
        assert due['wi-104']['completion_status'] == 'COMPLETED'
        return ('Sprint 12: wi-101 đã qua hạn chót (20/11) và vẫn đang thực hiện; wi-102 đến hạn hôm nay, chưa hoàn '
                'thành. Phương án: (1) ưu tiên gỡ vướng mắc wi-101 với người phụ trách và chốt hạn mới; (2) chuyển '
                'wi-103 (chưa bắt đầu) sang Cycle sau nếu không đủ nguồn lực.')
    state, sink, seen = _run(answer)
    steps = [e.payload['selected_tool'] for e in sink.of('agent.step') if e.payload['accepted']]
    assert steps[:2] == ['list_cycles', 'search_work_items'] and steps[-1] == 'ANSWER_READ_ONLY'
    assert state.answer_basis == 'LLM_VERIFIED_READ' and 'Phương án' in state.answer_text
    assert seen[0] == [] and seen[-1] == ['list_cycles', 'search_work_items']   # quyết định dựa trên observation


def test_unfounded_completion_claim_in_cycle_plan_is_replaced():
    GROUPS_BACKUP = dict(GROUPS)
    GROUPS.pop('wi-101')                                    # wi-101 không có nhóm trạng thái đã xác minh
    try:
        state, _, _ = _run(lambda due: 'wi-101 đã qua hạn chót và vẫn còn mở; cần xử lý ngay.')
    finally:
        GROUPS.clear()
        GROUPS.update(GROUPS_BACKUP)
    assert state.answer_basis == 'BACKEND_UNVERIFIED_READ' and 'COMPLETION_STATUS_UNKNOWN' in state.answer_text
