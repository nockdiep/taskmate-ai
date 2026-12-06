"""Regression: F03 observability trong Agent live (trace/audit) — offline hoàn toàn.

Runtime thật (AgentRunner + F07 + F06 + trace SQLite) + F03RecommenderAdapter thật (MockRanker, không Claude) +
Plane MOCK. `_f03_recommend` được bọc để dựng đúng tình huống dữ liệu (đủ evidence / cả 3 ứng viên
INSUFFICIENT_DATA) — logic xếp hạng F03 không đổi, adapter vẫn tự tính status/read_complete.

Bao phủ:
- F03 chạy, đủ evidence → tool SUCCESS, sự kiện f03.recommendation đúng schema, Trace Viewer RECORDED.
- F03 chạy nhưng cả 3 ứng viên INSUFFICIENT_DATA → tool INCOMPLETE (không phải lỗi), proposal vẫn RECOMMENDED,
  không READ_FAILED, không gọi lại F03; Trace Viewer INSUFFICIENT_DATA.
- F03 không được gọi → NOT_CALLED.
- Tool SUCCESS/INCOMPLETE nhưng thiếu sự kiện F03 → EVENT_MISSING; F03 lỗi → FAILED; UI không nói "không gọi F03".
- Payload F03 của đường mock và live đều qua observability.schema.validate_payload và Trace Viewer đọc như nhau.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest

import f03.agent_adapter as adapter_mod
from agent.routing import check_decision, is_read_failure
from f03.agent_adapter import F03RecommenderAdapter
from observability.f03_payload import f03_recommendation_payload
from observability.schema import validate_payload
from runtime import StaticSessionDirectory, build_runtime
from shared.models import (
    ApproverRole,
    AssignmentResolution,
    EventEnvelope,
    EventType,
    FitLevel,
    Intent,
    StopReason,
    WaitState,
)
from tests.agent_doubles import D, ScriptedLLM, T
from ui.demo_backend import DemoBackend
from ui.demo_backend.trace_view import (
    F03_EVENT_MISSING,
    F03_FAILED,
    F03_INSUFFICIENT_DATA,
    F03_NOT_CALLED,
    F03_RECORDED,
    build_trace_view,
)
from ui.services.trace_store import summarize

P = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'
OWNER_M = 'bf4d48e5-667b-4bd1-89c5-c90b3f79f6b3'
SESSIONS = StaticSessionDirectory({('u-owner', P): ApproverRole.OWNER})
NOW = datetime(2026, 11, 23, 3, 0, tzinfo=timezone.utc)
F05 = {'title': 'Viết tài liệu kiểm thử Cycle', 'project_text': 'Sandbox'}
SCRIPT = [D('RUN_F05_EXTRACTION', 'trích yêu cầu'),
          T('search_work_items', 'kiểm tra trùng', project_id=P, query='tài liệu cycle'),
          T('recommend_assignees', 'chưa có assignee → gợi ý F03', project_id=P),
          D('BUILD_PROPOSAL', 'đề xuất có gợi ý', intent=Intent.CHAT_TO_WORK,
            proposal={'assignment_resolution': 'RECOMMENDED'})]


# ----------------------------------------------------------------------------- helpers

def _complete(rec):
    """Tình huống dữ liệu đầy đủ: F03 báo data_complete + retrieval đủ (logic xếp hạng giữ nguyên)."""
    cov = rec.retrieval_coverage.model_copy(update={'read_complete': True})
    return rec.model_copy(update={'data_complete': True, 'retrieval_coverage': cov})


def _all_insufficient(rec):
    """Như live E2E Plane Cloud: cả 3 ứng viên INSUFFICIENT_DATA, không evidence/skill, data_complete=false."""
    cands = [c.model_copy(update={'fit_level': FitLevel.INSUFFICIENT_DATA, 'evidence_work_item_ids': [],
                                  'skill_evidence_refs': [], 'gaps': ['Không có lịch sử công việc']})
             for c in rec.candidates]
    return rec.model_copy(update={'candidates': cands, 'data_complete': False})


@pytest.fixture
def made(tmp_path):
    runtimes = []

    def make(llm, **kw):
        rt = build_runtime(data_dir=tmp_path / f'rt{len(runtimes)}', llm=llm, sessions=SESSIONS, **kw)
        runtimes.append(rt)
        return rt
    yield make
    for rt in runtimes:
        rt.close()


def _run(made, monkeypatch, rewrite=None, script=SCRIPT):
    if rewrite is not None:
        real = adapter_mod._f03_recommend
        monkeypatch.setattr(adapter_mod, '_f03_recommend', lambda *a, **kw: rewrite(real(*a, **kw)))
    rt = made(ScriptedLLM(list(script), [F05]),
              recommender_factory=lambda plane: F03RecommenderAdapter(plane=plane, llm_mode='mock', now=lambda: NOW))
    state = rt.runner.start_turn(thread_id='t-f03obs', session_user_id='u-owner',
                                 user_request='Tạo task "Viết tài liệu kiểm thử Cycle" trong Sandbox', project_id=P,
                                 session_member_id=OWNER_M)
    return rt, state, rt.trace_store.events_by_trace(state.trace_id)


def _of(events, event_type: str):
    return [e for e in events if e.event_type.value == event_type]


def _f03_result(events):
    [res] = [e for e in _of(events, 'agent.tool.result') if e.payload['tool_contract'] == 'recommend_assignees']
    return res


def _view(events, trace_id='t'):
    return build_trace_view(trace_id, summarize(trace_id, events), events,
                            member_name=lambda m: m or '—', work_item_title=lambda _: None)


# ----------------------------------------------------------------------------- live Agent

def test_f03_full_evidence_emits_schema_event_linked_to_tool_call(made, monkeypatch):
    rt, state, events = _run(made, monkeypatch, rewrite=_complete)
    assert state.wait_state == WaitState.PENDING_REVIEW, [e.safe_message for e in state.errors]
    res = _f03_result(events)
    assert res.payload['status'] == 'SUCCESS' and res.payload['complete'] is True
    [ev] = _of(events, 'f03.recommendation')
    rec = state.recommendation
    assert validate_payload(EventType.F03_RECOMMENDATION, ev.payload) == ev.payload        # đúng schema §10.2
    assert ev.span_id == res.span_id                                                        # ghép đúng lời gọi
    assert ev.payload['candidate_ids'] == [c.member_id for c in sorted(rec.candidates, key=lambda c: c.rank)]
    assert ev.payload['evidence_ids'] and ev.payload['data_complete'] is True
    assert ev.payload['eligible_count'] == len(rec.eligible_member_ids)

    v = _view(events, state.trace_id)
    assert v.f03_state == F03_RECORDED
    [r] = v.f03
    assert r['recommendation_id'] == rec.recommendation_id and r['tool_status'] == 'SUCCESS' and r['has_evidence']
    assert [c['member_id'] for c in r['candidates']] == ev.payload['candidate_ids']


def test_f03_all_insufficient_data_is_incomplete_not_a_tool_error(made, monkeypatch):
    rt, state, events = _run(made, monkeypatch, rewrite=_all_insufficient)
    # Chức năng giữ nguyên: proposal để trống assignee, RECOMMENDED, chờ người duyệt chọn.
    assert state.wait_state == WaitState.PENDING_REVIEW, [e.safe_message for e in state.errors]
    assert state.stop_reason != StopReason.READ_FAILED
    [a] = state.draft_actions
    assert a.assignment_resolution == AssignmentResolution.RECOMMENDED and a.payload.assignee_ids is None
    assert state.f03_outcome.status == 'RECOMMENDED' and state.f03_outcome.data_complete is False
    rec = state.recommendation
    assert len(rec.candidates) == 3 and all(c.fit_level == FitLevel.INSUFFICIENT_DATA for c in rec.candidates)

    # read_complete trung thực: INCOMPLETE, không error_code — không phải lỗi tool.
    res = _f03_result(events)
    assert res.payload['status'] == 'INCOMPLETE' and res.payload['complete'] is False
    assert res.payload['error_code'] is None and res.payload['source_ids'] == [rec.recommendation_id]
    [f03_obs] = [o for o in state.observations if o.tool_contract == 'recommend_assignees']
    assert not is_read_failure(f03_obs)

    # Guard: không coi là đọc lỗi, không gọi lại F03 cho cùng draft.
    assert check_decision(D('STOP_READ_FAILED', 'dừng'), state).startswith('READ_FAILED_UNSUPPORTED')
    assert check_decision(T('recommend_assignees', 'gọi lại', project_id=P), state).startswith('DUPLICATE_READ')

    [ev] = _of(events, 'f03.recommendation')
    assert validate_payload(EventType.F03_RECOMMENDATION, ev.payload) == ev.payload
    assert len(ev.payload['candidate_ids']) == 3 and ev.payload['data_complete'] is False
    assert ev.payload['evidence_ids'] == [] and ev.payload['skill_refs'] == []

    v = _view(events, state.trace_id)
    assert v.f03_state == F03_INSUFFICIENT_DATA
    [r] = v.f03
    assert r['tool_status'] == 'INCOMPLETE' and not r['has_evidence'] and len(r['candidates']) == 3


def test_f03_not_called(made, monkeypatch):
    script = [D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', 'trùng', project_id=P, query='tài liệu'),
              D('ANSWER_READ_ONLY', 'chỉ hỏi', intent=Intent.READ_ONLY, answer_text='Đã xem.')]
    rt, state, events = _run(made, monkeypatch, script=script)
    assert _of(events, 'f03.recommendation') == []
    v = _view(events, state.trace_id)
    assert v.f03_state == F03_NOT_CALLED and v.f03_calls == [] and v.f03 == []


def test_f03_tool_success_but_event_missing_is_reported_as_trace_gap(made, monkeypatch):
    rt, state, events = _run(made, monkeypatch, rewrite=_complete)
    without = [e for e in events if e.event_type != EventType.F03_RECOMMENDATION]   # như trace trước bản sửa
    v = _view(without, state.trace_id)
    assert v.f03_state == F03_EVENT_MISSING and v.f03 == []
    [call] = v.f03_calls
    assert call['status'] == 'SUCCESS' and not call['has_event']
    assert call['recommendation_id'] == state.recommendation.recommendation_id


def _env(event_type, payload, *, span_id=None, run_id='run-1'):
    return EventEnvelope(event_id=f'evt-{uuid.uuid4().hex}', event_type=event_type, occurred_at=datetime.now(timezone.utc),
                         trace_id='t', run_id=run_id, span_id=span_id, project_id=P, payload=payload)


def test_f03_tool_error_is_failed_not_missing():
    events = [_env(EventType.AGENT_TOOL_CALLED, {'tool_contract': 'recommend_assignees', 'arguments': {}}, span_id='c1'),
              _env(EventType.AGENT_TOOL_RESULT, {'tool_contract': 'recommend_assignees', 'status': 'ERROR',
                                                 'complete': False, 'error_code': 'UPSTREAM_ERROR', 'source_ids': []},
                   span_id='c1')]
    v = _view(events)
    assert v.f03_state == F03_FAILED
    [call] = v.f03_calls
    assert call['error_code'] == 'UPSTREAM_ERROR' and not call['has_event']
    assert len(v.tool_calls) == 1                         # called + result ghép theo span_id (đường live)


# ----------------------------------------------------------------------------- UI message

class _St:
    def __init__(self):
        self.out: list[tuple[str, str]] = []

    def __getattr__(self, name):
        return lambda *a, **kw: self.out.append((name, str(a[0]) if a else ''))


def _render(monkeypatch, view):
    from ui.views import trace as trace_page
    fake = _St()
    monkeypatch.setattr(trace_page, 'st', fake)
    trace_page._section_f03(view)
    return fake.out


def test_ui_distinguishes_not_called_event_missing_and_insufficient(made, monkeypatch):
    rt, state, events = _run(made, monkeypatch, rewrite=_all_insufficient)
    insufficient = _render(monkeypatch, _view(events, state.trace_id))
    assert any(k == 'warning' and 'data_complete=false' in m for k, m in insufficient)
    assert any(k == 'warning' and 'Không ứng viên nào có bằng chứng' in m for k, m in insufficient)

    missing = _render(monkeypatch, _view([e for e in events if e.event_type != EventType.F03_RECOMMENDATION]))
    text = ' '.join(m for _, m in missing)
    assert 'THIẾU sự kiện' in text and 'không có nghĩa F03 không chạy' in text
    assert 'không gọi F03' not in text

    not_called = _render(monkeypatch, _view(_of(events, 'agent.run.started')))
    assert any('không gọi F03' in m for _, m in not_called)


# ----------------------------------------------------------------------------- mock vs live: cùng schema

def test_mock_and_live_f03_payloads_share_schema_and_reader(made, monkeypatch):
    # Live (Agent LangGraph)
    rt, state, live_events = _run(made, monkeypatch, rewrite=_complete)
    [live] = _of(live_events, 'f03.recommendation')
    # Mock (DemoBackend → MockAgent)
    b = DemoBackend.from_fixture()
    tok = b.login_sandbox('ms-user-ha', 'proj-minishop')
    b.send_chat(tok, 'Tạo task sửa lỗi màn hình theo dõi đơn hàng khi mất mạng, ưu tiên cao')
    tid = b.list_traces(tok)[0].trace_id
    mock_events = b._traces.get_trace('proj-minishop', tid)
    [mock] = _of(mock_events, 'f03.recommendation')

    for ev in (live, mock):
        assert set(ev.payload) == set(validate_payload(EventType.F03_RECOMMENDATION, ev.payload))
    mv = b.get_trace_view(tok, tid)
    lv = _view(live_events, state.trace_id)
    for v in (mv, lv):
        [r] = v.f03
        assert r['recommendation_id'] and r['candidates'] and r['tool_status'] in ('SUCCESS', 'INCOMPLETE')
        assert set(r) == set(lv.f03[0])                                    # cùng dạng dòng hiển thị


def test_payload_builder_masks_candidate_names_and_rejects_nothing_extra(made, monkeypatch):
    rt, state, _ = _run(made, monkeypatch, rewrite=_complete)
    rec = state.recommendation
    name = rec.candidates[0].display_name
    noisy = rec.model_copy(update={'limitations': [f'{name} đang nghỉ phép', *rec.limitations]})
    p = f03_recommendation_payload(noisy)
    assert not any(name.lower() in x.lower() for x in p['limitations'] + p['gaps'])
    assert any('[PERSON]' in x for x in p['limitations'])
