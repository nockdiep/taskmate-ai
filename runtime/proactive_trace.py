"""WI-04: trace + audit cho Agent nền (proactive) và P06 trên CÙNG observability.TraceStore của runtime.

Không thêm loại event / trường mới vào contract §10.2:
- Run của Agent nền: AgentRunner dùng `ProactiveTrace` làm TraceSink → các event sẵn có của lõi Agent (run.started,
  step [quyết định điều phối + guard], tool.called / tool.result [source_ids, latency], llm.usage [token, latency],
  f03.recommendation, run.finished). Phân biệt với reactive qua thread_id `proactive:<alert_id>:<fp>`.
- Kết quả grounding: MỘT event `agent.step` (selected_tool='proactive.grounding') trong cùng trace/run + MỘT audit
  `proactive.analysis` (action_id = alert_id, event_id = event grounding → nối được tới trace_id).
- P06: audit `proactive.p06.dependency` (CHANGED/UNKNOWN/SAME) và `proactive.job` (job bị đưa lại hàng đợi vì căn cứ đổi
  trong lúc chạy). before/after_fingerprint = băm của tập digest dependency (không chứa dữ liệu nghiệp vụ).

Không ghi: văn bản câu trả lời, tiêu đề/mô tả Work Item, tên người, API key, token đăng nhập. Chỉ ID, mã, số đếm.
Chưa bind TraceStore → bỏ qua. Lỗi ghi trace không bao giờ làm hỏng job nền.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from shared.models import AuditEvent, EventEnvelope, EventType

logger = logging.getLogger(__name__)
ACTOR_REF = 'system:proactive'
GROUNDING_TOOL = 'proactive.grounding'


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _id() -> str:
    return str(uuid.uuid4())


def digest_ref(obj: Any) -> str | None:
    if not obj:
        return None
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


class ProactiveTrace:
    def __init__(self, store: Any = None):
        self._store = store
        self._lock = threading.Lock()

    def bind(self, store: Any) -> None:
        with self._lock:
            self._store = store

    @property
    def bound(self) -> bool:
        return self._store is not None

    # ------------------------------------------------------------------ TraceSink (agent.ports) cho AgentRunner nền

    def emit(self, event: EventEnvelope) -> None:
        store = self._store
        if store is None:
            return
        try:
            store.insert_event(event)
        except Exception:  # noqa: BLE001 — trace không được làm hỏng run
            logger.warning('proactive trace emit failed', exc_info=False)

    def _audit(self, *, event_type: str, alert_id: str, result: str, event_id: str | None = None,
               before: str | None = None, after: str | None = None) -> None:
        store = self._store
        if store is None:
            return
        try:
            store.insert_audit(AuditEvent(audit_id=_id(), event_id=event_id or _id(), action_id=alert_id,
                                          actor_ref=ACTOR_REF, event_type=event_type, before_fingerprint=before,
                                          after_fingerprint=after, result=result[:200], occurred_at=_now()))
        except Exception:  # noqa: BLE001
            logger.warning('proactive audit failed: %s', event_type, exc_info=False)

    # ------------------------------------------------------------------ kết quả phân tích (grounding)

    def analysis(self, alert: dict[str, Any], state: Any, result: dict[str, Any], *, duration_ms: int) -> None:
        if self._store is None or state is None:
            return
        try:
            self._analysis(alert, state, result, duration_ms)
        except Exception:  # noqa: BLE001 — dựng/validate event lỗi cũng không được làm hỏng job nền
            logger.warning('proactive analysis trace failed', exc_info=False)

    def _analysis(self, alert: dict[str, Any], state: Any, result: dict[str, Any], duration_ms: int) -> None:
        from observability.schema import validate_payload
        status = str(result.get('status') or 'FAILED')
        conclusion = result.get('conclusion')
        errors = [str(e) for e in result.get('grounding_errors') or []]
        stop = result.get('stop_reason')
        summary = (f"grounding {status} alert={alert['alert_id']} rule={alert.get('rule')} "
                   f"conclusion={conclusion or '-'} refs={len(result.get('evidence_refs') or [])} "
                   f"f03={'yes' if result.get('f03_called') else 'no'}")
        payload = validate_payload(EventType.AGENT_STEP, {
            'span_id': _id(), 'step_index': int(getattr(state, 'reasoning_steps', 0) or 0) + 1,
            'selected_tool': GROUNDING_TOOL, 'decision_summary': summary, 'duration_ms': max(0, int(duration_ms)),
            'error': ','.join([str(stop)] + errors) if status != 'READY' and stop else None,
        })
        event = EventEnvelope(event_id=_id(), event_type=EventType.AGENT_STEP, occurred_at=_now(),
                              trace_id=state.trace_id, run_id=state.run_id, span_id=payload['span_id'],
                              thread_id=getattr(state, 'thread_id', None), project_id=alert.get('project_id'),
                              payload=payload)
        self.emit(event)
        outcome = f'{status}:{conclusion}' if status == 'READY' else ':'.join([status, str(stop or 'NO_ANSWER'), *errors])
        self._audit(event_type='proactive.analysis', alert_id=alert['alert_id'], result=outcome, event_id=event.event_id,
                    before=alert.get('fingerprint'))

    # ------------------------------------------------------------------ P06

    def dependency(self, alert_id: str, outcome: str, *, old: dict | None, new: dict | None) -> None:
        action = {'CHANGED': 'STALE_REQUEUED', 'UNKNOWN': 'STALE_UNKNOWN', 'SAME': 'READY_RESTORED'}.get(outcome, outcome)
        self._audit(event_type='proactive.p06.dependency', alert_id=alert_id, result=f'{outcome}:{action}',
                    before=digest_ref(old), after=digest_ref(new))

    def job(self, alert_id: str, result: str) -> None:
        self._audit(event_type='proactive.job', alert_id=alert_id, result=result)


__all__ = ['ProactiveTrace', 'ACTOR_REF', 'GROUNDING_TOOL']
