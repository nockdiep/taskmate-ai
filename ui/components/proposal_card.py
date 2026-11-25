"""Reusable proposal card and field table for AI Workspace and review."""
from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

import streamlit as st

from shared.models import ActionStatus, Operation
from ui.demo_backend import ActionView
from ui.views import common
from ui.views import ui_kit as ui


_OPERATION_LABELS = {
    Operation.CREATE_WORK_ITEM: 'Tạo Work Item',
    Operation.UPDATE_WORK_ITEM: 'Cập nhật Work Item',
    Operation.ASSIGN: 'Giao người phụ trách',
    Operation.ATTACH_CYCLE: 'Gắn vào Sprint',
}
_PRIORITY_LABELS = {
    'none': 'Chưa đặt',
    'low': 'Thấp',
    'medium': 'Trung bình',
    'high': 'Cao',
    'urgent': 'Khẩn cấp',
}


def _mentions(text: str, *terms: str) -> bool:
    lowered = text.casefold()
    return any(term in lowered for term in terms)


def proposal_fields(av: ActionView, request_text: str = '') -> list[tuple[str, str, bool, str]]:
    """Return display fields and mark values that were not specified in the user's request."""
    action, payload = av.action, av.action.payload
    fields: list[tuple[str, object, bool, str]] = []
    if action.operation == Operation.CREATE_WORK_ITEM:
        inferred_title = bool(request_text) and not _mentions(request_text, payload.title)
        fields.append(('Tên', payload.title, inferred_title,
                       'AI đã biên soạn tên công việc từ nội dung yêu cầu.' if inferred_title else ''))
        assignee = ', '.join(av.assignee_names) or 'Chưa giao'
        inferred_assignee = bool(getattr(payload, 'assignee_ids', None)) and not _mentions(
            request_text, 'giao', 'phụ trách', 'assign', 'cho tôi', 'tự giao'
        )
        fields.append(('Người phụ trách', assignee, inferred_assignee,
                       'Bạn chưa chọn người phụ trách; AI đã gợi ý người phù hợp từ dữ liệu dự án.'))
        priority = getattr(payload, 'priority', None)
        if priority is not None:
            priority_value = getattr(priority, 'value', priority)
            inferred = not _mentions(request_text, 'ưu tiên', 'priority', 'khẩn', 'gấp', 'thấp', 'cao')
            fields.append(('Ưu tiên', _PRIORITY_LABELS.get(str(priority_value), str(priority_value)), inferred,
                           'Bạn chưa nêu mức ưu tiên; AI đã chọn giá trị mặc định.'))
        cycle_id = getattr(payload, 'cycle_id', None)
        if cycle_id:
            inferred = not _mentions(request_text, 'sprint', 'cycle', 'vòng lặp')
            fields.append(('Sprint', av.cycle_name or cycle_id, inferred,
                           'Bạn chưa nêu Sprint; AI đã suy ra từ ngữ cảnh yêu cầu.'))
        due_date = getattr(payload, 'due_date', None)
        if due_date:
            inferred = not _mentions(request_text, 'hạn', 'deadline', 'trước ngày', 'đến ngày')
            fields.append(('Hạn', common.fmt_date(due_date), inferred,
                           'Bạn chưa nêu hạn; AI đã suy ra từ ngữ cảnh yêu cầu.'))
        if getattr(payload, 'description', None):
            fields.append(('Mô tả', payload.description, False, ''))
    elif action.operation == Operation.UPDATE_WORK_ITEM:
        fields.append(('Work Item', payload.work_item_id, False, ''))
        for field, label in (('title', 'Tên'), ('description', 'Mô tả'), ('priority', 'Ưu tiên'),
                             ('due_date', 'Hạn')):
            if field not in payload.model_fields_set:
                continue
            value = getattr(payload, field)
            if field == 'priority':
                value = _PRIORITY_LABELS.get(getattr(value, 'value', value), '—')
            elif field == 'due_date':
                value = common.fmt_date(value)
            fields.append((label, value or '—', False, ''))
    elif action.operation == Operation.ASSIGN:
        fields = [('Work Item', payload.work_item_id, False, ''),
                  ('Người phụ trách', ', '.join(av.assignee_names) or 'Chưa giao', False, '')]
    elif action.operation == Operation.ATTACH_CYCLE:
        fields = [('Work Item', payload.work_item_id, False, ''),
                  ('Sprint', av.cycle_name or payload.cycle_id, False, '')]
    return [(label, ' '.join(str(value).split()) or '—', inferred, note)
            for label, value, inferred, note in fields]


def render_fields(av: ActionView, request_text: str = '', *, comparison: bool = False) -> None:
    rows = []
    notes = []
    for label, value, inferred, note in proposal_fields(av, request_text):
        tag = '<span class="tm-proposal-ai-tag">AI tự điền</span>' if inferred else ''
        current = ('—' if av.action.operation == Operation.CREATE_WORK_ITEM else 'Chưa có dữ liệu gốc')
        current_cell = f'<td class="tm-review-current">{ui.esc(current)}</td>' if comparison else ''
        rows.append(f'<tr><td>{ui.esc(label)}</td>{current_cell}<td><strong>{ui.esc(value)}</strong>{tag}</td></tr>')
        if inferred and note:
            notes.append(f'<li>{ui.esc(note)}</li>')
    headings = ('<thead><tr><th>Trường</th><th>Hiện tại</th><th>Sau khi duyệt</th></tr></thead>'
                if comparison else '')
    ui.html(
        f'<table class="tm-proposal-fields{" tm-review-fields" if comparison else ""}">{headings}<tbody>'
        + ''.join(rows) + '</tbody></table>'
        + (f'<div class="tm-proposal-ai-note">{"".join(notes)}</div>' if notes else '')
    )


@contextmanager
def proposal_card(
    av: ActionView,
    request_text: str = '',
    *,
    key: str,
    status_text: str = 'Kiểm tra hợp lệ',
    status_tone: str = 'success',
) -> Iterator[None]:
    """Render the common proposal heading and data, then yield for caller-specific actions."""
    action = av.action
    operation = _OPERATION_LABELS.get(action.operation, action.operation.value)
    with st.container(border=True, key=key):
        left, right = st.columns([4, 1], vertical_alignment='center')
        with left:
            ui.html(f'<div class="tm-proposal-card-meta">{ui.badge(operation, "blue")}'
                    f'<span>{ui.esc(common.action_title(av))}</span></div>')
        with right:
            ui.html(ui.badge(status_text, status_tone))
        render_fields(av, request_text)
        yield


def proposal_status(av: ActionView) -> tuple[str, str]:
    status = av.action.status
    if status == ActionStatus.PENDING_REVIEW:
        valid = av.validation is not None and av.validation.passed and (
            av.recommendation is None or av.recommendation.verified
        )
        return ('Kiểm tra hợp lệ', 'success') if valid else ('Cần xem lại', 'warning')
    if status == ActionStatus.REJECTED:
        return 'Đã từ chối', 'danger'
    if status == ActionStatus.SUCCESS:
        return 'Đã tạo', 'success'
    if status == ActionStatus.PARTIAL_SUCCESS:
        return 'Đã tạo một phần', 'warning'
    if status in (ActionStatus.APPROVED, ActionStatus.EXECUTING):
        return 'Đang ghi vào Plane', 'primary'
    if status in (ActionStatus.FAILED, ActionStatus.INVALIDATED, ActionStatus.UNKNOWN_RESULT):
        return 'Cần kiểm tra', 'danger'
    return str(getattr(av.action.status, 'value', av.action.status)), 'neutral'
