"""F05 extraction — test độc lập, không cần graph (SPEC v7.2 §4.3). LLM là test double."""
from __future__ import annotations

import unicodedata
from datetime import date

import pytest

from agent.f05 import F05Extraction, build_f05_result, extract_chat_request, sanitize_extraction, to_work_item_draft
from agent.ports import LLMInvalidOutputError, LLMUnavailableError
from shared.models import Clarification, DuplicateCandidate, Priority
from tests.agent_doubles import ScriptedLLM

REQ = 'Tạo task "API đăng nhập JWT" trong project TaskMate Web, giao cho Linh, ưu tiên cao, hạn 30/11/2026, gắn Sprint 12.'


def _ev(field, quote):
    return {'field': field, 'quote': quote}


def test_full_extraction_kept_when_every_field_has_verbatim_evidence():
    raw = F05Extraction(title='API đăng nhập JWT', priority=Priority.HIGH, due_date=date(2026, 11, 30),
                        project_text='TaskMate Web', assignee_text='Linh', cycle_text='Sprint 12',
                        field_evidence=[_ev('priority', 'ưu tiên cao'), _ev('due_date', 'hạn 30/11/2026')])
    ex = sanitize_extraction(raw, REQ)
    assert (ex.priority, ex.due_date, ex.assignee_text, ex.cycle_text) == (Priority.HIGH, date(2026, 11, 30), 'Linh', 'Sprint 12')
    assert ex.dropped_fields == [] and ex.missing_fields == []


def test_explicit_english_title_and_technical_constraint_survive_mapping():
    title = 'Rotate CDN signing keys'
    constraint = 'Keep existing signed URLs valid during rollout.'
    deadline = 'due 02/12/2026'
    request = f'Create a work item titled "{title}", assigned to Linh, {deadline}. {constraint}'
    raw = F05Extraction(title=title, description=constraint, assignee_text='Linh',
                        due_date=date(2026, 12, 2), field_evidence=[_ev('due_date', deadline)])
    extraction = sanitize_extraction(raw, request)
    draft = to_work_item_draft(extraction)
    assert (draft.title, draft.description, draft.due_date) == (title, constraint, date(2026, 12, 2))
    assert draft.acceptance_criteria is None and extraction.assignee_text == 'Linh'


def test_priority_without_evidence_is_dropped_not_inferred():
    req = 'Gấp lắm!!! Làm giúp mình trang báo cáo doanh thu.'
    raw = F05Extraction(title='Trang báo cáo doanh thu', priority=Priority.URGENT)  # suy diễn từ giọng điệu
    ex = sanitize_extraction(raw, req)
    assert ex.priority is None and 'priority' in ex.dropped_fields


def test_priority_with_fabricated_quote_is_dropped():
    raw = F05Extraction(title='X', priority=Priority.HIGH, field_evidence=[_ev('priority', 'ưu tiên khẩn cấp')])
    ex = sanitize_extraction(raw, 'Tạo task X')
    assert ex.priority is None and ex.field_evidence == []


@pytest.mark.parametrize('req,quote', [
    ('Tạo task X, xong trước tuần sau nhé', 'tuần sau'),          # ngày tương đối → không suy diễn deadline
    ('Tạo task X hạn 29/11', '29/11'),                              # ngày không khớp due_date LLM đưa ra
    ('Tạo task X hạn 30/11/2025', '30/11/2025'),                    # năm không khớp
])
def test_due_date_without_matching_explicit_date_is_dropped(req, quote):
    raw = F05Extraction(title='X', due_date=date(2026, 11, 30), field_evidence=[_ev('due_date', quote)])
    ex = sanitize_extraction(raw, req)
    assert ex.due_date is None and 'due_date' in ex.dropped_fields and ex.ambiguities


def test_due_date_day_month_without_year_is_accepted():
    raw = F05Extraction(title='X', due_date=date(2026, 11, 30), field_evidence=[_ev('due_date', 'hạn 30/11')])
    assert sanitize_extraction(raw, 'Tạo task X hạn 30/11', reference_date=date(2026, 11, 20)).due_date == date(2026, 11, 30)


def test_cycle_assignee_project_not_mentioned_are_dropped():
    raw = F05Extraction(title='X', cycle_text='Sprint 13', assignee_text='Minh', project_text='Mobile', label_texts=['backend', 'ui'])
    ex = sanitize_extraction(raw, 'Tạo task X cho backend')
    assert ex.cycle_text is None and ex.assignee_text is None and ex.project_text is None
    assert ex.label_texts == ['backend']
    assert {'cycle_text', 'assignee_text', 'project_text', 'label_texts'} <= set(ex.dropped_fields)


def test_missing_title_reported_and_draft_refused():
    ex = sanitize_extraction(F05Extraction(title='  '), 'ừ')
    assert ex.title is None and 'title' in ex.missing_fields
    with pytest.raises(ValueError):
        to_work_item_draft(ex)


def test_nfc_and_nfd_requests_give_same_result():
    nfd = unicodedata.normalize('NFD', REQ)
    raw = F05Extraction(title='API đăng nhập JWT', assignee_text='Linh', priority=Priority.HIGH,
                        field_evidence=[_ev('priority', 'ưu tiên cao')])
    assert sanitize_extraction(raw, REQ) == sanitize_extraction(raw, nfd)


# ============================================================================ B1: căn cứ phải CHỨNG MINH giá trị


REF = date(2026, 11, 20)  # ngày nghiệp vụ Asia/Ho_Chi_Minh


@pytest.mark.parametrize('req,quote,value', [
    ('Tạo task X, ưu tiên thấp', 'ưu tiên thấp', Priority.HIGH),              # quote nói thấp, giá trị là cao
    ('Tạo task X có ưu tiên', 'có ưu tiên', Priority.HIGH),                   # quote không nêu mức
    ('Tạo task X, không gấp, không cần ưu tiên cao', 'không cần ưu tiên cao', Priority.HIGH),  # phủ định
    ('Tạo task X, ưu tiên cao hay thấp chưa biết', 'ưu tiên cao hay thấp', Priority.HIGH),     # mâu thuẫn
    ('Gấp lắm, tạo task X', 'Gấp lắm', Priority.URGENT),                      # giọng điệu, không phải mức ưu tiên
    ('Tạo task X cho hệ thống tải cao', 'tải cao', Priority.HIGH),            # "cao" không nói về ưu tiên
])
def test_B1_priority_quote_must_support_the_value(req, quote, value):
    raw = F05Extraction(title='X', priority=value, field_evidence=[_ev('priority', quote)])
    ex = sanitize_extraction(raw, req, reference_date=REF)
    assert ex.priority is None and 'priority' in ex.dropped_fields


@pytest.mark.parametrize('req,quote,value', [
    ('Tạo task X, ưu tiên cao', 'ưu tiên cao', Priority.HIGH),
    ('Tạo task X, priority: urgent', 'priority: urgent', Priority.URGENT),
    ('Tạo task X khẩn cấp', 'khẩn cấp', Priority.URGENT),
    ('Tạo task X mức ưu tiên trung bình', 'mức ưu tiên trung bình', Priority.MEDIUM),
    ('Create task X, low priority', 'low priority', Priority.LOW),
    ('Tạo task X, không cần ưu tiên', 'không cần ưu tiên', Priority.NONE),
])
def test_B1_explicit_priority_kept(req, quote, value):
    raw = F05Extraction(title='X', priority=value, field_evidence=[_ev('priority', quote)])
    assert sanitize_extraction(raw, req, reference_date=REF).priority == value


@pytest.mark.parametrize('req,quote,value', [
    ('Tạo task X, sprint 11 có 30 điểm', 'sprint 11 có 30 điểm', date(2026, 11, 30)),   # số không phải ngày
    ('Tạo task X, họp ngày 30/11', 'họp ngày 30/11', date(2026, 11, 30)),               # ngày họp, không phải hạn
    ('Tạo task X hạn khoảng 30/11', 'hạn khoảng 30/11', date(2026, 11, 30)),            # mơ hồ
    ('Tạo task X hạn 30/11 hoặc 1/12', 'hạn 30/11 hoặc 1/12', date(2026, 11, 30)),      # hai ngày
    ('Tạo task X due 11/30', 'due 11/30', date(2026, 11, 30)),                          # kiểu tháng/ngày → mơ hồ
    ('Tạo task X hạn 31/02', 'hạn 31/02', date(2027, 2, 28)),                           # ngày không tồn tại
    ('Tạo task X hạn 30/11', 'hạn 30/11', date(2027, 11, 30)),                          # năm tự suy diễn sai
])
def test_B1_due_date_quote_must_be_an_unambiguous_deadline(req, quote, value):
    raw = F05Extraction(title='X', due_date=value, field_evidence=[_ev('due_date', quote)])
    ex = sanitize_extraction(raw, req, reference_date=REF)
    assert ex.due_date is None and 'due_date' in ex.dropped_fields and ex.ambiguities


@pytest.mark.parametrize('req,quote,value', [
    ('Tạo task X hạn 30/11/2026', 'hạn 30/11/2026', date(2026, 11, 30)),
    ('Tạo task X, deadline 2026-11-30', 'deadline 2026-11-30', date(2026, 11, 30)),
    ('Tạo task X, hoàn thành trước ngày 30 tháng 11 năm 2026', 'trước ngày 30 tháng 11 năm 2026', date(2026, 11, 30)),
    ('Tạo task X hạn 30/11', 'hạn 30/11', date(2026, 11, 30)),        # không năm → lần xuất hiện kế tiếp
    ('Tạo task X hạn 5/1', 'hạn 5/1', date(2027, 1, 5)),              # đã qua trong năm → năm sau
    ('Tạo task X, xong trước 05/06/2027', 'xong trước 05/06/2027', date(2027, 6, 5)),  # dd/mm (quy ước VN)
])
def test_B1_explicit_deadline_kept(req, quote, value):
    raw = F05Extraction(title='X', due_date=value, field_evidence=[_ev('due_date', quote)])
    assert sanitize_extraction(raw, req, reference_date=REF).due_date == value


# ============================================================================ B1 vòng 2: ngữ cảnh đầy đủ của chỉ thị


@pytest.mark.parametrize('req,field,quote,value', [
    ('Create task X. Do not set high priority.', 'priority', 'high priority', Priority.HIGH),           # probe Codex
    ('Create task X. No deadline 2026-12-01.', 'due_date', 'deadline 2026-12-01', date(2026, 12, 1)),  # probe Codex
    ('Tạo task X, đừng đặt ưu tiên cao', 'priority', 'ưu tiên cao', Priority.HIGH),
    ('Create task X, the deadline is not 2026-11-30', 'due_date', 'deadline is not 2026-11-30', date(2026, 11, 30)),
    ('Tạo task X ưu tiên cao. À không, ưu tiên thấp thôi.', 'priority', 'ưu tiên cao', Priority.HIGH),  # chỉ thị sau sửa lại
    ('Tạo task X hạn 30/11/2026. Nhầm, hạn 05/12/2026.', 'due_date', 'hạn 30/11/2026', date(2026, 11, 30)),
    ('Create task X with high priority and low priority', 'priority', 'high priority', Priority.HIGH),  # mâu thuẫn cùng câu
])
def test_B1r2_value_contradicted_by_full_context_is_dropped(req, field, quote, value):
    raw = F05Extraction(title='X', **{field: value}, field_evidence=[_ev(field, quote)])
    ex = sanitize_extraction(raw, req, reference_date=REF)
    assert getattr(ex, field) is None and field in ex.dropped_fields


@pytest.mark.parametrize('req,field,quote,value', [
    ('Create task X. Please set high priority.', 'priority', 'high priority', Priority.HIGH),
    ('Tạo task X, không gấp nhưng ưu tiên cao', 'priority', 'ưu tiên cao', Priority.HIGH),          # phủ định ở vế khác
    ('Create task X, deadline no later than 2026-12-01', 'due_date', 'deadline no later than 2026-12-01', date(2026, 12, 1)),
    ('Tạo task X, hạn không muộn hơn 30/11/2026', 'due_date', 'hạn không muộn hơn 30/11/2026', date(2026, 11, 30)),
    ('Tạo task X, họp ngày 25/11, hạn 30/11/2026', 'due_date', 'hạn 30/11/2026', date(2026, 11, 30)),  # ngày họp không phải hạn
    ('Tạo task X ưu tiên thấp. À không, ưu tiên cao.', 'priority', 'ưu tiên cao', Priority.HIGH),    # chỉ thị cuối cùng thắng
])
def test_B1r2_valid_values_kept_in_full_context(req, field, quote, value):
    raw = F05Extraction(title='X', **{field: value}, field_evidence=[_ev(field, quote)])
    assert getattr(sanitize_extraction(raw, req, reference_date=REF), field) == value


def test_B1r2_yearless_deadline_without_reference_date_is_not_confirmed():
    raw = F05Extraction(title='X', due_date=date(2031, 11, 30), field_evidence=[_ev('due_date', 'hạn 30/11')])
    ex = sanitize_extraction(raw, 'Tạo task X hạn 30/11')  # caller không truyền reference_date
    assert ex.due_date is None and 'due_date' in ex.dropped_fields
    explicit = F05Extraction(title='X', due_date=date(2026, 11, 30), field_evidence=[_ev('due_date', 'hạn 30/11/2026')])
    assert sanitize_extraction(explicit, 'Tạo task X hạn 30/11/2026').due_date == date(2026, 11, 30)


# ============================================================================ B3 vòng 2: chỉ thị về assignee của TASK NÀY


@pytest.mark.parametrize('req', [
    'Create a report about unassigned tickets. Please recommend an assignee for this task.',  # probe Codex
    'Thống kê các ticket chưa giao cho ai',              # "chưa giao" là đối tượng của task
    "Create task X. Don't leave it unassigned.",          # phủ định của chỉ thị để trống
    'Create task X, leave it unassigned. Actually, recommend someone.',  # chỉ thị sau thay chỉ thị trước
])
def test_B3r2_leave_unassigned_not_confirmed(req):
    raw = F05Extraction(title='X', assignee_directive='LEAVE_UNASSIGNED',
                        field_evidence=[_ev('assignee_directive', 'unassigned' if 'unassigned' in req else 'chưa giao cho ai')])
    ex = sanitize_extraction(raw, req, reference_date=REF)
    assert ex.assignee_directive != 'LEAVE_UNASSIGNED'


@pytest.mark.parametrize('req,quote', [
    ('Create task X and leave it unassigned for now.', 'leave it unassigned'),
    ('Tạo task X, tạm để trống người thực hiện', 'để trống người thực hiện'),
    ("Create task X. Don't assign anyone yet.", "Don't assign anyone"),
    ('Tạo task X, chưa cần giao cho ai', 'chưa cần giao cho ai'),
])
def test_B3r2_explicit_leave_unassigned_confirmed(req, quote):
    raw = F05Extraction(title='X', assignee_directive='LEAVE_UNASSIGNED', field_evidence=[_ev('assignee_directive', quote)])
    assert sanitize_extraction(raw, req, reference_date=REF).assignee_directive == 'LEAVE_UNASSIGNED'


def test_B3r2_llm_without_claim_never_gets_leave_unassigned():
    ex = sanitize_extraction(F05Extraction(title='X'), 'Create task X and leave it unassigned', reference_date=REF)
    assert ex.assignee_directive == 'NONE'  # backend không tự gán ý định thay LLM + căn cứ


# ============================================================================ B1 vòng 3: lệnh THU HỒI (CLEAR)


@pytest.mark.parametrize('req,field,quote,value', [
    ('Set high priority. Actually, remove the priority.', 'priority', 'high priority', Priority.HIGH),          # probe
    ('Create task with deadline 2026-12-01. Actually, remove the deadline.', 'due_date', 'deadline 2026-12-01',
     date(2026, 12, 1)),                                                                                        # probe
    ('Tạo task X ưu tiên cao. À không, bỏ ưu tiên đi.', 'priority', 'ưu tiên cao', Priority.HIGH),
    ('Tạo task X hạn 30/11/2026. Nhầm, không cần hạn.', 'due_date', 'hạn 30/11/2026', date(2026, 11, 30)),
    ('Tạo task X hạn 30/11/2026\nNo deadline please.', 'due_date', 'hạn 30/11/2026', date(2026, 11, 30)),       # lượt làm rõ
    ('Create task X with high priority\nPlease drop the priority', 'priority', 'high priority', Priority.HIGH),  # lượt làm rõ
    ('No deadline. Deadline 2026-12-01.', 'due_date', 'Deadline 2026-12-01', date(2026, 12, 1)),               # mâu thuẫn, không đính chính
])
def test_B1r3_clear_directive_invalidates_extracted_value(req, field, quote, value):
    raw = F05Extraction(title='X', **{field: value}, field_evidence=[_ev(field, quote)])
    ex = sanitize_extraction(raw, req, reference_date=REF)
    assert getattr(ex, field) is None and field in ex.dropped_fields


@pytest.mark.parametrize('req,field,quote,value', [
    ('No deadline. Actually, deadline 2026-12-01.', 'due_date', 'deadline 2026-12-01', date(2026, 12, 1)),     # đính chính sau CLEAR
    ('Remove the priority. Actually, set high priority.', 'priority', 'high priority', Priority.HIGH),
    ('Tạo task X hạn 30/11/2026\nĐổi hạn thành 05/12/2026', 'due_date', 'hạn thành 05/12/2026', date(2026, 12, 5)),  # lượt mới thay giá trị
    ('Tạo task X, không cần hạn\nCó hạn 05/12/2026 nhé', 'due_date', 'hạn 05/12/2026', date(2026, 12, 5)),
])
def test_B1r3_new_valid_value_after_clear_or_in_new_turn_kept(req, field, quote, value):
    raw = F05Extraction(title='X', **{field: value}, field_evidence=[_ev(field, quote)])
    assert getattr(sanitize_extraction(raw, req, reference_date=REF), field) == value


# ============================================================================ B3 vòng 3: đối tượng của chỉ thị


@pytest.mark.parametrize('req,quote', [
    ('Create a report. Leave unassigned tickets out of the report.', 'Leave unassigned tickets out'),    # probe
    ('Create a cleanup task. Keep unassigned items in the backlog.', 'Keep unassigned items'),
    ("Create a dashboard. Don't assign tickets to bots.", "Don't assign tickets"),
    ('Tạo task dọn dẹp, để trống các trường mô tả cũ', 'để trống các trường mô tả cũ'),
    ('Create a report. Leave unassigned tickets alone.', 'Leave unassigned tickets alone'),
])
def test_B3r3_directive_about_other_objects_not_leave_unassigned(req, quote):
    raw = F05Extraction(title='X', assignee_directive='LEAVE_UNASSIGNED', field_evidence=[_ev('assignee_directive', quote)])
    assert sanitize_extraction(raw, req, reference_date=REF).assignee_directive == 'NONE'


@pytest.mark.parametrize('req,quote', [
    ('Create task X. Leave it unassigned.', 'Leave it unassigned'),
    ('Tạo task X. Để trống người thực hiện.', 'Để trống người thực hiện'),
    ('Create task X, leave the assignee empty for now', 'leave the assignee empty'),
    ("Create task X. Don't assign anyone yet.", "Don't assign anyone"),
    ('Tạo task X, chưa cần giao cho ai nhé', 'chưa cần giao cho ai'),
])
def test_B3r3_real_leave_unassigned_still_confirmed(req, quote):
    raw = F05Extraction(title='X', assignee_directive='LEAVE_UNASSIGNED', field_evidence=[_ev('assignee_directive', quote)])
    assert sanitize_extraction(raw, req, reference_date=REF).assignee_directive == 'LEAVE_UNASSIGNED'


# ============================================================================ SELF-REVIEW: SR1 / SR2


@pytest.mark.parametrize('req,field,quote,value', [
    ('Deadline 2026-12-01. Actually, deadline: none.', 'due_date', 'Deadline 2026-12-01', date(2026, 12, 1)),
    ('High priority. Actually, priority: none.', 'priority', 'High priority', Priority.HIGH),
    ('Deadline 2026-12-01. Actually, forget the deadline.', 'due_date', 'Deadline 2026-12-01', date(2026, 12, 1)),
    ('Ưu tiên cao. Thôi khỏi ưu tiên.', 'priority', 'Ưu tiên cao', Priority.HIGH),
    ('Hạn 30/11/2026\nKhỏi deadline nhé', 'due_date', 'Hạn 30/11/2026', date(2026, 11, 30)),
    ('Deadline 2026-12-01\nSkip the deadline', 'due_date', 'Deadline 2026-12-01', date(2026, 12, 1)),
])
def test_SR1_withdrawal_without_value_in_other_wordings_clears_field(req, field, quote, value):
    raw = F05Extraction(title='X', **{field: value}, field_evidence=[_ev(field, quote)])
    assert getattr(sanitize_extraction(raw, req, reference_date=REF), field) is None


@pytest.mark.parametrize('req,quote', [
    ('Tạo task X, ưu tiên cao thôi', 'ưu tiên cao'),        # "thôi" = "chỉ", không phải thu hồi
    ('Deadline 2026-12-01, no later than that', 'Deadline 2026-12-01'),
])
def test_SR1_non_withdrawal_wordings_keep_value(req, quote):
    field, value = ('priority', Priority.HIGH) if 'ưu tiên' in req else ('due_date', date(2026, 12, 1))
    raw = F05Extraction(title='X', **{field: value}, field_evidence=[_ev(field, quote)])
    assert getattr(sanitize_extraction(raw, req, reference_date=REF), field) == value


@pytest.mark.parametrize('req', [
    'Tạo task X, giao cho Linh. À không, để trống người thực hiện.',
    'Tạo task X giao cho Linh\nĐể trống người thực hiện nhé',     # lượt làm rõ thu hồi assignee
    'Tạo task X, để trống người thực hiện, giao cho Linh',        # mâu thuẫn chưa giải quyết
])
def test_SR2_assignee_mention_withdrawn_or_contradicted_is_dropped(req):
    raw = F05Extraction(title='X', assignee_text='Linh')
    ex = sanitize_extraction(raw, req, reference_date=REF)
    assert ex.assignee_text is None and 'assignee_text' in ex.dropped_fields


def test_SR2_assignee_kept_when_final_directive_assigns():
    for req in ('Tạo task X, để trống người thực hiện\nÀ thôi giao cho Linh', 'Tạo task X, giao cho Linh'):
        assert sanitize_extraction(F05Extraction(title='X', assignee_text='Linh'), req, reference_date=REF).assignee_text == 'Linh'


# ============================================================================ Codex PR-gate: C1 / C2 (unit F05)


@pytest.mark.parametrize('req,field,quote,value', [
    ('Tạo task X ưu tiên cao\nPlease leave the priority/deadline blank.', 'priority', 'ưu tiên cao', Priority.HIGH),
    ('Tạo task X hạn 30/11/2026\nPlease leave the priority/deadline blank.', 'due_date', 'hạn 30/11/2026', date(2026, 11, 30)),
    ('Tạo task X hạn 30/11/2026\nĐể trống hạn nhé', 'due_date', 'hạn 30/11/2026', date(2026, 11, 30)),
    ('Create task X, high priority\nLeave the priority empty', 'priority', 'high priority', Priority.HIGH),
])
def test_C1_leave_field_blank_clears_previous_value(req, field, quote, value):
    raw = F05Extraction(title='X', **{field: value}, field_evidence=[_ev(field, quote)])
    assert getattr(sanitize_extraction(raw, req, reference_date=REF), field) is None


@pytest.mark.parametrize('req', [
    'Create task X, assign to Linh. Actually, unassign Linh from this task.',
    'Tạo task X, giao cho Linh\nActually, unassign Linh from this task.',
    'Tạo task X, giao cho Linh. À không, bỏ giao cho Linh.',
    'Tạo task X giao cho Linh\nKhông giao cho Linh nữa',
])
def test_C2_unassign_named_person_drops_assignee(req):
    ex = sanitize_extraction(F05Extraction(title='X', assignee_text='Linh'), req, reference_date=REF)
    assert ex.assignee_text is None and 'assignee_text' in ex.dropped_fields


@pytest.mark.parametrize('req', [
    'Create a cleanup task: unassign Linh from stale tickets. Assign it to Linh.',  # "unassign" là NỘI DUNG task
    'Tạo task X, giao cho Linh',
])
def test_C2_assignment_kept_when_not_revoked_for_this_task(req):
    assert sanitize_extraction(F05Extraction(title='X', assignee_text='Linh'), req, reference_date=REF).assignee_text == 'Linh'


def test_extract_chat_request_uses_llm_then_sanitizes():
    llm = ScriptedLLM(f05=[{'title': 'Trang báo cáo', 'priority': 'urgent'}])
    ex, call = extract_chat_request('Làm trang báo cáo', llm)
    assert llm.f05_inputs == ['Làm trang báo cáo']
    assert ex.title == 'Trang báo cáo' and ex.priority is None and call.usage.model == 'claude-sonnet-5-5'


def test_extract_chat_request_invalid_schema_and_unavailable():
    with pytest.raises(LLMInvalidOutputError):
        extract_chat_request('x', ScriptedLLM(f05=[{'title': 'x', 'unknown_field': 1}]))
    with pytest.raises(LLMUnavailableError):
        extract_chat_request('x', ScriptedLLM(f05=[LLMUnavailableError('down')]))


def test_build_f05_result_shared_contract():
    ex = sanitize_extraction(F05Extraction(title='API đăng nhập JWT'), REQ)
    dup = DuplicateCandidate(work_item_id='wi-101', title='Xây dựng API đăng nhập JWT', match_basis='cùng chức năng',
                             observed_at='2026-11-19T00:00:00Z')
    r = build_f05_result(project_id='proj-web', request_text=REQ, extraction=ex, duplicate_candidates=[dup],
                         read_complete=True, proposed_action_id='a1')
    assert r.extracted_draft.title == 'API đăng nhập JWT' and r.duplicate_candidates[0].work_item_id == 'wi-101'
    with pytest.raises(Exception):  # shared F05Result: clarification và proposed_action_id loại trừ nhau
        build_f05_result(project_id='proj-web', request_text=REQ, extraction=ex, duplicate_candidates=[], read_complete=False,
                         clarification=Clarification(question='?', missing_fields=[], created_at='2026-11-19T00:00:00Z'),
                         proposed_action_id='a1')
