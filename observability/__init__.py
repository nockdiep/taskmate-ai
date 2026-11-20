"""TaskMate AI — thư viện trace/audit dùng chung (đặc tả v7.2 Mục 10, D08, D24). Chỉ dùng stdlib + shared.

Ví dụ:
    from shared.models import EventType
    from observability import TraceContext, use_trace, span, emit

    ctx = TraceContext.new(thread_id=thread_id, project_id=project_id, actor_ref=session_user_id)
    with use_trace(ctx):
        emit(EventType.AGENT_RUN_STARTED, {'intent': 'CHAT_TO_WORK', 'model_version': m, 'prompt_version': p})
        with span('list_members'):
            emit(EventType.AGENT_TOOL_CALLED, {'tool_contract': 'list_members', 'arguments': {...}})
            ...
            emit(EventType.AGENT_TOOL_RESULT, {'tool_contract': 'list_members', 'arguments': {...},
                                               'source_ids': [...], 'complete': True, 'status': 'SUCCESS'})
        emit(EventType.AGENT_RUN_FINISHED, {'model_version': m, 'prompt_version': p, 'stop_reason': 'COMPLETED'})

Đường dẫn DB: shared.config.load_settings().sqlite_db_path. Bảng trường chuẩn: observability.schema.EVENT_FIELDS.
"""
from observability.context import Span, TraceContext, current_context, current_span, new_id, span, use_trace
from observability.emitter import (
    AUDIT_LOGGER,
    TRACE_LOGGER,
    JsonLineFormatter,
    configure_json_logging,
    emit,
    get_action_events,
    get_audit,
    get_run,
    get_trace,
    make_audit_event,
    purge_expired_traces,
    record_audit,
)
from observability.privacy import (
    PSEUDONYM_SALT_ENV,
    PseudonymizationError,
    pseudonymize,
    redact,
    redact_text,
    register_secret,
    text_fingerprint,
    truncate_text,
)
from observability.schema import EVENT_FIELDS, TraceSchemaError, required_fields, validate_payload
from observability.store import (
    TRACE_RETENTION,
    AuditConflictError,
    TraceConflictError,
    TraceStore,
    get_store,
    set_default_store,
)

__all__ = [
    'TraceContext', 'Span', 'use_trace', 'span', 'current_context', 'current_span', 'new_id',
    'emit', 'make_audit_event', 'record_audit', 'get_trace', 'get_run', 'get_action_events', 'get_audit',
    'purge_expired_traces', 'JsonLineFormatter', 'configure_json_logging', 'TRACE_LOGGER', 'AUDIT_LOGGER',
    'redact', 'redact_text', 'register_secret', 'pseudonymize', 'text_fingerprint', 'truncate_text',
    'PSEUDONYM_SALT_ENV', 'PseudonymizationError',
    'EVENT_FIELDS', 'TraceSchemaError', 'validate_payload', 'required_fields',
    'TraceStore', 'get_store', 'set_default_store', 'TRACE_RETENTION', 'AuditConflictError', 'TraceConflictError',
]
