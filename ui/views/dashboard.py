"""Dashboard — Tổng quan dự án (danh mục mọi project actor được cấu hình + tình trạng từng project).

Mọi số liệu được TÍNH từ dữ liệu đọc qua adapter READ (Plane MOCK hoặc Plane live) và sandbox TaskMate:
- Trạng thái dự án suy ra từ state group của Work Item (xem ui.project_overview.STATUS_RULES);
- Thời hạn dự án = due date muộn nhất của Work Item chưa hủy;
- Xu hướng tiến độ chỉ vẽ từ ảnh chụp TaskMate tự lưu mỗi ngày — chưa đủ 2 ngày thì không vẽ đường.
"""
from __future__ import annotations

from datetime import datetime, timezone

import streamlit as st

from shared.models import ActionStatus, EventEnvelope, EventType
from ui.demo_backend import BackendError, ResultView, ReviewView
from ui.project_overview import (
    GROUP_COLOR,
    GROUP_LABEL,
    STATUS,
    STATUS_RULES,
    ProjectOverview,
    build_overview,
    history_store,
    portfolio_counts,
)
from ui.views import common, layout
from ui.views import ui_kit as ui

MAX_PENDING_ROWS = 5
MAX_ACTIVITY = 6
PAGE_SIZE = 5
SEARCH_KEY = 'tm_dash_search'
PAGE_KEY = 'tm_dash_page'
STATUS_COLOR = {'in_progress': '#2563EB', 'done': '#22A06B', 'paused': '#94A3B8', 'not_started': '#93C5FD',
                'cancelled': '#CBD5E1', 'empty': '#E2E8F0', 'unknown': '#A78BFA'}
STATUS_ICON = {'in_progress': ('#2563EB', '#E3EDFF'), 'done': ('#16A34A', '#DDF3E5'), 'paused': ('#64748B', '#F1F5F9'),
               'not_started': ('#64748B', '#E8EDF4'), 'cancelled': ('#64748B', '#E8EDF4'),
               'empty': ('#64748B', '#E8EDF4'), 'unknown': ('#7C3AED', '#EFE8FF')}


def _share(n: int, total: int) -> str:
    return f'{round(100 * n / total)}%' if total else '0%'


def load_overviews(backend, token: str, current_view) -> list[ProjectOverview]:
    """Overview của mọi project actor truy cập được. Project đang mở dùng lại bản đọc của trang (không đọc lại)."""
    views = backend.project_overview_views(token, current_view=current_view)
    overviews = [build_overview(v) for v in views]
    store = history_store()
    if store is not None:
        store.record(overviews)
    return overviews


# ----------------------------------------------------------------------------- KPI

def _kpis(overviews: list[ProjectOverview]) -> None:
    n = len(overviews)
    counts = portfolio_counts(overviews)
    items = sum(o.total for o in overviews)
    cards = [
        dict(label='Tổng số dự án', value=n, tone='blue', icon_name='folder',
             meta=f'<b>{items}</b> Work Item trên các dự án'),
        dict(label='Đang thực hiện', value=counts['in_progress'], tone='orange', icon_name='play',
             meta=f'<b>{_share(counts["in_progress"], n)}</b> tổng dự án'),
        dict(label='Đã hoàn thành', value=counts['done'], tone='green', icon_name='check',
             meta=f'<b>{_share(counts["done"], n)}</b> tổng dự án'),
        dict(label='Chưa bắt đầu', value=counts['paused'], tone='gray', icon_name='pause',
             meta=f'<b>{_share(counts["paused"], n)}</b> tổng dự án'),
    ]
    with st.container(key='tm_kpi_row'):
        for col, c in zip(st.columns(4, gap='medium'), cards):
            with col:
                ui.html(ui.stat_card(**c))


# ----------------------------------------------------------------------------- bảng dự án

def open_project(project_id: str, current_project_id: str) -> None:
    """Mở trang chi tiết dự án. Project khác → đổi phiên sang project đó (mapping server-side) rồi mở."""
    if project_id == current_project_id:
        st.session_state['current_project_id'] = project_id
        st.session_state['page'] = 'project_dashboard'
        common.go('project')
    else:
        st.session_state['current_project_id'] = project_id
        common.switch_project(project_id, goto='project')


def _project_cell(o: ProjectOverview) -> str:
    fg, bg = STATUS_ICON[o.status]
    if o.total:
        sub = f'{o.total} công việc · {o.open_count} đang mở'
        if o.overdue:
            sub += f' · {o.overdue} quá hạn'
    else:
        sub = 'Chưa có Work Item'
    if not o.read_complete:
        sub += ' · dữ liệu chưa đủ'
    return (f'<div class="tm-proj"><span class="tm-proj__icon" style="background:{bg};color:{fg}">'
            f'{ui.icon("folder", size=20, stroke=2.1)}</span><div><div class="tm-proj__name" title="{ui.esc(o.name)}">'
            f'{ui.esc(o.name)}</div><div class="tm-proj__sub">{ui.esc(sub)}</div></div></div>')


def _deadline_cell(o: ProjectOverview) -> str:
    if not o.deadline:
        return '<span class="tm-cell-muted">Chưa đặt hạn</span>'
    return f'<span class="tm-cell-icon">{ui.icon("calendar", size=16)}{ui.esc(common.fmt_date(o.deadline))}</span>'


_COLS = [3.3, 2.1, 1.7, 1.8, 1.4]


def _project_table(overviews: list[ProjectOverview], current_project_id: str) -> None:
    with ui.card('dash_projects'):
        head, search = st.columns([1.4, 1], vertical_alignment='center')
        with head:
            ui.html(ui.card_head('Danh sách dự án', 'folder'))
        with search:
            query = st.text_input('Tìm dự án', key=SEARCH_KEY, placeholder='Tìm kiếm dự án...',
                                  label_visibility='collapsed', icon=':material/search:')
        q = ' '.join((query or '').casefold().split())
        rows = [o for o in overviews if not q or q in o.name.casefold()]
        if not rows:
            ui.html(ui.empty('Không tìm thấy dự án', 'Thử từ khóa khác.' if q else
                             'Chưa có project nào được cấu hình cho tài khoản này.'))
            return
        pages = max(1, -(-len(rows) // PAGE_SIZE))
        page = min(max(1, int(st.session_state.get(PAGE_KEY, 1))), pages)
        start = (page - 1) * PAGE_SIZE
        with st.container(key='tm_ptable'):
            with st.container(key='tm_phead'):
                for col, label in zip(st.columns(_COLS, vertical_alignment='center'),
                                      ['Dự án', 'Tiến độ', 'Thời hạn hoàn thành', 'Trạng thái', 'Thao tác']):
                    with col:
                        ui.html(f'<span class="tm-th">{ui.esc(label)}</span>')
            for o in rows[start:start + PAGE_SIZE]:
                with st.container(key=f'tm_prow_{ui.safe_key(o.project_id)}'):
                    c1, c2, c3, c4, c5 = st.columns(_COLS, vertical_alignment='center')
                    color = {'done': '#22A06B', 'paused': '#94A3B8'}.get(o.status, '#2563EB')
                    cells = [_project_cell(o),
                             ui.progress(o.progress, color=color) if o.total else '<span class="tm-cell-muted">—</span>',
                             _deadline_cell(o), ui.badge(o.status_label, o.status_tone, dot=True)]
                    for col, cell in zip((c1, c2, c3, c4), cells):
                        with col:
                            ui.html(cell)
                    with c5:
                        if st.button('Xem chi tiết', key=f'tm_proj_open_{ui.safe_key(o.project_id)}', type='tertiary',
                                     icon=':material/arrow_forward:', icon_position='right'):
                            open_project(o.project_id, current_project_id)
        foot, nav = st.columns([2, 1.4], vertical_alignment='center')
        foot.caption(f'Hiển thị {start + 1}–{min(start + PAGE_SIZE, len(rows))} / {len(rows)} dự án')
        if pages > 1:
            with nav:
                buttons = st.columns(min(pages, 5) + 2, gap='small')
                if buttons[0].button('', icon=':material/chevron_left:', key='tm_dash_prev', disabled=page == 1):
                    st.session_state[PAGE_KEY] = page - 1
                    st.rerun()
                for i, num in enumerate(range(1, min(pages, 5) + 1), start=1):
                    if buttons[i].button(str(num), key=f'tm_dash_pg_{num}',
                                         type='primary' if num == page else 'secondary'):
                        st.session_state[PAGE_KEY] = num
                        st.rerun()
                if buttons[-1].button('', icon=':material/chevron_right:', key='tm_dash_next', disabled=page == pages):
                    st.session_state[PAGE_KEY] = page + 1
                    st.rerun()


# ----------------------------------------------------------------------------- biểu đồ

def _overall_progress(overviews: list[ProjectOverview]) -> None:
    sums = {g: sum(o.counts[g] for o in overviews) for g in GROUP_LABEL}
    unknown = sum(o.unknown for o in overviews)
    denom = sum(o.total for o in overviews) - sums['cancelled']
    pct = f'{round(100 * sums["completed"] / denom)}%' if denom > 0 else '—'
    segments = [(GROUP_LABEL[g], sums[g], GROUP_COLOR[g]) for g in ('completed', 'started', 'unstarted', 'backlog')]
    if sums['cancelled']:
        segments.append((GROUP_LABEL['cancelled'], sums['cancelled'], GROUP_COLOR['cancelled']))
    if unknown:
        segments.append(('Chưa xác định', unknown, '#A78BFA'))
    with ui.card('dash_overall'):
        ui.html(ui.card_head('Tổng quan tiến độ dự án', 'chart', sub='Work Item trên mọi dự án theo nhóm trạng thái.'))
        ui.html(ui.donut(segments, center_value=pct, center_label='Tổng tiến độ', size=190))


def _trend(overviews: list[ProjectOverview]) -> None:
    store = history_store()
    series = store.series([o.project_id for o in overviews], days=28) if store is not None else []
    points = [(p.day.strftime('%d/%m'), p.ratio * 100) for p in series]
    with ui.card('dash_trend'):
        ui.html(ui.card_head('Xu hướng tiến độ', 'activity', sub='Tỉ lệ hoàn thành chung theo ngày (28 ngày gần nhất).'))
        ui.html(ui.line_chart(points, empty_title='Đang thu thập dữ liệu',
                              empty_body='TaskMate lưu ảnh chụp tiến độ mỗi ngày khi mở Dashboard; '
                                         'biểu đồ xuất hiện từ ngày thứ hai.'))


def _status_donut(overviews: list[ProjectOverview]) -> None:
    counts = portfolio_counts(overviews)
    shown = [k for k in STATUS if counts[k] or k in ('in_progress', 'done', 'paused')]
    segments = [(STATUS[k][0], counts[k], STATUS_COLOR[k]) for k in shown]
    with ui.card('dash_by_status'):
        ui.html(ui.card_head('Tiến độ dự án theo trạng thái', 'chart'))
        ui.html(ui.donut(segments, center_value=len(overviews), center_label='Dự án', size=170))


def _attention(overviews: list[ProjectOverview], current_project_id: str) -> None:
    candidates = [o for o in overviews if o.status not in ('done', 'cancelled') and (o.overdue or o.next_due)]
    candidates.sort(key=lambda o: (0 if o.overdue else 1, -o.overdue, o.next_due or o.today))
    with ui.card('dash_attention'):
        ui.html(ui.card_head('Dự án sắp tới cần chú ý', 'calendar'))
        if not candidates:
            ui.html(ui.empty('Không có hạn sắp tới', 'Chưa có Work Item đang mở nào có hạn hoàn thành.'))
            return
        out = []
        for o in candidates[:4]:
            if o.overdue:
                badge = ui.badge(f'Quá hạn {o.overdue} việc', 'red')
                sub = f'Hạn gần nhất: {common.fmt_date(o.next_due)}' if o.next_due else 'Có việc đã quá hạn'
            else:
                days = (o.next_due - o.today).days
                badge = ui.badge('Hôm nay' if days == 0 else f'Còn {days} ngày', 'orange' if days <= 7 else 'blue')
                sub = f'Hạn gần nhất: {common.fmt_date(o.next_due)}'
            out.append(f'<div class="tm-attn"><span class="tm-attn__icon">{ui.icon("calendar", size=18)}</span>'
                       f'<div class="tm-attn__body"><div class="tm-attn__name" title="{ui.esc(o.name)}">'
                       f'{ui.esc(o.name)}</div><div class="tm-attn__sub">{ui.esc(sub)}</div></div>{badge}</div>')
        ui.html(''.join(out))


def _quick_actions() -> None:
    with ui.card('dash_quick'):
        ui.html(ui.card_head('Thao tác nhanh', 'zap'))
        cols = st.columns(3, gap='small')
        actions = [('Tạo task', 'add_task', 'new'), ('Báo cáo', 'bar_chart', 'reports'),
                   ('Tiến độ', 'monitoring', 'project')]
        for col, (label, icon_name, target) in zip(cols, actions):
            with col:
                if st.button(label, icon=f':material/{icon_name}:', key=f'tm_quick_{target}', width='stretch'):
                    if target == 'new':
                        common.new_workspace_session()
                    else:
                        common.go(target)


# ----------------------------------------------------------------------------- phê duyệt & hoạt động (dùng chung)

def _pending_card(rv: ReviewView, now: datetime) -> None:
    rows, total = [], 0
    for g in rv.groups:
        if g.review.status != 'PENDING':
            continue
        for av in g.actions:
            if av.action.status != ActionStatus.PENDING_REVIEW:
                continue
            total += 1
            if len(rows) >= MAX_PENDING_ROWS:
                continue
            a = av.action
            rows.append([
                ui.icon('file', size=18, color='#94A3B8'),
                ui.op_badge(a.operation),
                f'<span class="tm-cell-title">{ui.esc(common.action_title(av))}</span>',
                ui.badge(a.source_feature.value, 'indigo'),
                ui.badge(av.required_role.value, 'violet' if av.required_role.value != 'MEMBER' else 'blue'),
                f'<span class="tm-cell-icon">{ui.icon("clock", size=16)}{ui.esc(ui.remaining(g.review.expires_at, now=now))}</span>',
            ])
    with ui.card('dash_pending'):
        head, link = st.columns([3, 1], vertical_alignment='center')
        with head:
            ui.html(ui.card_head(f'Đề xuất chờ phê duyệt ({total})', 'bookmark'))
        with link:
            if 'review' in common.pages():
                st.page_link(common.pages()['review'], label='Xem tất cả →')
        ui.html(ui.table(['', 'Hành động', 'Tên đề xuất', 'Nguồn', 'Vai trò duyệt', 'Thời hạn'], rows,
                         empty_text='Không có đề xuất nào đang chờ phê duyệt.'))
        if total > MAX_PENDING_ROWS:
            st.caption(f'Hiển thị {MAX_PENDING_ROWS}/{total} đề xuất — xem tất cả ở trang Phê duyệt.')


def activity_item(e: EventEnvelope, now: datetime) -> dict | None:
    """Chuyển một EventEnvelope (§10.2) thành mục timeline. Bỏ qua sự kiện kỹ thuật (tool call, step)."""
    p, t = e.payload, e.event_type
    when = ui.rel_time(e.occurred_at, now=now)
    aid = ui.esc(e.action_id or p.get('action_id') or '')
    if t == EventType.AGENT_RUN_FINISHED:
        wait, stop = p.get('wait_state'), p.get('stop_reason')
        if wait == 'PENDING_REVIEW':
            item = ('sparkles', 'violet', 'Agent đã lập đề xuất Work Item từ cuộc trò chuyện')
        elif wait == 'WAIT_USER':
            item = ('bot', 'orange', 'Agent hỏi lại để làm rõ yêu cầu')
        elif stop == 'BLOCKED':
            item = ('alert', 'red', 'Agent dừng — F07 chặn đề xuất')
        elif stop in ('READ_FAILED', 'LIMIT_REACHED', 'LLM_UNAVAILABLE'):
            item = ('alert', 'red', f'Agent dừng ({ui.esc(stop)})')
        else:
            item = ('bot', 'blue', 'Agent trả lời câu hỏi (chỉ đọc)')
        return dict(icon=item[0], tone=item[1], title=item[2], meta=f'AI Workspace • {when}', when=when)
    if t == EventType.F06_REVIEW:
        d = p.get('decision')
        if not d:
            return dict(icon='clock', tone='orange', meta=f'Phê duyệt • {when}', when=when,
                        title=f'Đề xuất “{ui.esc(p.get("title") or aid)}” đang chờ phê duyệt')
        label = {'APPROVE': ('check', 'green', 'Đã duyệt'), 'REJECT': ('x', 'red', 'Đã từ chối'),
                 'EDIT': ('edit', 'indigo', 'Đã sửa (EDIT)')}.get(d, ('info', 'gray', ui.esc(d)))
        return dict(icon=label[0], tone=label[1], meta=f'Phê duyệt • {when}', when=when,
                    title=f'{label[2]} action {aid} (rev {ui.esc(p.get("revision"))})')
    if t == EventType.F07_VALIDATION:
        phase = ui.esc(p.get('phase') or '')
        if p.get('passed'):
            return dict(icon='shield', tone='green', meta=f'Trace & Audit • {when}', when=when,
                        title=f'Kiểm tra chính sách F07 đạt ({phase})')
        rules = ui.esc(', '.join(p.get('policy_rule_ids') or []))
        return dict(icon='alert', tone='red', meta=f'Trace & Audit • {when}', when=when,
                    title=f'F07 chặn ({phase}): {rules}')
    if t == EventType.F08_EXECUTION:
        result = p.get('result') or ''
        tone = ui.STATUS_TONE.get(result, 'gray')
        executor = 'Executor' if common.is_live_plane() else 'Executor MOCK'
        return dict(icon='layers', tone=tone, meta=f'Work Items • {when}', when=when,
                    title=f'{executor}: {ui.esc(result)} · {ui.esc(p.get("plane_work_item_id") or aid)}')
    if t == EventType.F03_RECOMMENDATION:
        n = len(p.get('candidate_ids') or [])  # payload chuẩn §10.2 (observability.f03_payload)
        return dict(icon='user', tone='violet', meta=f'AI Workspace • {when}', when=when,
                    title=f'F03 gợi ý {n} ứng viên')
    return None


def activity_items(res: ResultView, now: datetime, limit: int | None = MAX_ACTIVITY) -> list[dict]:
    items = []
    for e in reversed(res.trace_events):
        it = activity_item(e, now)
        if it is not None:
            items.append(it)
        if limit is not None and len(items) >= limit:
            break
    return items


def _activity_card(res: ResultView, now: datetime) -> None:
    with ui.card('dash_activity'):
        head, link = st.columns([3, 1.3], vertical_alignment='center')
        with head:
            ui.html(ui.card_head('Hoạt động gần đây', 'zap'))
        with link:
            if 'trace' in common.pages():
                st.page_link(common.pages()['trace'], label='Xem tất cả →')
        ui.html(ui.timeline(activity_items(res, now)))


# ----------------------------------------------------------------------------- trang

def render() -> None:
    actor = common.require_actor()
    layout.page_header(actor, 'Tổng quan dự án', 'Theo dõi tiến độ và quản lý các dự án của bạn.',
                       icon_name='folder')
    backend, token = common.get_backend(), common.token()
    try:
        # Agent runtime: các view dùng CHUNG một bản đọc Plane của lần dựng trang này (không đọc lại members/cycles).
        dashboard_views = getattr(backend, 'dashboard_views', None)
        if callable(dashboard_views):
            wi, _res, rv = dashboard_views(token)
        else:
            wi = backend.get_work_items_view(token)
            rv = backend.get_review_view(token)
        overviews = load_overviews(backend, token, wi)
    except BackendError as e:
        common.handle_error(e)
        return
    now = datetime.now(timezone.utc)
    if any(not o.read_complete for o in overviews):
        ui.html(ui.note('<b>Một số dự án đọc chưa đầy đủ</b> (complete=false) — số liệu có thể thiếu, '
                        'không dùng để kết luận “không có”.', 'warn', 'alert'))
    _kpis(overviews)
    ui.html('<div class="tm-header-gap"></div>')
    with st.container(key='tm_stack_dash'):
        left, right = st.columns([2.45, 1], gap='medium')
        with left:
            _project_table(overviews, actor.project_id)
            charts_left, charts_right = st.columns([1, 1.25], gap='medium')
            with charts_left:
                _overall_progress(overviews)
            with charts_right:
                _trend(overviews)
            _pending_card(rv, now)
        with right:
            _status_donut(overviews)
            _attention(overviews, actor.project_id)
            _quick_actions()
    st.caption(f'Cách xác định trạng thái dự án — {STATUS_RULES} Thời hạn dự án = hạn muộn nhất của Work Item chưa hủy. '
               f'Đề xuất chờ phê duyệt thuộc dự án đang mở: {actor.project_name}.')
