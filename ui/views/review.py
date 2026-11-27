"""Phê duyệt (F06) — proposal theo lô, F03 top 3, quyết định TỪNG action: duyệt / từ chối / sửa; kết quả thực thi.

- "Duyệt tất cả" chỉ là phím tắt: gửi nhiều quyết định APPROVE trong một submission; backend tạo Approval riêng
  cho từng action với payload_hash của chính action đó (§6.3). Không có hash chung cho cả lô.
- Body gửi đi KHÔNG có actor_id; backend tự lấy actor từ session token.
- UI không gọi Plane: APPROVE → backend F07 revalidate → Executor (mock). REJECT không ghi. EDIT → revision mới,
  approval cũ mất hiệu lực, phải duyệt lại. Không hiển thị thành công trước khi Executor trả kết quả.
"""
from __future__ import annotations

import os
from pathlib import Path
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
from ui.views import common, layout
from ui.views import ui_kit as ui

LAST_RESPONSE_KEY = 'tm_last_review_response'
RECEIPTS_KEY = 'tm_review_receipts'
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
    receipts = st.session_state.get(RECEIPTS_KEY, {})
    # Chống gửi lại QUYẾT ĐỊNH đã được nhận; EDIT (kể cả sửa action đã duyệt) không bị chặn bởi receipt.
    if any(item.decision in (ReviewDecision.APPROVE, ReviewDecision.REJECT)
           and (rr_id, item.action_id, item.revision) in receipts for item in items):
        return
    body = ReviewDecisionInput(review_request_id=rr_id, submission_id=_submission_id(key_suffix), decisions=items)
    editing = bool(items) and all(item.decision == ReviewDecision.EDIT for item in items)
    try:
        with st.spinner('Đang cập nhật người phụ trách…' if editing else 'Đang gửi quyết định…'):
            resp = common.get_backend().submit_review_decisions(common.token(), body)
    except BackendError as e:
        common.handle_error(e)
        return
    if resp.status in ('ACCEPTED', 'ALREADY_PROCESSED'):
        confirmed = {r.action_id: r.decision_status for r in resp.action_results if r.safe_error_code is None}
        for item in items:
            if item.decision in (ReviewDecision.APPROVE, ReviewDecision.REJECT) and item.action_id in confirmed:
                receipts[(rr_id, item.action_id, item.revision)] = confirmed[item.action_id]
        st.session_state[RECEIPTS_KEY] = receipts
    # Ghi kèm loại quyết định đã gửi: EDIT (chọn người / lưu bản sửa) không được báo như một quyết định duyệt.
    st.session_state[LAST_RESPONSE_KEY] = {**resp.model_dump(mode='json'),
                                           'sent': {item.action_id: item.decision.value for item in items}}
    st.session_state.pop(f'tm_submission_{key_suffix}', None)
    st.session_state.pop('tm_sidebar_pending_cache', None)
    st.rerun()


def _item(av: ActionView, decision: ReviewDecision, edited=None) -> ReviewDecisionItem:
    a = av.action
    return ReviewDecisionItem(action_id=a.action_id, decision=decision, revision=a.revision,
                              reviewed_payload_hash=a.payload_hash, edited_payload=edited)


# ----------------------------------------------------------------------------- trạng thái review / lô

_SOURCE_LABELS = {'F01': 'Mục tiêu dự án', 'F02': 'Biên bản họp', 'F05': 'AI Workspace'}
_GROUP_LABELS = {'PENDING': 'Chờ xét duyệt', 'COMPLETED': 'Đã hoàn tất xét duyệt',
                 'EXPIRED': 'Hết hạn xét duyệt', 'CANCELLED': 'Đã hủy xét duyệt'}


def _decisions(group: ReviewGroup) -> dict[str, ReviewDecision]:
    """Đọc quyết định đúng nội dung được xét trong yêu cầu của nhóm."""
    request = group.review
    return {
        av.action.action_id: approval.decision
        for av in group.actions for approval in av.approvals
        if approval.review_request_id == request.review_request_id
        and approval.reviewed_payload_hash == request.payload_hashes.get(av.action.action_id)
        and approval.decision in (ReviewDecision.APPROVE, ReviewDecision.REJECT)
    }


def _render_status(group: ReviewGroup, decisions: dict[str, ReviewDecision]) -> None:
    rr, batch = group.review, group.batch
    source = batch.source_feature if batch else (group.actions[0].action.source_feature if group.actions else None)
    title = ('Nhóm đề xuất từ biên bản họp' if source and source.value == 'F02' else 'Nhóm đề xuất') if batch or rr.batch_id else 'Đề xuất đơn'
    if not (batch or rr.batch_id) and group.actions:
        title = common.action_title(group.actions[0])
    ui.html(ui.card_head(title, 'bookmark'))
    if source:
        st.caption(f'Nguồn {_SOURCE_LABELS.get(source.value, "AI Workspace")} · {common.fmt_dt(batch.created_at if batch else rr.issued_at)}')
    label = _GROUP_LABELS[rr.status]
    if rr.status == 'PENDING':
        st.warning(f'Đang chờ duyệt · {common.fmt_remaining(rr.expires_at)}')
    elif rr.status == 'EXPIRED':
        st.warning(label)
    else:
        st.info(label)
    total = len(rr.action_ids)
    approved = sum(d == ReviewDecision.APPROVE for d in decisions.values())
    rejected = sum(d == ReviewDecision.REJECT for d in decisions.values())
    decided = approved + rejected
    st.progress(decided / total, text=f'{decided}/{total} công việc đã có quyết định')
    st.caption(f'{total} công việc · {approved} đã duyệt · {rejected} đã từ chối · {total - decided} chưa có quyết định')


def _render_batch_bar(group: ReviewGroup) -> None:
    """Phím tắt duyệt lô: chỉ gồm action PENDING mà actor hiện tại đủ quyền (backend vẫn kiểm tra lại)."""
    pending = [av for av in group.actions if av.action.status == ActionStatus.PENDING_REVIEW]
    if group.review.status != 'PENDING' or len(group.review.action_ids) < 2 or not pending:
        return
    ids = group.decidable_ids
    st.markdown(f'**Duyệt theo lô** — bạn đủ quyền duyệt **{len(ids)}/{len(pending)}** action đang chờ.')
    if not ids:
        st.caption('Không có công việc nào trong nhóm mà bạn đủ quyền duyệt.')
        return
    rr_id = group.review.review_request_id
    receipts = st.session_state.get(RECEIPTS_KEY, {})
    if any((rr_id, av.action.action_id, av.action.revision) in receipts for av in pending):
        st.info('Đợi cập nhật nhóm đề xuất trước khi duyệt theo lô. Bạn vẫn có thể xem từng đề xuất.')
        return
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
        st.caption(f'Bạn sẽ duyệt {len(ids)} đề xuất đủ quyền trong nhóm. Các đề xuất còn lại vẫn chờ.')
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
        st.markdown('**Quyết định cho công việc này**')
        decision = st.radio('Quyết định', [ReviewDecision.APPROVE, ReviewDecision.REJECT], index=None, horizontal=True,
                            format_func=lambda d: common.DECISION_LABEL[d.value], label_visibility='collapsed',
                            key=f'tm_decision_{a.action_id}_{a.revision}')
        st.caption('Hệ thống sẽ kiểm tra lại trước khi thực thi trên Plane.')
        submitted = st.form_submit_button(SUBMIT_LABEL, type='primary', disabled=not av.can_decide)
    if not av.can_decide:
        st.caption('Bạn chưa có quyền quyết định công việc này.')
    if submitted:
        if decision is None:
            st.error('Hãy chủ động chọn Duyệt hoặc Từ chối trước khi xác nhận.')
            return
        _submit(rr_id, [_item(av, decision)], f'{a.action_id}_{a.revision}')


def _member_options(av: ActionView, opts: EditOptions) -> tuple[list[str], dict[str, str]]:
    labels = {NO_VALUE: '(chưa giao)'}
    order = [NO_VALUE]
    rv = av.recommendation
    if rv is not None and rv.verified:
        for c in rv.recommendation.candidates:
            labels[c.member_id] = f'Gợi ý {c.rank} · {c.display_name} ({common.FIT_LABEL[c.fit_level.value]})'
            order.append(c.member_id)
    for mid, name in opts.members:
        if mid not in labels:
            labels[mid] = name
            order.append(mid)
    for mid in getattr(av.action.payload, 'assignee_ids', None) or []:   # người đang giao (có thể không eligible)
        if mid not in labels:
            labels[mid] = f'{", ".join(av.assignee_names) or "Chưa rõ tên"} (hiện tại)'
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
        st.caption('Bạn không đủ quyền chọn người phụ trách cho công việc này.')
        return
    order, labels = _member_options(av, opts)
    current = (a.payload.assignee_ids or [NO_VALUE])[0]
    with st.form(key=f'tm_pick_{a.action_id}_{a.revision}', border=True):
        st.markdown(f'**{PICK_LABEL}**')
        choice = st.radio(PICK_LABEL, order, index=order.index(current), format_func=lambda x: labels[x],
                          label_visibility='collapsed', key=f'tm_pick_value_{a.action_id}_{a.revision}')
        st.caption('Đổi người phụ trách sẽ cập nhật đề xuất để xét duyệt lại.')
        save = st.form_submit_button(PICK_BUTTON)
    if not save:
        return
    if choice == current:
        st.info('Người phụ trách không thay đổi.')
        return
    try:
        edited = CreateWorkItemPayload.model_validate(
            {**a.payload.model_dump(), 'assignee_ids': None if choice == NO_VALUE else [choice]})
    except ValidationError:
        st.error('Lựa chọn người phụ trách không hợp lệ.')
        return
    _submit(rr_id, [_item(av, ReviewDecision.EDIT, edited)], f'pick_{a.action_id}_{a.revision}')

def _render_cycle_picker(rr_id: str, av: ActionView, opts: EditOptions) -> None:
    a = av.action

    if a.operation != Operation.CREATE_WORK_ITEM:
        return

    if not av.can_decide:
        return

    labels = {
        NO_VALUE: 'Không gắn Cycle (Backlog)',
        **dict(opts.cycles)
    }

    current = a.payload.cycle_id or NO_VALUE

    if current not in labels:
        st.warning('Chưa xác minh được Cycle hiện tại.')
        return

    if not opts.cycles:
        st.caption('Chưa có danh sách Cycle khả dụng.')
        return

    order = list(labels)

    with st.form(
        key=f'tm_cycle_{a.action_id}_{a.revision}',
        border=True
    ):
        choice = st.selectbox(
            'Cycle (Sprint)',
            order,
            index=order.index(current),
            format_func=lambda x: labels[x]
        )

        save = st.form_submit_button('Lưu Cycle')

    if not save:
        return

    if choice == current:
        st.info('Cycle không thay đổi.')
        return

    try:
        edited = CreateWorkItemPayload.model_validate({
            **a.payload.model_dump(),
            'cycle_id': None if choice == NO_VALUE else choice
        })
    except ValidationError:
        st.error('Lựa chọn Cycle không hợp lệ.')
        return

    _submit(
        rr_id,
        [_item(av, ReviewDecision.EDIT, edited)],
        f'cycle_{a.action_id}_{a.revision}'
    )
def _render_edit_form(rr_id: str, av: ActionView, opts: EditOptions) -> None:
    a = av.action
    if a.operation != Operation.CREATE_WORK_ITEM:
        return
    p = a.payload
    k = f'tm_edit_{a.action_id}_{a.revision}'
    with st.expander('Sửa đề xuất', icon=':material/edit:'):
        if not (av.can_decide or av.can_edit):
            st.caption('Bạn không đủ quyền sửa đề xuất này.')
            return
        if av.can_edit:
            st.caption('Công việc này đã được duyệt. Lưu bản sửa sẽ hủy phê duyệt hiện tại và cần duyệt lại.')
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
            st.caption('Sau khi lưu, đề xuất cần được kiểm tra và xét duyệt lại.')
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
    if last['status'] not in ('ACCEPTED', 'ALREADY_PROCESSED'):
        st.error('Chưa tiếp nhận quyết định. Hãy kiểm tra lại trạng thái đề xuất.')
        return
    results = last['action_results']
    if any(row.get('safe_error_code') for row in results):
        st.warning('Một hoặc nhiều quyết định không áp dụng được. Hãy kiểm tra quyền và trạng thái đề xuất.')
    sent = last.get('sent') or {}
    accepted = [sent.get(row['action_id']) for row in results if not row.get('safe_error_code')]
    if any(kind != 'EDIT' for kind in accepted):
        st.success('Đã tiếp nhận quyết định.')
    if 'EDIT' in accepted:
        st.info('Đã cập nhật đề xuất. Đề xuất chưa được duyệt — hãy xem lại và chủ động chọn Duyệt nếu đồng ý.')
    if last['resume_status'] == 'WAITING':
        st.caption('Vẫn còn đề xuất chờ quyết định.')


def _render_work(av: ActionView, decision: ReviewDecision | None, pending_count: int, *, batch_wait: bool,
                 group_actions: list[ActionView] | None = None) -> None:
    a, p = av.action, av.action.payload
    ui.html(ui.card_head(common.action_title(av), 'file'))
    priority = getattr(p, 'priority', None)
    priorities = {'urgent': 'Khẩn cấp', 'high': 'Cao', 'medium': 'Trung bình', 'low': 'Thấp', 'none': 'Không đặt'}
    ui.html(ui.kv([
        ('Thao tác', ui.esc(common.OP_LABEL.get(a.operation.value, 'Thay đổi công việc'))),
        ('Người phụ trách', ui.esc(', '.join(av.assignee_names) or 'Chưa phân công')),
        ('Thời hạn', ui.esc(common.fmt_date(getattr(p, 'due_date', None)))),
        ('Ưu tiên', ui.esc(priorities.get(priority.value.lower(), 'Chưa xác định') if priority else 'Không đặt')),
        ('Cycle', ui.esc(av.cycle_name or 'Chưa gắn Cycle')),
    ]))
    if decision is not None:
        st.caption('Đã duyệt' if decision == ReviewDecision.APPROVE else 'Đã từ chối')
    # Cùng hàm với trang Chi tiết đề xuất → cùng một câu trạng thái ở mọi màn hình (dựng từ dữ liệu thật).
    text, tone = common.action_state_text(av, group_actions)
    if (batch_wait and decision == ReviewDecision.APPROVE and a.status == ActionStatus.APPROVED
            and av.execution is None):
        st.info(text)
    elif tone in ('warn', 'error') and a.status != ActionStatus.REJECTED:
        st.warning(text)
    else:
        mock = tone == 'ok' and av.execution is not None and av.execution.execution_mode == 'MOCK'
        st.caption(text + (' (môi trường mô phỏng)' if mock else ''))
    if not a.read_complete:
        st.warning('Dữ liệu đối chiếu chưa đầy đủ.')
    if av.due_date_in_past:
        st.warning('Thời hạn đã qua.')
    for duplicate in a.duplicate_candidates:
        st.caption(f'Có thể trùng: {common.md_inline(duplicate.title)}')
    if av.validation and not av.validation.passed:
        for error in av.validation.errors:
            st.warning(common.md_inline(error.safe_message))
    if common.business_note(av):
        st.caption(common.md_inline(common.business_note(av)))
    if description := getattr(p, 'description', None):
        st.markdown(common.md(description))
    if criteria := getattr(p, 'acceptance_criteria', None):
        st.markdown('**Tiêu chí nghiệm thu**\n' + '\n'.join(f'- {common.md_inline(x)}' for x in criteria))
    for evidence in a.evidence_refs:
        if evidence.excerpt:
            st.caption(f'Căn cứ: {common.md_inline(evidence.excerpt)}')


def _render_group(group: ReviewGroup, opts: EditOptions) -> None:
    rr = group.review
    rr_id = rr.review_request_id
    decisions = _decisions(group)
    awaiting = {av.action.action_id for av in group.pending_actions}
    state_key = f'tm_review_open_{rr_id}'
    opened = st.session_state.setdefault(state_key, rr.status == 'PENDING')
    with ui.card(f'review_group_{rr_id}'):
        _render_status(group, decisions)
        if st.button('Thu gọn nhóm' if opened else 'Mở nhóm', key=f'tm_review_toggle_{rr_id}'):
            st.session_state[state_key] = not opened
            st.rerun()
        if not opened:
            return
        _render_batch_bar(group)
        for av in group.actions:
            aid = av.action.action_id
            with st.container(border=True):
                _render_work(av, decisions.get(aid), len(awaiting),
                             batch_wait=bool(rr.batch_id and rr.status == 'PENDING' and awaiting),
                             group_actions=group.actions)
                common.render_recommendation(av.recommendation)
                if 'proposal' in common.pages() and st.button('Xem chi tiết đề xuất', key=f'tm_review_detail_{rr_id}_{aid}'):
                    common.open_proposal(aid, origin='review')
                receipt = st.session_state.get(RECEIPTS_KEY, {}).get((rr_id, aid, av.action.revision))
                if receipt and aid in awaiting:
                    st.info('Đã tiếp nhận quyết định. Đang chờ cập nhật trạng thái đề xuất.')
                    st.button('Cập nhật trạng thái', key=f'tm_review_refresh_{aid}')
                elif aid in awaiting and aid not in decisions:
                    _render_assignee_picker(rr_id, av, opts)
                    _render_cycle_picker(rr_id, av, opts)
                    _render_decision_form(rr_id, av)
                    _render_edit_form(rr_id, av, opts)
                elif av.can_edit:
                    _render_edit_form(rr_id, av, opts)   # đã duyệt, nhóm còn chờ: vẫn sửa được (hủy phê duyệt)


def render() -> None:
    actor = common.require_project()
    layout.page_header(actor, 'Phê duyệt', icon_name='check')
    if common.is_live_plane():
        st.button('Làm mới kết quả thực thi', key='tm_refresh_execution')
        control = os.getenv('TASKMATE_WORKER_CONTROL_DIR')
        if control:
            from runtime.launch import worker_status

            status = worker_status(Path(control))
            st.caption({
                'READY': 'Worker thực thi sẵn sàng.',
                'BUSY': 'Worker đang xử lý công việc đã duyệt.',
                'DEGRADED': 'Worker gặp lỗi khi kiểm tra hàng chờ.',
                'UNAVAILABLE': 'Chưa nhận được trạng thái từ worker thực thi.',
            }[status])
    try:
        view = common.get_backend().get_review_view(common.token())
    except BackendError as e:
        common.handle_error(e)
        return

    _render_last_response()
    filters = {'all': 'Tất cả nhóm', 'pending': 'Chờ xét duyệt',
               'completed': 'Đã hoàn tất xét duyệt', 'history': 'Lịch sử (hết hạn hoặc đã hủy)'}
    scope = st.query_params.get('scope', 'all')
    if scope not in filters:
        scope = 'all'
    chosen = st.radio('Nhóm đề xuất', list(filters), index=list(filters).index(scope),
                      format_func=filters.__getitem__, horizontal=True, key=f'tm_review_filter_{scope}')
    if chosen != scope:
        st.query_params['scope'] = chosen
        scope = chosen
    groups = [g for g in view.groups if scope == 'all'
              or (scope == 'pending' and g.review.status == 'PENDING')
              or (scope == 'completed' and g.review.status == 'COMPLETED')
              or (scope == 'history' and g.review.status in ('EXPIRED', 'CANCELLED'))]
    # Bố cục redesign: cột chính = các nhóm (logic quyết định baseline giữ nguyên), cột phải = tóm tắt + hướng dẫn.
    main, side = st.columns([2, 1], gap='large')
    with main:
        if not groups:
            st.info('Không có nhóm đề xuất trong bộ lọc này.')
        for group in groups:
            _render_group(group, view.edit_options)
    with side:
        _render_summary(view.groups)
        _render_before_approve()


def _render_summary(groups) -> None:
    """Tóm tắt lô (redesign) — đếm từ trạng thái THẬT của từng action (common.group_progress), chỉ hiển thị."""
    actions = [av for g in groups for av in g.actions]
    progress = common.group_progress(actions)
    decidable = sum(len(g.decidable_ids) for g in groups if g.review.status == 'PENDING')
    with ui.card('review_summary'):
        ui.html(ui.card_head('Tóm tắt đề xuất', 'chart'))
        ui.html(ui.kv([('Chờ quyết định', str(progress['undecided'])),
                       ('Bạn đủ quyền quyết định', str(decidable)),
                       ('Đã duyệt / đã xử lý', str(progress['approved'])),
                       ('Đã từ chối', str(progress['rejected'])),
                       ('Hết hạn', str(progress['expired']))]))


def _render_before_approve() -> None:
    with ui.card('review_before'):
        ui.html(ui.card_head('Trước khi duyệt', 'shield'))
        st.markdown(
            '- AI chỉ **đề xuất**; chưa có gì được ghi lên Plane cho tới khi đề xuất được duyệt.\n'
            '- **Chọn người phụ trách** hoặc **Sửa** chỉ tạo bản sửa mới (kiểm tra F07 lại) — **không phải** phê duyệt.\n'
            '- Nhóm đề xuất chỉ được thực thi khi mọi mục trong nhóm đã có quyết định; quyền và dữ liệu được kiểm tra '
            'lại ngay trước khi ghi.\n'
            '- Mọi quyết định và kết quả thực thi được lưu ở Trace & Audit.')
