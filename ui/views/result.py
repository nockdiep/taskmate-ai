"""Trang Result — trạng thái từng action, approval và audit trong sandbox."""
from __future__ import annotations

import streamlit as st

from shared.models import ActionStatus
from ui.demo_backend import BackendError
from ui.views import common


def render() -> None:
    actor = common.current_actor()
    if actor is None:
        st.rerun()

    st.title('📊 Result')
    common.demo_banner()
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

    for av in view.actions:
        a = av.action
        with st.container(border=True):
            st.markdown(f'#### {common.md_inline(getattr(a.payload, "title", None) or a.action_id)}')
            st.markdown(f'{common.status_md(a.status)} · {common.md_code(a.action_id)} · rev {a.revision} · '
                        f'hash `{a.payload_hash[:16]}…`')
            if a.status == ActionStatus.PENDING_REVIEW:
                st.warning('⏳ Đang chờ duyệt. Chưa thực thi.')
            elif a.status == ActionStatus.APPROVED:
                st.info('Đã duyệt nhưng **chưa thực thi**: F07 revalidate và F08 Executor chưa nối trong skeleton. '
                        'APPROVED ≠ đã ghi Plane.')
            elif a.status == ActionStatus.REJECTED:
                st.info('Đã từ chối — không có thao tác ghi.')
            elif a.status == ActionStatus.EXPIRED:
                st.error('Hết hạn chờ duyệt — cần review mới.')

            if av.approvals:
                st.markdown('**Approval**')
                st.dataframe([{
                    'approval_id': x.approval_id, 'decision': x.decision.value, 'actor_id (server)': x.actor_id,
                    'role': x.permission_snapshot.taskmate_role, 'revision': x.revision,
                    'reviewed_hash': x.reviewed_payload_hash[:16] + '…', 'decided_at': common.fmt_dt(x.decided_at),
                    'expires_at': common.fmt_dt(x.expires_at),
                } for x in av.approvals], hide_index=True)
            st.markdown('**Execution:** — _(chưa có; sẽ hiển thị Execution + ReadbackResult khi nối F08)_')

    st.divider()
    st.markdown('### Nhật ký sandbox (AuditEvent)')
    if view.audit_events:
        st.dataframe([{
            'thời điểm': common.fmt_dt(e.occurred_at), 'event_type': e.event_type, 'actor': e.actor_ref,
            'action_id': e.action_id or '', 'revision': e.revision if e.revision is not None else '',
            'result': e.result,
        } for e in reversed(view.audit_events)], hide_index=True)
    else:
        st.caption('Chưa có sự kiện.')
