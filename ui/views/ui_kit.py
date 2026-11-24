"""Component giao diện dùng chung (HTML + CSS của theme.py) cho mọi màn hình TaskMate AI.

AN TOÀN: component được render bằng `st.markdown(..., unsafe_allow_html=True)` (cần SVG — `st.html` lọc SVG).
Vì vậy MỌI chuỗi không tin cậy (tiêu đề Work Item, tên, nội dung Agent/F02, ID...) phải đi qua `esc()`:
- escape HTML (`& < > " '`) và
- đổi các ký tự có nghĩa trong Markdown/Streamlit (`[ ] ( ) ! * _ \\` ~ : $ # | ...`) thành entity,
- gộp mọi khoảng trắng/xuống dòng (khối HTML không được có dòng trống — nếu không Markdown sẽ "thoát" khỏi HTML).
Hàm `html()` cũng gộp dòng của template trước khi render.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Iterable

import streamlit as st

from .theme import CHART

_ENTITY_CHARS = '&<>"\'`*_[](){}#!|~:$\\+=^'
_ENTITY = {c: f'&#{ord(c)};' for c in _ENTITY_CHARS}


def esc(text: object) -> str:
    """Escape nội dung KHÔNG tin cậy để chèn vào component HTML (không thể tạo thẻ, link, ảnh, Markdown)."""
    s = ' '.join(('' if text is None else str(text)).split())
    return ''.join(_ENTITY.get(ch, ch) for ch in s)


def html(markup: str) -> None:
    """Render một khối HTML. Gộp thành MỘT dòng để Markdown coi cả khối là raw HTML (không có dòng trống)."""
    st.markdown(''.join(line.strip() for line in markup.splitlines()), unsafe_allow_html=True)


def safe_key(*parts: object) -> str:
    return re.sub(r'[^A-Za-z0-9_-]', '_', '_'.join(str(p) for p in parts))


def card(key: str, *, height: int | None = None):
    """Card trắng bo góc lớn (CSS `[class*=st-key-tmcard]`). Dùng: `with card('x'): ...`."""
    kwargs = {'border': True, 'key': f'tmcard_{safe_key(key)}'}
    if height is not None:
        kwargs['height'] = height
    return st.container(**kwargs)


# ----------------------------------------------------------------------------- icon (outline, kiểu lucide)

_ICON_PATHS = {
    'layers': '<path d="m12 2.5 9 4.8-9 4.8-9-4.8z"/><path d="m3 12 9 4.8 9-4.8"/><path d="m3 16.6 9 4.8 9-4.8"/>',
    'user': '<circle cx="12" cy="8" r="4"/><path d="M4.5 21c.8-3.9 3.9-6 7.5-6s6.7 2.1 7.5 6"/>',
    'clock': '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.2 2"/>',
    'alert': '<path d="M10.3 3.9 1.9 18a2 2 0 0 0 1.7 3h16.8a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/>'
             '<path d="M12 9v4.5"/><path d="M12 17.2h.01"/>',
    'sparkles': '<path d="M12 3.5 13.9 9l5.6 1.9-5.6 1.9L12 18.5l-1.9-5.7-5.6-1.9L10.1 9z"/>'
                '<path d="M19 3v3.5M17.2 4.7h3.6"/><path d="M5 17v3M3.5 18.5h3"/>',
    'check': '<circle cx="12" cy="12" r="9"/><path d="m8.2 12.2 2.7 2.7 5-5.6"/>',
    'x': '<circle cx="12" cy="12" r="9"/><path d="m15 9-6 6M9 9l6 6"/>',
    'shield': '<path d="M12 3 4.5 6v5.6c0 4.6 3.1 8.2 7.5 9.4 4.4-1.2 7.5-4.8 7.5-9.4V6z"/><path d="m9 12 2.1 2.1L15.3 10"/>',
    'chart': '<path d="M5 20v-8"/><path d="M10 20V6"/><path d="M15 20v-6"/><path d="M20 20V9"/>',
    'history': '<path d="M3.5 12a8.5 8.5 0 1 0 2.5-6"/><path d="M3.5 4.5V9H8"/><path d="M12 8v4.3l3 1.8"/>',
    'file': '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/>'
            '<path d="M9 13h6M9 17h4"/>',
    'bookmark': '<path d="M7 3.5h10a1 1 0 0 1 1 1V21l-6-4-6 4V4.5a1 1 0 0 1 1-1z"/>',
    'edit': '<path d="M12 20h9"/><path d="M16.5 3.6a2.1 2.1 0 0 1 3 3L7.5 18.6 3.5 19.5l.9-4z"/>',
    'bot': '<rect x="4.5" y="8" width="15" height="11.5" rx="3.5"/><path d="M12 4v4"/><circle cx="12" cy="3.5" r=".6"/>'
           '<path d="M9.2 13h.01M14.8 13h.01"/><path d="M9.5 16.3h5"/>',
    'info': '<circle cx="12" cy="12" r="9"/><path d="M12 11v5.5"/><path d="M12 7.8h.01"/>',
    'arrow': '<path d="M5 12h14"/><path d="m13 6 6 6-6 6"/>',
    'folder': '<path d="M3.5 7a2 2 0 0 1 2-2h4l2 2.2h7a2 2 0 0 1 2 2V17a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2z"/>',
    'database': '<ellipse cx="12" cy="5.5" rx="7.5" ry="2.8"/><path d="M4.5 5.5v13c0 1.6 3.4 2.8 7.5 2.8s7.5-1.2 7.5-2.8v-13"/>'
                '<path d="M4.5 12c0 1.6 3.4 2.8 7.5 2.8s7.5-1.2 7.5-2.8"/>',
    'play': '<path d="M7 4.5v15l12.5-7.5z"/>',
    'activity': '<path d="M3 12h4l3-8 4 16 3-8h4"/>',
    'search': '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.6-3.6"/>',
    'gear': '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 '
            '1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1'
            'a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1'
            'a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 '
            '1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/>',
    'link': '<path d="M10 14a4.5 4.5 0 0 0 6.4 0l3-3a4.5 4.5 0 0 0-6.4-6.4l-1 1"/><path d="M14 10a4.5 4.5 0 0 0-6.4 0l-3 3a4.5 4.5 0 0 0 6.4 6.4l1-1"/>',
    'home': '<path d="M3.5 10.5 12 3.5l8.5 7"/><path d="M5.5 9v10.5a1 1 0 0 0 1 1H10v-6h4v6h3.5a1 1 0 0 0 1-1V9"/>',
    'calendar': '<rect x="3.5" y="5" width="17" height="15.5" rx="2.5"/><path d="M3.5 10h17"/><path d="M8 3v4"/><path d="M16 3v4"/>',
    'pause': '<circle cx="12" cy="12" r="9"/><path d="M10 9v6"/><path d="M14 9v6"/>',
    'plus': '<path d="M12 5v14"/><path d="M5 12h14"/>',
    'users': '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c.6-3.4 3.2-5.3 6.5-5.3s5.9 1.9 6.5 5.3"/><path d="M16 4.8a3.5 3.5 0 0 1 0 6.4"/><path d="M18 14.9c2 .7 3.2 2.4 3.5 5.1"/>',
    'zap': '<path d="M13 2.5 4.5 13.5H12l-1 8 8.5-11H12z"/>',
    'flag': '<path d="M5 21V4"/><path d="M5 4h11l-2 4 2 4H5"/>',
    'external': '<path d="M14 4h6v6"/><path d="M20 4 11 13"/><path d="M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/>',
    'cycle': '<path d="M20 12a8 8 0 0 1-14.3 4.9"/><path d="M4 12A8 8 0 0 1 18.3 7.1"/><path d="M18.5 3v4.3h-4.3"/><path d="M5.5 21v-4.3h4.3"/>',
    'bulb': '<path d="M9 18h6"/><path d="M10 21h4"/><path d="M12 3a6 6 0 0 0-3.6 10.8c.7.6 1.1 1.4 1.1 2.2h5c0-.8.4-1.6 1.1-2.2A6 6 0 0 0 12 3z"/>',
    'list': '<path d="M9 6h11"/><path d="M9 12h11"/><path d="M9 18h11"/><circle cx="4.5" cy="6" r="1"/><circle cx="4.5" cy="12" r="1"/><circle cx="4.5" cy="18" r="1"/>',
}


def icon(name: str, *, size: int = 20, color: str = 'currentColor', stroke: float = 1.9) -> str:
    body = _ICON_PATHS.get(name, _ICON_PATHS['info'])
    return (f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="{color}" '
            f'stroke-width="{stroke}" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{body}</svg>')


LOGO_SVG = ('<svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="#FFFFFF" stroke-width="2.6" '
            'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 12.5 4 4 8-9"/></svg>')

# ----------------------------------------------------------------------------- màu theo tone

TONE = {
    'blue': ('#2563EB', '#E3EDFF'), 'violet': ('#7C3AED', '#EFE8FF'), 'orange': ('#F08A12', '#FFEBD3'),
    'green': ('#16A34A', '#DDF3E5'), 'red': ('#E5484D', '#FBDADB'), 'gray': ('#64748B', '#E8EDF4'),
    'indigo': ('#1D4ED8', '#E8F0FF'),
}

# Trạng thái nghiệp vụ (enum schema 1.2.0 + trạng thái review/execution) → tone. Không thêm trạng thái mới.
STATUS_TONE = {
    'PENDING_REVIEW': 'orange', 'PENDING': 'orange', 'WAIT_USER': 'orange', 'PENDING GATE': 'orange',
    'APPROVED': 'blue', 'VALIDATED': 'blue', 'EXECUTING': 'blue', 'RESUMED': 'blue', 'WAITING': 'orange',
    'SUCCESS': 'green', 'COMPLETED': 'green', 'PASS': 'green', 'ACCEPTED': 'green', 'APPROVE': 'green',
    'REJECTED': 'red', 'FAILED': 'red', 'BLOCK': 'red', 'BLOCKED': 'red', 'REJECT': 'red', 'CONFLICT': 'red',
    'EXPIRED': 'gray', 'INVALIDATED': 'gray', 'DRAFT': 'gray', 'ALREADY_PROCESSED': 'gray', 'MOCK': 'violet',
    'PARTIAL_SUCCESS': 'orange', 'UNKNOWN_RESULT': 'violet', 'NEEDS_MANUAL_CHECK': 'violet',
    'RECONCILING': 'violet', 'RETRY_ALLOWED': 'violet', 'EDIT': 'indigo',
}
OP_SHORT = {'CREATE_WORK_ITEM': 'CREATE', 'UPDATE_WORK_ITEM': 'UPDATE', 'ASSIGN': 'ASSIGN', 'ATTACH_CYCLE': 'ATTACH_CYCLE'}
OP_TONE = {'CREATE_WORK_ITEM': 'blue', 'UPDATE_WORK_ITEM': 'orange', 'ASSIGN': 'violet', 'ATTACH_CYCLE': 'green'}
PRIORITY_TONE = {'urgent': 'red', 'high': 'orange', 'medium': 'blue', 'low': 'gray', 'none': 'gray'}
FIT_TONE = {'HIGH': 'green', 'MEDIUM': 'blue', 'LOW': 'gray', 'INSUFFICIENT_DATA': 'orange'}


def _val(x: object) -> str:
    return str(getattr(x, 'value', x))


def badge(text: object, tone: str = 'gray', *, dot: bool = False, title: str | None = None) -> str:
    tip = f' title="{esc(title)}"' if title else ''
    d = '<span class="tm-dot"></span>' if dot else ''
    return f'<span class="tm-badge tm-badge--{tone}"{tip}>{d}{esc(text)}</span>'


def status_badge(status: object) -> str:
    s = _val(status)
    return badge(s, STATUS_TONE.get(s, 'gray'), dot=True)


def op_badge(operation: object) -> str:
    o = _val(operation)
    return badge(OP_SHORT.get(o, o), OP_TONE.get(o, 'gray'), title=o)


def priority_badge(priority: object) -> str:
    if priority is None:
        return '<span class="tm-cell-muted">—</span>'
    p = _val(priority)
    return badge(p, PRIORITY_TONE.get(p, 'gray'))


# ----------------------------------------------------------------------------- khối nội dung

def card_head(title: str, icon_name: str | None = None, *, sub: str | None = None, right: str = '') -> str:
    ic = icon(icon_name, size=22) if icon_name else ''
    sub_html = f'<div class="tm-card-sub">{esc(sub)}</div>' if sub else ''
    return (f'<div class="tm-card-head"><div class="tm-card-title">{ic}<span>{esc(title)}</span></div>{right}</div>'
            f'{sub_html}')


def kpi_card(*, label: str, value: object, tone: str, icon_name: str, meta: str, ratio: float | None = None) -> str:
    """KPI card như ảnh reference. `meta` là HTML đã escape (do caller dựng). `ratio` (0..1) vẽ thanh tỉ lệ thật
    — không vẽ sparkline/xu hướng vì mock không có dữ liệu lịch sử."""
    fg, bg = TONE[tone]
    bar = ''
    if ratio is not None:
        pct = max(0.0, min(1.0, ratio)) * 100
        bar = f'<div class="tm-kpi__bar"><span style="width:{pct:.1f}%;background:{fg}"></span></div>'
    return (f'<div class="tm-kpi tm-kpi--{tone}"><div class="tm-kpi__head">'
            f'<span class="tm-kpi__icon" style="background:{bg};color:{fg}">{icon(icon_name, size=22)}</span>'
            f'<span>{esc(label)}</span></div><div class="tm-kpi__value">{esc(value)}</div>'
            f'<div class="tm-kpi__meta">{meta}</div>{bar}</div>')


def donut(segments: list[tuple[str, int, str]], *, center_value: object, center_label: str, size: int = 230) -> str:
    """Donut SVG + chú giải (tên, số lượng, %). `segments`: (nhãn, số, màu). Nhãn được escape."""
    total = sum(n for _, n, _ in segments)
    r, w = 76, 34
    c = 2 * 3.141592653589793 * r
    arcs, offset = [], 0.0
    for _, n, color in segments:
        if total <= 0 or n <= 0:
            continue
        ln = c * n / total
        arcs.append(f'<circle cx="100" cy="100" r="{r}" fill="none" stroke="{color}" stroke-width="{w}" '
                    f'stroke-dasharray="{ln:.2f} {c - ln:.2f}" stroke-dashoffset="{-offset:.2f}"/>')
        offset += ln
    if not arcs:
        arcs.append(f'<circle cx="100" cy="100" r="{r}" fill="none" stroke="#E9EEF7" stroke-width="{w}"/>')
    svg = (f'<svg class="tm-donut" width="{size}" height="{size}" viewBox="0 0 200 200" role="img" '
           f'aria-label="{esc(center_label)}"><g transform="rotate(-90 100 100)">{"".join(arcs)}</g>'
           f'<text x="100" y="98" text-anchor="middle" font-size="34" font-weight="800" fill="#0F172A">'
           f'{esc(center_value)}</text><text x="100" y="124" text-anchor="middle" font-size="14" fill="#64748B">'
           f'{esc(center_label)}</text></svg>')
    rows = []
    for name, n, color in segments:
        pct = f'{round(100 * n / total)}%' if total else '—'
        rows.append(f'<div class="tm-legend__row"><span class="tm-legend__dot" style="background:{color}"></span>'
                    f'<span class="tm-legend__name">{esc(name)}</span><span class="tm-legend__n">{n}</span>'
                    f'<span class="tm-legend__pct">{pct}</span></div>')
    return f'<div class="tm-donut-wrap">{svg}<div class="tm-legend">{"".join(rows)}</div></div>'


def chart_colors(n: int) -> list[str]:
    return [CHART[i % len(CHART)] for i in range(n)]


def timeline(items: list[dict]) -> str:
    """items: {icon, tone, title (đã escape/HTML), meta (đã escape/HTML)}."""
    if not items:
        return empty('Chưa có hoạt động', 'Hoạt động của Agent, F07, phê duyệt và Executor sẽ hiện ở đây.')
    out = []
    for it in items:
        fg, bg = TONE[it.get('tone', 'gray')]
        out.append(f'<div class="tm-tl-item"><span class="tm-tl-icon" style="background:{bg};color:{fg}">'
                   f'{icon(it.get("icon", "info"), size=20)}</span><div><div class="tm-tl-title">{it["title"]}</div>'
                   f'<div class="tm-tl-meta">{it.get("meta", "")}</div></div></div>')
    return f'<div class="tm-timeline">{"".join(out)}</div>'


def table(headers: list[str], rows: list[list[str]], *, empty_text: str = 'Không có dữ liệu.') -> str:
    """Bảng HTML. Ô trong `rows` là HTML ĐÃ escape (dùng esc()/badge()); header được escape ở đây."""
    if not rows:
        return empty(empty_text, '')
    head = ''.join(f'<th>{esc(h)}</th>' for h in headers)
    body = ''.join('<tr>' + ''.join(f'<td>{c}</td>' for c in r) + '</tr>' for r in rows)
    return f'<div class="tm-table-wrap"><table class="tm-table"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def empty(title: str, body: str) -> str:
    return f'<div class="tm-empty"><b>{esc(title)}</b>{esc(body)}</div>'


def note(text_html: str, tone: str = 'info', icon_name: str = 'info') -> str:
    return f'<div class="tm-note tm-note--{tone}">{icon(icon_name, size=18)}<div>{text_html}</div></div>'


def steps(items: Iterable[tuple[str, str]]) -> str:
    """Chuỗi bước pipeline. state ∈ done | wait | fail | skip | todo."""
    parts = []
    mark = {'done': icon('check', size=14), 'wait': icon('clock', size=14), 'fail': icon('x', size=14)}
    for i, (label, state) in enumerate(items):
        if i:
            parts.append('<span class="tm-step-arrow">→</span>')
        symbol = mark.get(state, '')
        separator = ' ' if symbol else ''
        parts.append(f'<span class="tm-step tm-step--{state}">{symbol}{separator}{esc(label)}</span>')
    return f'<div class="tm-steps">{"".join(parts)}</div>'


def kv(pairs: Iterable[tuple[str, str]]) -> str:
    """Danh sách khóa–giá trị. Giá trị là HTML đã escape."""
    return '<dl class="tm-kv">' + ''.join(f'<dt>{esc(k)}</dt><dd>{v}</dd>' for k, v in pairs) + '</dl>'


# ----------------------------------------------------------------------------- thời gian

def rel_time(dt: datetime | None, *, now: datetime | None = None) -> str:
    if dt is None:
        return '—'
    now = now or datetime.now(timezone.utc)
    secs = int((now - dt).total_seconds())
    if secs < 45:
        return 'vừa xong'
    if secs < 3600:
        return f'{max(1, secs // 60)} phút trước'
    if secs < 86400:
        return f'{secs // 3600} giờ trước'
    return f'{secs // 86400} ngày trước'


def remaining(expires_at: datetime | None, *, now: datetime | None = None) -> str:
    if expires_at is None:
        return '—'
    now = now or datetime.now(timezone.utc)
    secs = int((expires_at - now).total_seconds())
    if secs <= 0:
        return 'Đã hết hạn'
    h, rem = divmod(secs, 3600)
    return f'Còn {h} giờ' if h else f'Còn {max(1, rem // 60)} phút'


# ----------------------------------------------------------------------------- thẻ thống kê & biểu đồ SVG

def initials(name: object) -> str:
    """Chữ cái đầu cho avatar (tối đa 2 ký tự, đã escape)."""
    words = [w for w in str(name or '').replace('(', ' ').split() if w[:1].isalnum()]
    if not words:
        return '?'
    letters = words[-1][0] if len(words) == 1 else words[0][0] + words[-1][0]
    return esc(letters.upper()[:2])


def sparkline(values: list[float], *, color: str, width: int = 110, height: int = 40) -> str:
    """Sparkline SVG từ DỮ LIỆU THẬT (>= 2 điểm); không đủ điểm → chuỗi rỗng (không vẽ đường giả)."""
    if len(values) < 2:
        return ''
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1.0
    step = width / (len(values) - 1)
    pts = [(i * step, height - 4 - (v - lo) / span * (height - 8)) for i, v in enumerate(values)]
    line = ' '.join(f'{x:.1f},{y:.1f}' for x, y in pts)
    area = f'0,{height} ' + line + f' {width},{height}'
    return (f'<svg class="tm-stat__spark" width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
            f'aria-hidden="true"><polygon points="{area}" fill="{color}" opacity=".10"/>'
            f'<polyline points="{line}" fill="none" stroke="{color}" stroke-width="2" stroke-linecap="round" '
            f'stroke-linejoin="round"/></svg>')


def stat_card(*, label: str, value: object, tone: str, icon_name: str, meta: str = '',
              spark: list[float] | None = None) -> str:
    """Thẻ thống kê (icon tròn, số lớn, nhãn, ghi chú HTML đã escape). `spark` chỉ truyền khi có lịch sử thật."""
    fg, bg = TONE[tone]
    return (f'<div class="tm-stat tm-stat--{tone}"><span class="tm-stat__icon" style="background:{bg};color:{fg}">'
            f'{icon(icon_name, size=26, stroke=2.1)}</span><div class="tm-stat__body">'
            f'<div class="tm-stat__value">{esc(value)}</div><div class="tm-stat__label">{esc(label)}</div>'
            f'<div class="tm-stat__meta">{meta}</div></div>{sparkline(spark or [], color=fg)}</div>')


def progress(ratio: float | None, *, color: str = '#2563EB', label: str | None = None) -> str:
    pct = max(0.0, min(1.0, ratio or 0.0)) * 100
    text = esc(label) if label is not None else f'{pct:.0f}%'
    return (f'<div class="tm-prog"><div class="tm-prog__pct">{text}</div><div class="tm-prog__bar">'
            f'<span style="width:{pct:.1f}%;background:{color}"></span></div></div>')


def line_chart(points: list[tuple[str, float]], *, color: str = '#2563EB', height: int = 210,
               y_max: float = 100.0, suffix: str = '%', plan: list[float] | None = None,
               empty_title: str = 'Chưa đủ dữ liệu', empty_body: str = '') -> str:
    """Biểu đồ đường (SVG co giãn theo bề rộng). `points`: (nhãn trục X, giá trị). Cần >= 2 điểm thật."""
    if len(points) < 2:
        return empty(empty_title, empty_body)
    w, h, left, right, top, bottom = 600.0, float(height), 40.0, 16.0, 16.0, 28.0
    pw, ph = w - left - right, h - top - bottom
    n = len(points)

    def xy(i: int, v: float) -> tuple[float, float]:
        return left + pw * i / (n - 1), top + ph * (1 - max(0.0, min(v, y_max)) / y_max)

    grid = []
    for k in range(5):
        val = y_max * k / 4
        y = top + ph * (1 - k / 4)
        grid.append(f'<line x1="{left}" y1="{y:.1f}" x2="{w - right}" y2="{y:.1f}" stroke="#EEF2F8"/>'
                    f'<text x="{left - 8}" y="{y + 4:.1f}" text-anchor="end" font-size="13" fill="#94A3B8">'
                    f'{val:.0f}{esc(suffix)}</text>')
    coords = [xy(i, v) for i, (_, v) in enumerate(points)]
    line = ' '.join(f'{x:.1f},{y:.1f}' for x, y in coords)
    area = f'{coords[0][0]:.1f},{top + ph:.1f} {line} {coords[-1][0]:.1f},{top + ph:.1f}'
    every = max(1, n // 6)
    labels = ''.join(f'<text x="{coords[i][0]:.1f}" y="{h - 8:.1f}" text-anchor="middle" font-size="13" '
                     f'fill="#94A3B8">{esc(points[i][0])}</text>' for i in range(n) if i % every == 0 or i == n - 1)
    dots = ''.join(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.2" fill="#FFFFFF" stroke="{color}" stroke-width="2"/>'
                   for x, y in coords) if n <= 31 else ''
    plan_svg = ''
    if plan and len(plan) == n:
        pl = ' '.join(f'{xy(i, v)[0]:.1f},{xy(i, v)[1]:.1f}' for i, v in enumerate(plan))
        plan_svg = f'<polyline points="{pl}" fill="none" stroke="#93C5FD" stroke-width="2" stroke-dasharray="6 5"/>'
    lx, ly = coords[-1]
    last = (f'<rect x="{min(lx - 22, w - right - 44):.1f}" y="{max(ly - 30, 0):.1f}" width="44" height="20" rx="6" '
            f'fill="{color}"/><text x="{min(lx, w - right - 22):.1f}" y="{max(ly - 16, 14):.1f}" text-anchor="middle" '
            f'font-size="13" font-weight="700" fill="#FFFFFF">{points[-1][1]:.0f}{esc(suffix)}</text>')
    return (f'<div class="tm-chart"><svg width="100%" viewBox="0 0 {w:.0f} {h:.0f}" preserveAspectRatio="none" '
            f'role="img" aria-label="Biểu đồ xu hướng">{"".join(grid)}'
            f'<polygon points="{area}" fill="{color}" opacity=".08"/>{plan_svg}'
            f'<polyline points="{line}" fill="none" stroke="{color}" stroke-width="2.4" stroke-linejoin="round"/>'
            f'{dots}{labels}{last}</svg></div>')


def bar_chart(groups: list[tuple[str, int, int]], *, done_color: str = '#2563EB', rest_color: str = '#C7D9FB',
              height: int = 210, width: int = 600) -> str:
    """Cột chồng (hoàn thành / còn lại) theo nhóm, vd. theo Cycle. `groups`: (nhãn, hoàn thành, còn lại)."""
    if not groups:
        return empty('Chưa có dữ liệu Cycle', 'Work Item chưa được gắn vào Cycle nào.')
    w, h, left, bottom, top = float(width), float(height), 34.0, 38.0, 12.0
    ph = h - top - bottom
    peak = max(d + r for _, d, r in groups) or 1
    nice = max(5, -(-peak // 5) * 5)
    slot = (w - left - 10) / len(groups)
    bw = min(56.0, slot * 0.5)
    parts = []
    for k in range(4):
        val = nice * k / 3
        y = top + ph * (1 - k / 3)
        parts.append(f'<line x1="{left}" y1="{y:.1f}" x2="{w - 10}" y2="{y:.1f}" stroke="#EEF2F8"/>'
                     f'<text x="{left - 6}" y="{y + 4:.1f}" text-anchor="end" font-size="13" fill="#94A3B8">{val:.0f}</text>')
    for i, (label, done, rest) in enumerate(groups):
        x = left + slot * i + (slot - bw) / 2
        hd, hr = ph * done / nice, ph * rest / nice
        base = top + ph
        total = done + rest
        pct = f'{round(100 * done / total)}%' if total else '—'
        parts.append(f'<rect x="{x:.1f}" y="{base - hd - hr:.1f}" width="{bw:.1f}" height="{hr:.1f}" rx="4" fill="{rest_color}"/>'
                     f'<rect x="{x:.1f}" y="{base - hd:.1f}" width="{bw:.1f}" height="{hd:.1f}" rx="4" fill="{done_color}"/>'
                     f'<text x="{x + bw / 2:.1f}" y="{h - 22:.1f}" text-anchor="middle" font-size="13" font-weight="600" '
                     f'fill="#334155">{esc(label[:18])}</text><text x="{x + bw / 2:.1f}" y="{h - 7:.1f}" '
                     f'text-anchor="middle" font-size="13" fill="#94A3B8">({esc(pct)})</text>')
    return (f'<div class="tm-chart"><svg width="100%" viewBox="0 0 {w:.0f} {h:.0f}" role="img" '
            f'aria-label="Thống kê theo Cycle">{"".join(parts)}</svg></div>')


def chart_legend(items: list[tuple[str, str]]) -> str:
    return ('<div class="tm-chart-legend">' + ''.join(f'<span><i style="background:{c}"></i>{esc(t)}</span>'
                                                      for t, c in items) + '</div>')


def milestones(items: list[tuple[str, str, str]]) -> str:
    """Mốc ngang. items: (tiêu đề, ngày, state ∈ done|late|todo)."""
    if not items:
        return empty('Chưa có mốc', 'Work Item chưa có hạn hoàn thành.')
    mark = {'done': icon('check', size=14, stroke=2.6), 'late': '!', 'todo': ''}
    out = ''.join(f'<div class="tm-ms"><div class="tm-ms__dot tm-ms__dot--{state}">{mark.get(state, "")}</div>'
                  f'<div class="tm-ms__title" title="{esc(title)}">{esc(title)}</div>'
                  f'<div class="tm-ms__date">{esc(day)}</div></div>' for title, day, state in items)
    return f'<div class="tm-milestones">{out}</div>'


def info_row(icon_name: str, label: str, value_html: str) -> str:
    return (f'<div class="tm-info-row"><span class="tm-info-row__icon">{icon(icon_name, size=18)}</span><div>'
            f'<div class="tm-info-row__label">{esc(label)}</div><div class="tm-info-row__value">{value_html}</div>'
            f'</div></div>')
