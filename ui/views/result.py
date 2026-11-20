"""Trang Result — trạng thái từng action, Execution + read-back (Executor MOCK), tổng hợp lô, trace và audit."""
from __future__ import annotations

import streamlit as st

from shared.models import ActionStatus
from ui.demo_backend import BackendError
from ui.views import common

_STATUS_NOTE = {
    ActionStatus.APPROVED: 'Đã duyệt, đang chờ F07 revalidate / Executor.',
    ActionStatus.REJECTED: 'Đã từ chối — không có thao tác ghi.',
    ActionStatus.INVALIDATED: 'Bị vô hiệu (F07 revalidate thất bại hoặc Executor chặn) — KHÔNG ghi. Cần review mới.',
    ActionStatus.SUCCESS: 'Executor MOCK đã ghi vào Plane MOCK và read-back xác nhận. Không phải Plane thật.',
    ActionStatus.PARTIAL_SUCCESS: 'Tạo Work Item thành công nhưng bước gắn Cycle lỗi — giữ Plane ID, không tạo lại (D18).',
    ActionStatus.UNKNOWN_RESULT: 'Không xác định được kết quả ghi — cần đối soát, KHÔNG retry mù.',
    ActionStatus.FAILED: 'Ghi thất bại — không báo thành công.',
}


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
        if view.batch_summaries:
            st.markdown('**Tổng hợp theo lô / review**')
            st.dataframe([{'lô / review': k, **{s: n for s, n in sorted(c.items())}} for k, c in view.batch_summaries],
                         hide_index=True)

    for av in view.actions:
        a = av.action
        with st.container(border=True):
            st.markdown(f'#### {common.md_inline(getattr(a.payload, "title", None) or a.action_id)}')
            st.markdown(f'{common.status_md(a.status)} · {common.md_code(a.action_id)} · rev {a.revision} · '
                        f'hash `{a.payload_hash[:16]}…` · nguồn {a.source_feature.value}')
            if a.status == ActionStatus.PENDING_REVIEW:
                st.warning('⏳ Đang chờ duyệt. Chưa thực thi.')
            elif a.status == ActionStatus.EXPIRED:
                st.error('Hết hạn chờ duyệt — cần review mới.')
            elif a.status in _STATUS_NOTE:
                (st.success if a.status == ActionStatus.SUCCESS else st.info)(_STATUS_NOTE[a.status])
            if av.note:
                st.caption(common.md_inline(av.note))
            common.render_execution(av.execution)

            if av.approvals:
                st.markdown('**Approval**')
                st.dataframe([{
                    'approval_id': x.approval_id, 'decision': x.decision.value, 'actor_id (server)': x.actor_id,
                    'role': x.permission_snapshot.taskmate_role, 'revision': x.revision,
                    'reviewed_hash': x.reviewed_payload_hash[:16] + '…', 'decided_at': common.fmt_dt(x.decided_at),
                    'expires_at': common.fmt_dt(x.expires_at), 'consumed_at': common.fmt_dt(x.consumed_at),
                    'invalidated_at': common.fmt_dt(x.invalidated_at),
                } for x in av.approvals], hide_index=True)
            elif a.status == ActionStatus.PENDING_REVIEW:
                st.caption('Chưa có approval.')

    st.divider()
    st.markdown('### Trace luồng (EventEnvelope §10.2, in-memory)')
    st.caption('UI → Agent (agent.run.*, agent.tool.*) → F03 → F07 (f07.validation) → F06 (f06.review) → '
               'F07 revalidate → Executor (f08.execution). Thư viện trace chung thuộc nhánh khác; đây là bản tạm.')
    if view.trace_events:
        st.dataframe([{
            'thời điểm': common.fmt_dt(e.occurred_at), 'event_type': e.event_type.value, 'run_id': e.run_id,
            'action_id': e.action_id or '', 'actor': e.actor_ref or '',
            'tóm tắt': ', '.join(f'{k}={v}' for k, v in e.payload.items()
                                 if k in ('intent', 'tool_contract', 'phase', 'passed', 'policy_rule_ids', 'decision',
                                          'result', 'stop_reason', 'wait_state', 'plane_work_item_id', 'status')),
        } for e in reversed(view.trace_events[-200:])], hide_index=True)
    else:
        st.caption('Chưa có sự kiện trace. Gửi một yêu cầu ở trang Chat để bắt đầu.')

    st.markdown('### Nhật ký sandbox (AuditEvent)')
    if view.audit_events:
        st.dataframe([{
            'thời điểm': common.fmt_dt(e.occurred_at), 'event_type': e.event_type, 'actor': e.actor_ref,
            'action_id': e.action_id or '', 'revision': e.revision if e.revision is not None else '',
            'result': e.result,
        } for e in reversed(view.audit_events)], hide_index=True)
    else:
        st.caption('Chưa có sự kiện.')
