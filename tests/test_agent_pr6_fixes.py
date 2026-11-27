"""Regression cho 4 finding của GitHub PR #6 (Codex review) — WI-13 Agent.

P2-1 F05 deadline có dấu kết câu; P2-2 business fields của Work Item trong observation;
P2-3 ngân sách F03 không được cấp lại sau retry; P2-4 trace F02 không lộ tên trong meeting_text.
Không sleep thật, không gọi Plane WRITE.
"""
from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

import pytest

from agent.f05 import F05Extraction, sanitize_extraction
from agent.ids import new_id
from agent.tools import DispatchRequest, ToolDispatcher, build_observation, extract_records
from agent.trace import F02_SUMMARY_PREFIX, sensitive_terms, step, tool_result
from shared.contracts import ToolResult
from shared.models import (
    ErrorCode,
    Intent,
    RecommendAssigneesInput,
    WaitState,
    WorkItemDetail,
    WorkItemDraft,
)
from tests.agent_doubles import D, FakeClock, FakePlaneRead, FakeRecommender, ScriptedLLM, T, load_fixture
from tests.test_agent_day3 import Harness, assert_no_plane_write, item

REF = date(2026, 11, 20)


def _ev(field: str, quote: str) -> dict[str, str]:
    return {'field': field, 'quote': quote}


# ============================================================================ P2-1 F05 deadline + dấu kết câu


def test_p2_1_reproduction_deadline_with_terminal_period_is_kept():
    req = 'Tạo task API, hạn 30/11/2026.'
    raw = F05Extraction(title='API', due_date=date(2026, 11, 30),
                        field_evidence=[_ev('title', 'Tạo task API'), _ev('due_date', 'hạn 30/11/2026.')])
    ex = sanitize_extraction(raw, req, reference_date=REF)
    assert ex.due_date == date(2026, 11, 30)
    assert not any('due_date' in a for a in ex.ambiguities)


@pytest.mark.parametrize('req, quote, value', [
    ('Tạo task API, hạn 30/11/2026.', 'hạn 30/11/2026', date(2026, 11, 30)),
    ('Tạo task API, hạn 30-11-2026.', 'hạn 30-11-2026.', date(2026, 11, 30)),
    ('Tạo task API, hạn 30.11.2026.', 'hạn 30.11.2026.', date(2026, 11, 30)),
    ('Tạo task API, hạn 2026-11-30.', 'hạn 2026-11-30.', date(2026, 11, 30)),
    ('Tạo task API, hạn 30/11/2026!', 'hạn 30/11/2026!', date(2026, 11, 30)),
    ('Tạo task API hạn 30/11/2026?', 'hạn 30/11/2026?', date(2026, 11, 30)),
    ('Tạo task API hạn 30/11/2026, giao sau.', 'hạn 30/11/2026', date(2026, 11, 30)),
    ('Tạo task API, hạn 30/11.', 'hạn 30/11.', date(2026, 11, 30)),       # không năm → từ reference_date
    ('Tạo task API, hạn 30.11.', 'hạn 30.11.', date(2026, 11, 30)),
    ('Tạo task API, hạn 30/11/2026. Họp 25/11.', 'hạn 30/11/2026.', date(2026, 11, 30)),  # câu sau là ngày họp
])
def test_p2_1_terminal_punctuation_formats_kept(req, quote, value):
    raw = F05Extraction(title='API', due_date=value, field_evidence=[_ev('due_date', quote)])
    assert sanitize_extraction(raw, req, reference_date=REF).due_date == value


@pytest.mark.parametrize('req, quote, value', [
    ('Tạo task API, hạn 30/11/2026 hoặc 1/12/2026.', 'hạn 30/11/2026 hoặc 1/12/2026.', date(2026, 11, 30)),  # nhiều ngày
    ('Tạo task API, hạn khoảng 30/11/2026.', 'hạn khoảng 30/11/2026.', date(2026, 11, 30)),               # phỏng đoán
    ('Tạo task API, hạn 11/30/2026.', 'hạn 11/30/2026.', date(2026, 11, 30)),                              # tháng/ngày mơ hồ
    ('Tạo task API, hạn 30/11/2026.', 'hạn 30/11/2026.', date(2026, 12, 1)),                               # sai ngày
    ('Tạo task API, không đặt hạn 30/11/2026.', 'hạn 30/11/2026.', date(2026, 11, 30)),                    # phủ định
    ('Tạo task API, hạn 31/11/2026.', 'hạn 31/11/2026.', date(2026, 11, 30)),                              # ngày không tồn tại
    ('Tạo task API, hạn 30.11.2026.5', 'hạn 30.11.2026.5', date(2026, 11, 30)),                            # không phải dấu kết câu
    ('Tạo task API.', 'Tạo task API.', date(2026, 11, 30)),                                                # không nêu ngày
])
def test_p2_1_guards_not_weakened(req, quote, value):
    raw = F05Extraction(title='API', due_date=value, field_evidence=[_ev('due_date', quote)])
    assert sanitize_extraction(raw, req, reference_date=REF).due_date is None


def test_p2_1_deadline_reaches_f05_proposal():
    h = Harness(ScriptedLLM([D('RUN_F05_EXTRACTION', 'trích yêu cầu'),
                             T('search_work_items', 'kiểm tra trùng', project_id='proj-web', query='API báo cáo'),
                             D('BUILD_PROPOSAL', 'đề xuất tạo', intent=Intent.CHAT_TO_WORK,
                               proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_UNAVAILABLE'})],
                            [{'title': 'API báo cáo', 'project_text': 'TaskMate Web', 'due_date': '2026-11-30',
                              'field_evidence': [_ev('title', 'API báo cáo'), _ev('due_date', 'hạn 30/11/2026.')]}]))
    s = h.chat('Tạo task API báo cáo trong TaskMate Web, hạn 30/11/2026.')
    assert s.wait_state == WaitState.PENDING_REVIEW
    [a] = s.draft_actions
    assert a.payload.due_date == date(2026, 11, 30)
    assert_no_plane_write(h)


# ============================================================================ P2-2 business fields của Work Item


class _RichPlane(FakePlaneRead):
    """Fake adapter điền ĐỦ các trường WorkItemSummary có trong fixture (fake gốc bỏ due_date/cycle/labels)."""

    def _summary(self, project_id, w, cls=None, **extra):
        from tests.agent_doubles import BASE_TIME
        from datetime import timedelta
        from shared.models import WorkItemSummary
        cls = cls or WorkItemSummary
        return cls(project_id=project_id, created_at=BASE_TIME - timedelta(days=30), updated_at=BASE_TIME - timedelta(days=1),
                   **{k: w.get(k) for k in ('work_item_id', 'title', 'description', 'state_id', 'priority', 'due_date',
                                            'cycle_id')},
                   assignee_ids=w.get('assignee_ids', []), label_ids=w.get('label_ids', []), **extra)


def _rich_data() -> dict[str, Any]:
    data = load_fixture()
    web = data['work_items']['proj-web']
    web[0].update(due_date='2026-11-30', priority='high', cycle_id='cy-13', label_ids=['lb-api', 'lb-auth'])
    web[1].update(due_date=None, priority=None, cycle_id=None, label_ids=[])
    return data


def _call(plane, method, **kw):
    r = getattr(plane, method)(timeout_s=1, **kw)
    return r.model_copy(update={'call_id': new_id(), 'tool_name': method})


def test_p2_2_search_work_items_observation_carries_business_fields():
    clock = FakeClock()
    plane = _RichPlane(clock, _rich_data())
    res = _call(plane, 'search_work_items', project_id='proj-web', query=None, page_cursor=None)
    obs, visible = build_observation(res, max_chars=4000)
    items = {i['work_item_id']: i for i in json.loads(obs.summary)['items']}
    assert visible and obs.complete is True
    assert (items['wi-101']['due_date'], items['wi-101']['priority'], items['wi-101']['cycle_id'],
            items['wi-101']['label_ids']) == ('2026-11-30', 'high', 'cy-13', ['lb-api', 'lb-auth'])
    # None/[] giữ đúng nghĩa "không có", không suy diễn
    assert (items['wi-102']['due_date'], items['wi-102']['priority'], items['wi-102']['cycle_id'],
            items['wi-102']['label_ids']) == (None, None, None, [])
    recs = {r.source_id: r.attrs for r in extract_records(res)}
    assert recs['wi-101'] == {'state_id': 'st-done', 'assignee_ids': ['mem-nam-1'], 'due_date': '2026-11-30',
                              'priority': 'high', 'cycle_id': 'cy-13', 'label_ids': ['lb-api', 'lb-auth'],
                              'state_group': None}   # v11: nguồn fixture không cung cấp → None (không suy từ st-done)
    assert recs['wi-102']['due_date'] is None and recs['wi-102']['priority'] is None and recs['wi-102']['label_ids'] == []


def test_p2_2_get_work_item_observation_carries_business_fields():
    clock = FakeClock()
    plane = _RichPlane(clock, _rich_data())
    res = _call(plane, 'get_work_item', project_id='proj-web', work_item_id='wi-101')
    assert isinstance(res.data, WorkItemDetail)
    obs, visible = build_observation(res, max_chars=4000)
    view = json.loads(obs.summary)['item']
    assert visible and view['due_date'] == '2026-11-30' and view['priority'] == 'high'
    assert view['cycle_id'] == 'cy-13' and view['label_ids'] == ['lb-api', 'lb-auth']
    [rec] = extract_records(res)
    assert rec.attrs['due_date'] == '2026-11-30' and rec.attrs['cycle_id'] == 'cy-13'


def test_p2_2_truncated_observation_not_marked_visible_complete():
    clock = FakeClock()
    plane = _RichPlane(clock, _rich_data())
    res = _call(plane, 'get_work_item', project_id='proj-web', work_item_id='wi-101')
    obs, visible = build_observation(res, max_chars=120)  # quá nhỏ: LLM không thấy các field
    payload = json.loads(obs.summary)
    assert not visible and obs.complete is False and payload['visible_complete'] is False
    assert 'due_date' not in obs.summary
    res2 = _call(plane, 'search_work_items', project_id='proj-web', query=None, page_cursor=None)
    obs2, visible2 = build_observation(res2, max_chars=420)
    assert not visible2 and obs2.complete is False and json.loads(obs2.summary)['omitted_items'] >= 1


def test_p2_2_graph_observed_records_keep_fields():
    from tests.test_agent_graph import run_agent
    clock = FakeClock()
    r = run_agent(ScriptedLLM([T('get_work_item', 'xem hạn', project_id='proj-web', work_item_id='wi-101'),
                               D('ANSWER_READ_ONLY', 'trả lời hạn', intent=Intent.READ_ONLY,
                                 answer_text='wi-101 hạn 2026-11-30, ưu tiên high.')]),
                  request='wi-101 hạn khi nào?', plane=_RichPlane(clock, _rich_data()), clock=clock)
    rec = r.state.observed_records['wi-101'] if 'wi-101' in r.state.observed_records else \
        next(v for v in r.state.observed_records.values() if v.source_id == 'wi-101')
    assert rec.attrs['due_date'] == '2026-11-30' and rec.attrs['priority'] == 'high'
    assert rec.attrs['cycle_id'] == 'cy-13' and rec.attrs['label_ids'] == ['lb-api', 'lb-auth']
    assert '2026-11-30' in r.state.observations[-1].summary


# ============================================================================ P2-3 ngân sách F03


class _ScriptedRecommender(FakeRecommender):
    """Mỗi lần gọi: (latency giả, ErrorCode|None). Ghi lại timeout_s được cấp."""

    def __init__(self, clock, steps):
        super().__init__(clock)
        self.steps = list(steps)

    def recommend_assignees(self, request, *, timeout_s):
        latency, err = self.steps.pop(0)
        self.latency_s, self.error = latency, err
        return super().recommend_assignees(request, timeout_s=timeout_s)


def _f03_dispatch(steps, *, f03_timeout_s=45.0, backoff=0.5, max_attempts=2, remaining_agent_ms=60_000):
    clock = FakeClock()
    rec = _ScriptedRecommender(clock, steps)
    d = ToolDispatcher(plane=FakePlaneRead(clock), recommender=rec, clock=clock, max_attempts=max_attempts,
                       read_timeout_s=5.0, f03_timeout_s=f03_timeout_s, retry_backoff_s=backoff)
    out = d.dispatch(DispatchRequest(tool_name='recommend_assignees', raw_args={'project_id': 'proj-web'},
                                     session_user_id='u1', call_id=new_id(), remaining_agent_ms=remaining_agent_ms,
                                     tool_calls_exhausted=False),
                     build_f03_input=lambda a: RecommendAssigneesInput(action_id='a1', project_id=a.project_id,
                                                                       work_item_draft=WorkItemDraft(title='X'),
                                                                       request_id='q1'))
    return out, rec, clock


def test_p2_3_first_attempt_exhausts_budget_no_retry():
    out, rec, clock = _f03_dispatch([(45.0, ErrorCode.TIMEOUT), (0.0, None)])
    assert len(out.attempts) == 1 and rec.timeouts == [45.0]
    assert out.result.error_code == ErrorCode.TIMEOUT and clock.sleeps == []
    assert out.excluded_time_s == pytest.approx(45.0) and out.agent_time_ms == 0


def test_p2_3_fast_failure_retries_with_remaining_budget_only():
    out, rec, clock = _f03_dispatch([(10.0, ErrorCode.TIMEOUT), (0.0, None)])
    assert [a.status for a in out.attempts] == ['ERROR', 'SUCCESS']
    assert rec.timeouts[0] == pytest.approx(45.0)
    assert rec.timeouts[1] == pytest.approx(45.0 - 10.0 - 0.5)  # còn lại sau lần 1 và backoff, KHÔNG cấp lại 45s
    assert out.excluded_time_s == pytest.approx(10.5) and out.agent_time_ms == 0


def test_p2_3_backoff_would_exhaust_budget_stops():
    out, rec, clock = _f03_dispatch([(44.6, ErrorCode.TIMEOUT), (0.0, None)])  # còn 0.4s < backoff 0.5s
    assert len(out.attempts) == 1 and clock.sleeps == [] and len(rec.timeouts) == 1


def test_p2_3_total_time_of_all_attempts_within_budget():
    out, rec, clock = _f03_dispatch([(20.0, ErrorCode.RATE_LIMITED), (30.0, ErrorCode.TIMEOUT), (5.0, ErrorCode.TIMEOUT)],
                                    max_attempts=3)
    # lần 2 chỉ được 24.5s; adapter giả vượt (30s) → tổng vẫn đo đúng, không có lần 3 vì đã hết ngân sách
    assert rec.timeouts == [pytest.approx(45.0), pytest.approx(24.5)]
    assert len(out.attempts) == 2 and len(out.attempts) <= 3
    assert sum(rec.timeouts) <= 45.0 + 45.0 - 20.0  # không có lần nào nhận trọn 45s mới


def test_p2_3_respects_agent_independent_budget_and_max_attempts():
    # F03 không bị cắt theo thời gian Agent còn lại (§3.2)
    out, rec, _ = _f03_dispatch([(1.0, ErrorCode.TIMEOUT), (1.0, ErrorCode.TIMEOUT), (1.0, None)], remaining_agent_ms=100)
    assert len(out.attempts) == 2 and rec.timeouts[0] == pytest.approx(45.0)
    assert rec.timeouts[1] == pytest.approx(43.5)


def test_p2_3_read_tool_budget_unchanged():
    clock = FakeClock()
    plane = FakePlaneRead(clock)
    plane.errors['list_members'] = [ErrorCode.TIMEOUT]
    d = ToolDispatcher(plane=plane, recommender=None, clock=clock, max_attempts=2, read_timeout_s=5.0,
                       f03_timeout_s=45.0, retry_backoff_s=0.5)
    out = d.dispatch(DispatchRequest(tool_name='list_members', raw_args={'project_id': 'proj-web'}, session_user_id='u1',
                                     call_id=new_id(), remaining_agent_ms=3_000, tool_calls_exhausted=False))
    assert [a.status for a in out.attempts] == ['ERROR', 'SUCCESS'] and clock.sleeps == [0.5]
    assert out.excluded_time_s == 0.0 and out.agent_time_ms == 500
    out2 = d.dispatch(DispatchRequest(tool_name='list_members', raw_args={'project_id': 'proj-web'}, session_user_id='u1',
                                      call_id=new_id(), remaining_agent_ms=0, tool_calls_exhausted=False))
    assert not out2.counted and out2.rejected_reason == 'AGENT_TIME_EXHAUSTED'


# ============================================================================ P2-4 PII trong trace F02

MEETING_AN = 'Chốt: gửi báo cáo cho Nguyễn Văn An.'
SUMMARY_AN = 'Tạo việc gửi báo cáo cho Nguyễn Văn An.'


def _meeting_harness(summary=SUMMARY_AN, text=MEETING_AN, quote=MEETING_AN):
    f02 = {'items': [item('ACTION', 'Gửi báo cáo', quote)]}
    script = [D('RUN_F02_EXTRACTION', summary, intent=Intent.MEETING_TO_WORK),
              T('search_work_items', summary, project_id='proj-web'),
              D('BUILD_PROPOSAL', summary, intent=Intent.MEETING_TO_WORK, proposal={})]
    h = Harness(ScriptedLLM(script, f02=[f02]))
    return h, h.meeting(text)


def _all_trace_text(h) -> str:
    return json.dumps([e.model_dump(mode='json') for e in h.sink.events], ensure_ascii=False)


def test_p2_4_reproduction_meeting_name_not_in_trace_without_list_members():
    h, s = _meeting_harness()
    assert not any(r.kind == 'MEMBER' for r in s.observed_records.values())  # chưa list_members
    blob = _all_trace_text(h)
    for part in ('Nguyễn', 'Văn An', 'Văn', ' An'):
        assert part not in blob
    summaries = [e.payload['decision_summary'] for e in h.sink.of('agent.step') if e.payload['decision_summary']]
    # Fail-closed: run F02 chỉ ghi summary cấu trúc do backend dựng, không văn bản tự do
    assert summaries and all(x.startswith(F02_SUMMARY_PREFIX) for x in summaries)
    # meeting_text nguyên văn / title không vào trace
    assert MEETING_AN not in blob and 'gửi báo cáo' not in blob and 'báo cáo' not in blob
    # proposal + evidence giữ nguyên nội dung biên bản
    assert s.wait_state == WaitState.PENDING_REVIEW
    [a] = s.draft_actions
    assert a.payload.title == 'Gửi báo cáo'
    assert 'Nguyễn Văn An' in a.payload.description
    assert any('Nguyễn Văn An' in ref.excerpt for ref in a.evidence_refs)
    assert s.f02_extraction is not None and any('Nguyễn Văn An' in i.quote for i in s.f02_extraction.items)
    assert_no_plane_write(h)
    # metadata audit vẫn còn
    st = h.sink.of('agent.step')
    for e in st:
        p = e.payload
        assert p['decision_kind'] and p['selected_tool'] and isinstance(p['accepted'], bool)
        assert 'guard_reason' in p and isinstance(p['duration_ms'], int)
        assert e.event_id and e.trace_id
    assert h.sink.of('agent.run.started')


_PII_TAIL = ', email an.nguyen@x.vn, sđt 0912345678'


@pytest.mark.parametrize('text, summary', [
    ('An gửi báo cáo tuần cho khách.', 'An gửi báo cáo tuần'),                          # tên 1 từ đầu câu
    ('nguyễn văn an gửi báo cáo tuần.', 'nguyễn văn an gửi báo cáo tuần'),              # chữ thường
    ('Chốt: gửi báo cáo cho Nguyễn Văn An.', 'Tạo việc gửi báo cáo cho Nguyễn Văn An.'),
    ('Trần Thị Bích: tôi gửi báo cáo.', 'trần thị bích gửi báo cáo'),                   # nhãn người nói
    ('- ĐẶNG VĂN ÚT nhận việc deploy.', 'Đặng Văn Út nhận việc'),                       # viết hoa toàn bộ
    ('Chốt: gửi báo cáo tuần.', 'Giao cho Phạm Quốc Hùng gửi báo cáo'),                 # tên KHÔNG có trong biên bản
])
def test_p2_4_f02_step_summary_is_structured_fail_closed(text, summary):
    h, s = _meeting_harness(text=text, quote=text)
    assert not any(r.kind == 'MEMBER' for r in s.observed_records.values())
    ev = step(s, h.clock.now(), step_index=99, selected='llm.route', decision_kind='BUILD_PROPOSAL',
              decision_summary=summary + _PII_TAIL, accepted=False, guard_reason='DUPLICATE_UNCHECKED: chi tiết có tên',
              duration_ms=1)
    out = ev.payload['decision_summary']
    assert out.startswith(F02_SUMMARY_PREFIX) and 'BUILD_PROPOSAL' in out and 'REJECTED' in out
    words = {w.casefold() for w in re.findall(r'\w+', out)}
    summary_words = {w.casefold() for w in re.findall(r'\w+', summary + _PII_TAIL)}
    # chỉ còn token cấu trúc: không một từ nào của văn bản tự do (tên, email, sđt, nội dung) lọt vào
    assert words & summary_words <= {'f02_structured'}
    assert '@' not in out and '0912345678' not in out
    blob = json.dumps(ev.model_dump(mode='json'), ensure_ascii=False)
    assert text not in blob and 'chi tiết có tên' not in blob


def test_p2_4_f02_unsafe_kind_and_selected_are_neutralised():
    h, s = _meeting_harness()
    ev = step(s, h.clock.now(), step_index=1, selected='Nguyễn Văn An', decision_kind='gửi cho An',
              decision_summary='x', accepted=True, guard_reason=None, duration_ms=1)
    out = ev.payload['decision_summary']
    assert 'An' not in out.split() and '[UNKNOWN]' in out and '[NOT_ALLOWED]' in out


def test_p2_4_none_summary_stays_none():
    h, s = _meeting_harness()
    ev = step(s, h.clock.now(), step_index=1, selected='search_work_items', decision_kind='TOOL_REJECTED',
              decision_summary=None, accepted=False, guard_reason='BUDGET_EXHAUSTED', duration_ms=1)
    assert ev.payload['decision_summary'] is None


def test_p2_4_non_f02_runs_keep_existing_redaction():
    h = Harness(ScriptedLLM([D('ANSWER_READ_ONLY', 'chào', intent=Intent.READ_ONLY, answer_text='Xin chào')]))
    s = h.chat('Hỏi giúp Linh về task API')
    assert s.meeting_input is None
    ev = step(s, h.clock.now(), step_index=1, selected='llm.route', decision_kind='ANSWER_READ_ONLY',
              decision_summary='Trả lời cho Linh' + _PII_TAIL, accepted=True, guard_reason=None, duration_ms=1)
    out = ev.payload['decision_summary']
    assert not out.startswith(F02_SUMMARY_PREFIX)
    assert 'Linh' not in out and '[EMAIL]' in out and '[PHONE]' in out and 'Trả lời cho' in out


# ============================================================================ trace counts_agent_time


def test_trace_counts_agent_time_from_tool_spec_not_latency():
    # F03 hoàn thành TỨC THÌ (excluded_time_s == 0.0) vẫn phải được ghi counts_agent_time=False
    out, rec, _ = _f03_dispatch([(0.0, None)])
    assert out.excluded_time_s == 0.0 and out.result.status == 'SUCCESS'
    h, s = _meeting_harness()
    ev = tool_result(s, h.clock.now(), out, source_ids=[])
    assert ev.payload['counts_agent_time'] is False
    # F03 chậm cũng False; budget/timeout semantics không đổi
    slow, _, _ = _f03_dispatch([(12.0, None)])
    assert tool_result(s, h.clock.now(), slow, source_ids=[]).payload['counts_agent_time'] is False
    assert slow.excluded_time_s == pytest.approx(12.0) and slow.agent_time_ms == 0
    # READ tool luôn True
    clock = FakeClock()
    d = ToolDispatcher(plane=FakePlaneRead(clock), recommender=None, clock=clock, max_attempts=2, read_timeout_s=5.0,
                       f03_timeout_s=45.0, retry_backoff_s=0.5)
    rd = d.dispatch(DispatchRequest(tool_name='list_members', raw_args={'project_id': 'proj-web'}, session_user_id='u1',
                                    call_id=new_id(), remaining_agent_ms=60_000, tool_calls_exhausted=False))
    assert tool_result(s, h.clock.now(), rd, source_ids=[]).payload['counts_agent_time'] is True


def test_p2_4_sensitive_terms_include_meeting_text_candidates():
    _, s = _meeting_harness()
    _, maybe = sensitive_terms(s)
    assert {'Nguyễn', 'Văn', 'An'} <= set(maybe)
