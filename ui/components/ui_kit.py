"""Hàm render tái sử dụng cho mọi trang (header, KPI, badge, thẻ mục, trạng thái rỗng, thanh trạng thái).

Mọi chuỗi không tin cậy đi qua `esc()` (escape HTML + ký tự Markdown) trước khi chèn vào HTML.
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from datetime import date
from typing import Callable, Iterable, Iterator

import streamlit as st

from ui.views.ui_kit import esc, html, icon

from .theme import TONE

# ----------------------------------------------------------------------------- trạng thái Work Item (cố định)

# key → (nhãn tiếng Việt, màu). KHÔNG dùng "Tạm dừng".
WORK_ITEM_STATUS: dict[str, tuple[str, str]] = {
    'not_started': ('Chưa bắt đầu', '#CBD5E1'),
    'in_progress': ('Đang làm', '#2563EB'),
    'in_review': ('Đang review', '#F59E0B'),
    'done': ('Hoàn thành', '#16A34A'),
    'overdue': ('Quá hạn', '#DC2626'),
}
WORK_ITEM_TONE = {'not_started': 'neutral', 'in_progress': 'primary', 'in_review': 'warning', 'done': 'success',
                  'overdue': 'danger'}


def work_item_status(group: str | None, state_name: str | None = None, due_date: date | None = None,
                     today: date | None = None) -> str | None:
    """Trạng thái hiển thị của một Work Item. None = đã hủy / không xác định (không đưa vào thống kê).

    Quá hạn ưu tiên hơn mọi trạng thái còn mở; state có tên chứa "review" là Đang review."""
    if group in (None, 'cancelled'):
        return None
    if group == 'completed':
        return 'done'
    if due_date is not None and today is not None and due_date < today:
        return 'overdue'
    if 'review' in (state_name or '').lower():
        return 'in_review'
    if group == 'started':
        return 'in_progress'
    return 'not_started'


def safe_key(*parts: object) -> str:
    return re.sub(r'[^A-Za-z0-9_-]', '_', '_'.join(str(p) for p in parts))


# ----------------------------------------------------------------------------- thành phần

def status_badge(text: str, tone: str = 'neutral') -> str:
    """Badge ngữ nghĩa (primary | success | warning | danger | neutral). Trả về HTML để ghép vào khối khác."""
    tone = tone if tone in TONE else 'neutral'
    return f'<span class="tm-sbadge tm-sbadge--{tone}">{esc(text)}</span>'


def page_header(title: str, subtitle: str | None = None, actions: Iterable[dict] | None = None,
                breadcrumb: Iterable[str] | None = None, *, icon_name: str | None = None, badge_html: str = '',
                icon_tone: str | None = None) -> None:
    """Tiêu đề trang (đúng MỘT st.title) + phụ đề + nút hành động bên phải.

    actions: dict {label, key, on_click?, page?, type ('primary'|'secondary'), icon?}. `page` = key trang để điều hướng."""
    actions = list(actions or [])
    with st.container(key='tm_header'):
        if actions:
            left, right = st.columns([3, max(1, len(actions))], vertical_alignment='center')
        else:
            left, right = st.container(), None
        with left:
            if breadcrumb:
                html(f'<div class="tm-breadcrumb">{" / ".join(esc(b) for b in breadcrumb)}</div>')
            if icon_name:
                ic, txt = st.columns([0.08, 0.92], vertical_alignment='center', gap='small')
                with ic:
                    tone_class = ' tm-page-head__icon--danger' if icon_tone == 'danger' else ''
                    html(f'<div class="tm-page-head__icon{tone_class}">{icon(icon_name, size=26, stroke=2)}</div>')
                body = txt
            else:
                body = st.container()
            with body:
                st.title(title)
                extra = ''
                if badge_html:
                    extra += f'<div class="tm-header-badges">{badge_html}</div>'
                if subtitle:
                    extra += f'<div class="tm-subtitle">{esc(subtitle)}</div>'
                if extra:
                    html(extra)
        if actions:
            with right:
                cols = st.columns(len(actions), gap='small')
                for col, a in zip(cols, actions):
                    with col:
                        _action_button(a)


def _action_button(a: dict) -> None:
    from ui.views import common
    if 'popover' in a:
        with st.popover(a['label'], key=a['key'], help=a.get('help'),
                        icon=f':material/{a.get("icon", "info")}:'):
            st.markdown(a['popover'])
        return
    kwargs = {'key': a['key'], 'type': a.get('type', 'secondary'), 'width': 'stretch',
              'disabled': a.get('disabled', False)}
    if a.get('icon'):
        kwargs['icon'] = f':material/{a["icon"]}:'
    if a.get('on_click') is not None:
        st.button(a['label'], on_click=a['on_click'], **kwargs)
    elif st.button(a['label'], **kwargs) and a.get('page'):
        common.go(a['page'])


def kpi_card(label: str, value: object | None, hint: str | None = None, tone: str | None = None,
             link: tuple[str, str] | None = None, *, badge: tuple[str, str] | None = None) -> None:
    """Thẻ KPI phẳng. tone='danger' tô đỏ số. link=(nhãn, key trang). badge=(chữ, tone). value=None → "—"."""
    # value=None = CHƯA đọc được / không xác định → hiển thị "—" (không bao giờ biến dữ liệu thiếu thành 0).
    value_cls = ' tm-kpi2__value--muted' if value is None else (' tm-kpi2__value--danger' if tone == 'danger' else '')
    shown = '—' if value is None else value
    badge_html = status_badge(*badge) if badge else ''
    hint_html = f'<div class="tm-kpi2__hint">{esc(hint)}</div>' if hint else ''
    with st.container(key=f'tm_kpi_{safe_key(label)}'):
        html(f'<div class="tm-kpi2"><div class="tm-kpi2__head"><span class="tm-kpi2__label">{esc(label)}</span>'
             f'{badge_html}</div><div class="tm-kpi2__value{value_cls}">{esc(shown)}</div>{hint_html}</div>')
        if link is not None:
            from ui.views import common
            page = common.pages().get(link[1])
            if page is not None:
                st.page_link(page, label=link[0])


@contextmanager
def section_card(title: str, subtitle: str | None = None, *, key: str | None = None) -> Iterator[None]:
    """Thẻ mục có viền: `with section_card('Tiêu đề'): ...`."""
    with st.container(border=True, key=f'tm_section_{safe_key(key or title)}'):
        sub = f'<div class="tm-card-sub">{esc(subtitle)}</div>' if subtitle else ''
        html(f'<div class="tm-card-title">{esc(title)}</div>{sub}')
        yield


def empty_state(title: str, text: str, cta_label: str | None = None, on_click: Callable | None = None, *,
                key: str | None = None) -> bool:
    """Trạng thái rỗng + nút hành động (tùy chọn). Trả về True nếu nút được bấm."""
    html(f'<div class="tm-empty2"><div class="tm-empty2__title">{esc(title)}</div>'
         f'<div class="tm-empty2__text">{esc(text)}</div></div>')
    if not cta_label:
        return False
    _, mid, _ = st.columns([1, 1, 1])
    with mid:
        return st.button(cta_label, key=f'tm_empty_{safe_key(key or title)}', type='primary', on_click=on_click,
                         width='stretch')


def stacked_status_bar(counts: dict[str, int]) -> None:
    """Thanh chồng theo trạng thái Work Item (khóa của WORK_ITEM_STATUS) + chú giải có số lượng."""
    total = sum(max(0, counts.get(k, 0)) for k in WORK_ITEM_STATUS)
    segs = ''.join(f'<span style="flex:{counts.get(k, 0)};background:{color}" title="{esc(label)}"></span>'
                   for k, (label, color) in WORK_ITEM_STATUS.items() if counts.get(k, 0) > 0)
    if not total:
        segs = ''
    legend = ''.join(f'<div><div class="tm-sbar-legend__label"><i style="background:{color}"></i>{esc(label)}</div>'
                     f'<div class="tm-sbar-legend__value">{counts.get(k, 0)}</div></div>'
                     for k, (label, color) in WORK_ITEM_STATUS.items())
    html(f'<div class="tm-sbar" role="img" aria-label="Trạng thái Work Item">{segs}</div>'
         f'<div class="tm-sbar-legend">{legend}</div>')
