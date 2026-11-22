"""Dựng dữ liệu cho Trace Viewer từ các EventEnvelope của MỘT trace_id (không import Streamlit).

Chia trace thành các phần đọc được:
- agent_runs: mỗi run Agent (intent, stop_reason / wait_state, số tool call).
- tool_calls: quyết định gọi tool (tool, lý do, complete, số nguồn) — ghép agent.tool.called + agent.tool.result.
- f03: gợi ý người thực hiện (ứng viên, fit_level, evidence Work Item kèm tiêu đề, workload, limitation) + kết quả
  F07 verify Recommendation.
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

FIT_LABEL = {'HIGH': 'Phù hợp cao', 'MEDIUM': 'Phù hợp khá', 'LOW': 'Ít phù hợp',
             'INSUFFICIENT_DATA': 'Cần xác minh (thiếu dữ liệu)'}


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


def build_trace_view(trace_id: str, summary: TraceSummary, events: list[EventEnvelope], *,
                     member_name: Callable[[str], str], work_item_title: Callable[[str], str | None]) -> TraceView:
    runs: dict[str, dict] = {}
    calls: dict[str, dict] = {}
    f03, f07, hitl, f08 = [], [], [], []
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
            calls[p.get('call_id') or e.event_id] = {
                'at': e.occurred_at, 'run_id': e.run_id, 'tool': p.get('tool_contract'), 'reason': p.get('reason'),
                'complete': None, 'status': 'CALLED', 'sources': 0, 'summary': ''}
        elif t == EventType.AGENT_TOOL_RESULT:
            c = calls.setdefault(p.get('call_id') or e.event_id, {'at': e.occurred_at, 'run_id': e.run_id,
                                                                    'tool': p.get('tool_contract'), 'reason': None})
            c.update(complete=p.get('complete'), status=p.get('status'), sources=len(p.get('source_ids') or []),
                     summary=p.get('summary') or '')
        elif t == EventType.F03_RECOMMENDATION:
            cands = []
            for c in p.get('candidates') or []:
                cands.append({
                    'rank': c.get('rank'), 'member_id': c.get('member_id'), 'name': member_name(c.get('member_id')),
                    'fit_level': c.get('fit_level'), 'fit_label': FIT_LABEL.get(c.get('fit_level'), c.get('fit_level')),
                    'evidence': [(wid, work_item_title(wid)) for wid in c.get('evidence_work_item_ids') or []],
                    'skills': list(c.get('skill_evidence_refs') or []), 'open': c.get('open'),
                    'overdue': c.get('overdue'), 'gaps': c.get('gaps')})
            f03.append({'at': e.occurred_at, 'recommendation_id': p.get('recommendation_id'),
                        'requirements': p.get('requirements') or [], 'eligible': p.get('eligible_count'),
                        'evaluated': p.get('evaluated_count'), 'data_complete': p.get('data_complete'),
                        'limitations': p.get('limitations') or [], 'model_version': p.get('model_version'),
                        'candidates': cands, 'verified': None})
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
    return TraceView(trace_id=trace_id, summary=summary, events=events, agent_runs=list(runs.values()),
                     tool_calls=sorted(calls.values(), key=lambda c: c['at']), f03=f03, f07=f07, hitl=hitl, f08=f08)


__all__ = ['TraceView', 'build_trace_view']
