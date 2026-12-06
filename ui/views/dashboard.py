"""Dashboard — tổng quan dự án (bố cục theo ảnh reference).

Mọi số liệu được TÍNH từ dữ liệu mock hiện có: Plane MOCK (Work Item, qua adapter READ) và sandbox TaskMate
(ProposedAction, review, trace). Không có dữ liệu lịch sử → KHÔNG hiển thị % tăng/giảm 7 ngày hay sparkline.
"""
from __future__ import annotations

from datetime import datetime, timezone

import streamlit as st

from shared.models import ActionStatus, EventEnvelope, EventType, is_due_date_in_past
from ui.demo_backend import BackendError, ResultView, ReviewView, WorkItemsView
from ui.project_overview import build_overview, upcoming_due
from ui.views import common, layout
from ui.views import ui_kit as ui

# Action cần người kiểm tra/xử lý tiếp (trạng thái có sẵn trong schema 1.2.0).
ATTENTION = (ActionStatus.PARTIAL_SUCCESS, ActionStatus.UNKNOWN_RESULT, ActionStatus.NEEDS_MANUAL_CHECK,
             ActionStatus.RECONCILING, ActionStatus.FAILED, ActionStatus.INVALIDATED)
_OPEN_COLORS = ['#2F5BEA', '#8B5CF6', '#C4B5FD', '#6366F1', '#A78BFA']
_DONE_COLORS = ['#8FCBF7', '#DADDE6', '#BAE6FD']
MAX_PENDING_ROWS = 5
MAX_ACTIVITY = 6


def _pct(a: int, b: int) -> float | None:
    return (a / b) if b else None


def data_state(wi: WorkItemsView) -> str:
    """COMPLETE | PARTIAL (đọc được một phần) | UNAVAILABLE (chưa đọc được Work Item nào) | EMPTY (dự án thật sự trống)."""
    if wi.read_complete:
        return 'EMPTY' if not wi.items else 'COMPLETE'
    return 'PARTIAL' if wi.items else 'UNAVAILABLE'


def _count(value: int, state: str) -> object:
    """Không hiển thị 0 như một kết luận khi dữ liệu dự án chưa đọc đầy đủ."""
    return '—' if state in ('PARTIAL', 'UNAVAILABLE') and not value else value


# (key nút — giữ key cũ để không phá điều hướng/test, nhãn đọc màn hình, trang, query)
_KPI_LINKS = [
    ('tm_dash_work', 'Mở danh sách toàn bộ công việc', 'work_items', {'scope': 'all'}),
    ('tm_dash_unassigned', 'Mở danh sách công việc chưa phân công', 'work_items', {'scope': 'unassigned'}),
    ('tm_dash_review', 'Mở trang Phê duyệt, lọc nhóm đang chờ xét duyệt', 'review', {'scope': 'pending'}),
    ('tm_dash_overdue', 'Mở danh sách công việc quá hạn', 'work_items', {'scope': 'overdue'}),
]


def _kpis(wi: WorkItemsView, res: ResultView, rv: ReviewView, now: datetime) -> None:
    total = len(wi.items)
    known = wi.done_states_known
    state = data_state(wi)
    closed = sum(1 for w in wi.items if w.state_id in wi.done_state_ids) if known else 0
    open_items = [w for w in wi.items if w.state_id not in wi.done_state_ids] if known else []
    unassigned = sum(1 for w in open_items if not w.assignee_ids) if known else 0
    overdue = sum(1 for w in open_items if w.due_date and is_due_date_in_past(w.due_date, now=now)) if known else 0
    pending = [av for g in rv.groups for av in g.pending_actions]
    decidable = sum(len(g.decidable_ids) for g in rv.groups if g.review.status == 'PENDING')
    open_reviews = sum(1 for g in rv.groups if g.review.status == 'PENDING')
    attention = sum(1 for av in res.actions if av.action.status in ATTENTION)

    partial = state in ('PARTIAL', 'UNAVAILABLE')
    wi_meta = (f'<b>{len(open_items)}</b> đang mở · <b>{closed}</b> đã đóng' if known
               else 'Chưa phân loại được đang mở / đã đóng')
    cards = [
        dict(label='Work Items', value=_count(total, state), tone='blue', icon_name='layers',
             ratio=_pct(closed, total) if known and not partial else None,
             meta=('Chưa tải đầy đủ dữ liệu dự án' if partial else wi_meta)),
        dict(label='Chưa giao', value=_count(unassigned, state) if known else '—', tone='violet', icon_name='user',
             ratio=_pct(unassigned, len(open_items)) if known and not partial else None,
             meta=(f'trong <b>{len(open_items)}</b> Work Item đang mở' if known
                   else 'Chưa xác định được nhóm trạng thái công việc')),
        dict(label='Chờ phê duyệt', value=len(pending), tone='orange', icon_name='clock',
             ratio=_pct(len(pending), len(res.actions)),
             meta=f'<b>{decidable}</b> bạn đủ quyền duyệt · <b>{open_reviews}</b> nhóm đang chờ'),
        dict(label='Cần xử lý', value=(overdue + attention) if known else attention, tone='green',
             icon_name='alert', ratio=None,
             meta=(f'<b>{overdue}</b> công việc quá hạn · <b>{attention}</b> đề xuất cần kiểm tra' if known
                   else f'<b>{attention}</b> đề xuất cần kiểm tra lại')),
    ]
    # Chỉ card có handler + dữ liệu thật mới bấm được (không tạo tương tác giả).
    clickable = [True, known, True, known]
    with st.container(key='tm_kpi_row'):
        for i, (col, c) in enumerate(zip(st.columns(4, gap='medium'), cards)):
            key, label, page, query = _KPI_LINKS[i]
            linked = clickable[i] and page in common.pages()
            with col, st.container(key=f'tm_kpi_card_{i}' if linked else f'tm_kpi_static_{i}'):
                ui.html(ui.kpi_card(**c))
                # Nút thật phủ toàn bộ card (CSS) → bấm card / Tab + Enter đều điều hướng; nhãn dành cho đọc màn hình.
                if linked and st.button(label, key=key, help=label):
                    common.go(page, **query)


def _status_card(wi: WorkItemsView) -> None:
    names = dict(wi.states)
    counts: dict[str, int] = {}
    for w in wi.items:
        counts[w.state_id or ''] = counts.get(w.state_id or '', 0) + 1
    open_ids = [sid for sid, _ in reversed(wi.states) if sid not in wi.done_state_ids]
    done_ids = [sid for sid, _ in wi.states if sid in wi.done_state_ids]
    segments = []
    for i, sid in enumerate(open_ids):
        segments.append((names[sid], counts.get(sid, 0), _OPEN_COLORS[i % len(_OPEN_COLORS)]))
    for i, sid in enumerate(done_ids):
        segments.append((names[sid], counts.get(sid, 0), _DONE_COLORS[i % len(_DONE_COLORS)]))
    other = sum(n for sid, n in counts.items() if sid not in names)
    if other:
        segments.append(('Khác (không rõ trạng thái)', other, '#E5E7EB'))
    with ui.card('dash_status'):
        plane_label = 'Plane' if common.is_live_plane() else 'Plane (mô phỏng)'
        ui.html(ui.card_head('Tình trạng Work Items', 'chart', sub=plane_label))
        state = data_state(wi)
        if state == 'UNAVAILABLE':     # không vẽ biểu đồ rỗng như thể dự án không có việc
            ui.html(ui.empty('Chưa tải được danh sách công việc',
                             'Biểu đồ sẽ hiển thị khi đọc được dữ liệu dự án. Hãy tải lại trang.'))
            return
        if state == 'EMPTY':
            ui.html(ui.empty('Dự án chưa có công việc nào', 'Tạo công việc đầu tiên từ AI Workspace.'))
            return
        if state == 'PARTIAL':
            st.caption('Biểu đồ dựa trên phần dữ liệu đã đọc được — có thể thiếu công việc.')
        ui.html(ui.donut(segments, center_value=len(wi.items), center_label='Work Items'))
        if wi.done_states_known and 'work_items' in common.pages():
            left, right = st.columns(2)
            if left.button('Xem công việc đang mở', key='tm_dash_open'):
                common.go('work_items', scope='open')
            if right.button('Xem công việc đã đóng', key='tm_dash_closed'):
                common.go('work_items', scope='closed')


def _pending_card(rv: ReviewView, now: datetime) -> None:
    rows, proposals, total = [], [], 0
    for g in rv.groups:
        if g.review.status != 'PENDING':
            continue
        for av in g.pending_actions:
            total += 1
            if len(rows) >= MAX_PENDING_ROWS:
                continue
            a = av.action
            proposals.append(av)
            rows.append([
                ui.icon('file', size=18, color='#9095B0'),
                ui.op_badge(a.operation),
                f'<span class="tm-cell-title">{ui.esc(common.action_title(av))}</span>',
                ui.badge(av.required_role.value, 'violet' if av.required_role.value != 'MEMBER' else 'blue'),
                f'<span class="tm-cell-icon">{ui.icon("clock", size=16)}{ui.esc(ui.remaining(g.review.expires_at, now=now))}</span>',
            ])
    with ui.card('dash_pending'):
        head, link = st.columns([3, 1], vertical_alignment='center')
        with head:
            ui.html(ui.card_head(f'Đề xuất chờ phê duyệt ({total})', 'bookmark'))
        with link:
            if 'review' in common.pages():
                st.page_link(common.pages()['review'], label='Xem chi tiết →')
        ui.html(ui.table(['', 'Hành động', 'Tên đề xuất', 'Vai trò duyệt', 'Thời hạn'], rows,
                         empty_text='Không có đề xuất nào đang chờ phê duyệt.'))
        if 'proposal' in common.pages():
            for av in proposals:
                if st.button(f'Chi tiết · {common.action_title(av)}', key=f'tm_dash_detail_{av.action.action_id}'):
                    common.open_proposal(av.action.action_id, origin='dashboard')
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
            item = ('sparkles', 'violet', 'TaskMate AI đã lập đề xuất công việc, đang chờ phê duyệt')
        elif wait == 'WAIT_USER':
            item = ('bot', 'orange', 'Agent hỏi lại để làm rõ yêu cầu')
        elif stop == 'BLOCKED':
            item = ('alert', 'red', 'Đề xuất chưa đạt kiểm tra an toàn')
        elif stop in ('READ_FAILED', 'LIMIT_REACHED', 'LLM_UNAVAILABLE'):
            item = ('alert', 'red', 'Yêu cầu chưa thể hoàn tất — hãy kiểm tra thông báo trong AI Workspace')
        else:
            item = ('bot', 'blue', 'Agent trả lời câu hỏi (chỉ đọc)')
        return dict(icon=item[0], tone=item[1], title=item[2], meta=f'AI Workspace • {when}')
    if t == EventType.F06_REVIEW:
        d = p.get('decision')
        if not d:
            return dict(icon='clock', tone='orange', meta=f'Phê duyệt • {when}',
                        title=f'Đề xuất “{ui.esc(p.get("title") or aid)}” đang chờ phê duyệt')
        label = {'APPROVE': ('check', 'green', 'Đã duyệt'), 'REJECT': ('x', 'red', 'Đã từ chối'),
                 'EDIT': ('edit', 'indigo', 'Đã sửa')}.get(d, ('info', 'gray', 'Đã ghi nhận quyết định'))
        return dict(icon=label[0], tone=label[1], meta=f'Phê duyệt • {when}',
                    title=f'{label[2]} đề xuất')
    if t == EventType.F07_VALIDATION:
        phase = ui.esc(p.get('phase') or '')
        if p.get('passed'):
            return dict(icon='shield', tone='green', meta=f'Kiểm tra an toàn • {when}',
                        title='Đề xuất đã đạt kiểm tra an toàn')
        return dict(icon='alert', tone='red', meta=f'Kiểm tra an toàn • {when}',
                    title='Đề xuất chưa đạt kiểm tra an toàn')
    if t == EventType.F08_EXECUTION:
        result = p.get('result') or ''
        tone = ui.STATUS_TONE.get(result, 'gray')
        return dict(icon='layers', tone=tone, meta=f'Work Items • {when}',
                    title=f'Kết quả thực thi: {common.STATUS_LABEL.get(result, ui.esc(result))}')
    if t == EventType.F03_RECOMMENDATION:
        n = len(p.get('candidate_ids') or [])  # payload chuẩn §10.2 (observability.f03_payload)
        return dict(icon='user', tone='violet', meta=f'AI Workspace • {when}', title=f'Đã gợi ý {n} ứng viên')
    return None


def _activity_card(res: ResultView, now: datetime) -> None:
    items = []
    for e in reversed(res.trace_events):
        it = activity_item(e, now)
        if it is not None:
            items.append(it)
        if len(items) >= MAX_ACTIVITY:
            break
    with ui.card('dash_activity'):
        head, link = st.columns([3, 1.3], vertical_alignment='center')
        with head:
            ui.html(ui.card_head('Hoạt động gần đây', 'history'))
        with link:
            if 'trace' in common.pages():
                st.page_link(common.pages()['trace'], label='Xem tất cả →')
        ui.html(ui.timeline(items))


def _cycle_card(wi: WorkItemsView) -> None:
    """Tiến độ theo Cycle — tính từ CÙNG bản đọc `wi` của trang (không đọc Plane thêm)."""
    ov = build_overview(wi)
    with ui.card('dash_cycles'):
        ui.html(ui.card_head('Tiến độ theo Cycle', 'chart', sub='Hoàn thành / còn lại theo Cycle (không tính việc hủy).'))
        if data_state(wi) == 'UNAVAILABLE':
            ui.html(ui.empty('Chưa tải được danh sách công việc', 'Biểu đồ sẽ hiển thị khi đọc được dữ liệu dự án.'))
            return
        if ov.unknown:
            st.caption(f'{ov.unknown} công việc chưa xác định được nhóm trạng thái — không tính là hoàn thành.')
        ui.html(ui.bar_chart([(c.name, c.completed, c.total - c.completed) for c in ov.cycles]))
        ui.html(ui.chart_legend([('Hoàn thành', '#2563EB'), ('Còn lại', '#C7D9FB')]))
        if data_state(wi) == 'PARTIAL':
            st.caption('Dựa trên phần dữ liệu đã đọc được — có thể thiếu công việc.')


def _upcoming_card(wi: WorkItemsView) -> None:
    """Việc còn mở sắp đến hạn (7 ngày) hoặc đã quá hạn — từ CÙNG bản đọc `wi`."""
    ov = build_overview(wi)
    items = upcoming_due(ov, days=7)
    with ui.card('dash_upcoming'):
        ui.html(ui.card_head('Sắp đến hạn', 'history', sub='Việc còn mở có hạn trong 7 ngày tới hoặc đã quá hạn.'))
        if data_state(wi) == 'UNAVAILABLE':
            ui.html(ui.empty('Chưa tải được danh sách công việc', 'Danh sách sẽ hiển thị khi đọc được dữ liệu dự án.'))
            return
        if not items:
            ui.html(ui.empty('Không có việc sắp đến hạn', 'Không có Work Item đang mở nào có hạn trong 7 ngày tới.'))
        else:
            out = []
            for d in items[:6]:
                late = d.days_left < 0
                badge = ui.badge(f'Quá hạn {-d.days_left} ngày' if late else
                                 ('Hôm nay' if d.days_left == 0 else f'Còn {d.days_left} ngày'),
                                 'red' if late else ('orange' if d.days_left <= 2 else 'blue'))
                out.append(f'<div class="tm-attn"><span class="tm-attn__icon">{ui.icon("history", size=18)}</span>'
                           f'<div class="tm-attn__body"><div class="tm-attn__name" title="{ui.esc(d.title)}">'
                           f'{ui.esc(d.title)}</div><div class="tm-attn__sub">Hạn {ui.esc(common.fmt_date(d.due_date))}'
                           f'</div></div>{badge}</div>')
            ui.html(''.join(out))
        if items and 'work_items' in common.pages() and st.button('Xem trong Work Items', key='tm_dash_due_soon'):
            common.go('work_items', scope='due_soon')
        if data_state(wi) == 'PARTIAL':
            st.caption('Dựa trên phần dữ liệu đã đọc được — có thể thiếu công việc.')


def render() -> None:
    # Workspace mode (bản redesign): một mục Dashboard — 'Tất cả dự án' → tổng hợp; một dự án → chi tiết dự án.
    if common.is_workspace_mode():
        from ui.views import overview, project_dashboard
        if common.is_all_scope():
            overview.render()
        else:
            project_dashboard.render(common.require_actor())
        return
    actor = common.require_actor()
    layout.page_header(actor, 'Chào mừng đến với TaskMate AI 👋', actor.project_name, icon_name='dashboard')
    backend, token = common.get_backend(), common.token()
    read_generations = getattr(backend, 'dashboard_generations', None)
    generations = read_generations([actor.project_id]) if callable(read_generations) else {}
    try:
        with st.spinner('Đang tải dữ liệu dự án…'):
            # Agent runtime: ba view dùng CHUNG một bản đọc Plane của lần dựng trang này (không đọc lại members/cycles).
            dashboard_views = getattr(backend, 'dashboard_views', None)
            if callable(dashboard_views):
                wi, res, rv = dashboard_views(token)
            else:
                wi = backend.get_work_items_view(token)
                res = backend.get_result_view(token)
                rv = backend.get_review_view(token)
    except BackendError as e:
        common.handle_error(e)
        return
    if generations:
        common.watch_dashboard_generations(backend, generations)
    now = datetime.now(timezone.utc)
    # Không giữ snapshot dữ liệu dự án trong session UI: thiết kế hiện tại chỉ cho UI giữ token opaque.
    if data_state(wi) == 'PARTIAL':
        ui.html(ui.note('<b>Chưa tải đầy đủ dữ liệu dự án.</b> Số liệu bên dưới có thể thiếu — không dùng để kết '
                        'luận dự án không có công việc.', 'warn', 'alert'))
    elif data_state(wi) == 'UNAVAILABLE':
        ui.html(ui.note('<b>Chưa thể tải danh sách công việc của dự án.</b> Đây không có nghĩa là dự án trống. '
                        'Hãy tải lại trang sau ít giây.', 'error', 'alert'))
    if data_state(wi) in ('PARTIAL', 'UNAVAILABLE'):
        st.button('Tải lại dữ liệu', key='tm_dash_reload', icon=':material/refresh:')   # rerun = đọc lại một lần

    _kpis(wi, res, rv, now)
    with st.container(key='tm_stack_dash'):
        left, right = st.columns([1.72, 1], gap='medium')
        with left:
            _status_card(wi)
            _pending_card(rv, now)
            _cycle_card(wi)
        with right:
            _upcoming_card(wi)
            _activity_card(res, now)
    st.caption(f'Cập nhật lúc {common.fmt_dt(wi.fetched_at)}.')
