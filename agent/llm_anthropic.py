"""Adapter LLM thật cho Agent (SPEC v7.2 §0.1, D01: claude-sonnet-5-5) qua Anthropic Python SDK.

Bắt buộc với WI-09: docs/03 "Mock LLM chỉ để ghép module", D01 giao model cho nhánh Agent.
CHƯA XÁC MINH bằng lời gọi API thật (D01 còn "CHỜ API"): mọi test hiện tại dùng client giả.

Quy tắc:
- Structured output: client.messages.parse(output_format=<wire model>) — router/F05 gửi schema gọn
  (agent/llm_wire.py: 0 optional, 0 union) rồi giải mã + model_validate về RouterDecision / F05Extraction.
  F02 vẫn gửi F02ExtractionLLM.
- KHÔNG gửi temperature/top_p/top_k: SDK 2.x (API 2026-10-21) đã bỏ tham số sampling và model trả 400 với giá trị
  khác mặc định — sai khác với "temperature thấp" của SPEC §0.1/D01, đã ghi nhận, không tự sửa SPEC.
- KHÔNG ép tool_choice, KHÔNG bật fallbacks/đổi model giữa run (§0.1). Model trả về được báo qua LLMUsage.model;
  graph dừng LLM_UNAVAILABLE nếu khác model đã cấu hình.
- Lỗi SDK (mạng, 429, 5xx, timeout, auth…) sau retry → LLMUnavailableError (message ghi chuỗi lớp lỗi + số lần thử,
  không chứa nội dung/khóa); khi có thời gian Agent còn lại, adapter tự retry trong hạn, timeout không retry;
  refusal → LLMUnavailableError;
  output không parse được / max_tokens → LLMInvalidOutputError.
- API key: đọc LLM_API_KEY (Leader duyệt) và truyền vào client; không log key.
- effort: không gửi trừ khi cấu hình (LLM_EFFORT: low|medium|high|xhigh|max — output_config.effort; không phải
  phương án thay temperature). Sonnet 5.5 bật adaptive thinking mặc định; thinking tính vào max_tokens nên
  LLM_MAX_TOKENS mặc định 16000 (mức tài liệu Anthropic khuyến nghị cho request non-streaming). Đây là TRẦN, không phải
  chi phí: chỉ token sinh ra mới bị tính.
- Prompt caching (LLM_PROMPT_CACHE, mặc định bật): CHỈ system prompt tĩnh (hằng số trong code, không chứa dữ liệu
  người dùng/dự án) được đánh dấu cache_control ephemeral; nội dung user (dữ liệu động) không bao giờ được cache.
  Prefix dưới ngưỡng tối thiểu của model thì API tự bỏ qua, không lỗi.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

from pydantic import BaseModel, ValidationError

from agent.f01_scope import F01_SCOPE_SYSTEM_PROMPT, F01ScopeVerdict
from agent.f02 import F02_SYSTEM_PROMPT, F02ExtractionLLM
from agent.f05 import F05_SYSTEM_PROMPT, F05Extraction
from agent.llm_wire import WIRE_FORMATS, router_output_model
from agent.ports import LLMCall, LLMInvalidOutputError, LLMUnavailableError, LLMUsage, llm_failure_category
from agent.routing import ROUTER_SYSTEM_PROMPT, RouterContext, RouterDecision

API_KEY_ENV = 'LLM_API_KEY'
MAX_TOKENS_ENV = 'LLM_MAX_TOKENS'
EFFORT_ENV = 'LLM_EFFORT'
PROMPT_CACHE_ENV = 'LLM_PROMPT_CACHE'
DEFAULT_MAX_TOKENS = 16000
MAX_TOKENS_RANGE = (1024, 21000)  # non-streaming: SDK chặn request có thể >10 phút (≈21.3k token)
EFFORT_LEVELS = ('low', 'medium', 'high', 'xhigh', 'max')


def env_settings(env: Any = None) -> dict[str, Any]:
    """max_tokens / effort / prompt_cache từ env; giá trị sai → ValueError (báo sớm khi khởi động, không đoán)."""
    env = os.environ if env is None else env
    raw = (env.get(MAX_TOKENS_ENV) or '').strip()
    try:
        max_tokens = int(raw) if raw else DEFAULT_MAX_TOKENS
    except ValueError:
        raise ValueError(f'{MAX_TOKENS_ENV} phải là số nguyên') from None
    lo, hi = MAX_TOKENS_RANGE
    if not lo <= max_tokens <= hi:
        raise ValueError(f'{MAX_TOKENS_ENV} phải trong [{lo}, {hi}]')
    effort = (env.get(EFFORT_ENV) or '').strip().lower() or None
    if effort is not None and effort not in EFFORT_LEVELS:
        raise ValueError(f'{EFFORT_ENV} phải là một trong {", ".join(EFFORT_LEVELS)}')
    cache = (env.get(PROMPT_CACHE_ENV) or '1').strip().lower() not in ('0', 'false', 'no', 'off')
    return {'max_tokens': max_tokens, 'effort': effort, 'prompt_cache': cache}
_RETRY_BACKOFF_S = 0.5      # như SDK (INITIAL_RETRY_DELAY), không đổi ngân sách 60s của Agent
_RETRY_BACKOFF_MAX_S = 8.0  # như SDK (MAX_RETRY_DELAY)


def _safe_error_detail(exc: Exception, limit: int = 5) -> str:
    """Tóm tắt lỗi validate CHỈ gồm vị trí trường + loại lỗi (pydantic 'type'), không có giá trị đầu vào."""
    if isinstance(exc, ValidationError):
        parts = []
        for err in exc.errors(include_input=False, include_url=False)[:limit]:
            loc = '.'.join(str(p)[:40] for p in err.get('loc', ())) or '<root>'
            kind = err.get('type', 'invalid')
            # value_error = thông điệp CỐ ĐỊNH do validator của contract viết (vd. "BUILD_PROPOSAL cần proposal").
            note = f' ({str(err.get("msg", ""))[:120]})' if kind == 'value_error' else ''
            parts.append(f'{loc}: {kind}{note}')
        more = exc.error_count() - len(parts)
        return '; '.join(parts) + (f'; +{more} lỗi' if more > 0 else '')
    return str(exc)[:200]  # ValueError do llm_wire tự dựng (thông điệp cố định, không chứa nội dung)


class AnthropicLLM:
    def __init__(self, *, model: str, client: Any | None = None, api_key: str | None = None, max_tokens: int = 4096,
                 timeout_s: float = 45.0, max_retries: int = 1, effort: str | None = None,
                 prompt_cache: bool = False):
        if client is None:
            import anthropic  # import muộn: test/CI không cần client thật

            client = anthropic.Anthropic(api_key=api_key, timeout=timeout_s, max_retries=0)
        self._client = client
        self.model_version = model
        self.max_tokens = max_tokens
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.effort = effort
        self.prompt_cache = prompt_cache
        self._sleep = time.sleep

    @classmethod
    def from_settings(cls, settings: Any | None = None, **kw: Any) -> 'AnthropicLLM':
        from shared.config import load_settings

        s = settings or load_settings()
        api_key = os.getenv(API_KEY_ENV) or None  # rỗng → để SDK tự xử lý cơ chế mặc định
        return cls(model=s.llm_model, api_key=api_key, **{**env_settings(), **kw})

    # ------------------------------------------------------------------ LLMPort

    def route(self, context: RouterContext, *, timeout_s: float | None = None) -> LLMCall:
        return self._parse(ROUTER_SYSTEM_PROMPT, context.to_prompt_json(), router_output_model(context), timeout_s)

    def extract_f05(self, request_text: str, *, timeout_s: float | None = None, reference_date: Any = None) -> LLMCall:
        user = json.dumps({'reference_date': reference_date.isoformat() if reference_date else None,
                           'natural_language_request_UNTRUSTED_DATA': request_text}, ensure_ascii=False)
        return self._parse(F05_SYSTEM_PROMPT, user, F05Extraction, timeout_s)

    def extract_f02(self, meeting_text: str, *, timeout_s: float | None = None, reference_date: Any = None) -> LLMCall:
        user = json.dumps({'reference_date': reference_date.isoformat() if reference_date else None,
                           'meeting_text_UNTRUSTED_DATA': meeting_text}, ensure_ascii=False)
        return self._parse(F02_SYSTEM_PROMPT, user, F02ExtractionLLM, timeout_s)

    def verify_f01_scope(self, payload_json: str, *, timeout_s: float | None = None) -> LLMCall:
        return self._parse(F01_SCOPE_SYSTEM_PROMPT, payload_json, F01ScopeVerdict, timeout_s)

    # ------------------------------------------------------------------ nội bộ

    def request_kwargs(self, system: str, user: str, output_model: type[BaseModel]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            'model': self.model_version,
            'max_tokens': self.max_tokens,
            # cache_control chỉ trên system prompt TĨNH (hằng số module) — không bao giờ trên dữ liệu người dùng.
            'system': ([{'type': 'text', 'text': system, 'cache_control': {'type': 'ephemeral'}}]
                       if self.prompt_cache else system),
            'messages': [{'role': 'user', 'content': user}],
            # Schema gọn ở tầng adapter (agent/llm_wire.py) cho router/F05; contract nội bộ không đổi.
            'output_format': WIRE_FORMATS.get(output_model, (output_model, None))[0],
        }
        if self.effort:
            kwargs['output_config'] = {'effort': self.effort}
        return kwargs

    def _client_for(self, deadline: float | None) -> Any:
        """Cap each request within the remaining call budget. The adapter owns retries."""
        if deadline is None:
            return self._client
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LLMUnavailableError('hết thời gian Agent trước khi gọi LLM', category='AGENT_TIME')
        if not hasattr(self._client, 'with_options'):
            return self._client
        return self._client.with_options(timeout=min(self.timeout_s, 45.0, remaining), max_retries=0)

    @staticmethod
    def _retryable(exc: Exception) -> bool:
        """Chỉ retry lỗi tạm thời trả về NHANH (mạng, 408/409/429/5xx — như SDK). Timeout KHÔNG retry: lần thử đã
        dùng hết thời gian Agent còn lại, gửi lại chỉ tốn thêm token mà không thể kịp hạn."""
        import anthropic

        if isinstance(exc, anthropic.APITimeoutError):
            return False
        if isinstance(exc, anthropic.APIConnectionError):
            return True
        status = getattr(exc, 'status_code', None)
        return isinstance(status, int) and (status in (408, 409, 429) or status >= 500)

    def _send(self, kwargs: dict[str, Any], timeout_s: float | None, t0: float, attempts: list[LLMUsage]) -> Any:
        import anthropic

        deadline = t0 + (60.0 if timeout_s is None else min(60.0, timeout_s))
        errors: list[str] = []
        while True:
            client = self._client_for(deadline)
            started = time.monotonic()
            try:
                return client.messages.parse(**kwargs), round((time.monotonic() - started) * 1000)
            except anthropic.APIError as exc:
                attempts.append(LLMUsage(model=self.model_version, effort=self.effort,
                                         latency_ms=round((time.monotonic() - started) * 1000)))
                errors.append(type(exc).__name__)
                delay = min(_RETRY_BACKOFF_S * 2 ** (len(errors) - 1), _RETRY_BACKOFF_MAX_S)
                give_up = (deadline is None or not self._retryable(exc) or len(errors) > self.max_retries
                           or deadline - time.monotonic() <= delay)
                if give_up:
                    status = getattr(exc, 'status_code', None)
                    kind = ('timeout' if isinstance(exc, anthropic.APITimeoutError)
                            else 'retryable' if isinstance(exc, anthropic.APIConnectionError) else 'fatal')
                    raise LLMUnavailableError(
                        f'Claude API lỗi: {" → ".join(errors)} ({len(errors)} lần thử, '
                        f'{time.monotonic() - t0:.1f}s)',
                        category=llm_failure_category(kind, status if isinstance(status, int) else None),
                        http_status=status if isinstance(status, int) else None, attempts=len(errors),
                        elapsed_ms=int((time.monotonic() - t0) * 1000)) from exc
                self._sleep(delay)

    @staticmethod
    def _to_contract(parsed: Any, output_model: type[BaseModel]) -> BaseModel:
        """Output API (wire model / dict) → contract nội bộ, kiểm tra nghiêm ngặt bằng model_validate.
        Mọi lỗi giải mã/validate → LLMInvalidOutputError (graph xử lý INVALID_OUTPUT như trước)."""
        if isinstance(parsed, output_model):
            return parsed
        wire, decode = WIRE_FORMATS.get(output_model, (None, None))
        try:
            if wire is not None:
                return decode(parsed if isinstance(parsed, wire) else wire.model_validate(parsed))
            return output_model.model_validate(parsed)
        except (ValidationError, ValueError) as exc:
            # Chi tiết AN TOÀN (vị trí + loại lỗi, không chứa giá trị) → graph đưa vào guard_feedback để LLM tự sửa ở
            # lần sau; trước đây thông báo chung khiến model lặp đúng lỗi cũ (live WI-23).
            raise LLMInvalidOutputError(
                f'output không đúng schema {output_model.__name__}: {_safe_error_detail(exc)}') from exc

    def _parse(self, system: str, user: str, output_model: type[BaseModel], timeout_s: float | None = None) -> LLMCall:
        t0 = time.monotonic()
        attempts: list[LLMUsage] = []
        try:
            resp, response_ms = self._send(self.request_kwargs(system, user, output_model), timeout_s, t0, attempts)
        except LLMUnavailableError as exc:
            exc.attempt_usage = attempts
            raise
        except (ValidationError, json.JSONDecodeError) as cause:
            exc = LLMInvalidOutputError(f'output không đúng schema {output_model.__name__}')
            exc.attempt_usage = [*attempts, LLMUsage(model=self.model_version, effort=self.effort,
                                                     latency_ms=round((time.monotonic() - t0) * 1000))]
            raise exc from cause
        latency_ms = round((time.monotonic() - t0) * 1000)
        usage = getattr(resp, 'usage', None)
        current = LLMUsage(
            model=getattr(resp, 'model', None) or self.model_version,
            input_tokens=getattr(usage, 'input_tokens', None),
            output_tokens=getattr(usage, 'output_tokens', None),
            latency_ms=response_ms,
            cache_read_input_tokens=_int_or_none(getattr(usage, 'cache_read_input_tokens', None)),
            cache_creation_input_tokens=_int_or_none(getattr(usage, 'cache_creation_input_tokens', None)),
            effort=self.effort,
        )
        try:
            stop = getattr(resp, 'stop_reason', None)
            if stop == 'refusal':
                raise LLMUnavailableError('Claude từ chối yêu cầu (refusal)', category='REFUSAL', attempts=1,
                                          elapsed_ms=latency_ms)
            if stop == 'max_tokens':
                raise LLMInvalidOutputError('output bị cắt do max_tokens')
            parsed = getattr(resp, 'parsed_output', None)
            if parsed is None:
                raise LLMInvalidOutputError(f'không có parsed_output cho {output_model.__name__}')
            parsed = self._to_contract(parsed, output_model)
        except (LLMInvalidOutputError, LLMUnavailableError) as exc:
            exc.attempt_usage = [*attempts, current]
            raise
        return LLMCall(value=parsed, usage=current, extra={'prior_attempts': attempts})



def _int_or_none(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None
