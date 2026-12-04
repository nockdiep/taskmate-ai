"""Phân loại AN TOÀN lỗi provider (RATE_LIMIT / TIMEOUT / CONNECTION / …) — từ adapter tới ContractError của Agent.
Không nội dung prompt/output, không khóa, không body upstream."""
from __future__ import annotations

import httpx
import pytest

from agent.ports import LLMUnavailableError, llm_failure_category
from tests.test_llm_multi_provider import _ctx, api_error, gemini


@pytest.mark.parametrize('kind,status,expected', [
    ('retryable', 429, 'RATE_LIMIT'), ('timeout', None, 'TIMEOUT'), ('retryable', 408, 'TIMEOUT'),
    ('retryable', None, 'CONNECTION'), ('retryable', 503, 'SERVER'), ('fatal', 401, 'AUTH'), ('fatal', 403, 'AUTH'),
    ('fatal', 400, 'BAD_REQUEST'), ('fatal', 404, 'BAD_REQUEST'), (None, None, 'UNKNOWN')])
def test_category_mapping(kind, status, expected):
    assert llm_failure_category(kind, status) == expected


@pytest.mark.parametrize('errors,category,status,attempts', [
    ([api_error(429), api_error(429)], 'RATE_LIMIT', 429, 2),
    ([httpx.ReadTimeout('slow')], 'TIMEOUT', None, 1),
    ([httpx.ConnectError('down'), httpx.ConnectError('down')], 'CONNECTION', None, 2),
    ([api_error(503), api_error(503)], 'SERVER', 503, 2),
    ([api_error(401)], 'AUTH', 401, 1),
])
def test_gemini_adapter_reports_safe_category(errors, category, status, attempts):
    llm, _ = gemini(errors, max_retries=1)
    with pytest.raises(LLMUnavailableError) as err:
        llm.route(_ctx(), timeout_s=30)
    e = err.value
    assert (e.category, e.http_status, e.attempts) == (category, status, attempts)
    assert e.elapsed_ms is not None and e.elapsed_ms >= 0
    assert 'SECRET' not in str(e.safe_details()) and 'SECRET' not in e.safe_summary()


def test_gemini_agent_time_before_call():
    llm, client = gemini([])
    with pytest.raises(LLMUnavailableError) as err:
        llm.route(_ctx(), timeout_s=0.0)
    assert err.value.category == 'AGENT_TIME' and client.models.calls == []


def test_anthropic_adapter_reports_safe_category():
    from tests.test_agent_units import _ctx as actx, _http_errors, _llm_with
    anthropic, req, httpx2 = _http_errors()
    cases = [(anthropic.RateLimitError('429', response=httpx2.Response(429, request=req), body=None), 'RATE_LIMIT', 429),
             (anthropic.APITimeoutError(request=req), 'TIMEOUT', None),
             (anthropic.APIConnectionError(request=req), 'CONNECTION', None)]
    for exc, category, status in cases:
        llm, _ = _llm_with([exc, exc], max_retries=1)
        with pytest.raises(LLMUnavailableError) as err:
            llm.route(actx(), timeout_s=60.0)
        assert (err.value.category, err.value.http_status) == (category, status), category


def test_agent_stop_carries_category_in_error_details_and_message():
    from tests.agent_doubles import ScriptedLLM
    from tests.test_agent_graph import run_agent
    exc = LLMUnavailableError('Gemini API lỗi: ClientError(429) → ClientError(429) (2 lần thử, 0.8s)',
                              category='RATE_LIMIT', http_status=429, attempts=2, elapsed_ms=800)
    state = run_agent(ScriptedLLM([exc])).state
    err = state.errors[-1]
    assert state.stop_reason.value == 'LLM_UNAVAILABLE' and err.code.value == 'LLM_UNAVAILABLE'
    assert err.details == {'provider_error': 'RATE_LIMIT', 'http_status': 429, 'attempts': 2, 'elapsed_ms': 800}
    assert 'RATE_LIMIT' in err.safe_message and 'HTTP 429' in err.safe_message


def test_legacy_errors_without_category_stay_valid():
    from tests.agent_doubles import ScriptedLLM
    from tests.test_agent_graph import run_agent
    state = run_agent(ScriptedLLM([LLMUnavailableError('503')])).state
    assert state.stop_reason.value == 'LLM_UNAVAILABLE'
    assert state.errors[-1].details['provider_error'] == 'UNKNOWN'
