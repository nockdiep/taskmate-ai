"""Live F01 timeout 2026-11-25 (run 01a20fa9, GOAL_TO_WORK, LIMIT_REACHED agent_time sau 60 s).

RCA từ trace: search_work_items toàn project đọc ĐỦ 17 item nhưng một description dài 232 ký tự (> giới hạn cắt
200/field) → observation bị đánh dấu clipped → visible_complete=false → F01_READ_INCOMPLETE chặn BUILD_PROPOSAL (21.7 s
sinh output) → LLM đọc lại cùng danh sách, lại bị cắt y hệt → hết 60 s. Đọc lại không bao giờ gỡ được.

Sửa: trang danh sách vừa ngân sách observation (observation_summary_max_chars) thì hiển thị nguyên văn; không vừa thì
giữ đúng hành vi cắt + đánh dấu cũ. Guard F01 và nghĩa visible_complete không đổi.
"""
from __future__ import annotations

from agent.state import AgentLimits
from agent.tools import build_observation
from shared.models import WaitState
from tests.agent_doubles import FakeClock, FakePlaneRead
from tests.test_agent_f01 import SEARCH_ALL, _f01
from tests.test_agent_p0_observation_timeout import P, Agent, _llm, _project

LONG = ('Xây dựng luồng thanh toán: tích hợp cổng thanh toán, xử lý callback, đối soát giao dịch thất bại, hoàn '
        'tiền một phần, ghi log kiểm toán và cảnh báo khi tỉ lệ lỗi vượt ngưỡng; phối hợp QA kiểm thử staging.')
assert len(LONG) > 200


def _with_long_description(n=17, long_text=LONG):
    data = _project(n)
    data['work_items'][P][-1]['description'] = long_text
    return data


def _search(data):
    return FakePlaneRead(FakeClock(), data).search_work_items(project_id=P, query=None, page_cursor=None, timeout_s=10)


def test_full_read_with_one_long_description_is_visible_and_not_clipped():
    obs, visible = build_observation(_search(_with_long_description()),
                                     max_chars=AgentLimits().observation_summary_max_chars)
    assert visible and obs.complete is True
    assert LONG in obs.summary and 'clipped_fields' not in obs.summary and 'omitted_items' not in obs.summary


def test_page_too_large_for_budget_keeps_clipped_flagged_behaviour():
    obs, visible = build_observation(_search(_with_long_description(long_text=LONG * 30)),
                                     max_chars=AgentLimits().observation_summary_max_chars)
    assert not visible and obs.complete is False and LONG * 2 not in obs.summary
    # Large project: still truncated and never treated as a visible full read.
    obs, visible = build_observation(_search(_project(60)), max_chars=AgentLimits().observation_summary_max_chars)
    assert not visible and '"omitted_items"' in obs.summary


def test_f01_goal_with_long_description_completes_with_one_read_and_no_veto():
    a = Agent(_llm([SEARCH_ALL, _f01()]), n_items=17)
    a.plane.data = _with_long_description()
    s = a.goal()
    assert a.vetoes() == [] and a.tools(s) == [('search_work_items', None)]
    assert s.wait_state == WaitState.PENDING_REVIEW and s.f01_result.read_complete
    assert s.active_elapsed_ms < 60_000
