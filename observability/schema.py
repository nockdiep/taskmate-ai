"""Bảng trường chuẩn cho từng event — theo đặc tả v7.2 Mục 10.2 (ĐỊNH NGHĨA DUY NHẤT).

Muốn đối chiếu với đặc tả: chỉ cần đọc EVENT_FIELDS bên dưới.

Quy ước:
- REQ  = bắt buộc có và khác null.
- OPT  = được bỏ trống; khi lưu vẫn ghi key với giá trị null (hoặc giá trị mặc định) để mọi
         bản ghi cùng loại có cùng tập key — trang Trace đọc dễ hơn.
- Key không có trong bảng → lỗi (tránh mỗi nhánh tự thêm trường, và tránh log nhầm dữ liệu nhạy cảm).
- trace_id/run_id/thread_id/project_id (event agent.run.*), span_id/parent_span_id và
  duration_ms/latency_ms bắt buộc được emit() tự điền từ TraceContext/span đang mở nếu người gọi bỏ trống.

Không định nghĩa lại EventType/EventEnvelope: dùng shared.models.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping

from shared.models import (
    ErrorCode,
    EventType,
    Intent,
    Operation,
    ReviewDecision,
    StopReason,
    WaitState,
)


class TraceSchemaError(ValueError):
    """Payload không khớp bảng trường chuẩn §10.2 (thiếu trường, trường lạ, sai kiểu, sai enum)."""


STR = (str,)
INT = (int,)
NUM = (int, float)
BOOL = (bool,)
LIST = (list,)
DICT = (dict,)
_HEX64 = re.compile(r'^[0-9a-f]{64}$')


@dataclass(frozen=True)
class FieldSpec:
    required: bool
    types: tuple[type, ...]
    enum: tuple[str, ...] | None = None      # giá trị hợp lệ (wire value)
    item_types: tuple[type, ...] | None = None  # kiểu phần tử nếu là list
    pattern: re.Pattern[str] | None = None
    default: Any = None                      # giá trị ghi khi OPT bị bỏ trống


def REQ(types: tuple[type, ...], **kw: Any) -> FieldSpec:
    return FieldSpec(True, types, **kw)


def OPT(types: tuple[type, ...], **kw: Any) -> FieldSpec:
    return FieldSpec(False, types, **kw)


def _values(e: type[Enum]) -> tuple[str, ...]:
    return tuple(m.value for m in e)


_TOOL_STATUS = ('SUCCESS', 'ERROR', 'INCOMPLETE')                 # như ToolObservation/ToolResult
_RECONCILIATION = ('SUCCESS', 'RETRY_ALLOWED', 'NEEDS_MANUAL_CHECK')  # như ReadbackResult

_RUN_COMMON: dict[str, FieldSpec] = {
    'trace_id': REQ(STR),
    'run_id': REQ(STR),
    'thread_id': OPT(STR),
    'project_id': OPT(STR),
    'intent': OPT(STR, enum=_values(Intent)),
    'model_version': REQ(STR),
    'prompt_version': REQ(STR),
}

_TOOL_COMMON: dict[str, FieldSpec] = {
    'span_id': REQ(STR),
    'parent_span_id': OPT(STR),
    'tool_contract': REQ(STR),
    'arguments': REQ(DICT),  # đã redact tự động trong emit()
}

# ===================================================================== BẢNG TRƯỜNG CHUẨN §10.2
EVENT_FIELDS: dict[EventType, dict[str, FieldSpec]] = {
    EventType.AGENT_RUN_STARTED: {
        **_RUN_COMMON,
        'stop_reason': OPT(STR, enum=_values(StopReason)),
        'duration_ms': OPT(INT),
    },
    EventType.AGENT_RUN_FINISHED: {
        **_RUN_COMMON,
        # Đúng một trong stop_reason / wait_state != NONE: EventEnvelope.run_finished_shape kiểm tra.
        'stop_reason': OPT(STR, enum=_values(StopReason)),
        'wait_state': OPT(STR, enum=_values(WaitState), default=WaitState.NONE.value),
        'duration_ms': REQ(INT),
    },
    EventType.AGENT_STEP: {
        'span_id': REQ(STR),
        'step_index': REQ(INT),
        'selected_tool': OPT(STR),
        'decision_summary': REQ(STR),  # tóm tắt quyết định, KHÔNG phải chain-of-thought
        'duration_ms': REQ(INT),
        'error': OPT(STR),
    },
    EventType.AGENT_TOOL_CALLED: {
        **_TOOL_COMMON,
        'source_ids': OPT(LIST, item_types=STR, default=[]),
        'page_count': OPT(INT),
        'complete': OPT(BOOL),
        'latency_ms': OPT(INT),
        'status': OPT(STR, enum=_TOOL_STATUS),
    },
    EventType.AGENT_TOOL_RESULT: {
        **_TOOL_COMMON,
        'source_ids': REQ(LIST, item_types=STR),
        'page_count': OPT(INT),
        'complete': OPT(BOOL),
        'latency_ms': REQ(INT),
        'status': REQ(STR, enum=_TOOL_STATUS),
    },
    EventType.AGENT_LLM_USAGE: {
        'model': REQ(STR),
        'input_tokens': REQ(INT),
        'output_tokens': REQ(INT),
        'cost_estimate': OPT(NUM),
        'latency_ms': REQ(INT),
    },
    EventType.F03_RECOMMENDATION: {
        'eligible_count': REQ(INT),
        'evaluated_count': REQ(INT),
        'candidate_ids': REQ(LIST, item_types=STR),
        'evidence_ids': REQ(LIST, item_types=STR),
        'skill_refs': REQ(LIST, item_types=STR),
        'gaps': REQ(LIST, item_types=STR),
        'data_complete': REQ(BOOL),
        'limitations': REQ(LIST, item_types=STR),
        'model_version': REQ(STR),
    },
    EventType.F07_VALIDATION: {
        'action_id': REQ(STR),
        'revision': REQ(INT),
        'passed': REQ(BOOL),
        'policy_rule_ids': REQ(LIST, item_types=STR),  # cùng tên với ValidationResult.policy_rule_ids
        'safe_error_code': OPT(STR, enum=_values(ErrorCode)),
        'permission_result': OPT(STR),
    },
    EventType.F06_REVIEW: {
        'review_request_id': REQ(STR),
        'batch_id': OPT(STR),
        'action_id': REQ(STR),
        'reviewer_id': REQ(STR),  # emit() pseudonymize tự động
        'decision': REQ(STR, enum=_values(ReviewDecision)),
        'payload_hash': REQ(STR, pattern=_HEX64),
        'waiting_duration': OPT(INT),  # mili giây từ issued_at tới lúc quyết định
        'escalation': REQ(BOOL),
    },
    EventType.F08_EXECUTION: {
        'action_id': REQ(STR),
        'attempt_id': REQ(STR),
        'operation': REQ(STR, enum=_values(Operation)),
        'result': REQ(STR),
        'plane_work_item_id': OPT(STR),
        'readback_status': OPT(STR),
        'reconciliation_status': OPT(STR, enum=_RECONCILIATION),
    },
}

# Các trường thời gian emit() được tự điền từ span đang mở (chỉ khi trường đó là REQ và bị bỏ trống).
TIMING_FIELDS = ('duration_ms', 'latency_ms')


def _type_name(types: tuple[type, ...]) -> str:
    return '/'.join(t.__name__ for t in types)


def _is_type(value: Any, types: tuple[type, ...]) -> bool:
    if isinstance(value, bool) and bool not in types:
        return False  # bool là int trong Python; không nhận True cho trường int
    return isinstance(value, types)


def validate_payload(event_type: EventType | str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Kiểm tra payload theo EVENT_FIELDS; trả về bản đầy đủ key (OPT thiếu → null/mặc định).

    Lỗi → TraceSchemaError liệt kê MỌI vấn đề cùng lúc. Payload phải đã ở dạng JSON thuần.
    """
    et = EventType(event_type)
    spec = EVENT_FIELDS[et]
    problems: list[str] = []

    unknown = sorted(set(payload) - set(spec))
    if unknown:
        problems.append(f'trường lạ {unknown} (không có trong §10.2)')

    out: dict[str, Any] = {}
    for name, fs in spec.items():
        value = payload.get(name)
        if value is None:
            if fs.required:
                problems.append(f'thiếu trường bắt buộc "{name}"')
            out[name] = list(fs.default) if isinstance(fs.default, list) else fs.default
            continue
        if not _is_type(value, fs.types):
            problems.append(f'"{name}" phải là {_type_name(fs.types)}, nhận {type(value).__name__}')
            continue
        if fs.types in (INT, NUM) and value < 0:
            problems.append(f'"{name}" không được âm')
        if fs.enum is not None and value not in fs.enum:
            problems.append(f'"{name}"={value!r} không thuộc {list(fs.enum)}')
        if fs.pattern is not None and not fs.pattern.match(value):
            problems.append(f'"{name}" sai định dạng')
        if fs.item_types is not None and not all(_is_type(x, fs.item_types) for x in value):
            problems.append(f'"{name}" chỉ chứa phần tử {_type_name(fs.item_types)}')
        out[name] = value

    if problems:
        raise TraceSchemaError(f'{et.value}: ' + '; '.join(problems))
    return out


def required_fields(event_type: EventType | str) -> list[str]:
    return [n for n, fs in EVENT_FIELDS[EventType(event_type)].items() if fs.required]
