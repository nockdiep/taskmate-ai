"""Kết quả thực thi — trạng thái từng action, Execution + read-back (Executor MOCK), tổng hợp lô, approval và
Work Item đã ghi lên Plane MOCK. Hiển thị trong tab “Kết quả thực thi” của trang Phê duyệt.

Chỉ hiển thị thành công khi Executor MOCK đã trả kết quả SUCCESS (kèm read-back); trace/audit ở trang Trace & Audit.
"""
from __future__ import annotations

import streamlit as st

from shared.models import ActionStatus
from ui.demo_backend import BackendError
from ui.views import common, layout
from ui.views import ui_kit as ui

_STATUS_NOTE = {
    ActionStatus.APPROVED: 'Đã duyệt, đang chờ F07 revalidate / Executor.',
    ActionStatus.REJECTED: 'Đã từ chối — không có thao tác ghi.',
    ActionStatus.INVALIDATED: 'Bị vô hiệu (F07 revalidate thất bại hoặc Executor chặn) — KHÔNG ghi. Cần review mới.',
    ActionStatus.SUCCESS: 'Executor MOCK đã ghi vào Plane MOCK và read-back xác nhận. Không phải Plane thật.',
    ActionStatus.PARTIAL_SUCCESS: 'Tạo Work Item thành công nhưng bước gắn Cycle lỗi — giữ Plane ID, không tạo lại (D18).',
    ActionStatus.UNKNOWN_RESULT: 'Không xác định được kết quả ghi — cần đối soát, KHÔNG retry mù.',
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
                    f'{ui.badge(a.source_feature.value, "indigo")}<span>{ui.esc(a.action_id)} · rev {a.revision} · '
                    f'hash {ui.esc(a.payload_hash[:16])}…</span></div><div class="tm-card-title" '
                    f'style="margin:.5rem 0 .6rem">{ui.esc(common.action_title(av))}</div>')
            ui.html(ui.steps(common.pipeline_steps(av)))
            if a.status == ActionStatus.PENDING_REVIEW:
                st.warning('⏳ Đang chờ duyệt. Chưa thực thi.')
            elif a.status == ActionStatus.EXPIRED:
                st.error('Hết hạn chờ duyệt — cần review mới.')
            elif a.status in _STATUS_NOTE:
                note = (_STATUS_NOTE[a.status] if a.status != ActionStatus.SUCCESS or not common.is_live_plane()
                        else 'F08 đã ghi vào Plane và read-back xác nhận.')
                (st.success if a.status == ActionStatus.SUCCESS else st.info)(note)
            if av.note:
                st.caption(common.md_inline(av.note))
            common.render_execution(av.execution)

            if av.approvals:
                st.dataframe([{
                    'approval_id': x.approval_id, 'decision': x.decision.value, 'actor_id (server)': x.actor_id,
                    'role': x.permission_snapshot.taskmate_role, 'revision': x.revision,
                    'reviewed_hash': x.reviewed_payload_hash[:16] + '…', 'decided_at': common.fmt_dt(x.decided_at),
                    'expires_at': common.fmt_dt(x.expires_at), 'consumed_at': common.fmt_dt(x.consumed_at),
                    'invalidated_at': common.fmt_dt(x.invalidated_at),
                } for x in av.approvals], hide_index=True)
            elif a.status == ActionStatus.PENDING_REVIEW:
                st.caption('Chưa có approval.')

    with ui.card('res_plane_writes'):
        title = 'Work Item đã ghi lên Plane' if common.is_live_plane() else 'Work Item đã ghi lên Plane MOCK'
        subtitle = ('Đọc lại qua Plane READ sau khi F08 isolated executor ghi.' if common.is_live_plane()
                    else 'Đọc lại qua adapter READ sau khi Executor MOCK ghi (không phải Plane thật).')
        ui.html(ui.card_head(title, 'layers', sub=subtitle))
        rows = [[ui.esc(w.work_item_id), f'<span class="tm-cell-title">{ui.esc(w.title)}</span>', ui.esc(aid),
                 ui.priority_badge(w.priority), ui.esc(common.fmt_date(w.due_date))] for aid, w in view.plane_writes]
        ui.html(ui.table(['Plane ID', 'Tiêu đề', 'action_id', 'Priority', 'Hạn chót'], rows,
                         empty_text='Chưa có Work Item đã xác nhận và đọc lại được để hiển thị.'))


def render() -> None:
    """Trang độc lập (giữ cho tương thích/test): header chung + thân “Kết quả thực thi”."""
    actor = common.require_actor()
    executor = 'F08 isolated executor' if common.is_live_plane() else 'Executor MOCK'
    layout.page_header(actor, 'Kết quả thực thi', f'Trạng thái từng action, Execution và read-back ({executor}).')
    render_body()
