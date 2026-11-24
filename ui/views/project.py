"""Chi tiết dự án — trang con của Dashboard cho project ĐANG MỞ trong phiên.

Mở project khác từ Dashboard sẽ đổi phiên sang project đó (mapping actor ↔ project phía server) rồi mới vào đây,
nên mọi số liệu đọc bằng đúng quyền của actor trong project. Chỉ đọc: chỉnh sửa project thực hiện trên Plane.
"""
from __future__ import annotations

from datetime import date, datetime, timezone

import streamlit as st

from ui.demo_backend import BackendError
from ui.project_overview import (GROUP_COLOR, GROUP_LABEL, ProjectOverview, build_overview, history_store,
                                 today_clock, upcoming_due)
from ui.views import common, dashboard, layout
from ui.views import ui_kit as ui

MAX_ITEMS = 60
MAX_UPCOMING_DUE = 6
GROUP_TONE = {'completed': 'green', 'started': 'blue', 'unstarted': 'gray', 'backlog': 'orange', 'cancelled': 'gray'}


def due_label(due_date: date, today: date) -> tuple[str, str, str]:
    days_left = (due_date - today).days
    if days_left < 0:
        return f'Quá {-days_left} ngày', '#DC2626', '#B91C1C'
    if days_left == 0:
        return 'Hôm nay', '#D97706', '#92400E'
    if days_left == 1:
        return 'Ngày mai', '#D97706', '#92400E'
    return due_date.strftime('%d/%m'), '#94A3B8', '#475569'


def _share(n: int, total: int) -> str:
    return f'{round(100 * n / total)}%' if total else '0%'


def _kpis(o: ProjectOverview, spark: list[float]) -> None:
    c = o.counts
    cards = [
        dict(label='Tổng số nhiệm vụ', value=o.total, tone='blue', icon_name='folder',
             meta=f'<b>{o.open_count}</b> đang mở · <b>{c["cancelled"]}</b> đã hủy'),
        dict(label='Đang thực hiện', value=c['started'], tone='orange', icon_name='play',
             meta=f'<b>{_share(c["started"], o.total)}</b> tổng nhiệm vụ'),
        dict(label='Hoàn thành', value=c['completed'], tone='green', icon_name='check',
             meta=f'<b>{o.percent}%</b> tiến độ dự án', spark=spark),
        dict(label='Quá hạn', value=o.overdue, tone='red', icon_name='alert',
             meta=f'<b>{c["backlog"] + c["unstarted"]}</b> việc chưa bắt đầu'),
    ]
    with st.container(key='tm_kpi_row'):
        for col, card in zip(st.columns(4, gap='medium'), cards):
            with col:
                ui.html(ui.stat_card(**card))


def _progress_card(o: ProjectOverview, points: list[tuple[str, float]]) -> None:
    segments = [(GROUP_LABEL[g], o.counts[g], GROUP_COLOR[g]) for g in ('completed', 'started', 'unstarted', 'backlog')]
    if o.counts['cancelled']:
        segments.append((GROUP_LABEL['cancelled'], o.counts['cancelled'], GROUP_COLOR['cancelled']))
    if o.unknown:
        segments.append(('Chưa xác định', o.unknown, '#A78BFA'))
    with ui.card('proj_progress'):
        head, legend = st.columns([1.4, 1], vertical_alignment='center')
        with head:
            ui.html(ui.card_head('Tiến độ dự án', 'chart'))
        with legend:
            ui.html(ui.chart_legend([('Thực tế (% hoàn thành)', '#2563EB')]))
        donut_col, line_col = st.columns([1, 1.3], gap='medium')
        with donut_col:
            ui.html(ui.donut(segments, center_value=f'{o.percent}%' if o.progress is not None else '—',
                             center_label='Hoàn thành', size=170))
        with line_col:
            ui.html(ui.line_chart(points, empty_title='Đang thu thập dữ liệu',
                                  empty_body='Tiến độ được chụp lại mỗi ngày khi mở Dashboard hoặc trang dự án.'))


def _info_card(actor, o: ProjectOverview) -> None:
    with ui.card('proj_info'):
        ui.html(ui.card_head('Thông tin dự án', 'info'))
        deadline = common.fmt_date(o.deadline) if o.deadline else 'Chưa đặt hạn'
        if o.days_to_deadline is not None and o.status not in ('done', 'cancelled'):
            d = o.days_to_deadline
            deadline += f' · {"còn " + str(d) + " ngày" if d >= 0 else "trễ " + str(-d) + " ngày"}'
        cycles = ', '.join(c.name for c in o.cycles[-3:]) or 'Chưa có Work Item trong Cycle'
        ui.html(''.join([
            ui.info_row('folder', 'Tên dự án', ui.esc(o.name)),
            ui.info_row('calendar', 'Thời hạn hoàn thành', ui.esc(deadline)),
            ui.info_row('check', 'Trạng thái', ui.badge(o.status_label, o.status_tone, dot=True)),
            ui.info_row('user', 'Vai trò của bạn', ui.esc(f'{actor.taskmate_role.value} · Plane {actor.plane_role}')),
            ui.info_row('cycle', 'Cycle', ui.esc(cycles)),
        ]))
        url = common.plane_project_url(o.project_id)
        if url:
            st.link_button('Mở dự án trên Plane', url, icon=':material/open_in_new:', width='stretch')
        else:
            st.caption('Thông tin dự án chỉ đọc; chỉnh sửa trực tiếp trên Plane.')


def _sprint_card(o: ProjectOverview) -> None:
    with ui.card('proj_sprint'):
        ui.html(ui.card_head('Thống kê theo Cycle', 'cycle', right=ui.chart_legend([('Hoàn thành', '#2563EB'),
                                                                                    ('Còn lại', '#C7D9FB')])))
        ui.html(ui.bar_chart([(c.name, c.completed, c.total - c.completed) for c in o.cycles[-4:]], width=340,
                             height=220))


def _milestones_card(o: ProjectOverview) -> None:
    items = []
    for d in o.upcoming[:3]:
        state = 'late' if d.days_left < 0 else 'todo'
        items.append((d.title, common.fmt_date(d.due_date), state))
    if o.deadline:
        items.append(('Hoàn thành dự án', common.fmt_date(o.deadline), 'done' if o.status == 'done' else 'todo'))
    with ui.card('proj_milestones'):
        ui.html(ui.card_head('Các mốc quan trọng', 'flag', sub='Hạn của Work Item đang mở gần nhất và hạn cuối dự án.'))
        ui.html(ui.milestones(items))


def _activity_feed(res, now: datetime, *, limit: int | None, key: str) -> None:
    items = dashboard.activity_items(res, now, limit=limit)
    with ui.card(key):
        head, link = st.columns([3, 1.3], vertical_alignment='center')
        with head:
            ui.html(ui.card_head('Hoạt động gần đây', 'zap'))
        with link:
            if 'trace' in common.pages():
                st.page_link(common.pages()['trace'], label='Xem tất cả →')
        if not items:
            ui.html(ui.empty('Chưa có hoạt động', 'Đề xuất, phê duyệt và thực thi trong dự án sẽ hiện ở đây.'))
            return
        colors = {'green': '#22A06B', 'red': '#EF4444', 'orange': '#F59E0B', 'violet': '#8B5CF6', 'blue': '#2563EB',
                  'indigo': '#1D4ED8', 'gray': '#94A3B8'}
        rows = ''.join(f'<div class="tm-feed__row"><span class="tm-feed__time">{ui.esc(it["when"])}</span>'
                       f'<span class="tm-feed__dot" style="background:{colors.get(it["tone"], "#94A3B8")}"></span>'
                       f'<span class="tm-feed__text">{it["title"]}</span></div>' for it in items)
        ui.html(f'<div class="tm-feed">{rows}</div>')


def _open_work_item(work_item_id: str) -> None:
    st.session_state[common.WORK_ITEM_SEARCH_KEY] = work_item_id
    st.session_state[common.UPCOMING_DUE_FILTER_KEY] = False
    _reset_work_item_filters()
    common.go('work_items')


def _open_all_upcoming_due() -> None:
    st.session_state[common.WORK_ITEM_SEARCH_KEY] = ''
    st.session_state[common.UPCOMING_DUE_FILTER_KEY] = True
    _reset_work_item_filters()
    common.go('work_items')


def _reset_work_item_filters() -> None:
    for key in (common.WORK_ITEM_STATE_KEY, common.WORK_ITEM_ASSIGNEE_KEY,
                common.WORK_ITEM_CYCLE_KEY, common.WORK_ITEM_PRIORITY_KEY):
        st.session_state[key] = '__all__'


def _upcoming_due_card(wi, project_id: str, today: date) -> None:
    with ui.card('tm_upcoming_due'):
        ui.html('<div class="tm-due-card-title">Sắp đến hạn</div>'
                '<div class="tm-due-card-sub">7 ngày tới, quá hạn xếp đầu</div>')
        items = upcoming_due(wi, project_id, today)[:MAX_UPCOMING_DUE]
        if not items and wi.read_complete:
            ui.html(ui.empty('Không có Work Item nào đến hạn trong 7 ngày tới', ''))
        elif not items:
            ui.html(ui.note('Dữ liệu chưa đầy đủ; danh sách có thể còn thiếu.', 'warn', 'alert'))
        else:
            for item in items:
                assignees = ', '.join(wi.members.get(mid, mid) for mid in item.assignee_ids) or 'Chưa giao'
                label, dot_color, text_color = due_label(item.due_date, today)
                with st.container(key=f'tm_due_row_{ui.safe_key(item.work_item_id)}'):
                    title, due = st.columns([5, 2], vertical_alignment='center', gap='small')
                    with title:
                        if st.button(f'{item.work_item_id} · {item.title}',
                                     key=f'tm_due_open_{ui.safe_key(item.work_item_id)}',
                                     type='tertiary', width='stretch'):
                            _open_work_item(item.work_item_id)
                        ui.html(f'<div class="tm-due-assignee">{ui.esc(assignees)}</div>')
                    with due:
                        ui.html(f'<div class="tm-due-label"><span style="background:{dot_color}"></span>'
                                f'<b style="color:{text_color}">{ui.esc(label)}</b></div>')
        if st.button('Xem tất cả', key='tm_due_all', type='tertiary'):
            _open_all_upcoming_due()


def _work_items_tab(wi, o: ProjectOverview) -> None:
    order = {'started': 0, 'unstarted': 1, 'backlog': 2, None: 3, 'completed': 4, 'cancelled': 5}
    items = sorted(wi.items, key=lambda i: (order.get(o.groups.get(i.work_item_id), 3),
                                            i.due_date or o.today.replace(year=9999), i.title))
    rows = []
    for item in items[:MAX_ITEMS]:
        g = o.groups.get(item.work_item_id)
        due = common.fmt_date(item.due_date) if item.due_date else '—'
        late = item.due_date and item.due_date < o.today and g in ('backlog', 'unstarted', 'started')
        rows.append([
            f'<span class="tm-cell-title">{ui.esc(item.title)}</span>',
            ui.badge(GROUP_LABEL.get(g, 'Chưa xác định'), GROUP_TONE.get(g, 'violet'), dot=True),
            ui.priority_badge(item.priority),
            ui.esc(', '.join(wi.members.get(m, m) for m in item.assignee_ids) or '—'),
            ui.badge(due, 'red') if late else f'<span class="tm-cell-icon">{ui.esc(due)}</span>',
        ])
    with ui.card('proj_items'):
        head, link = st.columns([3, 1.3], vertical_alignment='center')
        with head:
            ui.html(ui.card_head(f'Công việc ({len(wi.items)})', 'list'))
        with link:
            if 'work_items' in common.pages():
                st.page_link(common.pages()['work_items'], label='Mở Work Items →')
        ui.html(ui.table(['Công việc', 'Trạng thái', 'Ưu tiên', 'Người thực hiện', 'Hạn'], rows,
                         empty_text='Dự án chưa có Work Item.'))
        if len(items) > MAX_ITEMS:
            st.caption(f'Hiển thị {MAX_ITEMS}/{len(items)} Work Item — xem đầy đủ ở trang Work Items.')


def _members_tab(wi, o: ProjectOverview) -> None:
    loads = {m.member_id: m for m in o.members}
    member_ids = list(dict.fromkeys([*(mid for mid, _ in wi.assignable_members), *loads]))
    rows = []
    for mid in member_ids:
        load = loads.get(mid)
        name = wi.members.get(mid) or (load.name if load else mid)
        rows.append([
            f'<span class="tm-proj"><span class="tm-avatar tm-avatar--soft">{ui.initials(name)}</span>'
            f'<span class="tm-cell-title">{ui.esc(name)}</span></span>',
            str(load.open_count if load else 0),
            ui.badge(str(load.overdue), 'red') if load and load.overdue else '0',
            str(load.completed if load else 0),
        ])
    with ui.card('proj_members'):
        ui.html(ui.card_head(f'Thành viên ({len(member_ids)})', 'users',
                             sub='Khối lượng việc tính từ Work Item được giao (không gồm việc đã hủy).'))
        ui.html(ui.table(['Thành viên', 'Đang mở', 'Quá hạn', 'Đã hoàn thành'], rows,
                         empty_text='Chưa đọc được danh sách thành viên.'))


def render() -> None:
    actor = common.require_actor()
    st.session_state['current_project_id'] = actor.project_id
    backend, token = common.get_backend(), common.token()
    try:
        dashboard_views = getattr(backend, 'dashboard_views', None)
        if callable(dashboard_views):
            wi, res, rv = dashboard_views(token)
        else:
            wi = backend.get_work_items_view(token)
            res = backend.get_result_view(token)
            rv = backend.get_review_view(token)
    except BackendError as e:
        layout.page_header(actor, actor.project_name, icon_name='folder')
        common.handle_error(e)
        return
    today = today_clock()
    o = build_overview(wi, today=today)
    store = history_store()
    series = []
    if store is not None:
        store.record([o])
        series = store.series([o.project_id], days=30)
    with st.container(key='tm_back'):
        if st.button('← Tất cả dự án', key='tm_project_all_projects', type='secondary'):
            st.session_state['page'] = 'overview'
            common.go('dashboard')
    layout.page_header(actor, o.name, f'{o.total} Work Item · cập nhật {common.fmt_dt(o.fetched_at)}',
                       icon_name='folder', badge_html=ui.badge(o.status_label, o.status_tone, dot=True),
                       breadcrumb=['Tổng quan', o.name])
    if not o.read_complete:
        ui.html(ui.note('<b>Dữ liệu Plane đọc chưa đầy đủ</b> (complete=false) — số liệu có thể thiếu.', 'warn', 'alert'))
    now = datetime.now(timezone.utc)
    overview_tab, items_tab, members_tab, activity_tab = st.tabs(['Tổng quan', 'Công việc', 'Thành viên', 'Hoạt động'])
    with overview_tab:
        _kpis(o, [float(p.completed) for p in series])
        ui.html('<div class="tm-header-gap"></div>')
        with st.container(key='tm_stack_proj_a'):
            left, right = st.columns([2, 1], gap='large')
            with left:
                _progress_card(o, [(p.day.strftime('%d/%m'), p.ratio * 100) for p in series])
            with right:
                _upcoming_due_card(wi, o.project_id, today)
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
            ui.html(ui.timeline(dashboard.activity_items(res, now, limit=40)))
