"""F03 ClaudeClient — parse Messages API response theo content block `type == "text"` (offline, transport giả;
KHÔNG gọi Anthropic thật).

Lỗi đã tái hiện: code cũ đọc cứng `content[0]["text"]` → response hợp lệ có block `thinking` đứng trước `text` (adaptive
thinking của claude-sonnet-5-5 khi không gửi `thinking`) bị coi là LLMError → F03 ERROR LLM_UNAVAILABLE.
Chẩn đoán an toàn: chỉ loại lỗi / HTTP status / loại block / stop_reason — không prompt, response text, token, key.
"""
from __future__ import annotations

import io
import json
import logging
import socket
import urllib.error

import pytest

from f03 import llm_client
from f03.agent_adapter import F03RecommenderAdapter
from f03.llm_client import ClaudeClient, LLMError, LLMOutputError, LLMTimeoutError, response_text
from f03.recommend import F03RankerUnavailableError, recommend_assignees
from shared.models import ErrorCode
from tests.test_f03_llm_request import GOOD, _request
from tests.test_f03_pr3_fixes import _GOOD, _inp, env  # noqa: F401 — env là fixture dùng lại

KEY = 'sk-test-SECRET-KEY-123'
SECRET_THOUGHT = 'PRIVATE-REASONING-DO-NOT-LOG'
THINKING = {'type': 'thinking', 'thinking': SECRET_THOUGHT, 'signature': 'sig-SECRET'}


def _client(content, **extra):
    def transport(url, headers, body, timeout):
        return {'content': content, 'stop_reason': 'end_turn', **extra}
    return ClaudeClient(api_key=KEY, model='claude-sonnet-5-5', transport=transport)


def _text(value):
    return {'type': 'text', 'text': value}


def _no_secret(*blobs):
    joined = ' '.join(str(b) for b in blobs)
    for secret in (KEY, SECRET_THOUGHT, 'sig-SECRET', 'untrusted_data', 'Kiểm thử Cycle'):
        assert secret not in joined


# ------------------------------------------------------------------ parse thành công


def test_text_only_response_is_parsed():
    ranked = _client([_text(json.dumps(GOOD, ensure_ascii=False))]).rank(_request())
    assert [c.member_id for c in ranked] == ['m-1']


def test_thinking_before_text_is_parsed_regression():
    """Trước khi sửa: LLMError('Response Anthropic thieu content text') → F03 LLM_UNAVAILABLE."""
    ranked = _client([THINKING, _text(json.dumps(GOOD, ensure_ascii=False))], stop_reason='end_turn').rank(_request())
    assert [c.member_id for c in ranked] == ['m-1']


def test_redacted_and_empty_thinking_blocks_are_skipped():
    content = [{'type': 'redacted_thinking', 'data': 'x'}, {'type': 'thinking', 'thinking': '', 'signature': 's'},
               _text(json.dumps(GOOD))]
    assert [c.member_id for c in _client(content).rank(_request())] == ['m-1']


def test_multiple_text_blocks_are_joined_in_order():
    raw = json.dumps(GOOD, ensure_ascii=False)
    half = len(raw) // 2
    # JSON bị tách qua hai text block (có thinking xen giữa) → ghép đúng thứ tự, không chèn ký tự.
    ranked = _client([_text(raw[:half]), THINKING, _text(raw[half:])]).rank(_request())
    assert [c.member_id for c in ranked] == ['m-1']
    # Lời dẫn + JSON ở block riêng: cơ chế tìm JSON array cũ vẫn áp dụng.
    assert response_text({'content': [_text('Kết quả:\n'), _text(raw)]}) == 'Kết quả:\n' + raw


def test_json_and_schema_validation_unchanged_on_text_blocks():
    with pytest.raises(LLMOutputError):                                   # không phải JSON array
        _client([THINKING, _text('không có JSON')]).rank(_request())
    with pytest.raises(LLMOutputError):                                   # quá 3 ứng viên → vẫn reject
        _client([THINKING, _text(json.dumps([{**GOOD[0], 'member_id': f'm-{i}'} for i in range(5)]))]).rank(_request())
    with pytest.raises(LLMOutputError):                                   # text rỗng → như trước
        _client([_text('')]).rank(_request())


# ------------------------------------------------------------------ không có text → vẫn lỗi


@pytest.mark.parametrize('content,types', [
    ([THINKING], ['thinking']),
    ([{'type': 'redacted_thinking', 'data': 'x'}], ['redacted_thinking']),
    ([{'type': 'tool_use', 'id': 't', 'name': 'x', 'input': {}}], ['tool_use']),
    ([], []),
    ([{'type': 'text', 'text': 123}], ['text']),                          # text không phải chuỗi
    (['not-a-block'], ['str']),
])
def test_response_without_text_block_still_fails_with_safe_diagnostic(content, types):
    with pytest.raises(LLMError) as err:
        _client(content, stop_reason='end_turn').rank(_request())
    assert not isinstance(err.value, LLMOutputError)                      # vẫn là lỗi LLM (→ LLM_UNAVAILABLE)
    assert err.value.diagnostic == {'stage': 'anthropic_response', 'reason_code': 'no_text_block',
                                    'content_types': types, 'stop_reason': 'end_turn'}
    _no_secret(err.value, err.value.diagnostic)


@pytest.mark.parametrize('data', [{}, {'content': None}, {'content': 'abc'}, [], None])
def test_response_without_content_list_fails(data):
    with pytest.raises(LLMError) as err:
        response_text(data)
    assert (err.value.diagnostic['stage'], err.value.diagnostic['reason_code']) == ('anthropic_response', 'no_content')


def test_untrusted_stop_reason_is_not_copied_when_long():
    with pytest.raises(LLMError) as err:
        response_text({'content': [THINKING], 'stop_reason': 'x' * 200})
    assert 'stop_reason' not in err.value.diagnostic


# ------------------------------------------------------------------ HTTP / network (transport mặc định)


def test_http_error_keeps_message_and_adds_status_without_body(monkeypatch):
    body = b'{"error":"SECRET_BODY","prompt":"private prompt"}'

    def fail(*a, **k):
        raise urllib.error.HTTPError('https://api.anthropic.com/v1/messages', 529, 'Overloaded', {}, io.BytesIO(body))
    monkeypatch.setattr(llm_client.urllib.request, 'urlopen', fail)
    with pytest.raises(LLMError) as err:
        llm_client._default_transport('https://example.invalid', {'x-api-key': KEY}, b'{}', 1)
    assert str(err.value) == 'Anthropic API HTTP 529'                     # message cũ giữ nguyên
    assert err.value.diagnostic == {'stage': 'anthropic_request', 'reason_code': 'http_status', 'http_status': 529}
    _no_secret(err.value, err.value.diagnostic)
    assert 'SECRET_BODY' not in str(err.value.diagnostic)


@pytest.mark.parametrize('reason,expected', [(socket.timeout('connect timed out to secret-host'), 'TimeoutError'),
                                             (OSError('proxy://user:pass@host'), 'OSError'),
                                             ('plain reason with http://user:pw@proxy', 'str')])
def test_network_error_reports_reason_type_only(monkeypatch, reason, expected):
    def fail(*a, **k):
        raise urllib.error.URLError(reason)
    monkeypatch.setattr(llm_client.urllib.request, 'urlopen', fail)
    with pytest.raises(LLMError) as err:
        llm_client._default_transport('https://example.invalid', {}, b'{}', 1)
    assert str(err.value) == 'Anthropic API network error (URLError)'
    assert err.value.diagnostic == {'stage': 'anthropic_request', 'reason_code': 'network_error',
                                    'reason_type': expected}
    assert 'secret-host' not in str(err.value.diagnostic) and 'pass' not in str(err.value.diagnostic)


def test_read_timeout_stays_llm_timeout(monkeypatch):
    def fail(*a, **k):
        raise TimeoutError('read timed out')
    monkeypatch.setattr(llm_client.urllib.request, 'urlopen', fail)
    with pytest.raises(LLMTimeoutError) as err:
        llm_client._default_transport('https://example.invalid', {}, b'{}', 1)
    assert err.value.diagnostic == {'stage': 'anthropic_request', 'reason_code': 'timeout'}


# ------------------------------------------------------------------ end-to-end F03 (ranking/verify giữ nguyên)


def test_f03_recommendation_succeeds_when_thinking_precedes_text(env):
    client = _client([THINKING, _text(json.dumps([_GOOD], ensure_ascii=False))])
    rec = recommend_assignees(_inp(), store=env['store'], llm_client=client, backend='fts')
    assert rec.candidates[0].member_id == 'MEM-01' and rec.candidates[0].evidence_work_item_ids == ['MS-1']
    assert rec.model_version == 'claude-sonnet-5-5'


def test_f03_no_text_block_is_llm_unavailable_with_safe_diagnostic(env):
    with pytest.raises(F03RankerUnavailableError) as err:
        recommend_assignees(_inp(), store=env['store'], llm_client=_client([THINKING], stop_reason='end_turn'),
                            backend='fts')
    assert err.value.code == 'LLM_UNAVAILABLE'
    expected = {
    'error_type': 'LLMError',
    'stage': 'anthropic_response',
    'reason_code': 'no_text_block',
    'content_types': ['thinking'],
    'stop_reason': 'end_turn'
}

    for key, value in expected.items():
        assert err.value.diagnostic[key] == value

    assert err.value.diagnostic['llm_calls'] == 1
    _no_secret(err.value, err.value.diagnostic)


def test_f03_adapter_logs_safe_diagnostic_and_returns_llm_unavailable(env, caplog):
    def transport(url, headers, body, timeout):
        raise LLMError('Anthropic API HTTP 529', diagnostic={'stage': 'anthropic_request',
                                                             'reason_code': 'http_status', 'http_status': 529})
    client = ClaudeClient(api_key=KEY, model='claude-sonnet-5-5', transport=transport)
    adapter = F03RecommenderAdapter(store=env['store'], llm_client=client, backend='fts')
    with caplog.at_level(logging.WARNING, logger='f03.agent_adapter'):
        res = adapter.recommend_assignees(_inp(), timeout_s=30)
    assert (res.status, res.error_code, res.provenance, res.data) == ('ERROR', ErrorCode.LLM_UNAVAILABLE,
                                                                      'f03.ranker', None)
    [record] = [r for r in caplog.records if r.name == 'f03.agent_adapter']
    msg = record.getMessage()
    assert "'http_status': 529" in msg and "'error_type': 'LLMError'" in msg and 'code=LLM_UNAVAILABLE' in msg
    _no_secret(msg)
