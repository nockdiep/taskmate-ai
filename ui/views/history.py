"""Lịch sử (theo bản redesign) — đề xuất đã có quyết định + các cuộc trò chuyện AI Workspace của bạn trong dự án.

Dữ liệu: get_result_view (F06 approvals + Execution bền) của dự án đang mở, list_conversations (lớp ứng dụng). Trang
CHỈ ĐỌC: không có nút quyết định; mở lại hội thoại chỉ nạp lại transcript, không chạy lại Agent hay tái thực thi.
"""
from __future__ import annotations

from datetime import datetime

import streamlit as st

from shared.models import BUSINESS_TIMEZONE, ActionStatus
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
    return sorted(done, key=lambda av: max((a.decided_at for a in av.approvals), default=av.action.created_at),
                  reverse=True)


def _bucket(av: ActionView) -> str:
    s = av.action.status
    if s in APPROVED:
        return 'approved'
    return 'rejected' if s == ActionStatus.REJECTED else 'other'


def _kpis(items: list[ActionView]) -> None:
    statuses = [av.action.status for av in items]
    confirmed = sum(1 for av in items if av.action.status == ActionStatus.SUCCESS and av.execution is not None
                    and av.execution.readback is not None and av.execution.readback.confirmed)
    cards = [('Đã duyệt', sum(s in APPROVED for s in statuses), 'success', ''),
             ('Đã thực thi & xác minh', confirmed, 'primary', 'Executor đã ghi và đọc lại thành công'),
             ('Đã từ chối', statuses.count(ActionStatus.REJECTED), 'danger', 'Không thực thi'),
             ('Cần kiểm tra', sum(s in ATTENTION for s in statuses), 'warning', 'Lỗi hoặc kết quả chưa rõ')]
    with st.container(key='tm_history_kpis'):
        for col, (label, value, tone, hint) in zip(st.columns(4, gap='medium'), cards):
            with col:
                kit.kpi_card(label, value, hint=hint, tone=tone)


def _row(av: ActionView, actor) -> None:
    a = av.action
    last = max(av.approvals, key=lambda x: x.decided_at, default=None)
    if last is not None:
        who = 'bạn' if last.actor_id == actor.actor_id else 'thành viên khác'
        when = f'{common.fmt_dt(last.decided_at)} · quyết định bởi {who}'
    else:
        when = f'Tạo lúc {common.fmt_dt(a.created_at)}'
    text, tone = common.action_state_text(av)
    facts = [kit.status_badge(common.STATUS_LABEL.get(a.status.value, a.status.value),
                              {'ok': 'success', 'error': 'danger', 'warn': 'warning'}.get(tone, 'neutral')),
             ui.badge(common.OP_LABEL.get(a.operation.value, a.operation.value), 'blue')]
    if av.assignee_names:
        facts.append(ui.badge(', '.join(av.assignee_names), 'gray'))
    if av.execution is not None and av.execution.plane_work_item_id:
        facts.append(ui.badge(f'Plane {av.execution.plane_work_item_id}', 'gray'))
    with st.container(border=True, key=f'tm_history_row_{ui.safe_key(a.action_id)}'):
        body, details = st.columns([4, 1.2], vertical_alignment='center')
        with body:
            ui.html(f'<div class="tm-sum__title">{ui.esc(common.action_title(av))}</div>'
                    f'<div class="tm-proposal__meta">{"".join(facts)}</div>'
                    f'<div class="tm-cell-muted">{ui.esc(text)} · {ui.esc(when)}</div>')
        with details:
            if 'proposal' in common.pages() and st.button('Xem chi tiết', key=f'tm_hist_open_{a.action_id}',
                                                          type='secondary'):
                common.open_proposal(a.action_id, origin='history')


def _conversations(backend) -> None:
    list_conversations = getattr(backend, 'list_conversations', None)
    if not callable(list_conversations):
        return
    try:
        items = list_conversations(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    with kit.section_card('Cuộc trò chuyện', key='history_sessions'):
        if not getattr(backend, 'conversations_persistent', True):
            st.caption('Lưu trong bộ nhớ của tiến trình — sẽ mất khi khởi động lại.')
        if not items:
            ui.html(ui.empty('Chưa có cuộc trò chuyện', 'Bắt đầu ở AI Workspace.'))
            return
        for c in items:
            name, btn = st.columns([4, 1.3], vertical_alignment='center')
            with name:
                badge = ui.badge('Đang mở', 'green', dot=True) if c.is_active else ''
                ui.html(f'<div class="tm-attn__name" title="{ui.esc(c.title)}">{ui.esc(c.title)}</div>'
                        f'<div class="tm-attn__sub">{c.message_count} tin nhắn · {ui.esc(ui.rel_time(c.updated_at))} '
                        f'{badge}</div>')
            with btn:
                if st.button('Mở lại', key=f'tm_hist_sess_{c.conversation_id}', type='tertiary'):
                    common.open_conversation(c.conversation_id)


def render() -> None:
    actor = common.require_project()
    backend = common.get_backend()
    layout.page_header(actor, 'Lịch sử', icon_name='history',
                       actions=[{'label': 'AI Workspace', 'key': 'tm_history_workspace', 'type': 'primary',
                                 'page': 'chat', 'icon': 'chat'}])
    try:
        res = backend.get_result_view(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    items = decided(res.actions)
    _kpis(items)
    left, right = st.columns([2.3, 1], gap='medium')
    with left:
        with kit.section_card('Hoạt động theo ngày', key='history_feed'):
            choice = st.selectbox('Lọc hoạt động', list(FILTERS), format_func=FILTERS.get, key=FILTER_KEY)
            shown = [av for av in items if choice == 'all' or _bucket(av) == choice]
            if not shown:
                ui.html(ui.empty('Chưa có hoạt động phù hợp', 'Thay đổi bộ lọc để xem thêm.'))
            grouped: dict[str, list[ActionView]] = {}
            for av in shown[:SHOWN]:
                when = max((x.decided_at for x in av.approvals), default=av.action.created_at)
                grouped.setdefault(when.astimezone(BUSINESS_TIMEZONE).strftime('%Y-%m-%d'), []).append(av)
            for day, day_items in grouped.items():
                st.markdown(f'**{datetime.strptime(day, "%Y-%m-%d").strftime("%d/%m/%Y")}**')
                for av in day_items:
                    _row(av, actor)
            if len(shown) > SHOWN:
                st.caption(f'Hiển thị {SHOWN}/{len(shown)} hoạt động mới nhất.')
    with right:
        _conversations(backend)
