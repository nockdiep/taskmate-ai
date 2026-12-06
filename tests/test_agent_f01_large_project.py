"""Live F01 timeout 2026-11-26 (run 01a217c6, GOAL_TO_WORK, LIMIT_REACHED agent_time 120 s).

RCA từ trace + checkpoint: project tăng 16 → 28 Work Item. search_work_items toàn project đọc ĐỦ (1 trang, complete)
nhưng observation vượt observation_summary_max_chars → 3 item bị lược + 2 description bị cắt → visible_complete=False.
LLM tự đọc bù đúng 3 item bị lược bằng get_work_item (visible_complete=True) nhưng guard F01 chỉ chấp nhận chuỗi search
mà MỌI trang visible_complete → F01_READ_INCOMPLETE ×2, đọc lại search vẫn bị lược y hệt → hết 120 s. Với project vượt
ngân sách observation, guard không bao giờ đạt được dù LLM đã thấy mọi item.

Sửa: ToolCallRecord ghi unseen_ids (item bị lược/cắt). Guard chấp nhận chuỗi search đầy đủ khi MỌI unseen_id đã được
get_work_item đọc trọn SAU trang đó (cùng project); veto nêu rõ ID cần đọc. get_work_item hiển thị nguyên văn khi vừa
ngân sách (như trang danh sách). Không đổi timeout, ngân sách observation, model hay ý nghĩa "LLM thấy trọn".
"""
from __future__ import annotations

import json
import re

from agent.routing import full_project_search_complete
from agent.state import AgentLimits
from agent.tools import build_observation, unseen_work_item_ids
from shared.models import WaitState
from tests.agent_doubles import FakeClock, FakePlaneRead, PolicyLLM, T
from tests.test_agent_f01 import SEARCH_ALL, _f01
from tests.test_agent_f01_long_description import LONG
from tests.test_agent_p0_observation_timeout import P, ROUTE_S, Agent, _project

N = 34                                   # vượt observation_summary_max_chars → một phần item bị lược (live: 28)
_ID_LIST = re.compile(r'chưa thấy trọn: ([^.]+)\.')


def _search(data):
    return FakePlaneRead(FakeClock(), data).search_work_items(project_id=P, query=None, page_cursor=None, timeout_s=10)


def _veto_ids(ctx) -> list[str]:
    for fb in ctx.guard_feedback:
        if fb.startswith('F01_READ_INCOMPLETE') and (m := _ID_LIST.search(fb)):
            return [i.strip() for i in m.group(1).split(',')]
    return []


def _reading_policy(*, skip_last: bool = False):
    """LLM động: đọc toàn project, đề xuất; bị veto thì đọc bù đúng các ID guard nêu rồi đề xuất lại."""
    todo: list[str] = []
    taken: set[str] = set()

    def policy(ctx):
        if not ctx.observations:
            return SEARCH_ALL
        ids = [i for i in _veto_ids(ctx) if i not in taken]
        if ids and not todo:
            taken.update(ids)
            todo.extend(ids[:-1] if skip_last else ids)
        if todo:
            return T('get_work_item', 'đọc trọn Work Item bị rút gọn', project_id=P, work_item_id=todo.pop(0))
        return _f01()
    return policy


def test_unseen_ids_are_exactly_the_omitted_or_clipped_items():
    data = _project(N)
    data['work_items'][P][0]['description'] = LONG * 30          # quá dài cho cả bản nguyên văn → bị cắt
    res = _search(data)
    obs, visible = build_observation(res, max_chars=AgentLimits().observation_summary_max_chars)
    assert not visible and '"omitted_items"' in obs.summary
    unseen = unseen_work_item_ids(res, obs.summary)
    omitted = [i.work_item_id for i in res.data.items][-len(unseen) + 1:]
    assert unseen[0] == res.data.items[0].work_item_id and unseen[1:] == omitted
    assert unseen_work_item_ids(_search(_project(16)), build_observation(
        _search(_project(16)), max_chars=AgentLimits().observation_summary_max_chars)[0].summary) == []


def test_observation_lists_unseen_ids_including_clipped_and_stays_within_budget():
    limit = AgentLimits().observation_summary_max_chars
    data = _project(N)
    data['work_items'][P][0]['description'] = LONG * 30
    res = _search(data)
    obs, visible = build_observation(res, max_chars=limit)
    listed = json.loads(obs.summary)['unseen_work_item_ids']
    assert not visible and len(obs.summary) <= limit
    assert listed == unseen_work_item_ids(res, obs.summary) and res.data.items[0].work_item_id in listed
    many, _ = build_observation(_search(_project(80)), max_chars=limit)
    body = json.loads(many.summary)
    assert len(body['unseen_work_item_ids']) == 20 and body['unseen_more'] > 0 and len(many.summary) <= limit


def test_f01_live_shape_reads_listed_unseen_items_up_front_without_any_veto():
    """28-like project: phần bị lược + description dài bị cắt (như live 01a217c6). LLM đọc theo danh sách trong observation."""
    def policy(ctx):
        if not ctx.observations:
            return SEARCH_ALL
        listed = json.loads(ctx.observations[0]['data']).get('unseen_work_item_ids', [])
        read = {o['args'].get('work_item_id') for o in ctx.observations[1:]}
        todo = [i for i in listed if i not in read]
        if todo:
            return T('get_work_item', 'đọc trọn Work Item chưa thấy', project_id=P, work_item_id=todo[0])
        return _f01()
    a = Agent(PolicyLLM(policy, clock=FakeClock(), think_s=ROUTE_S), n_items=N)
    a.plane.data['work_items'][P][1]['description'] = LONG * 5     # bị cắt trong danh sách, get_work_item thấy trọn
    s = a.goal()
    assert a.vetoes() == [] and s.wait_state == WaitState.PENDING_REVIEW and s.f01_result.read_complete


def test_get_work_item_shows_full_description_when_it_fits():
    data = _project(16)
    data['work_items'][P][-1]['description'] = LONG
    wid = data['work_items'][P][-1]['work_item_id']
    res = FakePlaneRead(FakeClock(), data).get_work_item(project_id=P, work_item_id=wid, timeout_s=10)
    obs, visible = build_observation(res, max_chars=AgentLimits().observation_summary_max_chars)
    assert visible and LONG in obs.summary and 'clipped_fields' not in obs.summary


def test_f01_large_project_completes_after_reading_unseen_items_within_budget():
    a = Agent(PolicyLLM(_reading_policy(), clock=FakeClock(), think_s=ROUTE_S), n_items=N)
    s = a.goal()
    search = s.tool_calls[0]
    assert search.tool_contract == 'search_work_items' and not search.visible_complete and search.unseen_ids
    assert a.vetoes() == ['F01_READ_INCOMPLETE']                   # một lần veto, có danh sách ID cần đọc
    assert [c.tool_contract for c in s.tool_calls] == ['search_work_items'] + ['get_work_item'] * len(search.unseen_ids)
    assert s.wait_state == WaitState.PENDING_REVIEW and len(s.draft_actions) == 2
    assert s.f01_result.read_complete and s.active_elapsed_ms < 120_000


def test_f01_large_project_still_vetoed_if_any_unseen_item_was_not_read():
    a = Agent(PolicyLLM(_reading_policy(skip_last=True), clock=FakeClock(), think_s=ROUTE_S), n_items=N)
    s = a.goal()
    assert not full_project_search_complete(s) and s.draft_actions == []
    assert set(a.vetoes()) == {'F01_READ_INCOMPLETE'} and len(a.vetoes()) >= 2


def test_get_work_item_before_search_or_legacy_record_does_not_count():
    state =Agent(PolicyLLM(_reading_policy(), clock=FakeClock(), think_s=ROUTE_S), n_items=N).goal()
    search, reads = state.tool_calls[0], state.tool_calls[1:]
    assert full_project_search_complete(state)
    # Đọc bù TRƯỚC trang search không tính (nội dung có thể đã đổi).
    assert not full_project_search_complete(state.model_copy(update={'tool_calls': [*reads, search]}))
    # Bản ghi cũ (checkpoint trước bản sửa): không có unseen_ids → không được bù.
    legacy = search.model_copy(update={'unseen_ids': []})
    assert not full_project_search_complete(state.model_copy(update={'tool_calls': [legacy, *reads]}))
