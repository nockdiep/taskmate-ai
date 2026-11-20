"""Adapter LLM thật cho Agent (SPEC v7.2 §0.1, D01: claude-sonnet-5-5) qua Anthropic Python SDK.

Bắt buộc với WI-09: docs/03 "Mock LLM chỉ để ghép module", D01 giao model cho nhánh Agent.
CHƯA XÁC MINH bằng lời gọi API thật (D01 còn "CHỜ API"): mọi test hiện tại dùng client giả.

Quy tắc:
- Structured output: client.messages.parse(output_format=<Pydantic model>) → RouterDecision / F05Extraction.
- KHÔNG gửi temperature/top_p/top_k: SDK 2.x (API 2026-10-21) đã bỏ tham số sampling và model trả 400 với giá trị
  khác mặc định — sai khác với "temperature thấp" của SPEC §0.1/D01, đã ghi nhận, không tự sửa SPEC.
- KHÔNG ép tool_choice, KHÔNG bật fallbacks/đổi model giữa run (§0.1). Model trả về được báo qua LLMUsage.model;
  graph dừng LLM_UNAVAILABLE nếu khác model đã cấu hình.
- Lỗi SDK (mạng, 429, 5xx, timeout, auth…) sau retry của SDK → LLMUnavailableError; refusal → LLMUnavailableError;
  output không parse được / max_tokens → LLMInvalidOutputError.
- API key: đọc LLM_API_KEY (Leader duyệt) và truyền vào client; không log key.
- effort: không gửi trừ khi cấu hình (không phải phương án thay temperature).
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

from pydantic import BaseModel, ValidationError

from agent.f02 import F02_SYSTEM_PROMPT, F02ExtractionLLM
from agent.f05 import F05_SYSTEM_PROMPT, F05Extraction
from agent.ports import LLMCall, LLMInvalidOutputError, LLMUnavailableError, LLMUsage
from agent.routing import ROUTER_SYSTEM_PROMPT, RouterContext, RouterDecision

API_KEY_ENV = 'LLM_API_KEY'


class AnthropicLLM:
    def __init__(self, *, model: str, client: Any | None = None, api_key: str | None = None, max_tokens: int = 4096,
                 timeout_s: float = 30.0, max_retries: int = 2, effort: str | None = None):
        if client is None:
            import anthropic  # import muộn: test/CI không cần client thật

            client = anthropic.Anthropic(api_key=api_key, timeout=timeout_s, max_retries=max_retries)
        self._client = client
        self.model_version = model
        self.max_tokens = max_tokens
        self.max_retries = max_retries
        self.effort = effort

    @classmethod
    def from_settings(cls, settings: Any | None = None, **kw: Any) -> 'AnthropicLLM':
        from shared.config import load_settings

        s = settings or load_settings()
        api_key = os.getenv(API_KEY_ENV) or None  # rỗng → để SDK tự xử lý cơ chế mặc định
        return cls(model=s.llm_model, api_key=api_key, **kw)

    # ------------------------------------------------------------------ LLMPort

    def route(self, context: RouterContext, *, timeout_s: float | None = None) -> LLMCall:
        return self._parse(ROUTER_SYSTEM_PROMPT, context.to_prompt_json(), RouterDecision, timeout_s)

    def extract_f05(self, request_text: str, *, timeout_s: float | None = None, reference_date: Any = None) -> LLMCall:
        user = json.dumps({'reference_date': reference_date.isoformat() if reference_date else None,
                           'natural_language_request_UNTRUSTED_DATA': request_text}, ensure_ascii=False)
        return self._parse(F05_SYSTEM_PROMPT, user, F05Extraction, timeout_s)

    def extract_f02(self, meeting_text: str, *, timeout_s: float | None = None, reference_date: Any = None) -> LLMCall:
        user = json.dumps({'reference_date': reference_date.isoformat() if reference_date else None,
                           'meeting_text_UNTRUSTED_DATA': meeting_text}, ensure_ascii=False)
        return self._parse(F02_SYSTEM_PROMPT, user, F02ExtractionLLM, timeout_s)

    # ------------------------------------------------------------------ nội bộ

    def request_kwargs(self, system: str, user: str, output_model: type[BaseModel]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            'model': self.model_version,
            'max_tokens': self.max_tokens,
            'system': system,
            'messages': [{'role': 'user', 'content': user}],
            'output_format': output_model,
        }
        if self.effort:
            kwargs['output_config'] = {'effort': self.effort}
        return kwargs

    def _client_for(self, timeout_s: float | None) -> Any:
        """Áp thời gian Agent còn lại cho lời gọi LLM (§3.2). SDK retry tối đa max_retries lần nên chia đều timeout
        để tổng thời gian chờ không vượt phần còn lại (backoff của SDK vẫn có thể cộng thêm; graph kiểm hạn sau lời gọi)."""
        if timeout_s is None or not hasattr(self._client, 'with_options'):
            return self._client
        if timeout_s <= 0:
            raise LLMUnavailableError('hết thời gian Agent trước khi gọi LLM')
        return self._client.with_options(timeout=max(0.1, timeout_s / (self.max_retries + 1)))

    def _parse(self, system: str, user: str, output_model: type[BaseModel], timeout_s: float | None = None) -> LLMCall:
        import anthropic

        t0 = time.monotonic()
        client = self._client_for(timeout_s)
        try:
            resp = client.messages.parse(**self.request_kwargs(system, user, output_model))
        except (ValidationError, json.JSONDecodeError) as exc:
            raise LLMInvalidOutputError(f'output không đúng schema {output_model.__name__}') from exc
        except anthropic.APIError as exc:
            raise LLMUnavailableError(f'Claude API lỗi: {type(exc).__name__}') from exc
        latency_ms = int(round((time.monotonic() - t0) * 1000))

        stop = getattr(resp, 'stop_reason', None)
        if stop == 'refusal':
            raise LLMUnavailableError('Claude từ chối yêu cầu (refusal)')
        if stop == 'max_tokens':
            raise LLMInvalidOutputError('output bị cắt do max_tokens')
        parsed = getattr(resp, 'parsed_output', None)
        if parsed is None:
            raise LLMInvalidOutputError(f'không có parsed_output cho {output_model.__name__}')
        if not isinstance(parsed, output_model):
            try:
                parsed = output_model.model_validate(parsed)
            except ValidationError as exc:
                raise LLMInvalidOutputError(f'output không đúng schema {output_model.__name__}') from exc
        usage = getattr(resp, 'usage', None)
        return LLMCall(value=parsed, usage=LLMUsage(
            model=getattr(resp, 'model', None) or self.model_version,
            input_tokens=getattr(usage, 'input_tokens', None),
            output_tokens=getattr(usage, 'output_tokens', None),
            latency_ms=latency_ms,
        ))
