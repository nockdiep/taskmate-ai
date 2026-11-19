"""Thành phần dùng chung cho các trang Streamlit.

UI chỉ giữ `session_token` (opaque) trong st.session_state. Không lưu/gửi actor_id: mọi danh tính
do backend tra từ token.
"""
from __future__ import annotations

from datetime import date, datetime, timezone

import streamlit as st

from shared.models import BUSINESS_TIMEZONE, ActionStatus, ErrorCode
from ui.demo_backend import ActionView, ActorContext, BackendError, DemoBackend

TOKEN_KEY = 'tm_session_token'
PAGES: dict[str, object] = {}  # app.py gán các st.Page để dùng với st.page_link

STATUS_COLOR = {
    'PENDING_REVIEW': 'orange', 'PENDING': 'orange', 'APPROVED': 'green', 'SUCCESS': 'green',
    'COMPLETED': 'green', 'REJECTED': 'red', 'FAILED': 'red', 'EXPIRED': 'gray', 'INVALIDATED': 'gray',
}
DECISION_LABEL = {'APPROVE': '✅ Duyệt', 'REJECT': '❌ Từ chối'}


@st.cache_resource(show_spinner=False)
def get_backend() -> DemoBackend:
    """Một backend cho cả process Streamlit (giống một server dùng chung cho mọi phiên)."""
    return DemoBackend.from_fixture()


def token() -> str | None:
    return st.session_state.get(TOKEN_KEY)


def current_actor() -> ActorContext | None:
    """Hỏi backend actor của token hiện tại; token hỏng/hết hạn thì xóa khỏi phiên UI."""
    t = token()
    if not t:
        return None
    try:
        return get_backend().whoami(t)
    except BackendError:
        st.session_state.pop(TOKEN_KEY, None)
        return None


def handle_error(e: BackendError) -> None:
    err = e.error
    rule = f' · rule `{err.policy_rule_id}`' if err.policy_rule_id else ''
    st.error(f'**{err.code.value}** — {err.safe_message}{rule}')
    if err.details:
        st.caption(f'Chi tiết: {err.details}')
    if err.code == ErrorCode.AUTH_FAILED:
        st.session_state.pop(TOKEN_KEY, None)
        if st.button('Đăng nhập lại'):
            st.rerun()


def fmt_dt(dt: datetime | None) -> str:
    """D08: backend lưu UTC; UI hiển thị giờ địa phương."""
    if dt is None:
        return '—'
    return dt.astimezone(BUSINESS_TIMEZONE).strftime('%d/%m/%Y %H:%M') + ' (GMT+7)'


def fmt_date(d: date | None) -> str:
    return d.strftime('%d/%m/%Y') if d else '—'


def fmt_remaining(expires_at: datetime) -> str:
    secs = int((expires_at - datetime.now(timezone.utc)).total_seconds())
    if secs <= 0:
        return 'đã hết hạn'
    h, rem = divmod(secs, 3600)
    return f'còn {h} giờ {rem // 60} phút'


def status_md(status: str | ActionStatus) -> str:
    s = status.value if isinstance(status, ActionStatus) else str(status)
    return f':{STATUS_COLOR.get(s, "blue")}[**{s}**]'


def demo_banner() -> None:
    st.caption('🧪 **Sandbox demo** — đăng nhập giả lập, dữ liệu mock. KHÔNG phải xác thực/RBAC production; '
               'không có thao tác ghi Plane.')


def render_sidebar(actor: ActorContext) -> None:
    with st.sidebar:
        st.markdown('### 👤 Phiên sandbox')
        st.markdown(f'**{actor.display_name}**  \n`{actor.actor_id}`')
        st.markdown(f'**Project:** {actor.project_name}  \n`{actor.project_id}`')
        st.markdown(f'**Vai trò TaskMate:** {actor.taskmate_role.value}  \n**Vai trò Plane:** {actor.plane_role}')
        st.caption('Danh tính do backend xác lập từ session token. UI không gửi actor_id.')
        if st.button('🔄 Đổi actor / Đăng xuất'):
            get_backend().logout(token())
            for k in list(st.session_state.keys()):
                if k.startswith('tm_'):
                    del st.session_state[k]
            st.rerun()
        _render_reset(actor)


def _render_reset(actor: ActorContext) -> None:
    """Reset dùng chung cho cả project: chỉ OWNER/AUTHORIZED_ROLE, phải xác nhận, báo rõ phạm vi."""
    st.divider()
    st.markdown('**♻️ Reset sandbox**')
    try:
        scope = get_backend().describe_reset(token())
    except BackendError as e:
        handle_error(e)
        return
    st.caption(f'Áp dụng cho **cả project** {actor.project_id}: đưa proposal về PENDING_REVIEW, xóa approval, '
               f'phát hành review mới. Đang có **{scope.other_active_sessions}** phiên khác mở project này. '
               'Không ảnh hưởng: phiên đăng nhập, chat, project khác, audit log.')
    if not scope.allowed:
        st.caption(f'🔒 {scope.reason}')
        return
    confirmed = st.checkbox('Tôi hiểu reset ảnh hưởng mọi phiên của project', key='tm_reset_confirm')
    if st.button('Reset dữ liệu demo', disabled=not confirmed):
        try:
            res = get_backend().reset_project(token())
            st.session_state.pop('tm_last_review_response', None)
            st.session_state.pop('tm_reset_confirm', None)
            st.toast(f'Đã reset sandbox (lần {res.epoch}); {res.other_active_sessions} phiên khác bị ảnh hưởng.')
            st.rerun()
        except BackendError as e:
            handle_error(e)


def render_action_card(av: ActionView) -> None:
    """Hiển thị một ProposedAction: nội dung, toàn vẹn (revision/hash), quyền duyệt (chỉ hiển thị)."""
    a = av.action
    p = a.payload
    title = getattr(p, 'title', None) or f'{a.operation.value} {getattr(p, "work_item_id", "")}'
    with st.container(border=True):
        st.markdown(f'#### {title}')
        st.markdown(f'Trạng thái: {status_md(a.status)} · `{a.action_id}` · nguồn {a.source_feature.value}')

        c1, c2, c3, c4 = st.columns(4)
        c1.metric('Operation', a.operation.value.replace('_', ' '))
        prio = getattr(p, 'priority', None)
        c2.metric('Priority', prio.value if prio else '—')
        c3.metric('Hạn chót', fmt_date(getattr(p, 'due_date', None)))
        c4.metric('Người được giao', ', '.join(av.assignee_names) or 'Chưa giao')
        if av.due_date_in_past:
            st.warning('Hạn chót đã ở quá khứ (D27, theo Asia/Ho_Chi_Minh) — F07 sẽ chặn khi validate thật.')

        desc = getattr(p, 'description', None)
        if desc:
            st.markdown(f'**Mô tả:** {desc}')
        ac = getattr(p, 'acceptance_criteria', None)
        if ac:
            st.markdown('**Tiêu chí chấp nhận:**\n' + '\n'.join(f'- {x}' for x in ac))

        st.markdown(f'**Gán người:** `{a.assignment_resolution.value}` · '
                    f'**Đọc đủ dữ liệu:** {"có" if a.read_complete else "KHÔNG"} · '
                    f'**Ứng viên trùng:** {len(a.duplicate_candidates)}')

        with st.expander('🔒 Toàn vẹn đề xuất (revision / payload_hash)'):
            st.markdown(f'Revision: **{a.revision}** · tạo lúc {fmt_dt(a.created_at)}')
            st.code(a.payload_hash, language=None)
            st.caption('payload_hash = SHA-256(JCS{action_id, project_id, operation, revision, payload}) — '
                       'shared.hashing. Quyết định gửi kèm đúng hash/revision bạn đang xem.')
        if a.evidence_refs:
            with st.expander(f'📎 Bằng chứng ({len(a.evidence_refs)})'):
                for ev in a.evidence_refs:
                    st.markdown(f'- `{ev.kind}` · `{ev.source_id}` · {fmt_dt(ev.captured_at)}')
                    if ev.excerpt:
                        st.markdown(f'  > {ev.excerpt}')
        with st.expander('{ } JSON ProposedAction'):
            st.json(a.model_dump(mode='json'))

        role_txt = f'Cần vai trò tối thiểu: **{av.required_role.value}** — {av.permission_note}'
        st.caption('Quyền duyệt (chỉ để hiển thị; backend kiểm tra lại khi nhận quyết định):')
        (st.success if av.role_ok else st.warning)(role_txt)
