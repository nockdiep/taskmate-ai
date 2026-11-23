"""Dashboard — tổng quan dự án (bố cục theo ảnh reference).

Mọi số liệu được TÍNH từ dữ liệu mock hiện có: Plane MOCK (Work Item, qua adapter READ) và sandbox TaskMate
(ProposedAction, review, trace). Không có dữ liệu lịch sử → KHÔNG hiển thị % tăng/giảm 7 ngày hay sparkline.
"""
from __future__ import annotations

from datetime import datetime, timezone

import streamlit as st

from shared.models import ActionStatus, EventEnvelope, EventType, is_due_date_in_past
from ui.demo_backend import BackendError, ResultView, ReviewView, WorkItemsView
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


def _kpis(wi: WorkItemsView, res: ResultView, rv: ReviewView, now: datetime) -> None:
    total = len(wi.items)
    known = wi.done_states_known
    closed = sum(1 for w in wi.items if w.state_id in wi.done_state_ids) if known else 0
    open_items = [w for w in wi.items if w.state_id not in wi.done_state_ids] if known else []
    unassigned = sum(1 for w in open_items if not w.assignee_ids) if known else 0
    overdue = sum(1 for w in open_items if w.due_date and is_due_date_in_past(w.due_date, now=now)) if known else 0
    pending = [av for av in res.actions if av.action.status == ActionStatus.PENDING_REVIEW]
    decidable = sum(len(g.decidable_ids) for g in rv.groups if g.review.status == 'PENDING')
    open_reviews = sum(1 for g in rv.groups if g.review.status == 'PENDING')
    attention = sum(1 for av in res.actions if av.action.status in ATTENTION)

    cards = [
        dict(label='Work Items', value=total, tone='blue', icon_name='layers',
             ratio=_pct(closed, total) if known else None,
             meta=(f'<b>{len(open_items)}</b> đang mở · <b>{closed}</b> đã đóng' if known
                   else 'Chưa có contract nhóm trạng thái open/closed')),
        dict(label='Chưa giao', value=unassigned if known else '—', tone='violet', icon_name='user',
             ratio=_pct(unassigned, len(open_items)) if known else None,
             meta=(f'trong <b>{len(open_items)}</b> Work Item đang mở' if known else 'Không suy đoán khi thiếu state group')),
        dict(label='Chờ phê duyệt', value=len(pending), tone='orange', icon_name='clock',
             ratio=_pct(len(pending), len(res.actions)),
             meta=f'<b>{decidable}</b> bạn đủ quyền duyệt · <b>{open_reviews}</b> review mở'),
        dict(label='Cần xử lý', value=(overdue + attention) if known else attention, tone='green',
             icon_name='alert', ratio=None,
             meta=(f'<b>{overdue}</b> Work Item quá hạn · <b>{attention}</b> action cần kiểm tra' if known
                   else f'Work Item overdue chưa xác định · <b>{attention}</b> action cần kiểm tra')),
    ]
    with st.container(key='tm_kpi_row'):
        for col, c in zip(st.columns(4, gap='medium'), cards):
            with col:
                ui.html(ui.kpi_card(**c))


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
        plane_label = 'Plane live' if common.is_live_plane() else 'Plane MOCK'
        ui.html(ui.card_head('Tình trạng Work Items', 'chart',
                             sub=f'Theo trạng thái trên {plane_label} (đọc qua adapter READ).'))
        ui.html(ui.donut(segments, center_value=len(wi.items), center_label='Work Items'))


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
                ui.icon('file', size=18, color='#9095B0'),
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
                st.page_link(common.pages()['review'], label='Xem chi tiết →')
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
        return dict(icon=item[0], tone=item[1], title=item[2], meta=f'AI Workspace • {when}')
    if t == EventType.F06_REVIEW:
        d = p.get('decision')
        if not d:
            return dict(icon='clock', tone='orange', meta=f'Phê duyệt • {when}',
                        title=f'Đề xuất “{ui.esc(p.get("title") or aid)}” đang chờ phê duyệt')
        label = {'APPROVE': ('check', 'green', 'Đã duyệt'), 'REJECT': ('x', 'red', 'Đã từ chối'),
                 'EDIT': ('edit', 'indigo', 'Đã sửa (EDIT)')}.get(d, ('info', 'gray', ui.esc(d)))
        return dict(icon=label[0], tone=label[1], meta=f'Phê duyệt • {when}',
                    title=f'{label[2]} action {aid} (rev {ui.esc(p.get("revision"))})')
    if t == EventType.F07_VALIDATION:
        phase = ui.esc(p.get('phase') or '')
        if p.get('passed'):
            return dict(icon='shield', tone='green', meta=f'Trace & Audit • {when}',
                        title=f'Kiểm tra chính sách F07 đạt ({phase})')
        rules = ui.esc(', '.join(p.get('policy_rule_ids') or []))
        return dict(icon='alert', tone='red', meta=f'Trace & Audit • {when}', title=f'F07 chặn ({phase}): {rules}')
    if t == EventType.F08_EXECUTION:
        result = p.get('result') or ''
        tone = ui.STATUS_TONE.get(result, 'gray')
        return dict(icon='layers', tone=tone, meta=f'Work Items • {when}',
                    title=f'Executor MOCK: {ui.esc(result)} · {ui.esc(p.get("plane_work_item_id") or aid)}')
    if t == EventType.F03_RECOMMENDATION:
        n = len(p.get('candidate_ids') or [])  # payload chuẩn §10.2 (observability.f03_payload)
        return dict(icon='user', tone='violet', meta=f'AI Workspace • {when}', title=f'F03 gợi ý {n} ứng viên')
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


def render() -> None:
    actor = common.require_actor()
    layout.page_header(actor, 'Chào mừng đến với TaskMate AI 👋',
                       'Trợ lý AI hỗ trợ tạo, quản lý và phân công Work Item theo ngữ cảnh dự án.')
    backend, token = common.get_backend(), common.token()
    try:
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
    now = datetime.now(timezone.utc)
    if not wi.read_complete:
        ui.html(ui.note('<b>Dữ liệu Plane đọc chưa đầy đủ</b> (complete=false) — số liệu có thể thiếu, '
                        'không dùng để kết luận “không có”.', 'warn', 'alert'))

    _kpis(wi, res, rv, now)
    with st.container(key='tm_stack_dash'):
        left, right = st.columns([1.72, 1], gap='medium')
        with left:
            _status_card(wi)
            _pending_card(rv, now)
        with right:
            _activity_card(res, now)
    st.caption(f'Nguồn: {wi.provenance} · đọc lúc {common.fmt_dt(wi.fetched_at)}. Số liệu tính từ dữ liệu mock '
               'hiện có; không có lịch sử nên không hiển thị xu hướng 7 ngày.')
