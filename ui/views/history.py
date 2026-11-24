"""Lịch sử — đề xuất đã được quyết định (duyệt / từ chối / hết hạn) và các phiên AI Workspace trước đó.

Khi người dùng duyệt hoặc từ chối bản nháp trong AI Workspace, đề xuất rời khỏi Workspace và được tra cứu ở đây.
Dữ liệu lấy từ result view của dự án đang mở (F06 approvals + Execution bền); không có nút quyết định ở trang này.
"""
from __future__ import annotations

import streamlit as st

from shared.models import ActionStatus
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
        dict(label='Đã duyệt', value=sum(s in APPROVED for s in statuses), tone='blue', icon_name='check',
             meta='Đề xuất được phê duyệt'),
        dict(label='Đã tạo trên Plane', value=statuses.count(ActionStatus.SUCCESS), tone='green', icon_name='layers',
             meta='Executor đã ghi và đọc lại'),
        dict(label='Đã từ chối', value=statuses.count(ActionStatus.REJECTED), tone='red', icon_name='x',
             meta='Không thực thi'),
        dict(label='Cần kiểm tra', value=sum(s in ATTENTION for s in statuses), tone='orange', icon_name='alert',
             meta='Lỗi / chưa rõ kết quả / vô hiệu'),
    ]
    with st.container(key='tm_kpi_row'):
        for col, c in zip(st.columns(4, gap='medium'), cards):
            with col:
                ui.html(ui.stat_card(**c))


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
    facts = [common.status_label_badge(a.status), ui.badge(common.OP_LABEL.get(a.operation.value, a.operation.value),
                                                            'blue')]
    if av.assignee_names:
        facts.append(f'<span class="tm-cell-icon">{ui.icon("user", size=15)}{ui.esc(", ".join(av.assignee_names))}</span>')
    if plane_id:
        facts.append(f'<span class="tm-cell-icon">{ui.icon("link", size=15)}Plane {ui.esc(plane_id)}</span>')
    with ui.card(f'hist_{a.action_id}'):
        text, btn = st.columns([5, 1.2], vertical_alignment='center')
        with text:
            ui.html(f'<div class="tm-sum"><span class="tm-sum__icon">{ui.icon("history", size=18)}</span>'
                    f'<div class="tm-sum__body"><div class="tm-hist__title">{ui.esc(common.action_title(av))}</div>'
                    f'<div class="tm-proposal__meta">{"".join(facts)}</div>'
                    f'<div class="tm-cell-muted">{ui.esc(when)}</div></div></div>')
        with btn:
            if st.button('Xem chi tiết', key=f'tm_hist_open_{a.action_id}', type='tertiary',
                         icon=':material/arrow_forward:', icon_position='right'):
                common.open_proposal(a.action_id)


def _sessions(backend) -> None:
    list_sessions = getattr(backend, 'list_workspace_sessions', None)
    if not callable(list_sessions):
        return
    try:
        sessions = list_sessions(common.token())
    except BackendError:
        return
    with ui.card('hist_sessions'):
        ui.html(ui.card_head('Phiên làm việc', 'chat', sub='Các cuộc hội thoại với AI trong phiên đăng nhập này.'))
        if not sessions:
            ui.html(ui.empty('Chưa có phiên', 'Bắt đầu ở AI Workspace.'))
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
    layout.page_header(actor, 'Lịch sử', 'Đề xuất đã được duyệt hoặc từ chối và các phiên làm việc với AI.',
                       icon_name='history')
    try:
        res = backend.get_result_view(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    items = decided(res.actions)
    _kpis(items)
    ui.html('<div class="tm-header-gap"></div>')
    with st.container(key='tm_stack_hist'):
        left, right = st.columns([2.3, 1], gap='medium')
        with left:
            head, pick = st.columns([2, 1], vertical_alignment='center')
            with head:
                ui.html(ui.card_head(f'Đề xuất đã xử lý ({len(items)})', 'history'))
            with pick:
                choice = st.selectbox('Lọc', list(FILTERS), format_func=FILTERS.get, key=FILTER_KEY,
                                      label_visibility='collapsed')
            shown = [av for av in items if choice == 'all' or _bucket(av) == choice]
            if not shown:
                ui.html(ui.empty('Chưa có đề xuất nào', 'Đề xuất được duyệt hoặc từ chối trong AI Workspace / '
                                 'Phê duyệt sẽ được ghi vào đây.'))
            for av in shown[:SHOWN]:
                _row(av, actor)
            if len(shown) > SHOWN:
                st.caption(f'Hiển thị {SHOWN}/{len(shown)} đề xuất mới nhất — xem đầy đủ ở Trace & Audit.')
        with right:
            _sessions(backend)
