"""emit() / record_audit() / hàm đọc — API cả nhóm dùng.

emit() làm theo thứ tự:
  1. JSON hóa payload (Enum → value, datetime → UTC Z, model → dict);
  2. redact (key nhạy cảm → "***", văn bản dài → cắt/hash, chuỗi chứa secret → "***");
  3. tự điền trường lấy được từ TraceContext/span đang mở;
  4. kiểm tra theo bảng EVENT_FIELDS (§10.2) — sai → TraceSchemaError, KHÔNG ghi gì;
  5. pseudonymize reviewer_id và actor_ref;
  6. ghi SQLite (event_id trùng → bỏ qua) và nếu là bản ghi mới thì log 1 dòng JSON.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Mapping

from shared.models import AuditEvent, EventEnvelope, EventType

from observability.context import TraceContext, current_context, current_span, new_id
from observability.privacy import pseudonymize, redact, redact_text, to_jsonable
from observability.schema import EVENT_FIELDS, TIMING_FIELDS, TraceSchemaError, validate_payload
from observability.store import TraceConflictError, TraceStore, get_store

TRACE_LOGGER = 'taskmate.trace'
AUDIT_LOGGER = 'taskmate.audit'
_trace_log = logging.getLogger(TRACE_LOGGER)
_audit_log = logging.getLogger(AUDIT_LOGGER)

_RUN_EVENTS = (EventType.AGENT_RUN_STARTED, EventType.AGENT_RUN_FINISHED)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def emit(event_type: EventType | str, payload: Mapping[str, Any] | None = None, *,
         ctx: TraceContext | None = None, event_id: str | None = None, occurred_at: datetime | None = None,
         action_id: str | None = None, actor_ref: str | None = None,
         store: TraceStore | None = None) -> EventEnvelope:
    """Ghi một trace event theo §10.2 vào SQLite + log JSON. Trả về EventEnvelope đã lưu.

    - ctx: mặc định lấy TraceContext đang kích hoạt bằng use_trace(); không có → RuntimeError.
    - event_id: truyền lại event_id cũ khi retry cùng một sự kiện → không nhân đôi, trả bản đã lưu.
      event_id đã thuộc sự kiện khác (khác event_type/trace_id/run_id/action_id) → TraceConflictError.
    - action_id: mặc định lấy payload["action_id"] nếu có.
    - actor_ref: mặc định ctx.actor_ref; luôn được pseudonymize trước khi ghi.
    """
    et = EventType(event_type)
    active = current_context()
    ctx = ctx or active
    if ctx is None:
        raise RuntimeError('emit() cần TraceContext: truyền ctx=... hoặc gọi trong use_trace(ctx)')
    # Span đang mở chỉ thuộc về ctx đang kích hoạt. Truyền ctx KHÁC (vd validator tạo trace riêng khi
    # đang ở trong trace của người gọi) thì không gắn span_id/parent/timing của trace kia vào event này.
    sp = current_span() if ctx == active else None

    data = redact(to_jsonable(dict(payload or {})))
    spec = EVENT_FIELDS[et]

    # --- tự điền từ ngữ cảnh (chỉ khi người gọi bỏ trống)
    if et in _RUN_EVENTS:
        for key, val in (('trace_id', ctx.trace_id), ('run_id', ctx.run_id),
                         ('thread_id', ctx.thread_id), ('project_id', ctx.project_id)):
            if data.get(key) is None:
                data[key] = val
            elif data[key] != val:
                raise TraceSchemaError(f'{et.value}: payload.{key}={data[key]!r} khác TraceContext ({val!r})')
    if sp is not None:
        if 'span_id' in spec and data.get('span_id') is None:
            data['span_id'] = sp.span_id
        if 'parent_span_id' in spec and data.get('parent_span_id') is None:
            data['parent_span_id'] = sp.parent_span_id
        for key in TIMING_FIELDS:
            if key in spec and spec[key].required and data.get(key) is None:
                data[key] = sp.elapsed_ms()

    clean = validate_payload(et, data)
    if clean.get('reviewer_id') is not None:
        clean['reviewer_id'] = pseudonymize(clean['reviewer_id'])

    try:
        env = EventEnvelope(
            event_id=event_id or new_id('evt'),
            event_type=et,
            occurred_at=occurred_at or _now(),
            trace_id=ctx.trace_id,
            run_id=ctx.run_id,
            span_id=clean.get('span_id') or (sp.span_id if sp else None),
            thread_id=ctx.thread_id,
            action_id=action_id or clean.get('action_id'),
            project_id=ctx.project_id,
            actor_ref=pseudonymize(actor_ref if actor_ref is not None else ctx.actor_ref),
            payload=clean,
        )
    except ValueError as e:  # gồm lỗi run_finished_shape của EventEnvelope
        raise TraceSchemaError(f'{et.value}: {e}') from e

    parent = clean.get('parent_span_id') if 'parent_span_id' in spec else (sp.parent_span_id if sp else None)
    st = store or get_store()
    if st.insert_event(env, parent_span_id=parent):
        _trace_log.info(env.model_dump_json())
        return env
    # event_id đã có: retry cùng sự kiện → trả bản ĐÃ LƯU (không phải bản vừa dựng, có thể khác timestamp/
    # timing). event_id bị dùng cho sự kiện khác → báo lỗi thay vì để người gọi tưởng event đã được ghi.
    stored = st.event_by_id(env.event_id)
    identity = lambda e: (e.event_type, e.trace_id, e.run_id, e.action_id)  # noqa: E731
    if stored is None or identity(stored) != identity(env):
        raise TraceConflictError(f'event_id {env.event_id} đã thuộc về sự kiện khác; event {et.value} KHÔNG được ghi')
    return stored


# ---------------------------------------------------------------------- audit

def make_audit_event(*, actor_ref: str, event_type: str, result: str, action_id: str | None = None,
                     revision: int | None = None, before_fingerprint: str | None = None,
                     after_fingerprint: str | None = None, event_id: str | None = None,
                     audit_id: str | None = None, occurred_at: datetime | None = None) -> AuditEvent:
    """Tạo shared.models.AuditEvent với audit_id/event_id/occurred_at sinh sẵn nếu bỏ trống.

    - Muốn nối với một trace event: truyền event_id của envelope do emit() trả về (nhiều audit được
      nối cùng một event_id).
    - Retry: giữ lại ĐÚNG object AuditEvent này (cùng audit_id) rồi gọi lại record_audit — không gọi
      make_audit_event lần nữa (audit_id mới = bản ghi mới)."""
    return AuditEvent(audit_id=audit_id or new_id('aud'), event_id=event_id or new_id('evt'),
                      action_id=action_id, revision=revision, actor_ref=actor_ref, event_type=event_type,
                      before_fingerprint=before_fingerprint, after_fingerprint=after_fingerprint,
                      result=result, occurred_at=occurred_at or _now())


def record_audit(event: AuditEvent, *, store: TraceStore | None = None) -> AuditEvent:
    """Ghi bất biến một AuditEvent (actor_ref được pseudonymize, result được xóa secret). Trả về bản đã lưu.

    Cùng audit_id + cùng nội dung → coi là retry, không ghi thêm. Cùng audit_id nhưng nội dung khác →
    observability.store.AuditConflictError (audit không bao giờ bị bỏ qua im lặng)."""
    safe = event.model_copy(update={'actor_ref': pseudonymize(event.actor_ref),
                                    'result': redact_text(event.result)})
    if (store or get_store()).insert_audit(safe):
        _audit_log.info(safe.model_dump_json())
    return safe


# ---------------------------------------------------------------------- đọc (trang Trace)

def get_trace(trace_id: str, *, store: TraceStore | None = None) -> list[EventEnvelope]:
    """Mọi event của một trace, theo thứ tự thời gian (cùng thời điểm → thứ tự ghi)."""
    return (store or get_store()).events_by_trace(trace_id)


def get_run(run_id: str, *, store: TraceStore | None = None) -> list[EventEnvelope]:
    return (store or get_store()).events_by_run(run_id)


def get_action_events(action_id: str, *, store: TraceStore | None = None) -> list[EventEnvelope]:
    return (store or get_store()).events_by_action(action_id)


def get_audit(*, action_id: str | None = None, event_id: str | None = None,
              store: TraceStore | None = None) -> list[AuditEvent]:
    """Audit theo action_id và/hoặc event_id (mọi audit nối với một trace event)."""
    return (store or get_store()).audits(action_id=action_id, event_id=event_id)


def purge_expired_traces(now: datetime, *, store: TraceStore | None = None) -> int:
    """D24: xóa trace_events quá 30 ngày tính từ occurred_at. Audit KHÔNG bị xóa. Trả số dòng đã xóa."""
    return (store or get_store()).purge_expired(now)


# ---------------------------------------------------------------------- logging JSON

class JsonLineFormatter(logging.Formatter):
    """Mỗi bản ghi log = 1 dòng JSON. Event của taskmate.trace/taskmate.audit (message đã là JSON)
    được in nguyên; log thường được bọc {ts, level, logger, message} và xóa secret."""

    def format(self, record: logging.LogRecord) -> str:
        msg = record.getMessage()
        if record.name in (TRACE_LOGGER, AUDIT_LOGGER):
            return msg
        doc = {
            'ts': datetime.fromtimestamp(record.created, timezone.utc).isoformat().replace('+00:00', 'Z'),
            'level': record.levelname,
            'logger': record.name,
            'message': redact_text(msg),
        }
        if record.exc_info:
            doc['exc'] = redact_text(self.formatException(record.exc_info))
        return json.dumps(doc, ensure_ascii=False)


def configure_json_logging(level: str | int | None = None, stream: Any = None) -> logging.Handler:
    """Gắn một StreamHandler JSON vào root logger (gọi một lần lúc khởi động app).
    level mặc định lấy LOG_LEVEL từ shared.config."""
    if level is None:
        from shared.config import load_settings
        level = load_settings().log_level
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonLineFormatter())
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(level)
    return handler
