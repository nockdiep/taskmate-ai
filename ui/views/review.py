"""Phê duyệt (F06) — MỘT form cho cả nhóm đề xuất: F03 top 3 ở trên, các trường chỉnh được ở dưới cho TỪNG Work Item,
một nút "Phê duyệt & Ghi Plane" và một nút "Từ chối" cho cả nhóm.

- Đổi dropdown/ngày KHÔNG gửi gì và không gọi Plane/LLM (st.form): chỉ khi bấm nút mới gửi.
- Contract ReviewDecisionInput cho phép MỘT quyết định / action / submission ⇒ "sửa rồi duyệt" là HAI bước, không
  atomic: (1) một submission EDIT cho mọi Work Item có thay đổi → backend F07 kiểm tra, tạo revision mới;
  (2) đọc lại nhóm, CHỈ khi revision mới có nội dung đúng như người dùng nhập, kiểm tra đạt và người dùng vẫn đủ
  quyền thì gửi một submission APPROVE/REJECT với revision/hash MỚI. Không đạt → dừng, bản sửa đã lưu vẫn chờ duyệt,
  không tự duyệt. Mỗi action có Approval riêng với hash của chính nó (§6.3); không có hash chung cho cả lô.
- Quyết định gắn với nội dung ĐÃ HIỂN THỊ (action_id, revision, payload_hash) của lần render trước; nội dung đổi
  giữa chừng → không gửi, yêu cầu xem lại (D25).
- Body gửi đi KHÔNG có actor_id; backend tự lấy actor từ session token. APPROVE → F07 revalidate → F08.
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
    ReviewDecisionResponse,
)
from ui.demo_backend import ActionView, BackendError, EditOptions, ReviewGroup
from ui.views import common, layout
from ui.views import ui_kit as ui

LAST_RESPONSE_KEY = 'tm_last_review_response'
RECEIPTS_KEY = 'tm_review_receipts'
NO_VALUE = '__none__'
_PRIORITY_OPTIONS = [NO_VALUE, *[p.value for p in Priority]]
APPROVE_LABEL = 'Phê duyệt & Ghi Plane'
REJECT_LABEL = 'Từ chối'
REJECT_ONE_LABEL = 'Từ chối công việc này'
EDIT_SAVE_LABEL = 'Lưu bản sửa'          # chỉ cho công việc ĐÃ duyệt khi nhóm còn chờ (hủy phê duyệt đó)
PICK_LABEL = 'Người phụ trách'
SPOOF_LABEL = 'Gửi request giả mạo'
BATCH_CONFIRM_LABEL = 'Tôi đã xem nội dung từng công việc'
NOTICE_KEY = 'tm_review_picker_notice'
PRIORITY_LABEL = {NO_VALUE: 'Không đặt', 'urgent': 'Khẩn cấp', 'high': 'Cao', 'medium': 'Trung bình', 'low': 'Thấp',
                  'none': 'Không ưu tiên'}


def _submission_id(key_suffix: str) -> str:
    """Khóa idempotency (D25): giữ nguyên khi bấm lại/rerun cho tới khi nhận được phản hồi."""
    key = f'tm_submission_{key_suffix}'
    if key not in st.session_state:
        st.session_state[key] = str(uuid.uuid4())
    return st.session_state[key]


def _submit(
    rr_id: str,
    items: list[ReviewDecisionItem],
    key_suffix: str,
    *,
    rerun: bool = True,
) -> None:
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
        if rerun:
            common.handle_error(e)
        else:
            st.session_state['tm_review_callback_error'] = e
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
    if rerun:
        st.rerun()


def _item(av: ActionView, decision: ReviewDecision, edited=None) -> ReviewDecisionItem:
    a = av.action
    return ReviewDecisionItem(action_id=a.action_id, decision=decision, revision=a.revision,
                              reviewed_payload_hash=a.payload_hash, edited_payload=edited)


# ----------------------------------------------------------------------------- trạng thái review / lô

_SOURCE_LABELS = {'F01': 'Mục tiêu dự án', 'F02': 'Biên bản họp', 'F05': 'AI Workspace',
                  'PROACTIVE': 'Cảnh báo chủ động'}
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


def _k(av: ActionView, name: str) -> str:
    """Khóa widget của MỘT Work Item, gắn revision: revision đổi → widget mới, giá trị cũ không lẫn sang."""
    return f'tm_rv_{name}_{av.action.action_id}_{av.action.revision}'


def _canon(payload) -> str:
    return canonical_json(payload.model_dump(mode='json'))


def _member_options(av: ActionView, opts: EditOptions) -> tuple[list[str], dict[str, str]]:
    """(chưa giao) → ứng viên F03 đã xác minh (kèm hạng) → MỌI thành viên đủ điều kiện → người đang giao (nếu khác)."""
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


def _cycle_options(av: ActionView, opts: EditOptions) -> tuple[list[str], dict[str, str]]:
    labels = {NO_VALUE: 'Không gắn Cycle', **dict(opts.cycles)}
    current = av.action.payload.cycle_id or NO_VALUE
    if current not in labels:                     # Cycle hiện tại không còn trong danh sách: giữ, không tự đổi
        labels[current] = av.cycle_name or 'Cycle hiện tại'
    return list(labels), labels


def _render_candidates(av: ActionView) -> None:
    """Tối đa 3 ứng viên F03 THỰC TẾ (đã xác minh) ở trên các trường chỉnh sửa. Không có F03 → không hiển thị gì."""
    rv = av.recommendation
    if rv is None:
        return
    if not rv.verified:
        st.warning('Gợi ý người thực hiện chưa đạt kiểm tra an toàn nên không hiển thị.')
        return
    ui.html(f'<div class="tm-card-sub"><b>Gợi ý người thực hiện</b></div>'
            f'{common.f03_quality_note(rv)}{common.f03_candidates_html(rv)}')


def _render_fields(av: ActionView, opts: EditOptions) -> None:
    """Trường chỉnh được của Work Item (trong st.form — đổi giá trị không gửi gì cho tới khi bấm nút của form)."""
    a, p = av.action, av.action.payload
    if a.operation != Operation.CREATE_WORK_ITEM:
        st.caption('Loại thay đổi này không có trường chỉnh sửa ở đây.')
        return
    m_order, m_labels = _member_options(av, opts)
    c_order, c_labels = _cycle_options(av, opts)
    cur_assignee = (p.assignee_ids or [NO_VALUE])[0]
    cur_prio = p.priority.value if p.priority else NO_VALUE
    c1, c2 = st.columns(2)
    c1.selectbox(PICK_LABEL, m_order, index=m_order.index(cur_assignee), format_func=m_labels.__getitem__,
                 key=_k(av, 'assignee'))
    c2.selectbox('Độ ưu tiên', _PRIORITY_OPTIONS, index=_PRIORITY_OPTIONS.index(cur_prio),
                 format_func=lambda x: PRIORITY_LABEL.get(x, x), key=_k(av, 'prio'))
    c1.selectbox('Cycle', c_order, index=c_order.index(p.cycle_id or NO_VALUE), format_func=c_labels.__getitem__,
                 key=_k(av, 'cycle'))
    c2.date_input('Hạn hoàn thành', value=p.due_date, format='DD/MM/YYYY', key=_k(av, 'due'))
    with st.expander('Tiêu đề, mô tả và tiêu chí nghiệm thu'):
        st.text_input('Tiêu đề', value=p.title, key=_k(av, 'title'))
        st.text_area('Mô tả', value=p.description or '', key=_k(av, 'desc'))
        st.text_area('Tiêu chí nghiệm thu (mỗi dòng một tiêu chí)', value='\n'.join(p.acceptance_criteria or []),
                     key=_k(av, 'ac'))


def _edited_payload(av: ActionView) -> CreateWorkItemPayload | None:
    """Payload từ giá trị form; None nếu không đổi gì hoặc không phải CREATE. Không hợp lệ → ValidationError."""
    a, p = av.action, av.action.payload
    if a.operation != Operation.CREATE_WORK_ITEM:
        return None
    s = st.session_state
    assignee, prio, cycle = s.get(_k(av, 'assignee')), s.get(_k(av, 'prio')), s.get(_k(av, 'cycle'))
    due = s.get(_k(av, 'due'))
    ac = [x.strip() for x in (s.get(_k(av, 'ac')) or '').splitlines() if x.strip()]
    edited = CreateWorkItemPayload.model_validate({
        **p.model_dump(),
        'title': (s.get(_k(av, 'title')) or '').strip(),
        'description': (s.get(_k(av, 'desc')) or '').strip() or None,
        'acceptance_criteria': ac or None,
        'assignee_ids': None if assignee in (None, NO_VALUE) else [assignee],
        'priority': None if prio in (None, NO_VALUE) else Priority(prio),
        'cycle_id': None if cycle in (None, NO_VALUE) else cycle,
        'due_date': due if isinstance(due, date) else None,
    })
    return None if _canon(edited) == _canon(p) else edited


def _post(rr_id: str, items: list[ReviewDecisionItem], key_suffix: str) -> ReviewDecisionResponse | None:
    """Gửi một submission và TRẢ phản hồi (không rerun) — dùng cho bước lưu thay đổi trước khi duyệt."""
    body = ReviewDecisionInput(review_request_id=rr_id, submission_id=_submission_id(key_suffix), decisions=items)
    try:
        with st.spinner('Đang lưu thay đổi và kiểm tra lại…'):
            resp = common.get_backend().submit_review_decisions(common.token(), body)
    except BackendError as e:
        common.handle_error(e)
        return None
    st.session_state.pop(f'tm_submission_{key_suffix}', None)
    return resp


def _stop(rr_id: str, message: str) -> None:
    """Dừng trước khi duyệt: báo rõ, tải lại để người dùng thấy bản đang lưu (không tự duyệt). Bản mới do CHÍNH người
    dùng lưu → không báo thêm "nội dung đã thay đổi" (bỏ snapshot cũ); vẫn phải tick xác nhận lại vì form mới."""
    st.session_state.pop(f'tm_batch_seen_{rr_id}', None)
    st.session_state[NOTICE_KEY] = ('error', message)
    st.session_state.pop('tm_sidebar_pending_cache', None)
    st.rerun()


def _approve_batch(group: ReviewGroup, decidable: list[ActionView], seen: list[list], digest: str) -> None:
    rr_id = group.review.review_request_id
    by_id = {av.action.action_id: av for av in decidable}
    multi = len(decidable) > 1
    rejected = {aid for aid, av in by_id.items() if multi and st.session_state.get(_k(av, 'reject'))}
    edits: dict[str, CreateWorkItemPayload] = {}
    for aid, av in by_id.items():
        if aid in rejected:
            continue
        try:
            payload = _edited_payload(av)
        except ValidationError:
            st.error(f'Nội dung chưa hợp lệ ở "{common.md_inline(common.action_title(av))}" (ví dụ tiêu đề trống). '
                     'Chưa gửi gì.')
            return
        if payload is not None:
            edits[aid] = payload
    fresh = by_id
    if edits:
        # Bước 1: lưu mọi thay đổi trong MỘT submission EDIT (backend F07 kiểm tra từng bản sửa).
        resp = _post(rr_id, [_item(by_id[aid], ReviewDecision.EDIT, p) for aid, p in edits.items()],
                     f'save_{rr_id}_{digest}')
        if resp is None:
            return
        if resp.status not in ('ACCEPTED', 'ALREADY_PROCESSED') or any(r.safe_error_code for r in resp.action_results):
            _stop(rr_id, 'Chưa lưu được thay đổi nên chưa phê duyệt. Hãy kiểm tra quyền và trạng thái đề xuất.')
            return
        try:
            view = common.get_backend().get_review_view(common.token())
        except BackendError as e:
            common.handle_error(e)
            return
        group2 = next((g for g in view.groups if g.review.review_request_id == rr_id), None)
        fresh = {av.action.action_id: av for av in (group2.actions if group2 else [])}
    # Bước 2: chỉ duyệt khi bản đang lưu đúng là nội dung người dùng vừa xác nhận và đã qua kiểm tra.
    items, blocked = [], []
    for aid, rev, h in seen:
        if aid in rejected:
            items.append(ReviewDecisionItem(action_id=aid, decision=ReviewDecision.REJECT, revision=rev,
                                            reviewed_payload_hash=h))
            continue
        if aid not in edits:
            items.append(ReviewDecisionItem(action_id=aid, decision=ReviewDecision.APPROVE, revision=rev,
                                            reviewed_payload_hash=h))
            continue
        av2 = fresh.get(aid)
        ok = (av2 is not None and av2.action.status == ActionStatus.PENDING_REVIEW and av2.can_decide
              and _canon(av2.action.payload) == _canon(edits[aid])
              and av2.validation is not None and av2.validation.passed
              and av2.validation.revision == av2.action.revision)
        if ok:
            items.append(_item(av2, ReviewDecision.APPROVE))
        else:
            blocked.append(common.action_title(av2 or by_id[aid]))
    if blocked:
        _stop(rr_id, 'Đã lưu thay đổi nhưng CHƯA phê duyệt vì bản sửa chưa qua kiểm tra hoặc bạn không còn đủ quyền: '
              + '; '.join(blocked) + '. Hãy xem lại rồi phê duyệt.')
        return
    _submit(rr_id, items, f'decide_{rr_id}_{digest}')


def _render_batch_form(group: ReviewGroup, opts: EditOptions, decidable: list[ActionView]) -> None:
    """Form duy nhất của nhóm: từng Work Item (F03 ở trên, trường chỉnh ở dưới) + hai nút cho cả nhóm."""
    rr = group.review
    rr_id = rr.review_request_id
    receipts = st.session_state.get(RECEIPTS_KEY, {})
    if any((rr_id, av.action.action_id, av.action.revision) in receipts for av in decidable):
        st.info('Đã tiếp nhận quyết định. Đang chờ cập nhật trạng thái đề xuất.')
        st.button('Cập nhật trạng thái', key=f'tm_review_refresh_{rr_id}')
        return
    # Snapshot (action_id, revision, payload_hash) ĐANG hiển thị; khi bấm nút, quyết định gắn với snapshot của lần
    # hiển thị TRƯỚC (thứ người dùng đã xem), không phải revision mới do phiên khác vừa sửa (§6.1, D25).
    current = [[av.action.action_id, av.action.revision, av.action.payload_hash] for av in decidable]
    seen_key = f'tm_batch_seen_{rr_id}'
    seen = st.session_state.get(seen_key)
    st.session_state[seen_key] = current
    digest = sha256_hex(canonical_json(current))
    changed = seen is not None and seen != current
    if changed:   # nội dung đổi giữa hai lần hiển thị (phiên khác sửa): form mới, phải xem và xác nhận lại
        st.error('Nội dung nhóm đã thay đổi kể từ khi bạn xem. Hãy xem lại và xác nhận lại.')
    multi = len(decidable) > 1
    with st.form(key=f'tm_review_form_{rr_id}_{digest}', border=False):
        for av in decidable:
            with st.container(border=True):
                _render_work(av, None, len(decidable), batch_wait=False, group_actions=group.actions)
                _render_candidates(av)
                _render_fields(av, opts)
                if multi:
                    st.checkbox(REJECT_ONE_LABEL, key=_k(av, 'reject'))
        others = len(group.pending_actions) - len(decidable)
        st.caption('Thay đổi chỉ được gửi khi bấm nút bên dưới. Hệ thống kiểm tra lại quyền và dữ liệu trước khi ghi.'
                   + (f' Còn {others} công việc chờ người khác quyết định; nhóm chỉ ghi lên Plane khi mọi công '
                      'việc đã có quyết định.' if others > 0 else ''))
        confirm = st.checkbox(BATCH_CONFIRM_LABEL, key=f'tm_review_confirm_{rr_id}_{digest}')
        b1, b2 = st.columns(2)
        approve = b1.form_submit_button(APPROVE_LABEL, type='primary', use_container_width=True)
        reject = b2.form_submit_button(REJECT_LABEL, use_container_width=True)
    if not (approve or reject) or changed or seen != current:
        return
    if not confirm:
        st.error('Hãy tick xác nhận đã xem nội dung từng công việc.')
        return
    if reject:
        _submit(rr_id, [ReviewDecisionItem(action_id=aid, decision=ReviewDecision.REJECT, revision=rev,
                                           reviewed_payload_hash=h) for aid, rev, h in seen], f'reject_{rr_id}_{digest}')
        return
    _approve_batch(group, decidable, seen, digest)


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
    error = st.session_state.pop(
        'tm_review_callback_error', None
    )
    if error is not None:
        common.handle_error(error)

    notice = st.session_state.pop(
        'tm_review_picker_notice', None
    )
    if notice is not None:
        tone, message = notice
        if tone == 'error':
            st.error(message)
        else:
            st.info(message)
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
    if (a.operation == Operation.CREATE_WORK_ITEM
            and a.status == ActionStatus.PENDING_REVIEW
            and not p.assignee_ids):
        st.warning('Công việc chưa có người phụ trách. Bạn có thể phân công trước khi duyệt.')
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
        # Công việc đang chờ mà người này đủ quyền → MỘT form chung; còn lại hiển thị chỉ xem.
        decidable = [av for av in group.pending_actions
                     if av.action.action_id in group.decidable_ids and av.action.action_id not in decisions]
        in_form = {av.action.action_id for av in decidable}
        if decidable:
            _render_batch_form(group, opts, decidable)
            if 'proposal' in common.pages():
                cols = st.columns(min(3, len(decidable)))
                for i, av in enumerate(decidable):
                    if cols[i % len(cols)].button(f'Xem chi tiết: {common.action_title(av)[:40]}',
                                                  key=f'tm_review_detail_{rr_id}_{av.action.action_id}'):
                        common.open_proposal(av.action.action_id, origin='review')
        elif awaiting:
            st.caption('Bạn chưa có quyền quyết định các công việc đang chờ trong nhóm này.')
        for av in group.actions:
            aid = av.action.action_id
            if aid in in_form:
                continue
            with st.container(border=True):
                _render_work(av, decisions.get(aid), len(awaiting),
                             batch_wait=bool(rr.batch_id and rr.status == 'PENDING' and awaiting),
                             group_actions=group.actions)
                common.render_recommendation(av.recommendation)
                if 'proposal' in common.pages() and st.button('Xem chi tiết đề xuất', key=f'tm_review_detail_{rr_id}_{aid}'):
                    common.open_proposal(aid, origin='review')
                if aid in awaiting and aid not in decisions:
                    st.caption('Đang chờ người có quyền quyết định.')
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
    # Kết quả lần lưu/quyết định trước (callback) hiển thị TRƯỚC khi đọc Plane: lần đọc lỗi tạm thời không được làm
    # mất thông báo đã lưu thành công (trước đây người dùng phải tải lại mới thấy).
    _render_last_response()
    try:
        view = common.get_backend().get_review_view(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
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
            '- Đổi người phụ trách, độ ưu tiên, Cycle hay hạn **không gửi gì** cho tới khi bấm **Phê duyệt & Ghi Plane**.\n'
            '- Khi phê duyệt, thay đổi được lưu và kiểm tra lại trước; chưa đạt kiểm tra thì **không** tự phê duyệt.\n'
            '- Nhóm đề xuất chỉ được thực thi khi mọi mục trong nhóm đã có quyết định; quyền và dữ liệu được kiểm tra '
            'lại ngay trước khi ghi.\n'
            '- Mọi quyết định và kết quả thực thi được lưu ở Trace & Audit.')
