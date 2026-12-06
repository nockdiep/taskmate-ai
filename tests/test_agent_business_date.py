"""Ngày nghiệp vụ trong ngữ cảnh router (D27) — Agent so hạn chót với business_date do backend cấp.

MOCK: LLM kịch bản (ghi lại RouterContext thật mà graph dựng), Plane READ giả. Clock cố định → không phụ thuộc ngày chạy.
Đồng hồ 2026-11-22T17:30Z = 2026-11-23 00:30 Asia/Ho_Chi_Minh → business_date phải là 2026-11-23 (không phải ngày UTC).
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

import pytest

from agent.graph import PROMPT_VERSION, AgentDeps
from agent.routing import (
    MAX_DUE_STATUS_ROWS,
    ROUTER_PROMPT_VERSION,
    ROUTER_SYSTEM_PROMPT,
    due_status,
    work_item_due_view,
)
from agent.runner import AgentRunner
from agent.state import AgentLimits
from shared.models import ErrorCode, Intent, StopReason
from tests.agent_doubles import D, FakeClock, FakePlaneRead, InMemoryTraceSink, ScriptedLLM, load_fixture

VN_MIDNIGHT_PLUS = datetime(2026, 11, 22, 17, 30, tzinfo=timezone.utc)
BUSINESS_DATE = date(2026, 11, 23)
DUES = {'wi-101': '2026-11-22', 'wi-102': '2026-11-23', 'wi-103': '2026-12-01', 'wi-104': None}
EXPECTED = {'wi-101': 'DATE_PASSED', 'wi-102': 'DUE_TODAY', 'wi-103': 'NOT_DUE', 'wi-104': 'NO_DUE_DATE'}


def _data():
    data = load_fixture()
    for item in data['work_items']['proj-web']:
        item['due_date'] = DUES.get(item['work_item_id'])
    return data


def _read(tool, **args):
    return D('CALL_READ_TOOL', 'tra cứu hạn chót', intent=Intent.READ_ONLY, tool_name=tool, tool_args=args)


def _runner(route, *, plane=None, clock=None):
    clock = clock or FakeClock(VN_MIDNIGHT_PLUS)
    plane = plane or FakePlaneRead(clock, _data())
    llm = ScriptedLLM(route)
    sink = InMemoryTraceSink()
    runner = AgentRunner(AgentDeps(plane=plane, llm=llm, clock=clock, recommender=None, limits=AgentLimits()),
                         trace_sink=sink)
    return runner, llm, plane, sink


def _ask(runner, text='Công việc nào đang quá hạn?'):
    return runner.start_turn(thread_id='th-due', session_user_id='u-ngan', user_request=text, project_id='proj-web',
                             session_member_id='mem-ngan')


def _prompt(ctx) -> dict:
    return json.loads(ctx.to_prompt_json())


# ------------------------------------------------------------------ due_status (tất định, không suy diễn)


@pytest.mark.parametrize('due, expected', [
    ('2026-11-22', 'DATE_PASSED'), (date(2026, 1, 1), 'DATE_PASSED'),
    ('2026-11-23', 'DUE_TODAY'), (BUSINESS_DATE, 'DUE_TODAY'),
    ('2026-11-24', 'NOT_DUE'), ('2027-01-01', 'NOT_DUE'),
    (None, 'NO_DUE_DATE'), ('', 'NO_DUE_DATE'),
    ('2026-02-30', 'INVALID_DUE_DATE'), ('30/11/2026', 'INVALID_DUE_DATE'), ('2026-11', 'INVALID_DUE_DATE'),
    (20261130, 'INVALID_DUE_DATE'), (datetime(2026, 11, 22, 23, 0, tzinfo=timezone.utc), 'INVALID_DUE_DATE'),
])
def test_due_status_cases(due, expected):
    assert due_status(due, BUSINESS_DATE) == expected


# ------------------------------------------------------------------ ngữ cảnh router do graph dựng


def test_router_context_carries_business_date_in_business_timezone_before_any_read():
    runner, llm, _, sink = _runner([D('ANSWER_READ_ONLY', 'chào', intent=Intent.READ_ONLY, answer_text='Xin chào')])
    _ask(runner, 'Chào bạn')
    p = _prompt(llm.contexts[0])
    assert p['business_date'] == '2026-11-23' and p['business_timezone'] == 'Asia/Ho_Chi_Minh'   # không phải 11-22 UTC
    assert p['work_item_due_status_COMPUTED'] == [] and p['work_item_due_status_truncated'] is False
    [started] = sink.of('agent.run.started')
    assert started.payload['prompt_version'] == PROMPT_VERSION and ROUTER_PROMPT_VERSION in PROMPT_VERSION
    assert ROUTER_PROMPT_VERSION == 'day3-router-v19'


def test_overdue_today_not_due_and_no_due_date_computed_from_read_data():
    route = [_read('search_work_items', project_id='proj-web'),
             D('ANSWER_READ_ONLY', 'trả lời', intent=Intent.READ_ONLY, answer_text='wi-101 quá hạn.')]
    runner, llm, _, _ = _runner(route)
    state = _ask(runner)
    assert state.stop_reason == StopReason.ANSWER_READ_ONLY
    second = _prompt(llm.contexts[1])
    assert second['business_date'] == '2026-11-23'
    got = {r['work_item_id']: (r['due_date'], r['due_status']) for r in second['work_item_due_status_COMPUTED']}
    assert got == {wid: (DUES[wid], EXPECTED[wid]) for wid in DUES}           # wi-104 không có hạn: không suy diễn
    assert second['unresolved_reads'] == []


def test_business_date_follows_injected_clock_not_wall_clock():
    clock = FakeClock(datetime(2026, 12, 2, 1, 0, tzinfo=timezone.utc))         # 2026-12-02 08:00 VN
    route = [_read('search_work_items', project_id='proj-web'),
             D('ANSWER_READ_ONLY', 'trả lời', intent=Intent.READ_ONLY, answer_text='ok')]
    runner, llm, _, _ = _runner(route, clock=clock)
    _ask(runner)
    p = _prompt(llm.contexts[1])
    assert p['business_date'] == '2026-12-02'
    assert {r['work_item_id']: r['due_status'] for r in p['work_item_due_status_COMPUTED']}['wi-103'] == 'DATE_PASSED'


def test_invalid_due_date_in_observed_record_is_flagged_not_guessed():
    route = [_read('search_work_items', project_id='proj-web'),
             D('ANSWER_READ_ONLY', 'trả lời', intent=Intent.READ_ONLY, answer_text='ok')]
    runner, _, _, _ = _runner(route)
    state = _ask(runner)
    key = next(k for k, r in state.observed_records.items() if r.source_id == 'wi-103')
    rec = state.observed_records[key]
    bad = state.model_copy(update={'observed_records': {
        **state.observed_records, key: rec.model_copy(update={'attrs': {**rec.attrs, 'due_date': '2026-02-30'}})}})
    rows, truncated = work_item_due_view(bad, BUSINESS_DATE)
    assert {r['work_item_id']: r['due_status'] for r in rows}['wi-103'] == 'INVALID_DUE_DATE' and truncated is False


def test_due_view_is_scoped_to_session_project_and_capped():
    route = [_read('search_work_items', project_id='proj-web'),
             D('ANSWER_READ_ONLY', 'trả lời', intent=Intent.READ_ONLY, answer_text='ok')]
    runner, _, _, _ = _runner(route)
    state = _ask(runner)
    other = state.model_copy(update={'project_id': 'proj-mobile'})
    assert work_item_due_view(other, BUSINESS_DATE) == ([], False)            # không lộ Work Item project khác
    rec = next(iter(r for r in state.observed_records.values() if r.kind == 'WORK_ITEM'))
    many = {f'WORK_ITEM:x{i}': rec.model_copy(update={'source_id': f'x{i:04d}'}) for i in range(MAX_DUE_STATUS_ROWS + 5)}
    rows, truncated = work_item_due_view(state.model_copy(update={'observed_records': many}), BUSINESS_DATE)
    assert len(rows) == MAX_DUE_STATUS_ROWS and truncated is True


# ------------------------------------------------------------------ READ lỗi / thiếu trang → không kết luận "không có"


def test_read_error_gives_no_due_rows_and_absence_claim_is_rejected():
    clock = FakeClock(VN_MIDNIGHT_PLUS)
    plane = FakePlaneRead(clock, _data())
    plane.errors['search_work_items'] = [ErrorCode.FORBIDDEN]
    route = [_read('search_work_items', project_id='proj-web'),
             D('ANSWER_READ_ONLY', 'kết luận', intent=Intent.READ_ONLY, answer_text='Không có việc quá hạn.',
               asserts_absence=True),
             D('STOP_READ_FAILED', 'không đọc được')]
    runner, llm, _, sink = _runner(route, plane=plane, clock=clock)
    state = _ask(runner)
    p = _prompt(llm.contexts[1])
    assert p['work_item_due_status_COMPUTED'] == [] and p['unresolved_reads']    # không có dữ liệu để kết luận
    steps = [(e.payload['decision_kind'], e.payload['accepted']) for e in sink.of('agent.step')]
    assert ('ANSWER_READ_ONLY', False) in steps                                # guard B2 chặn khẳng định vắng mặt
    assert state.stop_reason == StopReason.READ_FAILED and state.answer_text is None


def test_incomplete_pagination_lists_only_read_items_and_blocks_absence_claim():
    clock = FakeClock(VN_MIDNIGHT_PLUS)
    plane = FakePlaneRead(clock, _data(), page_size=2)                         # chỉ đọc trang đầu (wi-101, wi-102)
    route = [_read('search_work_items', project_id='proj-web'),
             D('ANSWER_READ_ONLY', 'kết luận', intent=Intent.READ_ONLY, answer_text='Không có việc chưa đến hạn.',
               asserts_absence=True),
             D('ANSWER_READ_ONLY', 'nêu hạn chế', intent=Intent.READ_ONLY,
               answer_text='Mới đọc 1 trang: wi-101 quá hạn, wi-102 đến hạn hôm nay; chưa xác minh phần còn lại.')]
    runner, llm, _, sink = _runner(route, plane=plane, clock=clock)
    state = _ask(runner)
    p = _prompt(llm.contexts[1])
    assert {r['work_item_id']: r['due_status'] for r in p['work_item_due_status_COMPUTED']} == \
        {'wi-101': 'DATE_PASSED', 'wi-102': 'DUE_TODAY'}
    assert p['unresolved_reads']                                               # LLM thấy đọc chưa đủ
    steps = [(e.payload['decision_kind'], e.payload['accepted']) for e in sink.of('agent.step')]
    assert steps.count(('ANSWER_READ_ONLY', False)) == 1
    # Đọc chưa đủ: graph thay câu trả lời bằng thông báo an toàn (đã có từ trước), không giữ kết luận của LLM.
    assert state.stop_reason == StopReason.ANSWER_READ_ONLY
    assert 'chưa được đọc đầy đủ' in state.answer_text and 'Không có việc' not in state.answer_text


def test_router_prompt_states_due_date_rules():
    for needle in ('business_date', 'DATE_PASSED', 'DUE_TODAY', 'NOT_DUE', 'NO_DUE_DATE', 'INVALID_DUE_DATE',
                   'KHÔNG suy diễn hạn', 'unresolved_reads rỗng', 'asserts_absence=true', 'KHÔNG lọc',
                   'completion_status=UNKNOWN', 'kể cả theo tên/ID state'):
        assert needle in ROUTER_SYSTEM_PROMPT, needle


# ------------------------------------------------------------------ P2-1: phủ định "không có việc quá hạn"
# Regression trên CÂU TRẢ LỜI CUỐI (state.answer_text), không chỉ helper/guard.

SAFE = 'Chưa thể trả lời chắc chắn'
NO_OVERDUE = 'Không có công việc nào quá hạn trong dự án.'


def _no_past_due_data():
    """Không Work Item nào có hạn đã qua (wi-101 đổi sang tương lai) — dữ liệu mà câu "không có việc quá hạn" ĐÚNG."""
    data = _data()
    for item in data['work_items']['proj-web']:
        if item['work_item_id'] == 'wi-101':
            item['due_date'] = '2026-12-15'
    return data


def _final(route, *, data=None, page_size=100, mutate=None):
    clock = FakeClock(VN_MIDNIGHT_PLUS)
    plane = FakePlaneRead(clock, data or _no_past_due_data(), page_size=page_size)
    if mutate:
        mutate(plane)
    runner, _, _, _ = _runner(route, plane=plane, clock=clock)
    return _ask(runner, 'Có công việc nào đang quá hạn không?')


def _answer(text=NO_OVERDUE, absence=True):
    return D('ANSWER_READ_ONLY', 'kết luận', intent=Intent.READ_ONLY, answer_text=text, asserts_absence=absence)


def test_p2_1_full_unfiltered_complete_search_allows_negative_overdue_answer():
    state = _final([_read('search_work_items', project_id='proj-web'), _answer()])
    assert state.answer_text == NO_OVERDUE and state.answer_basis == 'LLM_VERIFIED_READ'


def test_p2_1_filtered_search_cannot_support_project_wide_negative():
    """search có query (đọc đủ trang của KẾT QUẢ LỌC) → unresolved_reads rỗng nhưng không phủ toàn project."""
    state = _final([_read('search_work_items', project_id='proj-web', query='API'), _answer()])
    assert state.answer_text.startswith(SAFE) and NO_OVERDUE not in state.answer_text
    assert 'NO_FULL_PROJECT_SEARCH' in state.answer_text and state.answer_basis == 'BACKEND_UNVERIFIED_READ'


@pytest.mark.parametrize('text, absence', [
    ('Tất cả công việc đều chưa đến hạn.', False),                      # phủ định ngầm, không cờ
    ('Dự án không có việc quá hạn.', False),
    ('There are no overdue tasks.', False),
    ('Kết quả: 0 công việc.', True),                                    # cờ + câu hỏi về quá hạn
])
def test_p2_1_negative_without_any_search_is_replaced(text, absence):
    state = _final([_answer(text, absence)])                             # không đọc gì
    assert state.answer_text.startswith(SAFE) and text not in state.answer_text


def test_p2_1_incomplete_pages_or_read_error_replaced_by_safe_answer():
    # Lần 1 guard B2 từ chối câu phủ định (có unresolved_reads); lần 2 LLM trả lời khác → node vẫn thay bằng an toàn.
    paged = _final([_read('search_work_items', project_id='proj-web'), _answer(absence=False),
                    _answer('Các việc đều ổn.', absence=False)], page_size=2)
    assert paged.answer_text.startswith(SAFE) and 'PAGINATION_INCOMPLETE' in paged.answer_text
    assert NO_OVERDUE not in paged.answer_text

    def forbid(plane):
        plane.errors['search_work_items'] = [ErrorCode.FORBIDDEN]
    failed = _final([_read('search_work_items', project_id='proj-web'), _answer(absence=False),
                     D('STOP_READ_FAILED', 'dừng')], mutate=forbid)
    assert failed.answer_text is None and failed.stop_reason == StopReason.READ_FAILED   # guard B2 + dừng


def test_p2_1_invalid_due_date_or_truncated_rows_block_negative(monkeypatch):
    import agent.routing as routing
    route = [_read('search_work_items', project_id='proj-web'), _answer()]
    real = routing.due_status
    monkeypatch.setattr(routing, 'due_status',
                        lambda due, bd: 'INVALID_DUE_DATE' if due == '2026-12-01' else real(due, bd))
    invalid = _final(route)                                              # wi-103 mang ngày "không hợp lệ"
    assert invalid.answer_text.startswith(SAFE) and 'INVALID_DUE_DATE' in invalid.answer_text
    monkeypatch.setattr(routing, 'due_status', real)
    monkeypatch.setattr(routing, 'MAX_DUE_STATUS_ROWS', 2)               # 4 Work Item > giới hạn 2
    truncated = _final(route)
    assert truncated.answer_text.startswith(SAFE) and 'DUE_STATUS_TRUNCATED' in truncated.answer_text


def test_p2_1_negative_while_a_due_date_has_passed_is_completion_inference():
    """wi-101 hạn 2026-11-22 đã qua: "không có việc quá hạn" = ngầm cho là đã hoàn thành → không hiển thị."""
    state = _final([_read('search_work_items', project_id='proj-web'), _answer()], data=_data())
    assert state.answer_text.startswith(SAFE) and 'COMPLETION_STATUS_UNKNOWN' in state.answer_text
    assert 'chưa kết luận về việc quá hạn' in state.answer_text


# ------------------------------------------------------------------ P2-2: hạn đã qua ≠ chưa hoàn thành


def test_p2_2_due_rows_mark_completion_unknown_even_for_done_state():
    """wi-101 ở state 'st-done' (tên/ID gợi ý đã xong) nhưng contract không có nhóm trạng thái → UNKNOWN."""
    route = [_read('search_work_items', project_id='proj-web'), _read('list_states', project_id='proj-web'),
             D('ANSWER_READ_ONLY', 'trả lời', intent=Intent.READ_ONLY, answer_text='ok')]
    runner, llm, _, _ = _runner(route)
    _ask(runner)
    rows = {r['work_item_id']: r for r in _prompt(llm.contexts[2])['work_item_due_status_COMPUTED']}
    assert rows['wi-101']['due_status'] == 'DATE_PASSED' and rows['wi-101']['completion_status'] == 'UNKNOWN'
    assert {r['completion_status'] for r in rows.values()} == {'UNKNOWN'}


@pytest.mark.parametrize('text', [
    'wi-101 quá hạn và vẫn còn mở.',                                     # việc chưa xác định → khẳng định còn mở
    'wi-101 đã qua hạn chót nhưng chưa hoàn thành.',
    'wi-101 quá hạn nhưng đã hoàn thành (state Done) nên không đáng lo.',  # suy từ tên state
    'wi-101 is overdue and still open.',
])
def test_p2_2_answer_asserting_completion_state_is_replaced(text):
    route = [_read('search_work_items', project_id='proj-web'),
             D('ANSWER_READ_ONLY', 'trả lời', intent=Intent.READ_ONLY, answer_text=text)]
    state = _final(route, data=_data())
    assert state.answer_text.startswith(SAFE) and text not in state.answer_text
    assert 'COMPLETION_STATUS_UNKNOWN' in state.answer_text


@pytest.mark.parametrize('text', [
    'wi-101 đã qua hạn chót (2026-11-22); chưa xác định đã hoàn thành hay chưa.',
    'wi-101 chỉ thực sự quá hạn khi việc chưa hoàn thành; hệ thống chưa có dữ liệu trạng thái.',
    'wi-102 đến hạn hôm nay, wi-103 chưa tới hạn chót, wi-104 không có hạn.',
    'wi-101 đã qua hạn chót, chưa xác định đã xong hay chưa; wi-103 chưa quá hạn.',   # từng việc, không phủ định toàn bộ
])
def test_p2_2_date_only_answer_with_stated_limitation_is_kept(text):
    route = [_read('search_work_items', project_id='proj-web'),
             D('ANSWER_READ_ONLY', 'trả lời', intent=Intent.READ_ONLY, answer_text=text)]
    state = _final(route, data=_data())
    assert state.answer_text == text and state.answer_basis == 'LLM_VERIFIED_READ'


# ------------------------------------------------------------------ trạng thái hoàn thành ĐÃ XÁC MINH (state_group)


class _PlaneWithGroups(FakePlaneRead):
    """FakePlaneRead + state_group theo nguồn (như READ adapter map từ Plane); mục không có → None (UNKNOWN)."""

    def __init__(self, clock, data, groups):
        super().__init__(clock, data)
        self.groups = groups

    def _summary(self, project_id, w, cls=None, **extra):
        from shared.models import WorkItemSummary
        item = super()._summary(project_id, w, cls or WorkItemSummary, **extra)
        return item.model_copy(update={'state_group': self.groups.get(item.work_item_id)})


def _final_with_groups(text, groups):
    clock = FakeClock(VN_MIDNIGHT_PLUS)
    route = [_read('search_work_items', project_id='proj-web'),
             D('ANSWER_READ_ONLY', 'trả lời', intent=Intent.READ_ONLY, answer_text=text)]
    runner, _, _, _ = _runner(route, plane=_PlaneWithGroups(clock, _data(), groups), clock=clock)
    return _ask(runner, 'Có công việc nào đang quá hạn không?')


@pytest.mark.parametrize('text', [
    'wi-101 đã qua hạn chót và vẫn đang thực hiện.',
    'wi-101 quá hạn nhưng chưa hoàn thành.',
])
def test_completion_claim_about_item_with_verified_state_group_is_kept(text):
    """Detector báo quá hạn; Agent đọc được state_group (started) → khẳng định "chưa xong" có căn cứ, không bị thay."""
    state = _final_with_groups(text, {'wi-101': 'started'})
    assert state.answer_text == text and state.answer_basis == 'LLM_VERIFIED_READ'


def test_completion_claim_still_blocked_when_mentioned_item_status_unknown():
    state = _final_with_groups('wi-101 quá hạn và vẫn còn mở.', {'wi-102': 'started'})   # wi-101: không có nhóm
    assert state.answer_text.startswith(SAFE) and 'COMPLETION_STATUS_UNKNOWN' in state.answer_text


def test_completion_claim_without_item_reference_needs_every_read_item_verified():
    partial = _final_with_groups('Có việc đã qua hạn chót nhưng chưa hoàn thành.', {'wi-101': 'started'})
    assert partial.answer_text.startswith(SAFE) and 'COMPLETION_STATUS_UNKNOWN' in partial.answer_text
    groups = {w['work_item_id']: 'started' for w in _data()['work_items']['proj-web']}
    full = _final_with_groups('Có việc đã qua hạn chót nhưng chưa hoàn thành.', groups)
    assert full.answer_text == 'Có việc đã qua hạn chót nhưng chưa hoàn thành.'
