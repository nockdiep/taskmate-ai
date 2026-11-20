"""Trang Review — hiển thị proposal mẫu, trạng thái chờ duyệt, và form quyết định (mock F06)."""
from __future__ import annotations

import uuid

import streamlit as st

from shared.models import ActionStatus, ReviewDecision, ReviewDecisionInput, ReviewDecisionItem
from ui.demo_backend import ActionView, BackendError, ReviewView
from ui.views import common

LAST_RESPONSE_KEY = 'tm_last_review_response'


def _submission_id(action_id: str, revision: int) -> str:
    """Khóa idempotency (D25): giữ nguyên khi bấm lại/rerun cho tới khi nhận được phản hồi."""
    key = f'tm_submission_{action_id}_{revision}'
    if key not in st.session_state:
        st.session_state[key] = str(uuid.uuid4())
    return st.session_state[key]


def _render_status(view: ReviewView) -> None:
    rr = view.review
    c1, c2, c3, c4 = st.columns(4)
    c1.markdown(f'Review  \n{common.status_md(rr.status)}')
    c2.markdown(f'Lô  \n{common.md_code(rr.batch_id or "—")}')
    c3.markdown(f'Số action  \n**{len(rr.action_ids)}**')
    c4.markdown(f'Hết hạn  \n{common.fmt_dt(rr.expires_at)}')

    if rr.status == 'PENDING':
        st.warning(f'⏳ **Đang chờ duyệt (PENDING_REVIEW)** — {common.fmt_remaining(rr.expires_at)} (D20: 24h). '
                   'Chưa có thao tác nào được ghi lên Plane.')
    elif rr.status == 'COMPLETED':
        st.success('Review đã có quyết định cho mọi action. Xem kết quả ở trang Result.')
    elif rr.status == 'EXPIRED':
        st.error('Review đã hết hạn — cần tạo review mới.')
    else:
        st.info(f'Review ở trạng thái {rr.status}.')
    st.caption(f'Tóm tắt: {common.md_inline(rr.review_summary)}  ·  phát hành {common.fmt_dt(rr.issued_at)}  ·  '
               f'thread {common.md_code(rr.thread_id)}')


def _render_decision_form(rr_id: str, av: ActionView) -> None:
    a = av.action
    with st.form(key=f'decide_{a.action_id}_{a.revision}', border=True):
        st.markdown('**Quyết định cho action này**')
        decision = st.radio('Quyết định', [ReviewDecision.APPROVE, ReviewDecision.REJECT], horizontal=True,
                            format_func=lambda d: common.DECISION_LABEL[d.value], label_visibility='collapsed')
        st.caption(f'Sẽ gửi kèm revision **{a.revision}** và hash `{a.payload_hash[:16]}…` bạn đang xem. '
                   '“Sửa (EDIT)” sẽ có ở nhiệm vụ F06 tiếp theo.')
        submitted = st.form_submit_button('Gửi quyết định', type='primary', disabled=not av.can_decide)
    if not av.can_decide:
        st.caption('Nút bị khóa vì vai trò hiện tại không đủ. Hãy “Đổi actor” sang Owner để duyệt.')
    if submitted:
        # Body KHÔNG có actor_id — backend tự lấy actor từ session token.
        body = ReviewDecisionInput(
            review_request_id=rr_id, submission_id=_submission_id(a.action_id, a.revision),
            decisions=[ReviewDecisionItem(action_id=a.action_id, decision=decision, revision=a.revision,
                                          reviewed_payload_hash=a.payload_hash)])
        try:
            resp = common.get_backend().submit_review_decisions(common.token(), body)
        except BackendError as e:
            common.handle_error(e)
            return
        st.session_state[LAST_RESPONSE_KEY] = resp.model_dump(mode='json')
        st.session_state.pop(f'tm_submission_{a.action_id}_{a.revision}', None)
        st.rerun()


def _render_spoof_demo(rr_id: str, av: ActionView) -> None:
    with st.expander('🛡️ Thử giả mạo: gửi body có actor_id của người khác'):
        st.caption('Mô phỏng một client sửa request để mạo danh Owner. Backend phải từ chối vì '
                   'ReviewDecisionInput không có trường actor_id (extra=forbid) và actor chỉ lấy từ session.')
        if st.button('Gửi request giả mạo', key=f'spoof_{av.action.action_id}'):
            forged = {
                'review_request_id': rr_id,
                'submission_id': str(uuid.uuid4()),
                'actor_id': 'demo-user-an',  # cố tình chèn
                'decisions': [{'action_id': av.action.action_id, 'decision': 'APPROVE',
                               'revision': av.action.revision, 'reviewed_payload_hash': av.action.payload_hash}],
            }
            st.code(str(forged), language='python')
            try:
                common.get_backend().submit_review_decisions(common.token(), forged)
                st.error('Backend đã chấp nhận request giả mạo — đây là lỗi!')
            except BackendError as e:
                st.success('Backend đã từ chối như mong đợi.')
                common.handle_error(e)


def render() -> None:
    actor = common.current_actor()
    if actor is None:
        st.rerun()

    st.title('📝 Review')
    common.demo_banner()
    try:
        view = common.get_backend().get_review_view(common.token())
    except BackendError as e:
        common.handle_error(e)
        return

    last = st.session_state.pop(LAST_RESPONSE_KEY, None)
    if last:
        ok = last['status'] in ('ACCEPTED', 'ALREADY_PROCESSED')
        (st.success if ok else st.error)(f'Phản hồi backend: **{last["status"]}** · resume: {last["resume_status"]}')
        for r in last['action_results']:
            err = f' · lỗi `{r["safe_error_code"]}`' if r.get('safe_error_code') else ''
            st.markdown(f'- {common.md_code(r["action_id"])} → **{common.md_inline(r["decision_status"])}**{err}')
        if last['status'] == 'CONFLICT':
            st.caption('submission_id này đã được dùng cho một quyết định KHÁC (khác nội dung, người gửi hoặc '
                       'project). Backend không áp dụng request này. Form đã được cấp submission_id mới — '
                       'kiểm tra lại trạng thái rồi gửi lại nếu cần.')
        elif last['status'] == 'ALREADY_PROCESSED':
            st.caption('Request trùng với một lần gửi trước (cùng submission_id, cùng nội dung): trả lại kết quả cũ, '
                       'không tạo approval mới (D25).')
        if ok:
            st.caption('resume_status=WAITING vì skeleton chưa nối LangGraph Command(resume) và F08.')

    if view.review is None:
        st.info('Project này không có đề xuất nào đang chờ duyệt.')
        return

    _render_status(view)
    st.divider()
    for av in view.actions:
        common.render_action_card(av)
        if view.review.status == 'PENDING' and av.action.status == ActionStatus.PENDING_REVIEW:
            _render_decision_form(view.review.review_request_id, av)
            _render_spoof_demo(view.review.review_request_id, av)
        for apv in av.approvals:
            st.caption(f'Đã quyết định: **{apv.decision.value}** bởi {common.md_code(apv.actor_id)} (từ server session) '
                       f'lúc {common.fmt_dt(apv.decided_at)}')

    if 'result' in common.pages():
        st.page_link(common.pages()['result'], label='Xem trang Result →', icon='📊')
