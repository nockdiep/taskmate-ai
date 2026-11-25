"""Lịch sử — đề xuất đã được quyết định (duyệt / từ chối / hết hạn) và các phiên AI Workspace trước đó.

Khi người dùng duyệt hoặc từ chối bản nháp trong AI Workspace, đề xuất rời khỏi Workspace và được tra cứu ở đây.
Dữ liệu lấy từ result view của dự án đang mở (F06 approvals + Execution bền); không có nút quyết định ở trang này.
"""
from __future__ import annotations

from datetime import datetime

import streamlit as st

from shared.models import ActionStatus
from ui.components import ui_kit as kit
from ui.demo_backend import ActionView, BackendError
from ui.views import common, layout
from ui.views import ui_kit as ui

OPEN_STATUSES = {ActionStatus.DRAFT, ActionStatus.VALIDATED, ActionStatus.PENDING_REVIEW}
APPROVED = {ActionStatus.APPROVED, ActionStatus.EXECUTING, ActionStatus.SUCCESS, ActionStatus.PARTIAL_SUCCESS,
            ActionStatus.UNKNOWN_RESULT, ActionStatus.RECONCILING, ActionStatus.RETRY_ALLOWED,
            ActionStatus.NEEDS_MANUAL_CHECK, ActionStatus.FAILED}
ATTENTION = {ActionStatus.PARTIAL_SUCCESS, ActionStatus.UNKNOWN_RESULT, ActionStatus.RECONCILING,
             ActionStatus.NEEDS_MANUAL_CHECK, ActionStatus.FAILED, ActionStatus.INVALIDATED}
FILTERS = {'all': 'Tất cả', 'approved': 'Đã duyệt', 'rejected': 'Đã từ chối', 'other': 'Hết hạn / vô hiệu'}
FILTER_KEY = 'tm_history_filter'
SHOWN = 30


def decided(actions: list[ActionView]) -> list[ActionView]:
    """Đề xuất đã rời trạng thái chờ duyệt, mới quyết định nhất trước."""
    done = [av for av in actions if av.action.status not in OPEN_STATUSES]

    def when(av: ActionView):
        return max((a.decided_at for a in av.approvals), default=av.action.created_at)
    return sorted(done, key=when, reverse=True)


def _bucket(av: ActionView) -> str:
    s = av.action.status
    if s in APPROVED:
        return 'approved'
    if s == ActionStatus.REJECTED:
        return 'rejected'
    return 'other'


def _kpis(items: list[ActionView]) -> None:
    statuses = [av.action.status for av in items]
    cards = [
        ('Đã duyệt', sum(s in APPROVED for s in statuses), 'success', 'Các đề xuất đã được duyệt'),
        ('Đã tạo trên Plane', statuses.count(ActionStatus.SUCCESS), 'primary', 'Executor đã ghi và đọc lại'),
        ('Đã từ chối', statuses.count(ActionStatus.REJECTED), 'danger', 'Không thực thi'),
        ('Cần kiểm tra', sum(s in ATTENTION for s in statuses), 'warning', 'Lỗi hoặc kết quả chưa rõ'),
    ]
    with st.container(key='tm_history_kpis'):
        for col, (label, value, tone, hint) in zip(st.columns(4, gap='medium'), cards):
            with col:
                kit.kpi_card(label, value, hint=hint, tone=tone)


def _row(av: ActionView, actor) -> None:
    a = av.action
    last = max(av.approvals, key=lambda x: x.decided_at, default=None)
    who = ''
    if last is not None:
        who = 'bạn' if last.actor_id == actor.actor_id else 'thành viên khác'
        when = f'{common.fmt_dt(last.decided_at)} · quyết định bởi {who}'
    else:
        when = f'Tạo lúc {common.fmt_dt(a.created_at)}'
    plane_id = av.execution.plane_work_item_id if av.execution is not None else None
    status_text = common.STATUS_LABEL.get(a.status.value, a.status.value)
    tone = {'SUCCESS': 'success', 'REJECTED': 'danger', 'PARTIAL_SUCCESS': 'warning',
            'FAILED': 'danger', 'PENDING_REVIEW': 'warning'}.get(a.status.value, 'neutral')
    facts = [kit.status_badge(status_text, tone), ui.badge(common.OP_LABEL.get(a.operation.value, a.operation.value),
                                                            'blue')]
    if av.assignee_names:
        facts.append(f'<span class="tm-cell-icon">{ui.icon("user", size=15)}{ui.esc(", ".join(av.assignee_names))}</span>')
    if plane_id:
        facts.append(f'<span class="tm-cell-icon">{ui.icon("link", size=15)}Plane {ui.esc(plane_id)}</span>')
    trace_id = av.trace_id
    with st.container(border=True, key=f'tm_history_row_{ui.safe_key(a.action_id)}'):
        text, details, trace = st.columns([4, 1.1, 1.1], vertical_alignment='center')
        with text:
            ui.html(f'<div class="tm-sum"><span class="tm-sum__icon">{ui.icon("history", size=18)}</span>'
                    f'<div class="tm-sum__body"><div class="tm-hist__title">{ui.esc(common.action_title(av))}</div>'
                    f'<div class="tm-proposal__meta">{"".join(facts)}</div>'
                    f'<div class="tm-cell-muted">TaskMate AI · Đề xuất · {ui.esc(when)}</div></div></div>')
        with details:
            if st.button('Xem chi tiết', key=f'tm_hist_open_{a.action_id}', type='secondary',
                         icon=':material/arrow_forward:', icon_position='right'):
                common.open_proposal(a.action_id)
        with trace:
            if st.button('Mở trace', key=f'tm_hist_trace_{a.action_id}', type='tertiary',
                         disabled=not trace_id, icon=':material/receipt_long:'):
                from ui.views.trace import QUERY_KEY
                st.session_state[QUERY_KEY] = trace_id
                common.go('trace')


def _sessions(backend) -> None:
    list_sessions = getattr(backend, 'list_workspace_sessions', None)
    if not callable(list_sessions):
        return
    try:
        sessions = list_sessions(common.token())
    except BackendError as exc:
        common.handle_error(exc)
        return
    with kit.section_card('Phiên làm việc', 'Các cuộc hội thoại với AI trong phiên đăng nhập này.',
                          key='history_sessions'):
        if not sessions:
            kit.empty_state('Chưa có phiên', 'Bắt đầu ở AI Workspace.', key='history_sessions_empty')
            return
        for s in sessions:
            name, btn = st.columns([4, 1.3], vertical_alignment='center')
            with name:
                badge = ui.badge('Đang mở', 'green', dot=True) if s.is_active else ''
                ui.html(f'<div class="tm-attn__name" title="{ui.esc(s.title)}">{ui.esc(s.title)}</div>'
                        f'<div class="tm-attn__sub">{ui.esc(ui.rel_time(s.updated_at))} {badge}</div>')
            with btn:
                if st.button('Mở lại', key=f'tm_hist_sess_{s.session_id}', type='tertiary',
                             icon=':material/arrow_forward:', icon_position='right'):
                    common.open_workspace_session(s.session_id)


def render() -> None:
    actor = common.require_actor()
    backend = common.get_backend()
    layout.page_header(
        actor, 'Lịch sử', 'Các đề xuất đã xử lý và phiên AI Workspace.',
        actions=[
            {'label': 'AI Workspace', 'key': 'tm_history_workspace', 'type': 'primary',
             'page': 'chat', 'icon': 'chat'},
            {'label': 'ⓘ', 'key': 'tm_history_info', 'icon': 'info',
             'popover': 'Lịch sử chỉ hiển thị đề xuất đã được quyết định. Tên người duyệt được giới hạn theo quyền '
                        'hiển thị; dữ liệu chi tiết của từng quyết định có thể mở trong Trace & Audit.'},
        ],
    )
    try:
        res = backend.get_result_view(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    items = decided(res.actions)
    _kpis(items)
    with st.container(key='tm_history_stack'):
        left, right = st.columns([2.3, 1], gap='medium')
        with left:
            with kit.section_card('Hoạt động theo ngày', f'{len(items)} đề xuất đã xử lý.', key='history_feed'):
                choice = st.selectbox('Lọc hoạt động', list(FILTERS), format_func=FILTERS.get, key=FILTER_KEY)
                shown = [av for av in items if choice == 'all' or _bucket(av) == choice]
                if not shown:
                    kit.empty_state('Chưa có hoạt động phù hợp', 'Thay đổi bộ lọc để xem thêm.',
                                    key='history_filtered_empty')
                grouped: dict[str, list[ActionView]] = {}
                for av in shown[:SHOWN]:
                    when = max((approval.decided_at for approval in av.approvals),
                               default=av.action.created_at)
                    local_date = when.astimezone(common.BUSINESS_TIMEZONE).date()
                    grouped.setdefault(local_date.strftime('%Y-%m-%d'), []).append(av)
                for day, day_items in grouped.items():
                    label = datetime.strptime(day, '%Y-%m-%d').strftime('%d/%m/%Y')
                    with kit.section_card(label, key=f'history_day_{day}'):
                        for av in day_items:
                            _row(av, actor)
                if len(shown) > SHOWN:
                    st.caption(f'Hiển thị {SHOWN}/{len(shown)} hoạt động mới nhất.')
        with right:
            _sessions(backend)
