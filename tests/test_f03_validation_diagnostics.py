"""F03 VALIDATION_FAILED — chẩn đoán an toàn theo stage (offline, transport giả; KHÔNG gọi Anthropic thật).

Bối cảnh: Live E2E run 01a20764 trả VALIDATION_FAILED nhưng adapter làm mất lý do. Các test này khóa:
- mỗi điểm reject ghi stage / reason_code / field_path (+ policy_rule_ids với F07);
- metadata response (stop_reason, output_tokens, text_length) để phân biệt output BỊ CẮT với output SAI SCHEMA;
- chính sách KHÔNG đổi: vẫn reject (F03OutputRejectedError / VALIDATION_FAILED), không sửa output, không MockRanker;
- không ghi prompt, response, rationale, thinking, giá trị field do LLM sinh, token hay key.
"""
from __future__ import annotations

import json
import logging

import pytest

from f03.agent_adapter import F03RecommenderAdapter
from f03.llm_client import ClaudeClient
from f03.recommend import F03OutputRejectedError, recommend_assignees
from shared.models import ErrorCode
from tests.test_f03_pr3_fixes import _GOOD, _inp, env  # noqa: F401 — env là fixture dùng lại

KEY = 'sk-test-SECRET-KEY-123'
SECRET_RATIONALE = 'SECRET-RATIONALE-TEXT'
SECRET_THOUGHT = 'PRIVATE-REASONING-DO-NOT-LOG'
THINKING = {'type': 'thinking', 'thinking': SECRET_THOUGHT, 'signature': 'sig-SECRET'}
GOOD = {**_GOOD, 'rationale': SECRET_RATIONALE}


def _client(text, *, stop_reason='end_turn', output_tokens=512, thinking=True):
    content = ([THINKING] if thinking else []) + [{'type': 'text', 'text': text}]

    def transport(url, headers, body, timeout):
        return {'content': content, 'stop_reason': stop_reason, 'usage': {'output_tokens': output_tokens}}
    return ClaudeClient(api_key=KEY, model='claude-sonnet-5-5', transport=transport)


def _reject(env, text, **kw) -> dict:
    """Chạy F03 với output giả; PHẢI bị reject (chính sách giữ nguyên). Trả diagnostic đã kiểm an toàn."""
    with pytest.raises(F03OutputRejectedError) as err:
        recommend_assignees(_inp(), store=env['store'], llm_client=_client(text, **kw), backend='fts')
    diag = err.value.diagnostic
    _no_secret(diag, err.value)
    return diag


def _no_secret(*blobs):
    joined = ' '.join(str(b) for b in blobs)
    for secret in (KEY, SECRET_RATIONALE, SECRET_THOUGHT, 'sig-SECRET', 'untrusted_data', 'MEM-99', 'đăng nhập Google'):
        assert secret not in joined, secret


def _common(diag, *, stage, reason_code, stop_reason='end_turn', output_tokens=512):
    assert (diag['stage'], diag['reason_code']) == (stage, reason_code)
    assert (diag['stop_reason'], diag['output_tokens']) == (stop_reason, output_tokens)
    assert diag['content_types'] == ['thinking', 'text']


# ------------------------------------------------------------------ JSON extraction: bị cắt vs sai định dạng


def test_truncated_output_is_distinguishable_by_stop_reason_and_text_length(env):
    text = json.dumps([GOOD], ensure_ascii=False)[:-12]              # JSON bị cắt giữa chừng
    diag = _reject(env, text, stop_reason='max_tokens', output_tokens=2048)
    assert (diag['stage'], diag['reason_code']) == ('anthropic_response', 'output_truncated')
    assert (diag['stop_reason'], diag['output_tokens']) == ('max_tokens', 2048)
    assert 'text_length' not in diag


def test_structured_output_refusal_is_not_parsed(env):
    client = _client('', stop_reason='refusal', output_tokens=12)
    adapter = F03RecommenderAdapter(store=env['store'], llm_client=client, backend='fts')
    result = adapter.recommend_assignees(_inp(), timeout_s=30)
    assert (result.status, result.error_code, result.data) == ('ERROR', ErrorCode.LLM_UNAVAILABLE, None)
    assert client.last_response_meta == {'stop_reason': 'refusal', 'output_tokens': 12,
                                         'content_types': ['thinking', 'text']}


def test_empty_completed_structured_output_is_rejected(env):
    diag = _reject(env, '', stop_reason='end_turn', output_tokens=8, thinking=False)
    assert (diag['stage'], diag['reason_code']) == ('structured_output', 'empty_output')


def test_structured_output_must_be_exact_json_not_fenced(env):
    diag = _reject(env, '```json\n' + json.dumps([GOOD]) + '\n```', thinking=False)
    assert (diag['stage'], diag['reason_code']) == ('structured_output', 'json_decode_error')


def test_prose_without_json_array(env):
    diag = _reject(env, 'Không có ứng viên phù hợp.')
    _common(diag, stage='structured_output', reason_code='json_decode_error')
    assert diag['text_length'] == len('Không có ứng viên phù hợp.')


def test_invalid_json_reports_decoder_reason_and_position_only(env):
    diag = _reject(env, '[{"member_id": "MEM-01", "fit_level": HIGH}]')
    _common(diag, stage='structured_output', reason_code='json_decode_error')
    assert isinstance(diag['json_error'], str) and isinstance(diag['json_error_pos'], int)


# ------------------------------------------------------------------ số lượng + schema ứng viên


def test_too_many_candidates(env):
    many = [{**GOOD, 'member_id': f'MEM-0{i}'} for i in range(1, 5)]
    diag = _reject(env, json.dumps(many, ensure_ascii=False))
    _common(diag, stage='candidate_count', reason_code='too_many_candidates')
    assert diag['candidate_count'] == 4


def test_fit_level_case_mismatch_is_flagged_but_still_rejected(env):
    diag = _reject(env, json.dumps([{**GOOD, 'fit_level': 'High'}], ensure_ascii=False))
    _common(diag, stage='candidate_schema', reason_code='fit_level_invalid')
    assert diag['field_path'] == 'candidates[0].fit_level' and diag['case_or_space_mismatch'] is True
    other = _reject(env, json.dumps([{**GOOD, 'fit_level': 'EXCELLENT'}], ensure_ascii=False))
    assert other['case_or_space_mismatch'] is False and 'EXCELLENT' not in str(other)


def test_list_field_wrong_type_reports_field_path(env):
    diag = _reject(env, json.dumps([GOOD, {**GOOD, 'member_id': 'MEM-02', 'evidence_work_item_ids': 'MS-1'}],
                                   ensure_ascii=False))
    _common(diag, stage='candidate_schema', reason_code='list_field_not_list')
    assert diag['field_path'] == 'candidates[1].evidence_work_item_ids' and diag['value_type'] == 'str'


def test_member_id_missing(env):
    diag = _reject(env, json.dumps([{**GOOD, 'member_id': ''}], ensure_ascii=False))
    _common(diag, stage='candidate_schema', reason_code='member_id_invalid')
    assert diag['field_path'] == 'candidates[0].member_id'


# ------------------------------------------------------------------ roster / member


def test_member_outside_project_roster_never_logs_the_invented_id(env):
    diag = _reject(env, json.dumps([{**GOOD, 'member_id': 'MEM-99', 'evidence_work_item_ids': []}],
                                   ensure_ascii=False))
    _common(diag, stage='roster_validation', reason_code='member_not_in_project_roster')
    assert diag['field_path'] == 'candidates[0].member_id' and diag['in_evaluated_member_ids'] is False


# ------------------------------------------------------------------ RecommendationCandidate / Recommendation schema


def test_empty_rationale_fails_recommendation_candidate_schema(env):
    diag = _reject(env, json.dumps([{**GOOD, 'rationale': ''}], ensure_ascii=False))
    _common(diag, stage='recommendation_candidate_schema', reason_code='string_too_short')
    assert diag['field_path'] == 'candidates[0].rationale'
    assert diag['schema_errors'][0]['field_path'] == 'candidates[0].rationale'


def test_duplicate_evidence_refs_fail_candidate_schema_with_validator_message(env):
    diag = _reject(env, json.dumps([{**GOOD, 'evidence_work_item_ids': ['MS-1', 'MS-1']}], ensure_ascii=False))
    _common(diag, stage='recommendation_candidate_schema', reason_code='value_error')
    assert 'duplicate evidence_work_item_ids' in diag['schema_errors'][0]['message']


def test_duplicate_candidates_fail_recommendation_schema(env):
    diag = _reject(env, json.dumps([GOOD, GOOD], ensure_ascii=False))
    _common(diag, stage='recommendation_schema', reason_code='value_error')
    assert diag['field_path'].startswith('recommendation')


# ------------------------------------------------------------------ F07 evidence verification


@pytest.mark.parametrize('patch,field,reason', [
    ({'evidence_work_item_ids': ['MS-404']}, 'candidates[0].evidence_work_item_ids[0]', 'not_in_project'),
    ({'skill_evidence_refs': ['SK-404']}, 'candidates[0].skill_evidence_refs[0]', 'not_found'),
])
def test_f07_rejection_reports_policy_rule_field_and_reason(env, patch, field, reason):
    diag = _reject(env, json.dumps([{**GOOD, **patch}], ensure_ascii=False))
    _common(diag, stage='f07_verification', reason_code=reason)
    assert diag['field_path'] == field and diag['policy_rule_ids']
    first = diag['f07_errors'][0]
    assert (first['field'], first['reason'], first['policy_rule_id']) == (field, reason, diag['policy_rule_ids'][0])
    assert first['error_code'] and first['safe_message']


# ------------------------------------------------------------------ adapter: VALIDATION_FAILED được log, không đổi kết quả


def test_adapter_logs_stage_and_keeps_validation_failed_result(env, caplog):
    client = _client(json.dumps([{**GOOD, 'skill_evidence_refs': ['SK-404']}], ensure_ascii=False))
    adapter = F03RecommenderAdapter(store=env['store'], llm_client=client, backend='fts')
    with caplog.at_level(logging.WARNING, logger='f03.agent_adapter'):
        res = adapter.recommend_assignees(_inp(), timeout_s=30)
    assert (res.status, res.error_code, res.data) == ('ERROR', ErrorCode.VALIDATION_FAILED, None)  # không MockRanker
    [record] = [r for r in caplog.records if r.name == 'f03.agent_adapter']
    msg = record.getMessage()
    assert msg.startswith('F03 output rejected:') and 'code=VALIDATION_FAILED' in msg
    for part in ("'stage': 'f07_verification'", "'reason_code': 'not_found'", "'policy_rule_ids':",
                 "'field_path': 'candidates[0].skill_evidence_refs[0]'", "'stop_reason': 'end_turn'",
                 "'output_tokens': 512", "'text_length':"):
        assert part in msg, part
    _no_secret(msg)


def test_valid_output_still_accepted_and_ranker_meta_available(env):
    client = _client(json.dumps([GOOD], ensure_ascii=False))
    rec = recommend_assignees(_inp(), store=env['store'], llm_client=client, backend='fts')
    assert rec.candidates[0].member_id == 'MEM-01'
    assert client.last_response_meta == {'stop_reason': 'end_turn', 'output_tokens': 512,
                                          'content_types': ['thinking', 'text'],
                                          'text_length': len(json.dumps([GOOD], ensure_ascii=False))}
