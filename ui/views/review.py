"""Trang Review (F06) — hiển thị proposal theo lô, F03 top 3, và quyết định TỪNG action: duyệt / từ chối / sửa.

- "Duyệt tất cả" chỉ là phím tắt: gửi nhiều quyết định APPROVE trong một submission; backend tạo Approval riêng
  cho từng action với payload_hash của chính action đó (§6.3). Không có hash chung cho cả lô.
- Body gửi đi KHÔNG có actor_id; backend tự lấy actor từ session token.
- UI không gọi Plane: APPROVE → backend F07 revalidate → Executor (mock).
"""
from __future__ import annotations

import uuid
from datetime import date

import streamlit as st
from pydantic import ValidationError

from shared.hashing import canonical_json, sha256_hex
from shared.models import (
    ActionStatus,
    CreateWorkItemPayload,
    Operation,
    Priority,
    ReviewDecision,
    ReviewDecisionInput,
    ReviewDecisionItem,
)
from ui.demo_backend import ActionView, BackendError, EditOptions, ReviewGroup
from ui.views import common

LAST_RESPONSE_KEY = 'tm_last_review_response'
NO_VALUE = '__none__'
_PRIORITY_OPTIONS = [NO_VALUE, *[p.value for p in Priority]]


def _submission_id(key_suffix: str) -> str:
    """Khóa idempotency (D25): giữ nguyên khi bấm lại/rerun cho tới khi nhận được phản hồi."""
    key = f'tm_submission_{key_suffix}'
    if key not in st.session_state:
        st.session_state[key] = str(uuid.uuid4())
    return st.session_state[key]


def _submit(rr_id: str, items: list[ReviewDecisionItem], key_suffix: str) -> None:
    body = ReviewDecisionInput(review_request_id=rr_id, submission_id=_submission_id(key_suffix), decisions=items)
    try:
        resp = common.get_backend().submit_review_decisions(common.token(), body)
    except BackendError as e:
        common.handle_error(e)
        return
    st.session_state[LAST_RESPONSE_KEY] = resp.model_dump(mode='json')
    st.session_state.pop(f'tm_submission_{key_suffix}', None)
    st.rerun()


def _item(av: ActionView, decision: ReviewDecision, edited=None) -> ReviewDecisionItem:
    a = av.action
    return ReviewDecisionItem(action_id=a.action_id, decision=decision, revision=a.revision,
                              reviewed_payload_hash=a.payload_hash, edited_payload=edited)


# ----------------------------------------------------------------------------- trạng thái review / lô

def _render_status(group: ReviewGroup) -> None:
    rr = group.review
    c1, c2, c3, c4 = st.columns(4)
    c1.markdown(f'Review  \n{common.status_md(rr.status)}')
    c2.markdown(f'Lô  \n{common.md_code(rr.batch_id or "—")}')
    c3.markdown(f'Số action  \n**{len(rr.action_ids)}**')
    c4.markdown(f'Hết hạn  \n{common.fmt_dt(rr.expires_at)}')

    if rr.status == 'PENDING':
        pending = sum(av.action.status == ActionStatus.PENDING_REVIEW for av in group.actions)
        st.warning(f'⏳ **Đang chờ duyệt (PENDING_REVIEW)** — {pending}/{len(group.actions)} action, '
                   f'{common.fmt_remaining(rr.expires_at)} (D20: 24h). Chưa action nào được ghi khi chưa duyệt.')
    elif rr.status == 'COMPLETED':
        st.success('Review đã có quyết định cho mọi action. Xem kết quả ở trang Result.')
    elif rr.status == 'EXPIRED':
        st.error('Review đã hết hạn — cần tạo review mới.')
    else:
        st.info(f'Review ở trạng thái {rr.status}.')
    st.caption(f'Tóm tắt: {common.md_inline(rr.review_summary)}  ·  phát hành {common.fmt_dt(rr.issued_at)}  ·  '
               f'thread {common.md_code(rr.thread_id)}')


def _render_batch_bar(group: ReviewGroup) -> None:
    """Phím tắt duyệt lô: chỉ gồm action PENDING mà actor hiện tại đủ quyền (backend vẫn kiểm tra lại)."""
    pending = [av for av in group.actions if av.action.status == ActionStatus.PENDING_REVIEW]
    if group.review.status != 'PENDING' or len(pending) < 2:
        return
    ids = group.decidable_ids
    with st.container(border=True):
        st.markdown(f'**Duyệt theo lô** — bạn đủ quyền duyệt **{len(ids)}/{len(pending)}** action đang chờ.')
        if not ids:
            st.caption('Không có action nào bạn đủ quyền duyệt. Action cần Owner sẽ chờ Owner (§6.3).')
            return
        rr_id = group.review.review_request_id
        # Snapshot (action_id, revision, payload_hash) ĐANG hiển thị. Khi bấm nút, Streamlit chạy lại script và
        # đọc view MỚI từ backend; quyết định phải gắn với snapshot của lần hiển thị TRƯỚC (thứ người dùng đã xem),
        # không phải revision mới do phiên khác vừa sửa (§6.1, D25: APPROVE khớp revision/hash được xem).
        current = [[av.action.action_id, av.action.revision, av.action.payload_hash]
                   for av in pending if av.action.action_id in ids]
        seen_key = f'tm_batch_seen_{rr_id}'
        seen = st.session_state.get(seen_key)
        st.session_state[seen_key] = current
        digest = sha256_hex(canonical_json(current))[:16]
        with st.form(key=f'tm_batch_form_{rr_id}', border=False):
            st.caption('Sẽ gửi MỘT submission gồm các quyết định APPROVE riêng cho: '
                       + ', '.join(common.md_code(i) for i in ids)
                       + '. Mỗi action có Approval và payload_hash riêng; action còn lại vẫn chờ.')
            # Khóa gắn với nội dung: nội dung lô đổi → ô xác nhận trở về chưa tick, phải xác nhận lại.
            confirm = st.checkbox('Tôi đã xem nội dung từng action', key=f'tm_batch_confirm_{rr_id}_{digest}')
            go = st.form_submit_button(f'✅ Duyệt tất cả ({len(ids)})', type='primary')
        if go:
            if seen != current:
                st.error('Nội dung lô đã thay đổi kể từ khi bạn xem (action được sửa sang revision mới, đã có '
                         'quyết định hoặc quyền duyệt thay đổi). KHÔNG gửi quyết định nào — hãy xem lại nội dung '
                         'hiện tại và xác nhận lại.')
                return
            if not confirm:
                st.error('Hãy tick xác nhận đã xem từng action trước khi duyệt cả lô.')
                return
            items = [ReviewDecisionItem(action_id=aid, decision=ReviewDecision.APPROVE, revision=rev,
                                        reviewed_payload_hash=h) for aid, rev, h in seen]
            key = f'batch_{rr_id}_' + '_'.join(f'{aid}r{rev}' for aid, rev, _ in seen)
            _submit(rr_id, items, key)


# ----------------------------------------------------------------------------- quyết định từng action

def _render_decision_form(rr_id: str, av: ActionView) -> None:
    a = av.action
    with st.form(key=f'tm_decide_{a.action_id}_{a.revision}', border=True):
        st.markdown('**Quyết định cho action này**')
        decision = st.radio('Quyết định', [ReviewDecision.APPROVE, ReviewDecision.REJECT], horizontal=True,
                            format_func=lambda d: common.DECISION_LABEL[d.value], label_visibility='collapsed',
                            key=f'tm_decision_{a.action_id}_{a.revision}')
        st.caption(f'Sẽ gửi kèm revision **{a.revision}** và hash `{a.payload_hash[:16]}…` bạn đang xem. '
                   'Duyệt → backend F07 revalidate → Executor (MOCK) ghi và read-back.')
        submitted = st.form_submit_button('Gửi quyết định', type='primary', disabled=not av.can_decide)
    if not av.can_decide:
        st.caption('Nút bị khóa vì vai trò hiện tại không đủ cho action này. Hãy “Đổi actor” sang người có quyền.')
    if submitted:
        _submit(rr_id, [_item(av, decision)], f'{a.action_id}_{a.revision}')


def _member_options(av: ActionView, opts: EditOptions) -> tuple[list[str], dict[str, str]]:
    labels = {NO_VALUE: '(chưa giao)'}
    order = [NO_VALUE]
    rv = av.recommendation
    if rv is not None and rv.verified:
        for c in rv.recommendation.candidates:
            labels[c.member_id] = f'⭐ F03 #{c.rank} — {c.display_name} ({common.FIT_LABEL[c.fit_level.value]})'
            order.append(c.member_id)
    for mid, name in opts.members:
        if mid not in labels:
            labels[mid] = name
            order.append(mid)
    for mid in getattr(av.action.payload, 'assignee_ids', None) or []:   # người đang giao (có thể không eligible)
        if mid not in labels:
            labels[mid] = f'{", ".join(av.assignee_names) or mid} (hiện tại)'
            order.append(mid)
    return order, labels


def _render_edit_form(rr_id: str, av: ActionView, opts: EditOptions) -> None:
    a = av.action
    if a.operation != Operation.CREATE_WORK_ITEM:
        return
    p = a.payload
    k = f'tm_edit_{a.action_id}_{a.revision}'
    with st.expander('✏️ Sửa đề xuất (EDIT → revision mới, phải duyệt lại)'):
        if not av.can_decide:
            st.caption('Bạn không đủ quyền sửa action này.')
            return
        m_order, m_labels = _member_options(av, opts)
        c_labels = {NO_VALUE: '(không gắn Cycle)', **dict(opts.cycles)}
        cur_assignee = (p.assignee_ids or [NO_VALUE])[0]
        with st.form(key=f'{k}_form', border=False):
            title = st.text_input('Tiêu đề', value=p.title, key=f'{k}_title')
            desc = st.text_area('Mô tả', value=p.description or '', key=f'{k}_desc')
            ac = st.text_area('Tiêu chí chấp nhận (mỗi dòng một tiêu chí)', value='\n'.join(p.acceptance_criteria or []),
                              key=f'{k}_ac')
            c1, c2 = st.columns(2)
            prio = c1.selectbox('Priority', _PRIORITY_OPTIONS,
                                index=_PRIORITY_OPTIONS.index(p.priority.value if p.priority else NO_VALUE),
                                format_func=lambda x: '(không đặt)' if x == NO_VALUE else x, key=f'{k}_prio')
            due = c2.date_input('Hạn chót (để trống = không đặt)', value=p.due_date, format='DD/MM/YYYY',
                                key=f'{k}_due')
            assignee = c1.selectbox('Người được giao', m_order, index=m_order.index(cur_assignee),
                                    format_func=lambda x: m_labels[x], key=f'{k}_assignee')
            c_order = list(c_labels)
            cycle = c2.selectbox('Cycle', c_order, index=c_order.index(p.cycle_id or NO_VALUE)
                                 if (p.cycle_id or NO_VALUE) in c_order else 0,
                                 format_func=lambda x: c_labels[x], key=f'{k}_cycle')
            st.caption('Sửa không làm giảm mức duyệt cần thiết (§6.2: không hạ priority/bỏ Cycle để né duyệt).')
            saved = st.form_submit_button('Lưu bản sửa (EDIT)')
        if saved:
            try:
                edited = CreateWorkItemPayload(
                    title=title.strip(), description=desc.strip() or None,
                    acceptance_criteria=[x.strip() for x in ac.splitlines() if x.strip()] or None,
                    priority=None if prio == NO_VALUE else Priority(prio),
                    due_date=due if isinstance(due, date) else None,
                    assignee_ids=None if assignee == NO_VALUE else [assignee],
                    cycle_id=None if cycle == NO_VALUE else cycle, label_ids=p.label_ids)
            except ValidationError:
                st.error('Bản sửa không hợp lệ (ví dụ tiêu đề trống).')
                return
            _submit(rr_id, [_item(av, ReviewDecision.EDIT, edited)], f'edit_{a.action_id}_{a.revision}')


def _render_spoof_demo(rr_id: str, av: ActionView) -> None:
    with st.expander('🛡️ Thử giả mạo: gửi body có actor_id của người khác'):
        st.caption('Mô phỏng một client sửa request để mạo danh Owner. Backend phải từ chối vì '
                   'ReviewDecisionInput không có trường actor_id (extra=forbid) và actor chỉ lấy từ session.')
        if st.button('Gửi request giả mạo', key=f'spoof_{av.action.action_id}_{av.action.revision}'):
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


# ----------------------------------------------------------------------------- trang

def _render_last_response() -> None:
    last = st.session_state.pop(LAST_RESPONSE_KEY, None)
    if not last:
        return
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
    if last['resume_status'] == 'WAITING' and ok:
        st.caption('resume_status=WAITING: review vẫn còn action chờ quyết định.')
    elif last['resume_status'] == 'RESUMED':
        st.caption('resume_status=RESUMED: mọi action đã có quyết định; luồng đã chạy tiếp (F07 revalidate → '
                   'Executor MOCK). Chưa nối LangGraph Command(resume) thật.')


def _render_group(group: ReviewGroup, opts: EditOptions) -> None:
    rr_id = group.review.review_request_id
    _render_status(group)
    _render_batch_bar(group)
    for av in group.actions:
        common.render_action_card(av)
        common.render_recommendation(av.recommendation)
        if group.review.status == 'PENDING' and av.action.status == ActionStatus.PENDING_REVIEW:
            _render_decision_form(rr_id, av)
            _render_edit_form(rr_id, av, opts)
            _render_spoof_demo(rr_id, av)
        common.render_execution(av.execution)
        for apv in av.approvals:
            st.caption(f'Đã quyết định: **{apv.decision.value}** (rev {apv.revision}) bởi {common.md_code(apv.actor_id)} '
                       f'(từ server session) lúc {common.fmt_dt(apv.decided_at)}')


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

    _render_last_response()
    pending = [g for g in view.groups if g.review.status == 'PENDING']
    done = [g for g in view.groups if g.review.status != 'PENDING']
    if not pending:
        st.info('Project này không có đề xuất nào đang chờ duyệt.')
    for g in pending:
        st.divider()
        _render_group(g, view.edit_options)
    if done:
        st.divider()
        st.markdown(f'### Review đã xong ({len(done)})')
        st.caption('Các review dưới đây không còn action chờ duyệt (kết quả chi tiết ở trang Result).')
        for g in done:
            with st.container(border=True):   # không dùng expander: thẻ action bên trong đã có expander
                _render_group(g, view.edit_options)

    if 'result' in common.pages():
        st.page_link(common.pages()['result'], label='Xem trang Result →', icon='📊')
