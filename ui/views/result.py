"""Trạng thái thực thi, adapter và kết quả đọc lại cho từng action đã duyệt."""
from __future__ import annotations

import streamlit as st

from shared.models import ActionStatus
from ui.demo_backend import BackendError
from ui.views import common, layout
from ui.views import ui_kit as ui

_STATUS_NOTE = {
    ActionStatus.APPROVED: 'Đã duyệt, đang chờ kiểm tra lại và thực thi.',
    ActionStatus.REJECTED: 'Đã từ chối — không có thao tác ghi.',
    ActionStatus.INVALIDATED: 'Đề xuất không còn hợp lệ sau khi kiểm tra lại — chưa ghi lên Plane.',
    ActionStatus.SUCCESS: 'Đã thực thi và xác nhận kết quả bằng cách đọc lại Work Item.',
    ActionStatus.PARTIAL_SUCCESS: 'Tạo Work Item thành công nhưng chưa gắn được vào Cycle — không tạo lại.',
    ActionStatus.UNKNOWN_RESULT: 'Chưa xác định được kết quả ghi — cần đối soát, không tự động thử lại.',
    ActionStatus.FAILED: 'Ghi thất bại — không báo thành công.',
}


def render_body() -> None:
    try:
        view = common.get_backend().get_result_view(common.token())
    except BackendError as e:
        common.handle_error(e)
        return

    if not view.actions:
        st.info('Project này chưa có đề xuất nào.')
    else:
        # §6.3: trạng thái lô = tổng hợp theo từng action, không rollback chéo.
        cols = st.columns(max(len(view.status_counts), 1))
        for col, (status, n) in zip(cols, sorted(view.status_counts.items())):
            col.metric(status, n)
        if view.batch_summaries:
            with ui.card('res_batches'):
                ui.html(ui.card_head('Tổng hợp theo lô / review', 'bookmark'))
                st.dataframe([{'lô / review': k, **{s: n for s, n in sorted(c.items())}}
                              for k, c in view.batch_summaries], hide_index=True)

    for av in view.actions:
        a = av.action
        with ui.card(f'res_{a.action_id}'):
            ui.html(f'<div class="tm-proposal__meta">{ui.op_badge(a.operation)}{ui.status_badge(a.status)}'
                    f'</div><div class="tm-card-title" '
                    f'style="margin:.5rem 0 .6rem">{ui.esc(common.action_title(av))}</div>')
            if a.status == ActionStatus.PENDING_REVIEW:
                st.warning('⏳ Đang chờ duyệt. Chưa thực thi.')
            elif a.status == ActionStatus.EXPIRED:
                st.error('Hết hạn chờ duyệt — cần review mới.')
            elif a.status in _STATUS_NOTE:
                note = _STATUS_NOTE[a.status]
                if a.status == ActionStatus.SUCCESS and av.execution and av.execution.execution_mode == 'MOCK':
                    note = 'Đã thực thi trong môi trường mô phỏng và xác nhận kết quả bằng cách đọc lại.'
                (st.success if a.status == ActionStatus.SUCCESS else st.info)(note)
            if common.business_note(av):
                st.caption(common.md_inline(common.business_note(av)))
            common.render_execution(av.execution)

            if av.approvals:
                st.dataframe([{
                    'Quyết định': common.DECISION_LABEL.get(x.decision.value, x.decision.value),
                    'Vai trò': x.permission_snapshot.taskmate_role,
                    'Thời điểm': common.fmt_dt(x.decided_at),
                    'Hiệu lực đến': common.fmt_dt(x.expires_at),
                } for x in av.approvals], hide_index=True)
            elif a.status == ActionStatus.PENDING_REVIEW:
                st.caption('Chưa có approval.')

    with ui.card('res_plane_writes'):
        title = 'Work Item đã ghi lên Plane'
        subtitle = 'Chỉ hiển thị Work Item đã xác nhận và đọc lại được.'
        ui.html(ui.card_head(title, 'layers', sub=subtitle))
        rows = [[ui.esc(w.work_item_id), f'<span class="tm-cell-title">{ui.esc(w.title)}</span>',
                 ui.priority_badge(w.priority), ui.esc(common.fmt_date(w.due_date))] for aid, w in view.plane_writes]
        ui.html(ui.table(['Mã công việc', 'Tiêu đề', 'Ưu tiên', 'Hạn chót'], rows,
                         empty_text='Chưa có Work Item đã xác nhận và đọc lại được để hiển thị.'))


def render() -> None:
    """Trang độc lập (giữ cho tương thích/test): header chung + thân “Kết quả thực thi”."""
    actor = common.require_project()
    layout.page_header(actor, 'Kết quả thực thi', icon_name='play')
    render_body()
