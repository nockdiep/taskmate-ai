"""F03 ClaudeClient — payload request theo model (offline, transport giả; KHÔNG gọi Anthropic thật).

Căn cứ: tài liệu Claude API (model migration — Claude Sonnet 5, áp dụng cho Claude Sonnet 5.5): "Setting
`temperature`, `top_p`, or `top_k` to a non-default value returns a 400; omitting the parameter is accepted".
F03 gửi temperature 0.1 (khác mặc định 1) → claude-sonnet-5-5 phải KHÔNG nhận tham số này.
"""
from __future__ import annotations

import json

import pytest

from f03.llm_client import (
    ANTHROPIC_VERSION,
    CLAUDE_MAX_TOKENS,
    CLAUDE_SYSTEM_PROMPT,
    CLAUDE_TEMPERATURE,
    ClaudeClient,
    LLMOutputError,
    MemberBundle,
    RankingRequest,
    sends_temperature,
)

GOOD = [{'member_id': 'm-1', 'fit_level': 'MEDIUM', 'rationale': 'Từng làm việc tương tự.',
         'skill_evidence_refs': [], 'evidence_work_item_ids': [], 'related_experience': [], 'gaps': [],
         'limitations': []}]


def _request():
    return RankingRequest(requirements=['Nhiệm vụ: Kiểm thử Cycle'], draft_title='Kiểm thử Cycle',
                          draft_description=None, required_skills=[], priority=None, due_date=None,
                          members=[MemberBundle(member_id='m-1', display_name='member_1', role='member')])


def _capture(model):
    seen = {}

    def transport(url, headers, body, timeout):
        seen.update(url=url, headers=headers, payload=json.loads(body.decode('utf-8')))
        return {'content': [{'type': 'text', 'text': json.dumps(GOOD, ensure_ascii=False)}],
                'stop_reason': 'end_turn'}
    ranked = ClaudeClient(api_key='sk-test-fake', model=model, transport=transport).rank(_request())
    return seen, ranked


def test_sonnet_5_5_payload_has_no_sampling_params_and_keeps_everything_else():
    seen, ranked = _capture('claude-sonnet-5-5')
    p = seen['payload']
    assert not ({'temperature', 'top_p', 'top_k'} & p.keys())                 # tránh HTTP 400
    assert set(p) == {'model', 'max_tokens', 'system', 'messages', 'output_config'}
    assert (p['model'], p['max_tokens']) == ('claude-sonnet-5-5', CLAUDE_MAX_TOKENS)
    # System prompt tĩnh được đánh dấu cache (nội dung không đổi); effort F03 mặc định medium (cấu hình được).
    assert p['system'] == [{'type': 'text', 'text': CLAUDE_SYSTEM_PROMPT, 'cache_control': {'type': 'ephemeral'}}]
    assert p['output_config']['effort'] == 'medium'
    assert p['messages'][0]['role'] == 'user' and 'untrusted_data' in p['messages'][0]['content']   # prompt giữ nguyên
    fmt = p['output_config']['format']
    assert fmt['type'] == 'json_schema' and fmt['schema']['type'] == 'array'
    assert fmt['schema']['items']['additionalProperties'] is False
    assert set(fmt['schema']['items']['required']) == set(GOOD[0])
    assert seen['headers']['anthropic-version'] == ANTHROPIC_VERSION
    assert [c.member_id for c in ranked] == ['m-1']                           # parse kết quả không đổi


@pytest.mark.parametrize('model', ['claude-sonnet-5-5', 'claude-sonnet-5', 'claude-haiku-5-5', 'claude-opus-4-7',
                                   'claude-opus-4-8', 'claude-opus-5', 'claude-opus-5-5', 'claude-fable-5-2',
                                   'anthropic.claude-sonnet-5-5', 'CLAUDE-SONNET-5-5'])
def test_models_rejecting_non_default_sampling_get_no_temperature(model):
    assert sends_temperature(model) is False
    assert 'temperature' not in _capture(model)[0]['payload']


@pytest.mark.parametrize('model', ['claude-sonnet-4-6', 'claude-opus-4-6', 'claude-haiku-4-5', 'claude-sonnet-4-5'])
def test_other_models_keep_low_temperature_unchanged(model):
    assert sends_temperature(model) is True
    assert _capture(model)[0]['payload']['temperature'] == CLAUDE_TEMPERATURE == 0.1


def test_ranker_rejects_overlong_response():
    many = [{**GOOD[0], 'member_id': f'm-{i}'} for i in range(5)]

    def transport(url, headers, body, timeout):
        return {'content': [{'type': 'text', 'text': json.dumps(many)}], 'stop_reason': 'end_turn'}
    with pytest.raises(LLMOutputError):
        ClaudeClient(api_key='sk-test-fake', model='claude-sonnet-5-5', transport=transport).rank(_request())


def test_f03_effort_and_cache_are_configurable(monkeypatch):
    monkeypatch.setenv('F03_LLM_EFFORT', 'default')
    monkeypatch.setenv('LLM_PROMPT_CACHE', '0')
    p = _capture('claude-sonnet-5-5')[0]['payload']
    assert 'effort' not in p['output_config'] and p['system'] == CLAUDE_SYSTEM_PROMPT
    monkeypatch.setenv('F03_LLM_EFFORT', 'turbo')
    with pytest.raises(ValueError):
        _capture('claude-sonnet-5-5')
