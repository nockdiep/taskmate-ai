"""Chọn adapter LLMPort cho Agent theo LLM_PROVIDER (.env): anthropic (mặc định, cấu hình cũ) | gemini.

- Một provider cho cả process/run; KHÔNG fallback tự động sang provider khác khi lỗi.
- Không đổi Agent Core: graph chỉ thấy LLMPort.
- Gọi AnthropicLLM.from_settings / GeminiLLM.from_settings qua thuộc tính lớp (test có thể monkeypatch như trước).
"""
from __future__ import annotations

from typing import Any

from shared.config import llm_api_key, llm_api_key_env, llm_provider_from_env, load_settings


def make_agent_llm(settings: Any | None = None, **kw: Any) -> Any:
    """LLMPort thật theo provider đã cấu hình. Provider/model sai → ValueError từ load_settings (báo sớm)."""
    s = settings or load_settings()
    provider = getattr(s, 'llm_provider', 'anthropic')
    if provider == 'gemini':
        from agent.llm_gemini import GeminiLLM
        return GeminiLLM.from_settings(s, **kw)
    if provider != 'anthropic':
        raise ValueError(f'LLM provider không hỗ trợ: {provider}')
    from agent.llm_anthropic import AnthropicLLM
    return AnthropicLLM.from_settings(s, **kw)


def llm_configured(provider: str | None = None) -> bool:
    """Đã có API key cho provider đang cấu hình chưa (không gọi mạng, không log key)."""
    return bool(llm_api_key(provider))


__all__ = ['make_agent_llm', 'llm_configured', 'llm_api_key_env', 'llm_provider_from_env']
