"""Trace của Agent theo SPEC v7.2 §10, §10.2 (EventEnvelope của WI-06).

- Node KHÔNG phát event trực tiếp: event được ghi vào state.trace_outbox với event_id UUIDv7 tạo một lần.
  Runner đẩy event mới ra TraceSink sau mỗi bước graph; đẩy lại cùng event_id là an toàn (sink bỏ trùng).
- Không ghi chain-of-thought, nội dung yêu cầu người dùng, câu trả lời, token hay nội dung Plane đầy đủ;
  chỉ ghi decision_summary ngắn, tool đã chọn, ID nguồn, trạng thái, thời gian, lỗi (§10).
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from typing import TYPE_CHECKING, Any, Iterable

from agent.ids import new_id
from agent.routing import guard_code
from agent.tools import READ_TOOL_NAMES, TOOL_SPECS
from observability.f03_payload import f03_recommendation_payload
from shared.models import EventEnvelope, EventType, StopReason, WaitState

if TYPE_CHECKING:
    from shared.models import Execution, Operation, Recommendation, ValidationResult
    from agent.routing import RouterDecision
    from agent.state import AgentGraphState
    from agent.tools import DispatchOutcome

_MAX_IDS = 50
_MAX_TEXT = 200
_ID_ARGS = frozenset({'project_id', 'work_item_id', 'page_cursor'})
_EMAIL = re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+')
_PHONE = re.compile(r'(?<!\d)(?:\+?84|0)(?:[\s.-]?\d){8,10}(?!\d)')


_WORD = re.compile(r'\w+', re.UNICODE)
_SENTENCE_START = re.compile(r'(^|[.!?\n:]\s*|["“(]\s*)$')


def _proper_noun_candidates(text: str) -> set[str]:
    """Từ viết hoa KHÔNG đứng đầu câu trong lời người dùng — có thể là tên riêng (heuristic, che thừa còn hơn lộ)."""
    text = unicodedata.normalize('NFC', text)
    out: set[str] = set()
    for m in _WORD.finditer(text):
        w = m.group()
        if len(w) >= 2 and w[0].isupper() and not w.isdigit() and not _SENTENCE_START.search(text[:m.start()]):
            out.add(w)
    return out


_SPEAKER_LABEL = re.compile(r'^[ \t\-–•*>]*([^\W\d_][\w]*(?:[ \t]+[^\W\d_][\w]*){0,4})[ \t]*:', re.MULTILINE)


def _meeting_name_candidates(text: str) -> set[str]:
    """P2-4: biên bản họp thường nêu tên ở đầu câu/dòng ("Nguyễn Văn An gửi…", "An: …") mà
    _proper_noun_candidates bỏ qua. Thêm (fail-closed, che thừa còn hơn lộ):
    - mọi từ thuộc chuỗi ≥2 từ viết hoa liên tiếp (tên nhiều từ), kể cả khi chuỗi đứng đầu câu;
    - từ viết hoa trong nhãn người nói đầu dòng ("Nguyễn Văn An:", "An:").
    """
    text = unicodedata.normalize('NFC', text)
    out = _proper_noun_candidates(text)
    run: list[str] = []
    prev_end = -1
    for m in [*_WORD.finditer(text), None]:
        w = m.group() if m else ''
        capital = bool(w) and w[0].isupper() and not w.isdigit()
        adjacent = m is not None and prev_end >= 0 and text[prev_end:m.start()].strip(' \t') == ''
        if capital and (adjacent or not run):
            run.append(w)
        else:
            if len(run) >= 2:
                out.update(x for x in run if len(x) >= 2)
            run = [w] if capital else []
        prev_end = m.end() if m else -1
    for m in _SPEAKER_LABEL.finditer(text):
        out.update(w for w in m.group(1).split() if len(w) >= 2 and w[0].isupper())
    return out


def sensitive_terms(state: 'AgentGraphState') -> tuple[list[str], list[str]]:
    """(tên người đã biết, từ có thể là tên riêng). D24: redact PII trong log/trace.

    - Đã biết: tên thành viên đã đọc (đầy đủ + tên gọi), assignee_text của F05.
    - Có thể: từ viết hoa không đứng đầu câu trong yêu cầu và câu trả lời của người dùng (trước khi đọc members
      Agent chưa biết đâu là tên người); với F02 thêm ứng viên tên từ meeting_input.meeting_text (P2-4) — chỉ
      dùng để che, meeting_text không bao giờ được ghi vào trace.
    """
    known: set[str] = set()
    for r in state.observed_records.values():
        if r.kind == 'MEMBER' and r.name:
            known.add(r.name)
            parts = r.name.split()
            if parts:
                known.add(parts[-1])
    ex = state.f05_extraction
    if ex is not None and ex.assignee_text:
        known.add(ex.assignee_text)
    f02 = getattr(state, 'f02_extraction', None)
    if f02 is not None:
        known.update(t for i in f02.items for t in (i.assignee_text, i.decision_owner_text) if t)
    maybe: set[str] = set()
    for text in [state.user_request, *(t.text for t in state.user_turns)]:
        maybe |= _proper_noun_candidates(text)
    meeting = getattr(state, 'meeting_input', None)
    if meeting is not None and meeting.meeting_text:
        maybe |= _meeting_name_candidates(meeting.meeting_text)
    return [t for t in known if len(t.strip()) >= 2], sorted(maybe - known)


def _sub_terms(out: str, terms: Iterable[str], placeholder: str) -> str:
    for term in sorted({unicodedata.normalize('NFC', t) for t in terms}, key=len, reverse=True):
        out = re.sub(r'(?<!\w)' + re.escape(term) + r'(?!\w)', placeholder, out, flags=re.IGNORECASE)
    return out


def redact_text(text: str | None, terms: Iterable[str] = (), limit: int = _MAX_TEXT, maybe_terms: Iterable[str] = ()) -> str | None:
    """Che email, số điện thoại, tên người đã biết ([PERSON]) và từ có thể là tên riêng ([REDACTED])."""
    if text is None:
        return None
    out = unicodedata.normalize('NFC', text)
    out = _EMAIL.sub('[EMAIL]', out)
    out = _PHONE.sub('[PHONE]', out)
    out = _sub_terms(out, terms, '[PERSON]')
    out = _sub_terms(out, maybe_terms, '[REDACTED]')
    return out if len(out) <= limit else out[:limit] + '…'


def _redact_args(args: dict[str, Any]) -> dict[str, Any]:
    """Giữ ID/cursor; văn bản tự do (vd query lấy từ lời người dùng) chỉ ghi độ dài (§10.2 'arguments (redacted)')."""
    out: dict[str, Any] = {}
    for k, v in args.items():
        if isinstance(v, str) and k not in _ID_ARGS:
            out[k] = f'[REDACTED:{len(v)} chars]'
        else:
            out[k] = v
    return out


def _event(state: 'AgentGraphState', event_type: EventType, now: datetime, payload: dict[str, Any],
           span_id: str | None = None, action_id: str | None = None) -> EventEnvelope:
    return EventEnvelope(
        event_id=new_id(),
        event_type=event_type,
        occurred_at=now,
        trace_id=state.trace_id,
        run_id=state.run_id,
        span_id=span_id,
        thread_id=state.thread_id,
        action_id=action_id,
        project_id=state.project_id,
        actor_ref=None,
        payload=payload,
    )


def run_started(state: 'AgentGraphState', now: datetime, *, model_version: str, prompt_version: str,
                continuation_of: str | None = None, trigger: str | None = None, reply_id: str | None = None) -> EventEnvelope:
    return _event(state, EventType.AGENT_RUN_STARTED, now, {
        'intent': state.intent.value if state.intent else None,
        'model_version': model_version,
        'prompt_version': prompt_version,
        'max_tool_calls': state.tool_budget.max_tool_calls,
        'max_run_seconds': state.tool_budget.max_run_seconds,
        'continuation_of': continuation_of,
        'trigger': trigger or 'USER_REQUEST',
        'reply_id': reply_id,
    })


_SAFE_KIND = re.compile(r'[A-Z][A-Z0-9_]{0,63}')
F02_SUMMARY_PREFIX = '[F02_STRUCTURED]'


def _safe_kind(kind: str | None) -> str:
    return kind if kind and _SAFE_KIND.fullmatch(kind) else '[UNKNOWN]'


def _structured_summary(decision_kind: str, selected: str, accepted: bool, guard_reason: str | None) -> str:
    """Summary do backend dựng CHỈ từ giá trị thuộc tập cố định/đã chuẩn hóa — không chứa văn bản tự do."""
    status = 'ACCEPTED' if accepted else 'REJECTED'
    code = guard_code(guard_reason)
    return f'{F02_SUMMARY_PREFIX} {_safe_kind(decision_kind)} via {safe_selected(selected)}: {status}' + \
        (f' ({code})' if code else '')


def _summary_for_trace(state: 'AgentGraphState', *, decision_kind: str, selected: str, decision_summary: str | None,
                       accepted: bool, guard_reason: str | None) -> str | None:
    """D24 — fail-closed cho run F02 (có meeting_input): biên bản họp là văn bản tự do nhiều tên người mà heuristic
    nhận diện tên (đầu câu, chữ thường, tên chưa có trong member records) không bảo đảm che hết. Vì vậy KHÔNG ghi
    văn bản tự do của router/LLM vào trace; thay bằng summary cấu trúc. Các run khác giữ redaction hiện có.
    Nội dung F02 extraction/proposal/evidence trong state không bị ảnh hưởng (chỉ payload trace)."""
    if decision_summary is None:
        return None
    if getattr(state, 'meeting_input', None) is not None:
        return _structured_summary(decision_kind, selected, accepted, guard_reason)
    known, maybe = sensitive_terms(state)
    return redact_text(decision_summary, known, maybe_terms=maybe)


def step(state: 'AgentGraphState', now: datetime, *, step_index: int, selected: str, decision_kind: str,
         decision_summary: str | None, accepted: bool, guard_reason: str | None, duration_ms: int,
         error: str | None = None) -> EventEnvelope:
    return _event(state, EventType.AGENT_STEP, now, {
        'step_index': step_index,
        'selected_tool': safe_selected(selected),
        'decision_kind': decision_kind,
        'decision_summary': _summary_for_trace(state, decision_kind=decision_kind, selected=selected,
                                               decision_summary=decision_summary, accepted=accepted,
                                               guard_reason=guard_reason),
        'accepted': accepted,
        # Chỉ mã cấu trúc; thông điệp đầy đủ (có thể chứa tên người) chỉ nằm trong state.guard_feedback cho LLM.
        'guard_reason': guard_code(guard_reason),
        'intent': state.intent.value if state.intent else None,
        'duration_ms': duration_ms,
        'error': guard_code(error),
    })


NOT_ALLOWED_TOOL = '[NOT_ALLOWED]'
_SAFE_SELECTED = frozenset({'RUN_F05_EXTRACTION', 'RUN_F02_EXTRACTION', 'REGISTER_MEETING_SOURCE',
                            'register_meeting_source', 'ASK_CLARIFY', 'ANSWER_READ_ONLY',
                            'BUILD_PROPOSAL', 'STOP_READ_FAILED', 'CALL_READ_TOOL', 'f05_extract', 'f02_extract',
                            'llm.route'})


def safe_selected(name: str | None) -> str:
    """selected_tool trong trace chỉ nhận giá trị từ tập cố định: tên tool trong allowlist hoặc tên bước Agent.
    Tên do LLM tự đặt ngoài allowlist (có thể chứa PII/injection) → '[NOT_ALLOWED]'."""
    if name in READ_TOOL_NAMES or name in _SAFE_SELECTED:
        return name
    return NOT_ALLOWED_TOOL


def decision_step(state: 'AgentGraphState', now: datetime, decision: 'RouterDecision', *, step_index: int,
                  accepted: bool, guard_reason: str | None, duration_ms: int,
                  plan: dict[str, Any] | None = None) -> EventEnvelope:
    selected = decision.tool_name if decision.kind == 'CALL_READ_TOOL' else decision.kind
    ev = step(state, now, step_index=step_index, selected=selected or decision.kind, decision_kind=decision.kind,
              decision_summary=decision.decision_summary, accepted=accepted, guard_reason=guard_reason,
              duration_ms=duration_ms)
    if plan is None:
        return ev
    # V3.2: kế hoạch chi phối bước nào (chỉ ID/số đếm — không có nội dung goal để tránh PII trong trace).
    safe = {'plan_step_id': (plan.get('plan_step_id') or '')[:40] or None, 'plan_version': int(plan['plan_version']),
            'replanned': bool(plan['replanned']), 'plan_steps': int(plan['plan_steps'])}
    return ev.model_copy(update={'payload': {**ev.payload, 'plan': safe}})


def tool_called(state: 'AgentGraphState', now: datetime, outcome: 'DispatchOutcome', *, draft_fp: str | None = None) -> EventEnvelope:
    return _event(state, EventType.AGENT_TOOL_CALLED, now, {
        'tool_contract': outcome.tool_name,
        'arguments': _redact_args(outcome.args),
        'draft_fp': draft_fp[:16] if draft_fp else None,  # bằng chứng này gắn với draft nào (C3/C4); hash, không PII
    }, span_id=outcome.call_id)


def _counts_agent_time(tool_name: str) -> bool:
    spec = TOOL_SPECS.get(tool_name)
    return True if spec is None else spec.counts_agent_time  # ngoài allowlist không tới đây (bị chặn ở dispatcher)


def tool_result(state: 'AgentGraphState', now: datetime, outcome: 'DispatchOutcome', *, source_ids: list[str]) -> EventEnvelope:
    r = outcome.result
    assert r is not None
    page_count = 1 if r.data is not None and hasattr(r.data, 'items') else None
    return _event(state, EventType.AGENT_TOOL_RESULT, now, {
        'tool_contract': outcome.tool_name,
        'status': r.status,
        'complete': r.read_complete,
        'error_code': r.error_code.value if r.error_code else None,
        'source_ids': source_ids[:_MAX_IDS],
        'source_id_count': len(source_ids),
        'page_count': page_count,
        'latency_ms': sum(a.latency_ms for a in outcome.attempts),
        'attempt_count': len(outcome.attempts),
        'attempts': [{'attempt_no': a.attempt_no, 'status': a.status, 'error_code': a.error_code, 'latency_ms': a.latency_ms,
                      'abandoned': a.abandoned, 'saturated': a.saturated}
                     for a in outcome.attempts],
        # Phân loại theo metadata của ToolSpec, KHÔNG suy ra từ thời gian chạy (F03 trả tức thì vẫn là F03).
        'counts_agent_time': _counts_agent_time(outcome.tool_name),
        # Chẩn đoán F03 (A1): đã lọc whitelist ở f03.agent_adapter — chỉ mã/số đếm/metadata, không nội dung.
        **({'f03_diagnostic': outcome.diagnostic} if outcome.diagnostic else {}),
    }, span_id=outcome.call_id)


def f03_recommendation(state: 'AgentGraphState', now: datetime, rec: 'Recommendation', *,
                       call_id: str) -> EventEnvelope:
    """§10.2 f03.recommendation: bằng chứng F03 (ID ứng viên/evidence/skill, data_complete, limitation) cho MỖI
    Recommendation Agent nhận được (SUCCESS hoặc INCOMPLETE). span_id = call_id của agent.tool.result tương ứng
    để Trace Viewer ghép đúng lời gọi. Văn bản ngắn (gaps/limitations) che tên theo D24."""
    known, maybe = sensitive_terms(state)
    payload = f03_recommendation_payload(
        rec, redact=lambda text: redact_text(text, known, limit=len(text) + 1, maybe_terms=maybe) or '')
    return _event(state, EventType.F03_RECOMMENDATION, now, payload, span_id=call_id)


def llm_usage(state: 'AgentGraphState', now: datetime, *, purpose: str, model: str | None,
              input_tokens: int | None, output_tokens: int | None, latency_ms: int | None,
              cache_read_input_tokens: int | None = None,
              cache_creation_input_tokens: int | None = None, effort: str | None = None) -> EventEnvelope:
    from shared.llm_cost import estimate_usd
    payload = {
        'purpose': purpose,
        'model': model,
        'input_tokens': input_tokens,
        'output_tokens': output_tokens,
        'latency_ms': latency_ms,
    }
    if cache_read_input_tokens is not None or cache_creation_input_tokens is not None:
        payload['cache_read_input_tokens'] = cache_read_input_tokens
        payload['cache_creation_input_tokens'] = cache_creation_input_tokens
    if effort is not None:
        payload['effort'] = effort
    est = estimate_usd(model, payload)
    if est is not None:
        payload['est_cost_usd'] = est      # ƯỚC TÍNH theo bảng giá công bố, không phải số đã thanh toán
    return _event(state, EventType.AGENT_LLM_USAGE, now, payload)


def f07_validation(state: 'AgentGraphState', now: datetime, result: 'ValidationResult', *, accepted: bool,
                   duration_ms: int | None = None) -> EventEnvelope:
    """§10.2 f07.validation: kết quả F07 mà Agent nhận cho từng action (accepted_by_agent=False khi kết quả không
    khớp action_id/revision → fail closed). duration_ms: thời gian F07 (gồm đọc Plane fresh) — đo lường."""
    payload = {
        'action_id': result.action_id,
        'revision': result.revision,
        'passed': result.passed,
        'accepted_by_agent': accepted,
        'policy_rule_ids': list(result.policy_rule_ids),
        'safe_error_code': result.errors[0].code.value if result.errors else None,
    }
    if duration_ms is not None:
        payload['duration_ms'] = duration_ms
    return _event(state, EventType.F07_VALIDATION, now, payload, action_id=result.action_id)


def f06_review(state: 'AgentGraphState', now: datetime, *, review_request_id: str, batch_id: str | None, action_id: str,
               decision: str | None, payload_hash: str, reviewer_ref: str | None, result_status: str) -> EventEnvelope:
    """§10.2 f06.review: reviewer đã pseudonymize (D24); không ghi danh tính thô."""
    return _event(state, EventType.F06_REVIEW, now, {
        'review_request_id': review_request_id,
        'batch_id': batch_id,
        'action_id': action_id,
        'reviewer_id': reviewer_ref,
        'decision': decision,
        'payload_hash': payload_hash,
        'result_status': result_status,
    }, action_id=action_id)


def f08_execution(state: 'AgentGraphState', now: datetime, operation: 'Operation', ex: 'Execution') -> EventEnvelope:
    """Correlate the bound F08 result with the Agent trace, including on durable recovery."""
    rb = ex.readback
    return _event(state, EventType.F08_EXECUTION, now, {
        'action_id': ex.action_id, 'attempt_id': ex.attempt_id, 'operation': operation.value,
        'result': ex.status.value, 'plane_work_item_id': ex.plane_work_item_id,
        'adapter': ex.adapter, 'steps': [f'{step.step}:{step.status}' for step in ex.steps],
        'readback_status': ('CONFIRMED' if rb.confirmed else 'UNCONFIRMED') if rb else None,
        'reconciliation_status': rb.reconciliation_status if rb else None,
    }, action_id=ex.action_id)


def run_finished(state: 'AgentGraphState', now: datetime, *, stop_reason: StopReason | None, wait_state: WaitState,
                 limit_kind: str | None, action_ids: list[str], f03_outcome: str | None = None,
                 answer_basis: str | None = None) -> EventEnvelope:
    payload: dict[str, Any] = {
        'f03_outcome': f03_outcome,
        'answer_basis': answer_basis,
        'wait_state': wait_state.value,
        'intent': state.intent.value if state.intent else None,
        'duration_ms': state.active_elapsed_ms,
        'tool_calls': state.tool_budget.used_tool_calls,
        'physical_attempts': state.physical_attempts,
        'reasoning_steps': state.reasoning_steps,
        'limit_kind': limit_kind,
        'action_ids': action_ids,
        'error_codes': [e.code.value for e in state.errors],
    }
    from shared.llm_cost import summarize_run
    events = [e for e in state.trace_outbox if e.run_id == state.run_id]
    start = next((e for e in events if e.event_type == EventType.AGENT_RUN_STARTED), None)
    if start:
        payload['wall_ms'] = max(0, round((now - start.occurred_at).total_seconds() * 1000))
    payload['mode'] = 'proactive' if state.session_user_id == 'system:proactive' else 'reactive'
    payload['usage'] = summarize_run([(e.event_type.value, e.payload) for e in events])
    payload['f03_wall_ms'] = state.f03_elapsed_ms
    payload['interactive_wait_ms'] = state.interactive_wait_ms
    if stop_reason is not None:
        payload['stop_reason'] = stop_reason.value
    return _event(state, EventType.AGENT_RUN_FINISHED, now, payload)
