"""Thao tác form Phê duyệt (một form / nhóm) trong AppTest — dùng chung cho các test UI."""
from __future__ import annotations

from ui.views import review

FORM_PREFIX = 'tm_review_form_'


def in_form(widget, rr_id: str | None = None) -> bool:
    form = widget.proto.form_id or ''
    return form.startswith(FORM_PREFIX + (f'{rr_id}_' if rr_id else ''))


def form_ids(page) -> set[str]:
    return {b.proto.form_id for b in page.button if in_form(b)}


def button(page, label: str, rr_id: str | None = None):
    return next(b for b in page.button if b.label == label and in_form(b, rr_id))


def buttons(page, label: str, rr_id: str | None = None) -> list:
    return [b for b in page.button if b.label == label and in_form(b, rr_id)]


def confirm(page, rr_id: str | None = None, value: bool = True) -> None:
    box = next(c for c in page.checkbox if c.label == review.BATCH_CONFIRM_LABEL
               and (rr_id is None or c.key.startswith(f'tm_review_confirm_{rr_id}_')))
    box.check() if value else box.uncheck()


def field_key(av_or_action, name: str) -> str:
    a = getattr(av_or_action, 'action', av_or_action)
    return f'tm_rv_{name}_{a.action_id}_{a.revision}'


def set_field(page, action, name: str, value) -> None:
    key = field_key(action, name)
    if name == 'due':
        page.date_input(key=key).set_value(value)
    elif name in ('title',):
        page.text_input(key=key).set_value(value)
    elif name in ('desc', 'ac'):
        page.text_area(key=key).set_value(value)
    elif name == 'reject':
        page.checkbox(key=key).check() if value else page.checkbox(key=key).uncheck()
    else:
        page.selectbox(key=key).set_value(value)


def approve(page, rr_id: str | None = None, *, confirmed: bool = True):
    if confirmed:
        confirm(page, rr_id)
    return button(page, review.APPROVE_LABEL, rr_id).click().run()


def reject(page, rr_id: str | None = None, *, confirmed: bool = True):
    if confirmed:
        confirm(page, rr_id)
    return button(page, review.REJECT_LABEL, rr_id).click().run()
