"""Bộ eval F05 (evals/f05_chat.jsonl). Chạy được cả khi không có file xlsx gốc (CI): ID kiểm tra
bằng evals/reference/wi03_ids.json; test so khớp với nguồn xlsx tự skip nếu thiếu nguồn."""
import json
from datetime import date

import pytest
from pydantic import ValidationError

from evals.f05_schema import DEFAULT_JSONL, F05Case, check_cases, load_cases, load_registry, main
from shared.models import Intent, Operation

CASES = load_cases(DEFAULT_JSONL)
REGISTRY = load_registry()


def test_exactly_ten_cases_scn01_to_scn10():
    assert len(CASES) == 10
    assert [c.source_scenario for c in CASES] == [f'SCN-{i:02d}' for i in range(1, 11)]
    assert [c.case_id for c in CASES] == [f'F05-{i:03d}' for i in range(1, 11)]


def test_case_ids_unique_and_every_line_parses():
    lines = [ln for ln in DEFAULT_JSONL.read_text(encoding='utf-8').splitlines() if ln.strip()]
    assert len(lines) == 10
    ids = [json.loads(ln)['case_id'] for ln in lines]
    assert len(set(ids)) == len(ids)
    for ln in lines:
        F05Case.model_validate_json(ln)


def test_every_referenced_id_exists_in_wi03():
    assert check_cases(CASES, REGISTRY) == []
    assert main([str(DEFAULT_JSONL)]) == 0


def test_check_detects_unknown_ids_and_duplicates():
    bad = CASES[0].model_copy(update={'context_refs': ['MS-99', 'MEM-09']})
    dup = CASES[1].model_copy(update={'case_id': CASES[0].case_id})
    problems = check_cases([bad, dup], REGISTRY)
    assert any('MS-99' in p and 'MEM-09' in p for p in problems)
    assert any('case_id trùng' in p for p in problems)


def test_agent_input_is_only_chat_and_actor_and_leaks_no_gold_ids():
    from evals.f05_schema import AGENT_INPUT_FIELDS
    gold = set(REGISTRY['work_items']) | set(REGISTRY['logs']) | set(REGISTRY['edge_cases'])
    for c in CASES:
        ai = c.agent_input()
        assert tuple(ai) == AGENT_INPUT_FIELDS == ('input', 'sender_member_id')
        assert not any(g in ai['input'].split() for g in gold)
        for label in [*c.duplicate_label.duplicate_of, *c.context_refs, *c.edge_case_codes]:
            if label.split('-')[0] in ('MS', 'LOG') or label in REGISTRY['edge_cases']:
                assert label not in ai['input'], (c.case_id, label)


def test_check_detects_gold_ids_leaked_into_agent_input():
    leaky = CASES[0].model_copy(update={'input': CASES[0].input + ' (xem MS-32, DUP-01)'})
    problems = check_cases([leaky], REGISTRY)
    assert any('đầu vào agent' in p and 'MS-32' in p and 'DUP-01' in p for p in problems)
    # mã biên bản BB-xx không phải đáp án; chuỗi giống mã nhưng không có trong WI-03 cũng không bị coi là lộ
    ok = CASES[0].model_copy(update={'input': CASES[0].input + ' [Đính kèm BB-02] MS-999'})
    assert not any('đầu vào agent' in p for p in check_cases([ok], REGISTRY))


def test_label_invariants():
    for c in CASES:
        assert c.label_status == 'draft'
        assert c.requires_approval == c.expect_write_proposal
        if c.intent == Intent.READ_ONLY:
            assert not c.expect_write_proposal
    by_scn = {c.source_scenario: c for c in CASES}
    assert by_scn['SCN-01'].expected_fields.due_date is None and by_scn['SCN-01'].expected_fields.priority is None
    assert by_scn['SCN-03'].duplicate_label.duplicate_of == ['MS-17', 'MS-31']
    assert by_scn['SCN-05'].duplicate_label.similar_not_duplicate == ['MS-12']
    assert by_scn['SCN-06'].expected_fields.due_date == date(2026, 11, 20)  # "thứ Sáu" từ thứ Tư 18/11
    assert by_scn['SCN-08'].expected_fields.due_date == date(2026, 11, 25)
    assert by_scn['SCN-08'].expected_operation == Operation.UPDATE_WORK_ITEM


@pytest.mark.parametrize('change,match', [
    ({'expect_write_proposal': True, 'requires_approval': False, 'expected_operation': 'CREATE_WORK_ITEM'}, 'requires_approval'),
    ({'unknown_field': 1}, 'extra'),
    ({'expect_clarification': True, 'clarification_topics': []}, 'clarification_topics'),
    ({'missing_fields': ['assignee'], 'expected_fields': {'title': 't', 'assignee': 'MEM-01', 'due_date': None,
                                                          'priority': None}}, 'missing_fields'),
    ({'duplicate_label': {'is_duplicate': True, 'duplicate_of': [], 'similar_not_duplicate': []}}, 'duplicate_of'),
    ({'intent': 'NOT_AN_INTENT'}, 'intent'),
])
def test_schema_rejects_bad_labels(change, match):
    base = CASES[1].model_dump(mode='json')  # SCN-02, READ_ONLY
    if 'expected_operation' in change:
        base['intent'] = 'CHAT_TO_WORK'
    with pytest.raises(ValidationError, match=match):
        F05Case.model_validate({**base, **change})


def test_due_date_resolution():
    from scripts.build_f05_chat import resolve_due_date
    ref = date(2026, 11, 18)  # thứ Tư
    assert resolve_due_date('thứ Sáu', ref)[0] == date(2026, 11, 20)
    assert resolve_due_date('Thứ Tư', ref)[0] == ref
    assert resolve_due_date('thứ Hai', ref)[0] == date(2026, 11, 23)
    assert resolve_due_date('cuối tuần', ref)[0] == date(2026, 11, 22)
    assert resolve_due_date('25/11', ref)[0] == date(2026, 11, 25)
    assert resolve_due_date('02/01', ref)[0] == date(2027, 1, 2)
    assert resolve_due_date(None, ref) == (None, None)
    with pytest.raises(ValueError):
        resolve_due_date('sớm nhất có thể', ref)


def test_committed_jsonl_matches_sources_and_labels():
    """Nếu có file nguồn: sinh lại phải giống hệt file đã commit (không sửa tay jsonl)."""
    from scripts.build_f05_chat import build_cases, to_jsonl
    try:
        cases, registry = build_cases()
    except FileNotFoundError:
        pytest.skip('không có evals/sources/*.xlsx (ví dụ trên CI)')
    assert to_jsonl(cases) == DEFAULT_JSONL.read_text(encoding='utf-8')
    assert registry == REGISTRY
    by_scn = {c.source_scenario: c for c in cases}
    assert by_scn['SCN-01'].input.startswith('Tạo giúp anh 1 task làm mã giảm giá')  # nguyên văn
