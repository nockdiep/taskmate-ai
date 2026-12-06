from __future__ import annotations

from agent.f05 import F05Extraction
from agent.ports import WorkItemTemplateCandidate
from agent.template_matching import find_template_match


def _candidate(template_id, name, *, keywords=()):
    return WorkItemTemplateCandidate(
        template_id=template_id,
        name=name,
        description='Mô tả mẫu.',
        acceptance_criteria=('Tiêu chí mẫu.',),
        keywords=tuple(keywords),
        version=1,
    )


def test_match_ignores_vietnamese_diacritics_and_returns_named_template():
    extraction = F05Extraction(title='kiem thu API dang nhap')
    candidate = _candidate('template-1', 'Kiểm thử API đăng nhập')

    match = find_template_match(extraction, [candidate])

    assert match is not None
    assert match.template.template_id == 'template-1'


def test_close_duplicate_templates_are_rejected_as_ambiguous():
    extraction = F05Extraction(title='Kiểm thử API đăng nhập')
    candidates = [
        _candidate('template-a', 'Kiểm thử API đăng nhập'),
        _candidate('template-b', 'Kiểm thử API đăng nhập'),
    ]

    assert find_template_match(extraction, candidates) is None


def test_weak_keyword_overlap_does_not_select_template():
    extraction = F05Extraction(title='Tạo báo cáo doanh thu theo tháng')
    candidate = _candidate('template-1', 'Kiểm thử API đăng nhập', keywords=('đăng nhập', 'API'))

    assert find_template_match(extraction, [candidate]) is None


def test_template_without_any_needed_field_is_not_selected():
    extraction = F05Extraction(
        title='Kiểm thử API đăng nhập',
        description='Người dùng đã cung cấp mô tả.',
        acceptance_criteria=['Người dùng đã cung cấp tiêu chí.'],
    )

    assert find_template_match(extraction, [_candidate('template-1', 'Kiểm thử API đăng nhập')]) is None
