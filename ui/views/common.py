"""Thành phần dùng chung cho các trang Streamlit.

UI chỉ giữ `session_token` (opaque) trong st.session_state. Không lưu/gửi actor_id: mọi danh tính
do backend tra từ token.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timezone

import streamlit as st

from shared.models import BUSINESS_TIMEZONE, ActionStatus, ErrorCode, Execution
from ui.demo_backend import ActionView, ActorContext, BackendError, DemoBackend, RecommendationView

TOKEN_KEY = 'tm_session_token'
UI_STATE_PREFIX = 'tm_'          # mọi state UI gắn với một phiên đăng nhập đều có tiền tố này
FLASH_KEY = 'tm_flash'           # thông báo một lần cho trang đăng nhập (đặt SAU khi dọn phiên)
# Registry st.Page để dùng với st.page_link. Lưu trong st.session_state (theo từng phiên trình duyệt),
# KHÔNG dùng biến module: module được import một lần cho cả process nên dict toàn cục bị mọi phiên
# Streamlit (mỗi phiên một thread) ghi đè/clear lẫn nhau.
PAGES_KEY = '_tm_pages'


def set_pages(pages: dict[str, object]) -> None:
    st.session_state[PAGES_KEY] = dict(pages)


def pages() -> dict[str, object]:
    return st.session_state.get(PAGES_KEY) or {}


# Ký tự có nghĩa trong Markdown của Streamlit (CommonMark + GFM + directive màu `:red[..]` + LaTeX `$`).
_MD_SPECIAL = re.compile(r'([\\`*_{}\[\]()#+\-=.!|<>~:$])')


def md(text: object) -> str:
    """Escape nội dung KHÔNG tin cậy trước khi đưa vào st.markdown/st.caption.

    Payload/evidence/chat đến từ LLM (Agent F05), biên bản họp (F02) hoặc tên từ Plane: không được để chúng
    tạo ảnh tải từ URL ngoài (`![](http://..)`), link giả, tiêu đề hay chữ màu giả trên màn hình duyệt."""
    s = '' if text is None else str(text)
    return _MD_SPECIAL.sub(r'\\\1', s.replace('\r\n', '\n').replace('\r', '\n'))


def md_inline(text: object) -> str:
    """Như md() nhưng gộp xuống dòng thành khoảng trắng — dùng trong tiêu đề, mục danh sách, trích dẫn."""
    return md(' '.join(('' if text is None else str(text)).split()))


def md_code(text: object) -> str:
    """Code span cho ID: backtick trong giá trị không được đóng sớm code span."""
    return '`' + ('' if text is None else str(text)).replace('`', "'").replace('\n', ' ') + '`'


def clear_ui_session() -> None:
    """Xóa MỌI state UI gắn với phiên cũ (token, submission_id, phản hồi chờ hiển thị, xác nhận reset...).

    Gọi mỗi khi token bị bỏ (đăng xuất, token hỏng/hết hạn, AUTH_FAILED) và trước khi đăng nhập phiên mới,
    để không có gì của actor/project trước lọt sang actor/project sau."""
    for k in list(st.session_state.keys()):
        if isinstance(k, str) and k.startswith(UI_STATE_PREFIX):
            del st.session_state[k]

STATUS_COLOR = {
    'PENDING_REVIEW': 'orange', 'PENDING': 'orange', 'APPROVED': 'blue', 'SUCCESS': 'green',
    'COMPLETED': 'green', 'REJECTED': 'red', 'FAILED': 'red', 'EXPIRED': 'gray', 'INVALIDATED': 'gray',
    'PARTIAL_SUCCESS': 'orange', 'UNKNOWN_RESULT': 'violet', 'NEEDS_MANUAL_CHECK': 'violet', 'RECONCILING': 'violet',
    'EXECUTING': 'blue', 'VALIDATED': 'blue', 'DRAFT': 'gray',
}
DECISION_LABEL = {'APPROVE': '✅ Duyệt', 'REJECT': '❌ Từ chối', 'EDIT': '✏️ Sửa'}
# §5.5: nhãn hiển thị fit_level (không xuất điểm 0–100).
FIT_LABEL = {'HIGH': 'Phù hợp cao', 'MEDIUM': 'Phù hợp khá', 'LOW': 'Ít phù hợp',
             'INSUFFICIENT_DATA': 'Cần xác minh (thiếu dữ liệu)'}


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
        clear_ui_session()
        st.session_state[FLASH_KEY] = 'Phiên sandbox không còn hiệu lực (đã đăng xuất hoặc hết hạn). Hãy chọn lại actor.'
        return None


def handle_error(e: BackendError) -> None:
    err = e.error
    if err.code == ErrorCode.AUTH_FAILED:
        # Phiên mất giữa chừng: dọn toàn bộ state của phiên cũ rồi quay về trang đăng nhập. Không vẽ thêm
        # widget ở đây (handle_error có thể bị gọi nhiều lần trong một lần chạy → trùng element ID).
        clear_ui_session()
        st.session_state[FLASH_KEY] = err.safe_message
        st.rerun()
    rule = f' · rule `{err.policy_rule_id}`' if err.policy_rule_id else ''
    st.error(f'**{err.code.value}** — {err.safe_message}{rule}')
    if err.details:
        st.caption(f'Chi tiết: {md_inline(err.details)}')  # details.fields có thể chứa tên field do client gửi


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
    st.caption('🧪 **Sandbox demo — MOCK**: đăng nhập giả lập; Agent F05, F03, F07, Executor F08 và Plane đều là '
               'mock trong ui/services. Executor chỉ ghi vào Plane MOCK (in-memory), KHÔNG ghi Plane thật. '
               'Không phải xác thực/RBAC production.')


def render_sidebar(actor: ActorContext) -> None:
    with st.sidebar:
        st.markdown('### 👤 Phiên sandbox')
        st.markdown(f'**{md_inline(actor.display_name)}**  \n{md_code(actor.actor_id)}')
        st.markdown(f'**Project:** {md_inline(actor.project_name)}  \n{md_code(actor.project_id)}')
        st.markdown(f'**Vai trò TaskMate:** {actor.taskmate_role.value}  \n**Vai trò Plane:** {actor.plane_role}')
        st.caption('Danh tính do backend xác lập từ session token. UI không gửi actor_id.')
        if st.button('🔄 Đổi actor / Đăng xuất'):
            get_backend().logout(token())
            clear_ui_session()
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
    st.caption(f'Áp dụng cho **cả project** {md_code(actor.project_id)}: xóa đề xuất từ chat, approval, kết quả '
               'Executor và Work Item trên Plane MOCK; đưa proposal mẫu về PENDING_REVIEW với review mới. Đang có '
               f'**{scope.other_active_sessions}** phiên khác mở project này. Không ảnh hưởng: phiên đăng nhập, '
               'chat, project khác, audit log, trace.')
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
        st.markdown(f'#### {md_inline(title)}')
        who = f' · yêu cầu bởi {md_inline(av.requester_name)}' if av.requester_name else ''
        st.markdown(f'Trạng thái: {status_md(a.status)} · {md_code(a.action_id)} · rev {a.revision} · '
                    f'nguồn {a.source_feature.value}{who}')

        c1, c2, c3, c4 = st.columns(4)
        c1.metric('Operation', a.operation.value.replace('_', ' '))
        prio = getattr(p, 'priority', None)
        c2.metric('Priority', prio.value if prio else '—')
        c3.metric('Hạn chót', fmt_date(getattr(p, 'due_date', None)))
        c4.metric('Người được giao', ', '.join(av.assignee_names) or 'Chưa giao')
        if av.cycle_name:
            st.markdown(f'**Cycle:** {md_inline(av.cycle_name)}')
        if av.due_date_in_past:
            st.warning('Hạn chót đã ở quá khứ (D27, theo Asia/Ho_Chi_Minh) — cần Owner duyệt (§6.2).')

        desc = getattr(p, 'description', None)
        if desc:
            st.markdown(f'**Mô tả:** {md(desc)}')
        ac = getattr(p, 'acceptance_criteria', None)
        if ac:
            st.markdown('**Tiêu chí chấp nhận:**\n' + '\n'.join(f'- {md_inline(x)}' for x in ac))

        st.markdown(f'**Gán người:** `{a.assignment_resolution.value}` · '
                    f'**Đọc đủ dữ liệu:** {"có" if a.read_complete else "KHÔNG"} · '
                    f'**Ứng viên trùng:** {len(a.duplicate_candidates)}')
        for d in a.duplicate_candidates[:5]:
            st.caption(f'↔ Có thể trùng: {md_code(d.work_item_id)} {md_inline(d.title)} ({md_inline(d.match_basis)})')
        if av.validation is not None:
            v = av.validation
            if v.passed:
                st.caption(f'F07 (mock, rev {v.revision}): ✅ đạt · {fmt_dt(v.checked_at)}')
            else:
                st.caption(f'F07 (mock, rev {v.revision}): ⛔ ' + '; '.join(
                    f'{md_code(e.policy_rule_id)} {md_inline(e.safe_message)}' for e in v.errors))
        if av.note:
            st.warning(md_inline(av.note))

        with st.expander('🔒 Toàn vẹn đề xuất (revision / payload_hash)'):
            st.markdown(f'Revision: **{a.revision}** · tạo lúc {fmt_dt(a.created_at)}')
            st.code(a.payload_hash, language=None)
            st.caption('payload_hash = SHA-256(JCS{action_id, project_id, operation, revision, payload}) — '
                       'shared.hashing. Quyết định gửi kèm đúng hash/revision bạn đang xem.')
        if a.evidence_refs:
            with st.expander(f'📎 Bằng chứng ({len(a.evidence_refs)})'):
                for ev in a.evidence_refs:
                    st.markdown(f'- {md_code(ev.kind)} · {md_code(ev.source_id)} · {fmt_dt(ev.captured_at)}')
                    if ev.excerpt:
                        st.markdown(f'  > {md_inline(ev.excerpt)}')
        with st.expander('{ } JSON ProposedAction'):
            st.json(a.model_dump(mode='json'))

        why = f' (vì {md_inline(", ".join(av.role_reasons))})' if av.role_reasons else ''
        role_txt = f'Cần vai trò tối thiểu: **{av.required_role.value}**{why} — {md_inline(av.permission_note)}'
        st.caption('Quyền duyệt (chỉ để hiển thị; backend kiểm tra lại khi nhận quyết định):')
        (st.success if av.role_ok else st.warning)(role_txt)


def render_recommendation(rv: RecommendationView | None) -> None:
    """F03 top 3 (§5.5): fit_level dạng nhãn, lý do, bằng chứng, workload, gaps, limitations. Không có điểm số."""
    if rv is None:
        return
    rec = rv.recommendation
    with st.expander(f'👥 Gợi ý người thực hiện F03 (mock) — {len(rec.candidates)} ứng viên', expanded=False):
        if not rv.verified:
            st.error('F07 loại gợi ý F03 này (F07-F03-001): ' + '; '.join(md_inline(e.safe_message)
                                                                        for e in rv.verify_errors))
            return
        st.caption(f'Yêu cầu kỹ năng: {md_inline(", ".join(rec.requirements))} · đã xét '
                   f'{len(rec.evaluated_member_ids)}/{len(rec.eligible_member_ids)} thành viên đủ điều kiện · '
                   f'data_complete={rec.data_complete} · {md_inline(rec.model_version)}')
        for c in rec.candidates:
            w = c.workload_snapshot
            st.markdown(f'**{c.rank}. {md_inline(c.display_name)}** — {FIT_LABEL[c.fit_level.value]}  \n'
                        f'{md_inline(c.rationale)}')
            ev = ', '.join(md_code(x) for x in c.evidence_work_item_ids) or '—'
            sk = ', '.join(md_code(x) for x in c.skill_evidence_refs) or '—'
            st.caption(f'Bằng chứng Work Item: {ev} · Skill: {sk} · Workload: {w.open_count} mở, '
                       f'{w.overdue_count} quá hạn, {w.due_soon_count} sắp đến hạn')
            if c.gaps or c.limitations:
                st.caption('Lưu ý: ' + md_inline('; '.join([*c.gaps, *c.limitations])))
        if rec.limitations:
            st.caption('Giới hạn: ' + md_inline(' '.join(rec.limitations)))
        st.caption('F03 chỉ đề xuất — muốn giao người, chọn trong phần ✏️ Sửa đề xuất rồi duyệt.')


def render_execution(ex: Execution | None) -> None:
    if ex is None:
        return
    rb = ex.readback
    st.markdown(f'**Execution (Executor MOCK):** {status_md(ex.status.value)} · attempt {md_code(ex.attempt_id)} · '
                f'Plane ID {md_code(ex.plane_work_item_id or "—")} (Plane MOCK)')
    st.caption('Các bước: ' + ' → '.join(f'{s.step}:{s.status}' + (f' ({s.error_code.value})' if s.error_code else '')
                                       for s in ex.steps))
    if rb is not None:
        st.caption(f'Read-back: confirmed={rb.confirmed} · đối soát={rb.reconciliation_status or "—"} · '
                   f'{fmt_dt(rb.checked_at)}')
