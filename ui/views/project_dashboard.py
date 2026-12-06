"""Dashboard chi tiết dự án (workspace mode, phạm vi MỘT dự án) — bố cục theo trang dự án của bản redesign.

Dữ liệu: dashboard_views(token) của dự án đang mở — một bản đọc Plane cho cả trang (không đọc lại). Chỉ đọc:
không ghi Plane, không tạo đề xuất. Không vẽ xu hướng (chưa có dữ liệu lịch sử thật). Dữ liệu đọc thiếu được ghi rõ.
"""
from __future__ import annotations

from datetime import date, datetime, timezone

import streamlit as st

from ui.components.sidebar import role_label
from ui.demo_backend import BackendError
from ui.project_overview import (GROUP_COLOR, GROUP_LABEL, UNKNOWN_COLOR, ProjectOverview, build_overview,
                                 item_group, upcoming_due)
from ui.views import common, dashboard, layout
from ui.views import ui_kit as ui

MAX_ITEMS = 60
MAX_UPCOMING_DUE = 6
GROUP_TONE = {'completed': 'green', 'started': 'blue', 'unstarted': 'gray', 'backlog': 'orange', 'cancelled': 'gray'}
FEED_COLOR = {'green': '#22A06B', 'red': '#EF4444', 'orange': '#F59E0B', 'violet': '#8B5CF6', 'blue': '#2563EB',
              'indigo': '#1D4ED8', 'gray': '#94A3B8'}


def due_label(due_date: date, today: date) -> tuple[str, str]:
    days_left = (due_date - today).days
    if days_left < 0:
        return f'Quá {-days_left} ngày', 'red'
    if days_left == 0:
        return 'Hôm nay', 'orange'
    if days_left == 1:
        return 'Ngày mai', 'orange'
    return due_date.strftime('%d/%m'), 'gray'


def _share(n: int, total: int) -> str:
    return f'{round(100 * n / total)}%' if total else '—'


def _num(value: int, o: ProjectOverview) -> object:
    """Không hiển thị 0 như kết luận khi dữ liệu dự án chưa đọc đầy đủ."""
    return None if o.data_state in ('PARTIAL', 'UNAVAILABLE') and not value else value


def _kpis(o: ProjectOverview) -> None:
    c = o.counts
    pct = f'{round(o.progress * 100)}%' if o.progress is not None else '—'
    cards = [
        dict(label='Tổng số nhiệm vụ', value=_num(o.total, o), tone='blue', icon_name='folder',
             meta=f'<b>{o.open_count}</b> đang mở · <b>{c["cancelled"]}</b> đã hủy'),
        dict(label='Đang thực hiện', value=_num(c['started'], o), tone='orange', icon_name='play',
             meta=f'<b>{_share(c["started"], o.total)}</b> tổng nhiệm vụ'),
        dict(label='Hoàn thành', value=_num(c['completed'], o), tone='green', icon_name='check',
             meta=f'<b>{pct}</b> tiến độ dự án'),
        dict(label='Quá hạn', value=_num(o.overdue, o), tone='red', icon_name='history',
             meta=f'<b>{c["unstarted"]}</b> chưa bắt đầu · <b>{c["backlog"]}</b> Backlog'),
    ]
    # Mỗi thẻ → Work Items với ĐÚNG phạm vi đã đếm (ui.project_overview.scope_matches, cùng định nghĩa build_overview).
    scopes = [('all', 'Mở tất cả công việc'), ('started', 'Lọc công việc đang thực hiện'),
              ('completed', 'Lọc công việc đã hoàn thành'), ('overdue', 'Lọc công việc quá hạn')]
    linked = 'work_items' in common.pages() and o.data_state != 'UNAVAILABLE'
    with st.container(key='tm_kpi_row'):
        for i, (col, card, (scope, label)) in enumerate(zip(st.columns(4, gap='medium'), cards, scopes)):
            with col, st.container(key=f'tm_kpi_card_project_{i}' if linked else f'tm_kpi_static_project_{i}'):
                ui.html(ui.stat_card(**card))
                if linked and st.button(label, key=f'tm_project_kpi_{scope}', help=label):
                    common.go('work_items', scope=scope)
    if linked:
        extra = [('cancelled', 'Đã hủy', c['cancelled']), ('unstarted', 'Chưa bắt đầu', c['unstarted']),
                 ('backlog', 'Backlog', c['backlog'])]
        for col, (scope, label, n) in zip(st.columns(len(extra)), extra):
            if col.button(f'{label}: {_num(n, o) if _num(n, o) is not None else "—"}',
                          key=f'tm_project_kpi_{scope}', width='stretch', help=f'Lọc công việc: {label}'):
                common.go('work_items', scope=scope)


def _progress_card(o: ProjectOverview) -> None:
    segments = [(GROUP_LABEL[g], o.counts[g], GROUP_COLOR[g]) for g in ('completed', 'started', 'unstarted', 'backlog')]
    if o.counts['cancelled']:
        segments.append((GROUP_LABEL['cancelled'], o.counts['cancelled'], GROUP_COLOR['cancelled']))
    if o.unknown:
        segments.append(('Chưa xác định', o.unknown, UNKNOWN_COLOR))
    with ui.card('proj_progress'):
        ui.html(ui.card_head('Tiến độ dự án', 'chart'))
        if o.data_state == 'UNAVAILABLE':
            ui.html(ui.empty('Chưa tải được danh sách công việc', ''))
            return
        ui.html(ui.donut(segments, center_value=f'{round(o.progress * 100)}%' if o.progress is not None else '—',
                         center_label='Hoàn thành', size=190))


def _info_card(actor, o: ProjectOverview) -> None:
    with ui.card('proj_info'):
        ui.html(ui.card_head('Thông tin dự án', 'info'))
        deadline = common.fmt_date(o.deadline) if o.deadline else 'Chưa đặt hạn'
        if o.deadline and o.status not in ('done', 'cancelled'):
            d = (o.deadline - o.today).days
            deadline += f' · {"còn " + str(d) + " ngày" if d >= 0 else "trễ " + str(-d) + " ngày"}'
        cycles = ', '.join(c.name for c in o.cycles[-3:]) or 'Chưa có Work Item trong Cycle'
        ui.html(''.join([
            ui.info_row('folder', 'Tên dự án', ui.esc(o.name)),
            ui.info_row('history', 'Thời hạn hoàn thành', ui.esc(deadline)),
            ui.info_row('check', 'Trạng thái', ui.badge(o.status_label, o.status_tone, dot=True)),
            ui.info_row('user', 'Vai trò của bạn', ui.esc(f'{role_label(actor)} · Plane {actor.plane_role}')),
            ui.info_row('activity', 'Cycle', ui.esc(cycles)),
        ]))


def _sprint_card(o: ProjectOverview) -> None:
    with ui.card('proj_sprint'):
        ui.html(ui.card_head('Thống kê theo Cycle', 'chart',
                             right=ui.chart_legend([('Hoàn thành', '#2563EB'), ('Còn lại', '#C7D9FB')])))
        ui.html(ui.bar_chart([(c.name, c.completed, c.total - c.completed) for c in o.cycles[-4:]], width=340,
                             height=220))


def _milestones_card(o: ProjectOverview) -> None:
    items = [(d.title, common.fmt_date(d.due_date), 'late' if d.days_left < 0 else 'todo') for d in o.upcoming[:3]]
    if o.deadline:
        items.append(('Hoàn thành dự án', common.fmt_date(o.deadline), 'done' if o.status == 'done' else 'todo'))
    with ui.card('proj_milestones'):
        ui.html(ui.card_head('Các mốc quan trọng', 'bookmark',
                             sub='Hạn của Work Item đang mở gần nhất và hạn cuối dự án.'))
        ui.html(ui.milestones(items))


def activity_rows(res, now: datetime, limit: int | None) -> list[dict]:
    """Mục hoạt động dựng bằng dashboard.activity_item (baseline) + thời gian tương đối."""
    out = []
    for e in reversed(res.trace_events):
        it = dashboard.activity_item(e, now)
        if it is not None:
            out.append({**it, 'when': ui.rel_time(e.occurred_at, now=now)})
        if limit is not None and len(out) >= limit:
            break
    return out


def _activity_feed(res, now: datetime, *, limit: int | None, key: str) -> None:
    items = activity_rows(res, now, limit)
    with ui.card(key):
        head, link = st.columns([3, 1.3], vertical_alignment='center')
        with head:
            ui.html(ui.card_head('Hoạt động gần đây', 'activity'))
        with link:
            if 'trace' in common.pages():
                st.page_link(common.pages()['trace'], label='Xem tất cả →')
        if not items:
            ui.html(ui.empty('Chưa có hoạt động', ''))
            return
        rows = ''.join(f'<div class="tm-feed__row"><span class="tm-feed__time">{ui.esc(it["when"])}</span>'
                       f'<span class="tm-feed__dot" style="background:{FEED_COLOR.get(it["tone"], "#94A3B8")}"></span>'
                       f'<span class="tm-feed__text">{it["title"]}</span></div>' for it in items)
        ui.html(f'<div class="tm-feed">{rows}</div>')


def _upcoming_due_card(wi, o: ProjectOverview) -> None:
    with ui.card('tm_upcoming_due'):
        ui.html(ui.card_head('Sắp đến hạn', 'history', sub='7 ngày tới, quá hạn xếp đầu.'))
        items = upcoming_due(o, days=7)[:MAX_UPCOMING_DUE]
        if o.data_state == 'UNAVAILABLE':
            ui.html(ui.empty('Chưa tải được danh sách công việc', ''))
            return
        if not items:
            ui.html(ui.empty('Không có Work Item nào đến hạn trong 7 ngày tới', ''))
        by_id = {i.work_item_id: i for i in wi.items}
        out = []
        for d in items:
            item = by_id.get(d.work_item_id)
            assignees = ', '.join(wi.members.get(m, m) for m in (item.assignee_ids if item else [])) or 'Chưa giao'
            label, tone = due_label(d.due_date, o.today)
            out.append(f'<div class="tm-attn"><span class="tm-attn__icon">{ui.icon("history", size=18)}</span>'
                       f'<div class="tm-attn__body"><div class="tm-attn__name" title="{ui.esc(d.title)}">'
                       f'{ui.esc(d.title)}</div><div class="tm-attn__sub">{ui.esc(assignees)}</div></div>'
                       f'{ui.badge(label, tone)}</div>')
        ui.html(''.join(out))
        if items and 'work_items' in common.pages() and st.button('Xem tất cả', key='tm_due_all', type='tertiary'):
            common.go('work_items', scope='due_soon')


def _work_items_tab(wi, o: ProjectOverview) -> None:
    order = {'started': 0, 'unstarted': 1, 'backlog': 2, None: 3, 'completed': 4, 'cancelled': 5}
    groups = {i.work_item_id: item_group(i, wi) for i in wi.items}
    items = sorted(wi.items, key=lambda i: (order.get(groups[i.work_item_id], 3),
                                            i.due_date or date.max, i.title))
    rows = []
    for item in items[:MAX_ITEMS]:
        g = groups[item.work_item_id]
        due = common.fmt_date(item.due_date) if item.due_date else '—'
        late = item.due_date and item.due_date < o.today and g in ('backlog', 'unstarted', 'started')
        rows.append([
            f'<span class="tm-cell-title">{ui.esc(item.title)}</span>',
            ui.badge(GROUP_LABEL.get(g, 'Chưa xác định'), GROUP_TONE.get(g, 'violet'), dot=True),
            ui.priority_badge(item.priority),
            ui.esc(', '.join(wi.members.get(m, m) for m in item.assignee_ids) or '—'),
            ui.badge(due, 'red') if late else f'<span class="tm-cell-muted">{ui.esc(due)}</span>',
        ])
    with ui.card('proj_items'):
        head, link = st.columns([3, 1.3], vertical_alignment='center')
        with head:
            ui.html(ui.card_head(f'Công việc ({len(wi.items)})', 'file'))
        with link:
            if 'work_items' in common.pages():
                st.page_link(common.pages()['work_items'], label='Mở Work Items →')
        ui.html(ui.table(['Công việc', 'Trạng thái', 'Ưu tiên', 'Người thực hiện', 'Hạn'], rows,
                         empty_text='Chưa đọc được Work Item.' if o.data_state == 'UNAVAILABLE'
                         else 'Dự án chưa có Work Item.'))
        if len(items) > MAX_ITEMS:
            st.caption(f'Hiển thị {MAX_ITEMS}/{len(items)} Work Item — xem đầy đủ ở trang Work Items.')


def _members_tab(wi, o: ProjectOverview) -> None:
    loads = {m.member_id: m for m in o.members}
    member_ids = list(dict.fromkeys([*(mid for mid, _ in wi.assignable_members), *loads]))
    rows = []
    for mid in member_ids:
        load = loads.get(mid)
        name = wi.members.get(mid) or (load.name if load else mid)
        rows.append([f'<span class="tm-cell-title">{ui.esc(name)}</span>',
                     str(load.open_count if load else 0),
                     ui.badge(str(load.overdue), 'red') if load and load.overdue else '0',
                     str(load.completed if load else 0)])
    with ui.card('proj_members'):
        ui.html(ui.card_head(f'Thành viên ({len(member_ids)})', 'user'))
        ui.html(ui.table(['Thành viên', 'Đang mở', 'Quá hạn', 'Đã hoàn thành'], rows,
                         empty_text='Chưa đọc được danh sách thành viên.'))


def render(actor) -> None:
    backend, token = common.get_backend(), common.token()
    read_generations = getattr(backend, 'dashboard_generations', None)
    generations = read_generations([actor.project_id]) if callable(read_generations) else {}
    try:
        with st.spinner('Đang tải dữ liệu dự án…'):
            dashboard_views = getattr(backend, 'dashboard_views', None)
            if callable(dashboard_views):
                wi, res, rv = dashboard_views(
                    token,
                    include_plane_writes=False,
                )
            else:
                wi, res, rv = (backend.get_work_items_view(token), backend.get_result_view(token),
                               backend.get_review_view(token))
    except BackendError as e:
        layout.page_header(actor, actor.project_name, icon_name='folder')
        common.handle_error(e)
        return
    if generations:
        common.watch_dashboard_generations(backend, generations)
    o = build_overview(wi)
    with st.container(key='tm_back'):
        if st.button(f'← {common.ALL_SCOPE_LABEL}', key='tm_project_all_projects', type='secondary'):
            common.open_all_scope()
    layout.page_header(actor, o.name, icon_name='folder', badge_html=ui.badge(o.status_label, o.status_tone, dot=True),
                       breadcrumb=['Dashboard', o.name])
    if o.data_state == 'PARTIAL':
        st.warning(common.INCOMPLETE_LABEL)
    elif o.data_state == 'UNAVAILABLE':
        st.error('Chưa tải được danh sách công việc.')
    if st.button('Làm mới', key='tm_dash_reload', icon=':material/refresh:'):
        st.rerun()
    now = datetime.now(timezone.utc)
    overview_tab, items_tab, members_tab, activity_tab = st.tabs(['Tổng quan', 'Công việc', 'Thành viên', 'Hoạt động'])
    with overview_tab:
        _kpis(o)
        ui.html('<div class="tm-header-gap"></div>')
        left, right = st.columns([2, 1], gap='large')
        with left:
            _progress_card(o)
        with right:
            _upcoming_due_card(wi, o)
        left, right = st.columns([2.2, 1], gap='medium')
        with left:
            _activity_feed(res, now, limit=5, key='proj_activity')
        with right:
            _info_card(actor, o)
            _sprint_card(o)
        _milestones_card(o)
        dashboard._pending_card(rv, now)
    with items_tab:
        _work_items_tab(wi, o)
    with members_tab:
        _members_tab(wi, o)
    with activity_tab:
        with ui.card('proj_timeline'):
            ui.html(ui.card_head('Lịch sử hoạt động', 'history'))
            ui.html(ui.timeline(activity_rows(res, now, 40)))
