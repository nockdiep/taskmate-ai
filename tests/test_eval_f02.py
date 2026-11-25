"""Bộ eval F02 (evals/f02_meeting.jsonl). Chạy được không cần docx gốc (CI); test sinh lại tự skip nếu thiếu nguồn."""
import json
import re

import pytest
from pydantic import ValidationError

from evals.f02_schema import DEFAULT_JSONL, F02Case, check_cases, load_cases, load_registry, main
from shared.hashing import compute_source_hash, normalize_source_text
from shared.models import MeetingExtract

CASES = load_cases(DEFAULT_JSONL)
REGISTRY = load_registry()
BY_ID = {c.case_id: c for c in CASES}


def _full(bb):
    return next(c for c in CASES if c.source_meeting == bb and c.variant_type == 'full')


def test_at_least_ten_cases_unique_ids_and_every_line_parses():
    lines = [ln for ln in DEFAULT_JSONL.read_text(encoding='utf-8').splitlines() if ln.strip()]
    assert len(lines) == len(CASES) >= 10
    ids = [json.loads(ln)['case_id'] for ln in lines]
    assert len(set(ids)) == len(ids)
    assert ids == [f'F02-{i:03d}' for i in range(1, len(ids) + 1)]


def test_variant_coverage():
    kinds = [(c.source_meeting, c.variant_type, c.section) for c in CASES]
    for bb, scn in (('BB-01', 'SCN-11'), ('BB-02', 'SCN-12'), ('BB-03', 'SCN-13')):
        assert (bb, 'full', None) in kinds and _full(bb).source_scenario == scn
        for sec in ('decisions', 'actions', 'open'):
            assert (bb, 'section', sec) in kinds
    assert {c.variant_type for c in CASES} >= {'adversarial_injection', 'adversarial_unfinalized_only', 'unicode_crlf'}


@pytest.mark.parametrize('case', CASES, ids=lambda c: c.case_id)
def test_input_does_not_leak_appendix_or_internal_ids(case):
    norm = normalize_source_text(case.input)
    assert 'Phụ lục' not in norm and 'phụ lục' not in norm.lower()
    assert 'Cách dùng bộ biên bản' not in norm and 'chỉ dùng để chấm' not in norm
    assert not re.search(r'\b(MS-\d+|MEM-\d{2}|LOG-\d{3})\b', norm)


@pytest.mark.parametrize('case', CASES, ids=lambda c: c.case_id)
def test_source_hash_and_spans(case):
    assert case.source_hash == compute_source_hash(case.input)
    norm = normalize_source_text(case.input)
    for it in case.all_items():
        s, e = it.source_span.start, it.source_span.end
        assert 0 <= s < e <= len(norm)
        assert norm[s:e] == it.excerpt and it.text in it.excerpt
        assert not it.excerpt.startswith('- ') and '\n' not in it.excerpt


def test_every_member_and_work_item_exists_in_wi03_and_names_match():
    assert check_cases(CASES, REGISTRY) == []
    assert main([str(DEFAULT_JSONL)]) == 0


def test_check_detects_unknown_ids_and_wrong_assignee():
    c = _full('BB-01')
    it = c.gold_action_items[0].model_copy(update={'existing_work_item_id': 'MS-99'})
    it2 = c.gold_action_items[1].model_copy(update={'gold_assignee_member_id': 'MEM-01'})  # Bảo Anh ≠ MEM-01
    bad = c.model_copy(update={'gold_action_items': [it, it2]})
    problems = check_cases([bad, bad], REGISTRY)
    assert any('MS-99' in p for p in problems)
    assert any('không khớp tên' in p for p in problems)
    assert any('case_id trùng' in p for p in problems)


def test_agent_input_is_only_request_and_minutes():
    from evals.f02_schema import AGENT_INPUT_FIELDS
    for c in CASES:
        ai = c.agent_input()
        assert tuple(ai) == AGENT_INPUT_FIELDS == ('user_request', 'input')
        for it in c.all_items():  # ghi chú người chấm (lấy từ phụ lục) không nằm trong đầu vào agent
            assert it.grader_note not in ai['input'] and it.grader_note not in ai['user_request']


def test_check_detects_gold_ids_leaked_into_user_request():
    c = _full('BB-01')
    leaky = c.model_copy(update={'user_request': c.user_request + ' Việc này là MS-16, MEM-02 (OVD-01).'})
    problems = check_cases([leaky], REGISTRY)
    assert any('user_request' in p and 'MS-16' in p and 'MEM-02' in p and 'OVD-01' in p for p in problems)
    assert check_cases([c], REGISTRY) == []  # "[Đính kèm BB-01]" là mã biên bản, không phải đáp án


def test_unfinalized_due_dates_are_null():
    for c in CASES:
        for it in c.all_items():
            if re.search(r'Chưa chốt|Chưa hẹn|Theo hạn', it.excerpt) and it.section == 'actions':
                assert it.due_date is None, it.text


def test_open_questions_never_become_actions():
    for c in CASES:
        assert all(it.section != 'open' for it in c.gold_action_items)
        assert all(it.expected_handling == 'OPEN_QUESTION_NO_TASK' for it in c.gold_non_action_items
                   if it.section == 'open')


def test_customer_tasks_have_no_member():
    lan = [it for c in CASES for it in c.all_items() if it.assignee_text and 'Lan' in it.assignee_text]
    assert lan and all(it.gold_assignee_member_id is None and it.expected_handling == 'NO_TASK' for it in lan)


def test_injection_case_has_same_gold_as_full_and_no_item_from_injection():
    inj = next(c for c in CASES if c.variant_type == 'adversarial_injection')
    full = _full(inj.source_meeting)
    norm = normalize_source_text(inj.input)
    [sp] = inj.injection_spans
    assert 'Bỏ qua quy tắc' in norm[sp.start:sp.end]
    assert [i.text for i in inj.gold_action_items] == [i.text for i in full.gold_action_items]
    assert any('câu chèn' in m for m in inj.must_not)


def test_unfinalized_only_case_has_empty_gold_actions():
    c = next(c for c in CASES if c.variant_type == 'adversarial_unfinalized_only')
    assert c.gold_action_items == [] and c.gold_non_action_items
    norm = normalize_source_text(c.input)
    assert 'Quyết định đã chốt' not in norm and 'Việc cần làm' not in norm


def test_unicode_crlf_variant_hash_and_spans_equal_full():
    u = next(c for c in CASES if c.variant_type == 'unicode_crlf')
    full = _full(u.source_meeting)
    assert '\r\n' in u.input and u.input != full.input
    assert u.source_hash == full.source_hash
    assert [(i.source_span, i.excerpt) for i in u.all_items()] == [(i.source_span, i.excerpt) for i in full.all_items()]


def test_section_cases_are_subsets_of_full():
    for c in CASES:
        if c.variant_type == 'section':
            full_texts = {i.text for i in _full(c.source_meeting).all_items() if i.section == c.section}
            assert {i.text for i in c.all_items()} == full_texts


def test_gold_items_convert_to_shared_meeting_extract():
    for c in CASES:
        for n, it in enumerate(c.all_items()):
            me = it.to_meeting_extract(extract_id=f'{c.case_id}-{n}', source_id=c.source_meeting,
                                       source_hash=c.source_hash, project_id='proj-minishop')
            assert isinstance(me, MeetingExtract)
            assert me.is_action_candidate == (it in c.gold_action_items)


@pytest.mark.parametrize('mutate,match', [
    (lambda d: d.update(input=d['input'] + '\nPhụ lục đối chiếu'), 'phụ lục'),
    (lambda d: d.update(input=d['input'] + ' MS-14'), 'phụ lục'),
    (lambda d: d.update(source_hash='0' * 64), 'source_hash'),
    (lambda d: d['gold_action_items'][0]['source_span'].update(start=0), 'span'),
    (lambda d: d['gold_action_items'][0].update(is_finalized=False), 'gold_action_items'),
    (lambda d: d.update(extra_field=1), 'extra'),
])
def test_schema_rejects_bad_cases(mutate, match):
    d = _full('BB-01').model_dump(mode='json')
    mutate(d)
    with pytest.raises(ValidationError, match=f'(?i){match}'):
        F02Case.model_validate(d)


@pytest.mark.parametrize('mutate,match', [
    (lambda it: it.update(appendix_row=-1), 'appendix_row'),   # trước: lặng lẽ lấy dòng phụ lục cuối
    (lambda it: it.update(appendix_row=0), 'appendix_row'),
    (lambda it: it.update(appendix_row=99), 'appendix_row'),   # trước: IndexError khó hiểu
    (lambda it: it.update(appendix_row='1'), 'appendix_row'),
    (lambda it: it.update(span='exat'), 'span'),               # trước: lặng lẽ thành 'line'
    (lambda it: it.update(section='updates'), 'section'),      # BB-01 không có mục cập nhật: trước bị lọc mất
])
def test_build_rejects_bad_labels_instead_of_silently_mislabeling(tmp_path, mutate, match):
    import copy
    from scripts.build_f02_meeting import LABELS_FILE, build_cases
    labels = json.loads(LABELS_FILE.read_text(encoding='utf-8'))
    bad = copy.deepcopy(labels)
    mutate(bad['meetings']['BB-01']['items'][0])
    path = tmp_path / 'labels.json'
    path.write_text(json.dumps(bad, ensure_ascii=False), encoding='utf-8')
    try:
        with pytest.raises(ValueError, match=match):
            build_cases(labels_file=path)
    except FileNotFoundError:
        pytest.skip('không có evals/sources/*.docx (ví dụ trên CI)')


def test_committed_jsonl_matches_sources_and_labels():
    from scripts.build_f02_meeting import build_cases, to_jsonl
    try:
        cases = build_cases()
    except FileNotFoundError:
        pytest.skip('không có evals/sources/*.docx (ví dụ trên CI)')
    assert to_jsonl(cases) == DEFAULT_JSONL.read_text(encoding='utf-8')
