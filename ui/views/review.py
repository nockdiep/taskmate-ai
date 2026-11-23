"""Phê duyệt (F06) — proposal theo lô, F03 top 3, quyết định TỪNG action: duyệt / từ chối / sửa; kết quả thực thi.

- "Duyệt tất cả" chỉ là phím tắt: gửi nhiều quyết định APPROVE trong một submission; backend tạo Approval riêng
  cho từng action với payload_hash của chính action đó (§6.3). Không có hash chung cho cả lô.
- Body gửi đi KHÔNG có actor_id; backend tự lấy actor từ session token.
- UI không gọi Plane: APPROVE → backend F07 revalidate → Executor (mock). REJECT không ghi. EDIT → revision mới,
  approval cũ mất hiệu lực, phải duyệt lại. Không hiển thị thành công trước khi Executor trả kết quả.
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
from ui.views import common, layout, result
from ui.views import ui_kit as ui

LAST_RESPONSE_KEY = 'tm_last_review_response'
NO_VALUE = '__none__'
_PRIORITY_OPTIONS = [NO_VALUE, *[p.value for p in Priority]]
SUBMIT_LABEL = 'Gửi quyết định'
EDIT_SAVE_LABEL = 'Lưu bản sửa (EDIT)'
PICK_LABEL = 'Người phụ trách'
PICK_BUTTON = 'Chọn người phụ trách'
SPOOF_LABEL = 'Gửi request giả mạo'
BATCH_CONFIRM_LABEL = 'Tôi đã xem nội dung từng action'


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
    kind = f'Lô {rr.batch_id}' if rr.batch_id else 'Đề xuất đơn'
    ui.html(f'<div class="tm-card-head"><div class="tm-card-title">{ui.icon("bookmark", size=22)}'
            f'<span>{ui.esc(kind)}</span></div>{ui.status_badge(rr.status)}</div>'
            f'<div class="tm-status-row"><span>Review <b>{ui.esc(rr.review_request_id)}</b></span>'
            f'<span>Số action <b>{len(rr.action_ids)}</b></span>'
            f'<span>Hết hạn <b>{ui.esc(common.fmt_dt(rr.expires_at))}</b></span>'
            f'<span>Thread <b>{ui.esc(rr.thread_id)}</b></span></div>')
    if rr.status == 'PENDING':
        pending = sum(av.action.status == ActionStatus.PENDING_REVIEW for av in group.actions)
        st.warning(f'⏳ **Đang chờ duyệt (PENDING_REVIEW)** — {pending}/{len(group.actions)} action, '
                   f'{common.fmt_remaining(rr.expires_at)} (D20: 24h). Chưa action nào được ghi khi chưa duyệt.')
    elif rr.status == 'COMPLETED':
        st.success('Review đã có quyết định cho mọi action. Xem tab “Kết quả thực thi”.')
    elif rr.status == 'EXPIRED':
        st.error('Review đã hết hạn — cần tạo review mới.')
    else:
        st.info(f'Review ở trạng thái {rr.status}.')
    st.caption(f'Tóm tắt: {common.md_inline(rr.review_summary)}  ·  phát hành {common.fmt_dt(rr.issued_at)}')


def _render_batch_bar(group: ReviewGroup) -> None:
    """Phím tắt duyệt lô: chỉ gồm action PENDING mà actor hiện tại đủ quyền (backend vẫn kiểm tra lại)."""
    pending = [av for av in group.actions if av.action.status == ActionStatus.PENDING_REVIEW]
    if group.review.status != 'PENDING' or len(pending) < 2:
        return
    ids = group.decidable_ids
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
    digest = sha256_hex(canonical_json(current))
    with st.form(key=f'tm_batch_form_{rr_id}_{digest}', border=True):
        st.caption('Sẽ gửi MỘT submission gồm các quyết định APPROVE riêng cho: '
                   + ', '.join(common.md_code(i) for i in ids)
                   + '. Mỗi action có Approval và payload_hash riêng; action còn lại vẫn chờ.')
        # Khóa gắn với nội dung: nội dung lô đổi → ô xác nhận trở về chưa tick, phải xác nhận lại.
        confirm = st.checkbox(BATCH_CONFIRM_LABEL, key=f'tm_batch_confirm_{rr_id}_{digest}')
        go = st.form_submit_button(f'✅ Duyệt tất cả ({len(ids)})', type='primary')
    if seen is not None and seen != current:
        st.error('Nội dung lô đã thay đổi kể từ khi bạn xem. Hãy xem lại các action và xác nhận lại.')
        return
    if go and seen == current:
        if not confirm:
            st.error('Hãy tick xác nhận đã xem từng action trước khi duyệt cả lô.')
            return
        items = [ReviewDecisionItem(action_id=aid, decision=ReviewDecision.APPROVE, revision=rev,
                                    reviewed_payload_hash=h) for aid, rev, h in seen]
        key = f'batch_{rr_id}_{digest}'
        _submit(rr_id, items, key)


# ----------------------------------------------------------------------------- quyết định từng action

def _render_decision_form(rr_id: str, av: ActionView) -> None:
    a = av.action
    with st.form(key=f'tm_decide_{a.action_id}_{a.revision}', border=True):
        st.markdown('**Quyết định cho action này**')
        decision = st.radio('Quyết định', [ReviewDecision.APPROVE, ReviewDecision.REJECT], horizontal=True,
                            format_func=lambda d: common.DECISION_LABEL[d.value], label_visibility='collapsed',
                            key=f'tm_decision_{a.action_id}_{a.revision}')
        execution_note = ('F08 isolated executor chạy ở process riêng sau approval' if common.is_live_plane()
                          else 'Executor MOCK ghi và read-back')
        st.caption(f'Sẽ gửi kèm revision **{a.revision}** và hash `{a.payload_hash[:16]}…` bạn đang xem. '
                   f'Duyệt → backend F07 revalidate → {execution_note}. Từ chối → không ghi.')
        submitted = st.form_submit_button(SUBMIT_LABEL, type='primary', disabled=not av.can_decide)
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


def _render_assignee_picker(rr_id: str, av: ActionView, opts: EditOptions) -> None:
    """Chọn người phụ trách ngay cạnh gợi ý F03 (SPEC §5.4 bước 7, §6): đúng MỘT người hoặc chưa giao.

    Mặc định = người đang giao (chưa có → "(chưa giao)"), không tự chọn top-1. Giá trị gửi đi là Plane member ID (khóa
    của _member_options), không phải tên. Chỉ đổi assignee_ids của payload hiện tại rồi gửi EDIT — cùng đường với
    "Sửa đề xuất": revision mới, hash mới, F07 kiểm tra lại, approval cũ mất hiệu lực, phải duyệt lại."""
    a = av.action
    if a.operation != Operation.CREATE_WORK_ITEM or av.recommendation is None or not av.recommendation.verified:
        return
    if not av.can_decide:
        st.caption('Bạn không đủ quyền chọn người phụ trách cho action này.')
        return
    order, labels = _member_options(av, opts)
    current = (a.payload.assignee_ids or [NO_VALUE])[0]
    with st.form(key=f'tm_pick_{a.action_id}_{a.revision}', border=True):
        st.markdown(f'**{PICK_LABEL}**')
        choice = st.radio(PICK_LABEL, order, index=order.index(current), format_func=lambda x: labels[x],
                          label_visibility='collapsed', key=f'tm_pick_value_{a.action_id}_{a.revision}')
        st.caption('Chọn một ứng viên F03 hoặc thành viên hợp lệ khác → tạo revision mới (F07 kiểm tra lại) và phải '
                   'duyệt lại ở form bên dưới. Muốn để chưa giao: giữ "(chưa giao)" và duyệt như bình thường.')
        save = st.form_submit_button(PICK_BUTTON)
    if not save:
        return
    if choice == current:
        st.info('Người phụ trách không thay đổi — không tạo revision mới.')
        return
    try:
        edited = CreateWorkItemPayload.model_validate(
            {**a.payload.model_dump(), 'assignee_ids': None if choice == NO_VALUE else [choice]})
    except ValidationError:
        st.error('Lựa chọn người phụ trách không hợp lệ.')
        return
    _submit(rr_id, [_item(av, ReviewDecision.EDIT, edited)], f'pick_{a.action_id}_{a.revision}')


def _render_edit_form(rr_id: str, av: ActionView, opts: EditOptions) -> None:
    a = av.action
    if a.operation != Operation.CREATE_WORK_ITEM:
        return
    p = a.payload
    k = f'tm_edit_{a.action_id}_{a.revision}'
    with st.expander('Sửa đề xuất (EDIT → revision mới, phải duyệt lại)', icon=':material/edit:'):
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
            st.caption('EDIT tăng revision, tạo payload_hash mới, F07 kiểm tra lại và làm mất hiệu lực approval cũ. '
                       'Sửa không làm giảm mức duyệt cần thiết (§6.2: không hạ priority/bỏ Cycle để né duyệt).')
            saved = st.form_submit_button(EDIT_SAVE_LABEL)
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
    with st.expander('Thử giả mạo: gửi body có actor_id của người khác', icon=':material/shield:'):
        st.caption('Mô phỏng một client sửa request để mạo danh Owner. Backend phải từ chối vì '
                   'ReviewDecisionInput không có trường actor_id (extra=forbid) và actor chỉ lấy từ session.')
        if st.button(SPOOF_LABEL, key=f'spoof_{av.action.action_id}_{av.action.revision}'):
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


def _render_revisions(av: ActionView) -> None:
    """Lịch sử quyết định/revision của action (Approval: APPROVE/REJECT/EDIT; actor lấy từ server session)."""
    if not av.approvals:
        return
    rows = []
    for apv in av.approvals:
        state = 'đã dùng' if apv.consumed_at else ('mất hiệu lực' if apv.invalidated_at else '—')
        rows.append([ui.status_badge(apv.decision.value), f'rev {apv.revision}', ui.esc(apv.actor_id),
                     ui.esc(common.fmt_dt(apv.decided_at)), ui.esc(apv.reviewed_payload_hash[:16] + '…'),
                     ui.esc(state)])
    with st.expander(f'Lịch sử quyết định / revision ({len(av.approvals)})', icon=':material/history:'):
        ui.html(ui.table(['Quyết định', 'Revision', 'Actor (server)', 'Lúc', 'Hash đã xem', 'Approval'], rows))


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
        st.caption('Mọi action đã có quyết định. Xem trạng thái từng action và read-back trong tab Kết quả thực thi.')


def _render_group(group: ReviewGroup, opts: EditOptions, ctx: str) -> None:
    rr_id = group.review.review_request_id
    with ui.card(f'{ctx}_rr_{rr_id}'):
        _render_status(group)
        _render_batch_bar(group)
    for av in group.actions:
        with ui.card(f'{ctx}_act_{av.action.action_id}'):
            common.render_action_card(av)
            ui.html(ui.steps(common.pipeline_steps(av)))
            common.render_recommendation(av.recommendation)
            if group.review.status == 'PENDING' and av.action.status == ActionStatus.PENDING_REVIEW:
                _render_assignee_picker(rr_id, av, opts)
                _render_decision_form(rr_id, av)
                _render_edit_form(rr_id, av, opts)
                _render_spoof_demo(rr_id, av)
            common.render_execution(av.execution)
            _render_revisions(av)


def _summary(view, pending_groups) -> None:
    pending = [av for g in pending_groups for av in g.actions if av.action.status == ActionStatus.PENDING_REVIEW]
    decidable = sum(len(g.decidable_ids) for g in pending_groups)
    done = sum(1 for g in view.groups for av in g.actions if av.action.status != ActionStatus.PENDING_REVIEW)
    owner = sum(1 for av in pending if av.required_role.value != 'MEMBER')
    cards = [('Chờ phê duyệt', len(pending), 'orange', 'clock', 'action PENDING_REVIEW'),
             ('Bạn đủ quyền duyệt', decidable, 'blue', 'check', 'theo vai trò hiện tại (backend kiểm tra lại)'),
             ('Cần Owner', owner, 'violet', 'user', 'vai trò duyệt OWNER / AUTHORIZED_ROLE'),
             ('Đã có quyết định', done, 'green', 'shield', 'đã duyệt / từ chối / vô hiệu / hết hạn')]
    with st.container(key='tm_kpi_row'):
        for col, (label, value, tone, icon_name, meta) in zip(st.columns(4, gap='medium'), cards):
            with col:
                ui.html(ui.kpi_card(label=label, value=value, tone=tone, icon_name=icon_name, meta=ui.esc(meta)))


def render() -> None:
    actor = common.require_actor()
    layout.page_header(actor, 'Phê duyệt',
                       'F06 — duyệt / từ chối / sửa từng action. Proposal → F07 → F06 → F07 revalidate → F08 → read-back.')
    try:
        view = common.get_backend().get_review_view(common.token())
    except BackendError as e:
        common.handle_error(e)
        return

    _render_last_response()
    pending = [g for g in view.groups if g.review.status == 'PENDING']
    done = [g for g in view.groups if g.review.status != 'PENDING']
    _summary(view, pending)
    t_pending, t_done, t_result = st.tabs([f'Chờ phê duyệt ({len(pending)})', f'Đã xử lý ({len(done)})',
                                           'Kết quả thực thi'])
    with t_pending:
        if not pending:
            st.info('Project này không có đề xuất nào đang chờ duyệt.')
        for g in pending:
            _render_group(g, view.edit_options, 'p')
    with t_done:
        if not done:
            ui.html(ui.empty('Chưa có review hoàn tất', 'Review đã có quyết định cho mọi action sẽ hiện ở đây.'))
        for g in done:
            _render_group(g, view.edit_options, 'd')
    with t_result:
        result.render_body()
