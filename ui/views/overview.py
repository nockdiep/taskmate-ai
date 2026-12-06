"""Tổng quan workspace (Dashboard tổng hợp) — mọi dự án member được phép truy cập, CHỈ ĐỌC.

Nguồn: AgentBackend.workspace_overview_views(member_token) — quyền từng dự án kiểm tra như select_project (Phase 1B);
dự án chưa xác minh được quyền không được đọc và không có số liệu. Trang này:
- KHÔNG đổi dự án đang hoạt động (chỉ nút "Mở dự án" mới chuyển, qua select_project);
- KHÔNG tạo phiên Agent / RAG, KHÔNG ghi Plane;
- cache theo phiên member, TTL 60 giây + nút Làm mới (common.workspace_overview);
- đọc thiếu được ghi rõ: tổng số là giới hạn dưới ("≥"), dự án không đọc được không tính vào tổng (không thành 0).
"""
from __future__ import annotations

import streamlit as st

from ui.demo_backend import BackendError
from ui.project_overview import (
    GROUP_COLOR,
    GROUP_LABEL,
    STATUS,
    UNKNOWN_COLOR,
    ProjectOverview,
    build_overview,
    portfolio_counts,
    upcoming_due,
)
from ui.views import common, layout
from ui.views import ui_kit as ui

STATUS_COLOR = {'in_progress': '#2563EB', 'done': '#22A06B', 'paused': '#94A3B8', 'not_started': '#93C5FD',
                'cancelled': '#CBD5E1', 'empty': '#E2E8F0', 'unknown': '#A78BFA'}
STATUS_ICON = {'in_progress': ('#2563EB', '#E3EDFF'), 'done': ('#16A34A', '#DDF3E5'), 'paused': ('#64748B', '#F1F5F9'),
               'not_started': ('#64748B', '#E8EDF4'), 'cancelled': ('#64748B', '#E8EDF4'),
               'empty': ('#64748B', '#E8EDF4'), 'unknown': ('#7C3AED', '#EFE8FF')}
REFRESH_LABEL = 'Làm mới'
OPEN_LABEL = 'Mở dự án'
_COLS = [3.2, 2.0, 1.7, 1.8, 1.4]


def _share(n: int, total: int) -> str:
    return f'{round(100 * n / total)}%' if total else '—'


def _scope(data, overviews: list[ProjectOverview]) -> None:
    if data.unverified or any(not o.read_complete for o in overviews):
        st.warning(common.INCOMPLETE_LABEL)
    if data.directory_error:
        st.error(data.directory_error)


def _total(overviews: list[ProjectOverview], attr) -> str:
    """Tổng chỉ trên dự án đọc được; có dự án đọc thiếu → "≥ N" (giới hạn dưới), không có dữ liệu → "—"."""
    readable = [o for o in overviews if o.data_state != 'UNAVAILABLE']
    if not readable:
        return '—'
    n = sum(attr(o) for o in readable)
    return f'≥ {n}' if any(not o.read_complete for o in overviews) else str(n)


def _kpis(overviews: list[ProjectOverview], pending: int) -> None:
    n = len(overviews)
    counts = portfolio_counts(overviews)
    due_soon = _total(overviews, lambda o: sum(1 for d in upcoming_due(o, days=7) if d.days_left >= 0))
    rows = [[
        dict(label='Tổng số dự án', value=n, tone='blue', icon_name='folder',
             meta=f'<b>{counts["in_progress"]}</b> đang thực hiện · <b>{counts["done"]}</b> đã hoàn thành'),
        dict(label='Tổng Work Item', value=_total(overviews, lambda o: o.total), tone='indigo', icon_name='database'),
        dict(label='Đã hoàn thành', value=_total(overviews, lambda o: o.counts['completed']), tone='green',
             icon_name='check'),
        dict(label='Đang thực hiện', value=_total(overviews, lambda o: o.counts['started']), tone='orange',
             icon_name='play'),
    ], [
        dict(label='Chưa hoàn thành', value=_total(overviews, lambda o: o.open_count), tone='gray', icon_name='file'),
        dict(label='Quá hạn', value=_total(overviews, lambda o: o.overdue), tone='red', icon_name='history'),
        dict(label='Sắp đến hạn', value=due_soon, tone='violet', icon_name='history', meta='Trong 7 ngày tới'),
        dict(label='Chờ phê duyệt', value=pending, tone='orange', icon_name='bookmark'),
    ]]
    for i, cards in enumerate(rows):
        with st.container(key=f'tm_kpi_row_{i}'):
            for col, c in zip(st.columns(4, gap='medium'), cards):
                with col:
                    ui.html(ui.stat_card(**c))


def _project_cell(o: ProjectOverview) -> str:
    fg, bg = STATUS_ICON[o.status]
    state = o.data_state
    if state == 'UNAVAILABLE':
        sub = 'Chưa đọc được Work Item'
    elif o.total:
        sub = f'{o.total} công việc · {o.open_count} đang mở' + (f' · {o.overdue} quá hạn' if o.overdue else '')
        if state == 'PARTIAL':
            sub += ' · ' + common.INCOMPLETE_LABEL.lower()
    else:
        sub = 'Chưa có Work Item'
    return (f'<div class="tm-proj"><span class="tm-proj__icon" style="background:{bg};color:{fg}">'
            f'{ui.icon("folder", size=20, stroke=2.1)}</span><div><div class="tm-proj__name" title="{ui.esc(o.name)}">'
            f'{ui.esc(o.name)}</div><div class="tm-proj__sub">{ui.esc(sub)}</div></div></div>')


def _deadline_cell(o: ProjectOverview) -> str:
    if not o.deadline:
        return '<span class="tm-cell-muted">Chưa đặt hạn</span>'
    return f'<span class="tm-cell-muted">{ui.esc(common.fmt_date(o.deadline))}</span>'


def _project_table(overviews: list[ProjectOverview], pending: dict[str, int]) -> None:
    with ui.card('ov_projects'):
        ui.html(ui.card_head('Danh sách dự án', 'folder'))
        if not overviews:
            ui.html(ui.empty('Chưa có dự án nào', ''))
            return
        with st.container(key='tm_ov_head'):
            for col, label in zip(st.columns(_COLS, vertical_alignment='center'),
                                  ['Dự án', 'Tiến độ', 'Thời hạn', 'Trạng thái', '']):
                with col:
                    ui.html(f'<span class="tm-th">{ui.esc(label)}</span>')
        for o in overviews:
            with st.container(key=f'tm_ov_row_{ui.safe_key(o.project_id)}'):
                c1, c2, c3, c4, c5 = st.columns(_COLS, vertical_alignment='center')
                color = {'done': '#22A06B', 'paused': '#94A3B8'}.get(o.status, '#2563EB')
                status = ui.badge(o.status_label, o.status_tone, dot=True)
                if pending.get(o.project_id):
                    status += ' ' + ui.badge(f'{pending[o.project_id]} chờ duyệt', 'orange')
                cells = [_project_cell(o), ui.progress(o.progress, color=color), _deadline_cell(o), status]
                for col, cell in zip((c1, c2, c3, c4), cells):
                    with col:
                        ui.html(cell)
                with c5:
                    if st.button(OPEN_LABEL, key=f'tmw_ov_open_{ui.safe_key(o.project_id)}', type='tertiary',
                                 icon=':material/arrow_forward:'):
                        common.open_project(o.project_id)   # sang phạm vi dự án (select_project kiểm tra quyền)


def _overall_progress(overviews: list[ProjectOverview]) -> None:
    readable = [o for o in overviews if o.data_state != 'UNAVAILABLE']
    sums = {g: sum(o.counts[g] for o in readable) for g in GROUP_LABEL}
    unknown = sum(o.unknown for o in readable)
    denom = sum(o.total for o in readable) - sums['cancelled']
    complete = all(o.read_complete for o in overviews) and unknown == 0
    pct = f'{round(100 * sums["completed"] / denom)}%' if denom > 0 and complete else '—'
    segments = [(GROUP_LABEL[g], sums[g], GROUP_COLOR[g]) for g in ('completed', 'started', 'unstarted', 'backlog')]
    if sums['cancelled']:
        segments.append((GROUP_LABEL['cancelled'], sums['cancelled'], GROUP_COLOR['cancelled']))
    if unknown:
        segments.append(('Chưa xác định', unknown, UNKNOWN_COLOR))
    with ui.card('ov_overall'):
        ui.html(ui.card_head('Tiến độ chung', 'chart'))
        ui.html(ui.donut(segments, center_value=pct, center_label='Hoàn thành', size=190))


def _status_donut(overviews: list[ProjectOverview]) -> None:
    counts = portfolio_counts(overviews)
    shown = [k for k in STATUS if counts[k]]
    segments = [(STATUS[k][0], counts[k], STATUS_COLOR[k]) for k in shown]
    with ui.card('ov_by_status'):
        ui.html(ui.card_head('Dự án theo trạng thái', 'chart'))
        ui.html(ui.donut(segments, center_value=len(overviews), center_label='Dự án', size=170))


def _attention(overviews: list[ProjectOverview]) -> None:
    candidates = [o for o in overviews if o.status not in ('done', 'cancelled') and (o.overdue or o.next_due)]
    candidates.sort(key=lambda o: (0 if o.overdue else 1, -o.overdue, o.next_due or o.today))
    with ui.card('ov_attention'):
        ui.html(ui.card_head('Cần chú ý', 'history'))
        if not candidates:
            ui.html(ui.empty('Không có hạn sắp tới', ''))
            return
        out = []
        for o in candidates[:5]:
            if o.overdue:
                badge = ui.badge(f'Quá hạn {o.overdue} việc', 'red')
                sub = f'Hạn gần nhất: {common.fmt_date(o.next_due)}' if o.next_due else 'Có việc đã quá hạn'
            else:
                days = (o.next_due - o.today).days
                badge = ui.badge('Hôm nay' if days == 0 else f'Còn {days} ngày', 'orange' if days <= 7 else 'blue')
                sub = f'Hạn gần nhất: {common.fmt_date(o.next_due)}'
            out.append(f'<div class="tm-attn"><span class="tm-attn__icon">{ui.icon("history", size=18)}</span>'
                       f'<div class="tm-attn__body"><div class="tm-attn__name" title="{ui.esc(o.name)}">'
                       f'{ui.esc(o.name)}</div><div class="tm-attn__sub">{ui.esc(sub)}</div></div>{badge}</div>')
        ui.html(''.join(out))


def render() -> None:
    """Phạm vi 'Tất cả dự án' (workspace mode, chưa chọn dự án)."""
    layout.page_header(None, 'Dashboard', icon_name='folder', breadcrumb=[common.ALL_SCOPE_LABEL])
    force = st.button(REFRESH_LABEL, icon=':material/refresh:', key='tmw_ov_refresh')
    try:
        data = common.workspace_overview(force=force)
    except BackendError as e:
        common.handle_error(e)
        return
    if data.generations:
        common.watch_dashboard_generations(common.get_backend(), data.generations)
    overviews = [build_overview(entry.view) for entry in data.entries]
    pending = {e.project.project_id: e.pending_reviews for e in data.entries}
    _scope(data, overviews)
    ui.html('<div class="tm-header-gap"></div>')
    _kpis(overviews, sum(pending.values()))
    ui.html('<div class="tm-header-gap"></div>')
    left, right = st.columns([2.45, 1], gap='medium')
    with left:
        _project_table(overviews, pending)
        _overall_progress(overviews)
    with right:
        _status_donut(overviews)
        _attention(overviews)
