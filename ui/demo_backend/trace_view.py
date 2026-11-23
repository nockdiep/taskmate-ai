"""Dựng dữ liệu cho Trace Viewer từ các EventEnvelope của MỘT trace_id (không import Streamlit).

Chia trace thành các phần đọc được:
- agent_runs: mỗi run Agent (intent, stop_reason / wait_state, số tool call).
- tool_calls: quyết định gọi tool (tool, lý do, complete, số nguồn) — ghép agent.tool.called + agent.tool.result.
- f03: sự kiện f03.recommendation đọc theo payload CHUẨN §10.2 (observability.schema — chung cho Agent live và mock):
  candidate_ids (theo hạng), evidence_ids (kèm tiêu đề), skill_refs, gaps, data_complete, limitation + kết quả F07
  verify Recommendation. Mỗi sự kiện được ghép với lời gọi recommend_assignees (span_id = call_id, hoặc lời gọi F03
  gần nhất cùng run) để lấy recommendation_id và trạng thái tool.
- f03_calls / f03_state: phân biệt rõ F03 KHÔNG được gọi, gọi nhưng lỗi, gọi xong nhưng THIẾU sự kiện F03 (lỗi
  trace), có sự kiện nhưng dữ liệu chưa đủ, và có sự kiện đầy đủ — UI không được suy "F03 chưa chạy" từ việc thiếu
  sự kiện.
- f07: mọi lần kiểm tra (pre_review / verify_recommendation / edit / revalidate) — pass hoặc block + policy_rule_id.
- hitl: chờ duyệt (PENDING_REVIEW) và các quyết định APPROVE / REJECT / EDIT (reviewer đã ẩn danh hóa).
- f08: kết quả Executor (các bước, Plane ID, read-back, đối soát).
Văn bản trong payload (title...) là dữ liệu KHÔNG tin cậy — view phải escape khi hiển thị.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from shared.models import EventEnvelope, EventType

from ui.services.trace_store import TraceSummary

F03_TOOL = 'recommend_assignees'
# Trạng thái F03 của trace (theo lời gọi F03 GẦN NHẤT — lời gọi quyết định proposal):
F03_NOT_CALLED = 'NOT_CALLED'                # không có lời gọi recommend_assignees và không có sự kiện F03
F03_FAILED = 'FAILED'                        # gọi nhưng tool ERROR (không có Recommendation)
F03_NO_RESULT = 'NO_RESULT'                  # có agent.tool.called nhưng chưa có agent.tool.result
F03_EVENT_MISSING = 'EVENT_MISSING'          # tool SUCCESS/INCOMPLETE nhưng thiếu f03.recommendation (lỗi trace)
F03_INSUFFICIENT_DATA = 'INSUFFICIENT_DATA'  # có sự kiện; data_complete=false hoặc không có evidence/skill nào
F03_RECORDED = 'RECORDED'                    # có sự kiện, dữ liệu đủ và có bằng chứng


@dataclass(frozen=True)
class TraceView:
    trace_id: str
    summary: TraceSummary
    events: list[EventEnvelope]
    agent_runs: list[dict] = field(default_factory=list)
    tool_calls: list[dict] = field(default_factory=list)
    f03: list[dict] = field(default_factory=list)
    f07: list[dict] = field(default_factory=list)
    hitl: list[dict] = field(default_factory=list)
    f08: list[dict] = field(default_factory=list)
    f03_calls: list[dict] = field(default_factory=list)
    f03_state: str = F03_NOT_CALLED


def _f03_entry(e: EventEnvelope, member_name: Callable[[str], str],
               work_item_title: Callable[[str], str | None]) -> dict:
    """Payload chuẩn §10.2 (observability.schema.EVENT_FIELDS[F03_RECOMMENDATION]) → dòng hiển thị."""
    p = e.payload
    evidence_ids = [w for w in p.get('evidence_ids') or [] if w]
    skill_refs = [s for s in p.get('skill_refs') or [] if s]
    return {
        'at': e.occurred_at, 'run_id': e.run_id, 'call_id': e.span_id, 'recommendation_id': None, 'tool_status': None,
        'eligible': p.get('eligible_count'), 'evaluated': p.get('evaluated_count'),
        'data_complete': p.get('data_complete'), 'limitations': list(p.get('limitations') or []),
        'model_version': p.get('model_version'),
        'candidates': [{'rank': i, 'member_id': mid, 'name': member_name(mid)}
                       for i, mid in enumerate(p.get('candidate_ids') or [], 1)],
        'evidence': [(wid, work_item_title(wid)) for wid in evidence_ids],
        'skill_refs': skill_refs, 'gaps': list(p.get('gaps') or []),
        'has_evidence': bool(evidence_ids or skill_refs),
        'verified': None,
    }


def _link_f03(f03: list[dict], calls: list[dict]) -> tuple[list[dict], str]:
    """Ghép sự kiện F03 ↔ lời gọi recommend_assignees; trả (f03_calls, f03_state)."""
    f03_calls = [c for c in calls if c.get('tool') == F03_TOOL]
    by_id = {c['call_id']: c for c in f03_calls}
    linked: set[str] = set()
    for rec in f03:
        call = by_id.get(rec['call_id']) if rec['call_id'] else None
        if call is None:  # sự kiện không mang span_id (vd. đường mock): lời gọi F03 gần nhất cùng run, chưa ghép
            prior = [c for c in f03_calls if c['call_id'] not in linked and c.get('run_id') == rec['run_id']
                     and c['at'] <= rec['at']]
            call = prior[-1] if prior else None
        if call is not None:
            linked.add(call['call_id'])
            rec['call_id'] = call['call_id']
            rec['tool_status'] = call.get('status')
            rec['recommendation_id'] = next(iter(call.get('source_ids') or []), None)
    out = [{'call_id': c['call_id'], 'at': c['at'], 'status': c.get('status'), 'error_code': c.get('error_code'),
            'recommendation_id': next(iter(c.get('source_ids') or []), None), 'has_event': c['call_id'] in linked}
           for c in f03_calls]
    if out:
        last = out[-1]
        if last['status'] == 'ERROR':
            return out, F03_FAILED
        if last['status'] == 'CALLED':
            return out, F03_NO_RESULT
        if not last['has_event']:
            return out, F03_EVENT_MISSING
        rec = next(r for r in reversed(f03) if r['call_id'] == last['call_id'])
    elif f03:
        rec = f03[-1]
    else:
        return out, F03_NOT_CALLED
    return out, (F03_RECORDED if rec['data_complete'] and rec['has_evidence'] else F03_INSUFFICIENT_DATA)


def build_trace_view(trace_id: str, summary: TraceSummary, events: list[EventEnvelope], *,
                     member_name: Callable[[str], str], work_item_title: Callable[[str], str | None]) -> TraceView:
    runs: dict[str, dict] = {}
    calls: dict[str, dict] = {}
    f03, f07, hitl, f08 = [], [], [], []

    def call_key(e: EventEnvelope) -> str:
        # Mock ghi call_id trong payload; Agent live ghi call_id vào span_id của EventEnvelope.
        return e.payload.get('call_id') or e.span_id or e.event_id

    for e in events:
        p, t = e.payload, e.event_type
        if t == EventType.AGENT_RUN_STARTED:
            runs[e.run_id] = {'run_id': e.run_id, 'started_at': e.occurred_at, 'intent': p.get('intent'),
                              'model_version': p.get('model_version'), 'stop_reason': None, 'wait_state': None,
                              'tool_calls': None}
        elif t == EventType.AGENT_RUN_FINISHED:
            r = runs.setdefault(e.run_id, {'run_id': e.run_id, 'started_at': e.occurred_at, 'intent': p.get('intent')})
            r.update(finished_at=e.occurred_at, stop_reason=p.get('stop_reason'), wait_state=p.get('wait_state'),
                     tool_calls=p.get('tool_calls'))
        elif t == EventType.AGENT_TOOL_CALLED:
            key = call_key(e)
            calls[key] = {
                'call_id': key, 'at': e.occurred_at, 'run_id': e.run_id, 'tool': p.get('tool_contract'),
                'reason': p.get('reason'), 'complete': None, 'status': 'CALLED', 'error_code': None, 'source_ids': [],
                'sources': 0, 'summary': ''}
        elif t == EventType.AGENT_TOOL_RESULT:
            key = call_key(e)
            c = calls.setdefault(key, {'call_id': key, 'at': e.occurred_at, 'run_id': e.run_id,
                                       'tool': p.get('tool_contract'), 'reason': None})
            source_ids = list(p.get('source_ids') or [])
            c.update(complete=p.get('complete'), status=p.get('status'), error_code=p.get('error_code'),
                     source_ids=source_ids, sources=len(source_ids), summary=p.get('summary') or '')
        elif t == EventType.F03_RECOMMENDATION:
            f03.append(_f03_entry(e, member_name, work_item_title))
        elif t == EventType.F07_VALIDATION:
            row = {'at': e.occurred_at, 'phase': p.get('phase'), 'action_id': p.get('action_id'),
                   'revision': p.get('revision'), 'passed': p.get('passed'), 'rules': p.get('policy_rule_ids') or [],
                   'errors': p.get('errors') or [], 'policy_version': p.get('policy_version')}
            f07.append(row)
            if p.get('phase') == 'verify_recommendation' and f03:
                f03[-1]['verified'] = p.get('passed')
        elif t == EventType.F06_REVIEW:
            hitl.append({'at': e.occurred_at, 'action_id': e.action_id, 'review_request_id': p.get('review_request_id'),
                         'kind': 'DECISION' if p.get('decision') else 'ISSUED',
                         'status': p.get('status'), 'decision': p.get('decision'), 'reviewer': p.get('reviewer_id'),
                         'required_role': p.get('required_role'), 'role_reasons': p.get('role_reasons') or [],
                         'revision': p.get('revision'), 'payload_hash': p.get('payload_hash'),
                         'waiting_s': p.get('waiting_duration_s'), 'source': p.get('source')})
        elif t == EventType.F08_EXECUTION:
            f08.append({'at': e.occurred_at, 'action_id': p.get('action_id'), 'result': p.get('result'),
                        'steps': p.get('steps') or [], 'plane_work_item_id': p.get('plane_work_item_id'),
                        'readback': p.get('readback_status'), 'reconciliation': p.get('reconciliation_status'),
                        'adapter': p.get('adapter'), 'attempt_id': p.get('attempt_id')})
    tool_calls = sorted(calls.values(), key=lambda c: c['at'])
    f03_calls, f03_state = _link_f03(f03, tool_calls)
    return TraceView(trace_id=trace_id, summary=summary, events=events, agent_runs=list(runs.values()),
                     tool_calls=tool_calls, f03=f03, f07=f07, hitl=hitl, f08=f08,
                     f03_calls=f03_calls, f03_state=f03_state)


__all__ = ['TraceView', 'build_trace_view', 'F03_NOT_CALLED', 'F03_FAILED', 'F03_NO_RESULT', 'F03_EVENT_MISSING',
           'F03_INSUFFICIENT_DATA', 'F03_RECORDED']
