"""Adapter LLM Gemini cho Agent qua google-genai SDK — hiện thực LLMPort (agent/ports.py), song song AnthropicLLM.

Chọn qua LLM_PROVIDER=gemini (agent/llm_factory.py). KHÔNG fallback tự động giữa provider: lỗi Gemini → lỗi LLMPort
như Claude (graph dừng LLM_UNAVAILABLE / đếm INVALID_OUTPUT), không gọi Claude thay.
CHƯA XÁC MINH bằng lời gọi API thật: mọi test dùng client giả.

Tương đương AnthropicLLM (không đổi Agent Core, prompt, guardrails):
- CÙNG system prompt (ROUTER/F05/F02) và CÙNG user payload JSON (dữ liệu không tin cậy giữ nguyên khóa *_UNTRUSTED_DATA).
- Structured output: response_mime_type=application/json + response_json_schema = CÙNG wire schema
  (agent/llm_wire.py: router/F05; F02ExtractionLLM) → json.loads → CÙNG bộ giải mã + model_validate về contract nội bộ
  (AnthropicLLM._to_contract). Sai JSON/schema → LLMInvalidOutputError kèm chi tiết an toàn (vị trí + loại lỗi).
- Timeout: mỗi lần thử nhận toàn bộ thời gian Agent còn lại (timeout_s); hết hạn trước khi gọi → LLMUnavailableError.
- Retry: adapter tự retry có giới hạn (max_retries) lỗi tạm thời (mạng, 408/409/429/5xx), backoff như Anthropic,
  chỉ khi còn kịp hạn; timeout và 4xx khác KHÔNG retry. SDK retry tắt.
- Error mapping: lỗi SDK sau retry → LLMUnavailableError (chuỗi lớp lỗi + HTTP status + số lần thử, không nội dung/
  khóa); prompt bị chặn / finish SAFETY… → LLMUnavailableError (tương đương refusal); MAX_TOKENS, finish bất thường,
  không có text, JSON sai → LLMInvalidOutputError.
- Token usage: LLMUsage(model, input=prompt_token_count, output=candidates+thoughts, latency_ms). model = model API báo;
  khác model cấu hình → graph dừng LLM_UNAVAILABLE như với Claude.
- API key: GEMINI_API_KEY (không dùng LLM_API_KEY của Anthropic); không log key.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

from pydantic import BaseModel

from agent.f01_scope import F01_SCOPE_SYSTEM_PROMPT, F01ScopeVerdict
from agent.f02 import F02_SYSTEM_PROMPT, F02ExtractionLLM
from agent.f05 import F05_SYSTEM_PROMPT, F05Extraction
from agent.llm_anthropic import AnthropicLLM
from agent.llm_wire import WIRE_FORMATS, router_output_model
from agent.ports import LLMCall, LLMInvalidOutputError, LLMUnavailableError, LLMUsage, llm_failure_category
from agent.routing import ROUTER_SYSTEM_PROMPT, RouterContext, RouterDecision
from shared import llm_gemini as gx

API_KEY_ENV = gx.GEMINI_API_KEY_ENV
_RETRY_BACKOFF_S = 0.5      # như AnthropicLLM
_RETRY_BACKOFF_MAX_S = 8.0


class GeminiLLM:
    provider = 'gemini'

    def __init__(self, *, model: str, client: Any | None = None, api_key: str | None = None, max_tokens: int = 4096,
                 timeout_s: float = 30.0, max_retries: int = 1):
        if client is None:
            key = (api_key or '').strip()
            if not key:
                raise LLMUnavailableError(f'{API_KEY_ENV} chưa được cấu hình', category='NOT_CONFIGURED')
            client = gx.make_client(key, timeout_s=timeout_s)  # import google-genai muộn
        self._client = client
        self.model_version = model
        self.max_tokens = max_tokens
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self._sleep = time.sleep
        self._schemas: dict[type[BaseModel], dict[str, Any]] = {}

    @classmethod
    def from_settings(cls, settings: Any | None = None, **kw: Any) -> 'GeminiLLM':
        from shared.config import load_settings

        s = settings or load_settings()
        return cls(model=s.llm_model, api_key=os.getenv(API_KEY_ENV) or None, **kw)

    # ------------------------------------------------------------------ LLMPort (payload y hệt AnthropicLLM)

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

    def _schema(self, output_model: type[BaseModel]) -> dict[str, Any]:
        if output_model not in self._schemas:
            wire = WIRE_FORMATS.get(output_model, (output_model, None))[0]
            self._schemas[output_model] = gx.json_schema(wire)
        return self._schemas[output_model]

    def request_kwargs(self, system: str, user: str, output_model: type[BaseModel]) -> dict[str, Any]:
        return {
            'model': self.model_version,
            'contents': user,
            'config': {
                'system_instruction': system,
                'response_mime_type': 'application/json',
                'response_json_schema': self._schema(output_model),
                'max_output_tokens': self.max_tokens,
            },
        }

    def _send(self, kwargs: dict[str, Any], timeout_s: float | None, t0: float) -> Any:
        deadline = t0 + (45.0 if timeout_s is None else min(45.0, timeout_s))
        errors: list[str] = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LLMUnavailableError("h\u1ebft th\u1eddi gian Agent tr\u01b0\u1edbc khi g\u1ecdi LLM",
                                          category='AGENT_TIME', attempts=len(errors),
                                          elapsed_ms=int((time.monotonic() - t0) * 1000))
            attempt_timeout = min(self.timeout_s, 30.0, remaining)
            request = {**kwargs, 'config': {**kwargs['config'], 'http_options': gx.request_http_options(attempt_timeout)}}
            try:
                return self._client.models.generate_content(**request)
            except Exception as exc:  # noqa: BLE001 — chỉ dịch lỗi SDK/mạng; lỗi khác nổi lên nguyên vẹn
                kind = gx.classify_error(exc)
                if kind is None:
                    raise
                errors.append(gx.error_label(exc, kind[1]))
                delay = min(_RETRY_BACKOFF_S * 2 ** (len(errors) - 1), _RETRY_BACKOFF_MAX_S)
                give_up = (kind[0] != 'retryable' or len(errors) > self.max_retries
                           or (deadline is not None and deadline - time.monotonic() <= delay))
                if give_up:
                    raise LLMUnavailableError(
                        f'Gemini API lỗi: {" → ".join(errors)} ({len(errors)} lần thử, '
                        f'{time.monotonic() - t0:.1f}s)', category=llm_failure_category(*kind), http_status=kind[1],
                        attempts=len(errors), elapsed_ms=int((time.monotonic() - t0) * 1000)) from exc
                self._sleep(delay)

    def _parse(self, system: str, user: str, output_model: type[BaseModel], timeout_s: float | None = None) -> LLMCall:
        t0 = time.monotonic()
        resp = self._send(self.request_kwargs(system, user, output_model), timeout_s, t0)
        latency_ms = int(round((time.monotonic() - t0) * 1000))

        blocked = gx.block_reason(resp)
        if blocked:
            raise LLMUnavailableError(f'Gemini chặn yêu cầu (block_reason={blocked})', category='REFUSAL',
                                      attempts=1, elapsed_ms=latency_ms)
        finish = gx.finish_reason(resp)
        if finish in gx.REFUSAL_FINISH_REASONS:
            raise LLMUnavailableError(f'Gemini từ chối yêu cầu (finish_reason={finish})', category='REFUSAL',
                                      attempts=1, elapsed_ms=latency_ms)
        if finish in gx.TRUNCATED_FINISH_REASONS:
            raise LLMInvalidOutputError('output bị cắt do max_tokens')
        if finish is not None and finish not in gx.OK_FINISH_REASONS:
            raise LLMInvalidOutputError(f'Gemini kết thúc bất thường (finish_reason={finish})')
        text = gx.response_text(resp)
        if not text.strip():
            raise LLMInvalidOutputError(f'không có output JSON cho {output_model.__name__}')
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise LLMInvalidOutputError(
                f'output không đúng schema {output_model.__name__}: JSON không hợp lệ ({exc.msg[:80]})') from exc
        parsed = AnthropicLLM._to_contract(data, output_model)  # CÙNG giải mã wire + validate như Claude
        input_tokens, output_tokens = gx.usage_tokens(resp)
        return LLMCall(value=parsed, usage=LLMUsage(
            model=gx.reported_model(resp, self.model_version),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
        ))
