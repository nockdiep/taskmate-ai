"""Phê duyệt F06 — hiển thị đề xuất, thu thập từng quyết định và gửi qua DemoBackend."""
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
from ui.views import ui_kit as ui

LAST_RESPONSE_KEY = 'tm_last_review_response'
NO_VALUE = '__none__'
_PRIORITY_OPTIONS = [NO_VALUE, *[p.value for p in Priority if p != Priority.NONE]]
EDIT_SAVE_LABEL = 'Lưu & kiểm tra lại'
_SEEN_SNAPSHOTS_KEY = 'tm_review_seen_snapshots'
_SELECT_ALL_KEY = 'tm_review_select_all'
_SELECTED_PREFIX = 'tm_review_selected_'
_EDIT_PREFIX = 'tm_review_edit_'
_CLEAR_SELECTION_KEY = 'tm_review_clear_selection'

_STATUS_PROCESSED = {
    ActionStatus.APPROVED, ActionStatus.REJECTED, ActionStatus.EXPIRED, ActionStatus.INVALIDATED,
    ActionStatus.EXECUTING, ActionStatus.SUCCESS, ActionStatus.PARTIAL_SUCCESS, ActionStatus.UNKNOWN_RESULT,
    ActionStatus.RECONCILING, ActionStatus.RETRY_ALLOWED, ActionStatus.NEEDS_MANUAL_CHECK, ActionStatus.FAILED,
}
_APPROVED_STATUSES = {
    ActionStatus.APPROVED, ActionStatus.EXECUTING, ActionStatus.SUCCESS, ActionStatus.PARTIAL_SUCCESS,
    ActionStatus.UNKNOWN_RESULT, ActionStatus.RECONCILING, ActionStatus.RETRY_ALLOWED,
    ActionStatus.NEEDS_MANUAL_CHECK, ActionStatus.FAILED, ActionStatus.INVALIDATED,
}


def _submission_id(key_suffix: str) -> str:
    """Khóa idempotency được giữ lại khi chưa nhận phản hồi từ backend."""
    key = f'tm_submission_{key_suffix}'
    if key not in st.session_state:
        st.session_state[key] = str(uuid.uuid4())
    return st.session_state[key]


def _item(av: ActionView, decision: ReviewDecision, edited=None) -> ReviewDecisionItem:
    action = av.action
    return ReviewDecisionItem(action_id=action.action_id, decision=decision, revision=action.revision,
                              reviewed_payload_hash=action.payload_hash, edited_payload=edited)


def _submit(rr_id: str, items: list[ReviewDecisionItem], key_suffix: str) -> None:
    body = ReviewDecisionInput(review_request_id=rr_id, submission_id=_submission_id(key_suffix), decisions=items)
    try:
        response = common.get_backend().submit_review_decisions(common.token(), body)
    except BackendError as error:
        common.handle_error(error)
        return
    st.session_state[LAST_RESPONSE_KEY] = response.model_dump(mode='json')
    st.session_state.pop(f'tm_submission_{key_suffix}', None)
    st.rerun()


def _snapshot_map(groups: list[ReviewGroup]) -> dict[str, tuple[str, int, str]]:
    return {
        av.action.action_id: (group.review.review_request_id, av.action.revision, av.action.payload_hash)
        for group in groups for av in group.actions
    }


def _capture_snapshots(groups: list[ReviewGroup]) -> set[str]:
    current = _snapshot_map(groups)
    previous = st.session_state.get(_SEEN_SNAPSHOTS_KEY)
    changed = set()
    if previous is not None:
        changed = {action_id for action_id, snapshot in current.items()
                   if previous.get(action_id) != snapshot}
    st.session_state[_SEEN_SNAPSHOTS_KEY] = current
    return changed


def _selected_key(action_id: str) -> str:
    return _SELECTED_PREFIX + ui.safe_key(action_id)


def _select_all(action_ids: tuple[str, ...]) -> None:
    value = bool(st.session_state.get(_SELECT_ALL_KEY, False))
    for action_id in action_ids:
        st.session_state[_selected_key(action_id)] = value


def _sync_select_all(action_ids: tuple[str, ...]) -> None:
    st.session_state[_SELECT_ALL_KEY] = bool(action_ids) and all(
        st.session_state.get(_selected_key(action_id), False) for action_id in action_ids
    )


def _submit_selected(groups: list[ReviewGroup], action_ids: list[str], decision: ReviewDecision,
                     changed_ids: set[str]) -> None:
    if not action_ids:
        return
    if set(action_ids) & changed_ids:
        st.error('Nội dung đề xuất đã thay đổi kể từ khi bạn xem. Hãy xem lại các mục rồi gửi lại quyết định.')
        return

    snapshots = st.session_state[_SEEN_SNAPSHOTS_KEY]
    grouped: dict[str, list[ReviewDecisionItem]] = {}
    for group in groups:
        for av in group.actions:
            action_id = av.action.action_id
            if action_id not in action_ids or not av.can_decide:
                continue
            rr_id, revision, payload_hash = snapshots[action_id]
            grouped.setdefault(rr_id, []).append(ReviewDecisionItem(
                action_id=action_id, decision=decision, revision=revision, reviewed_payload_hash=payload_hash
            ))
    if not grouped:
        st.warning('Không còn mục nào đủ điều kiện cho quyết định này. Hãy tải lại danh sách.')
        return

    responses, errors = [], []
    for rr_id, items in grouped.items():
        digest = sha256_hex(canonical_json([[item.action_id, item.revision, item.reviewed_payload_hash]
                                            for item in items]))
        suffix = f'selected_{decision.value.lower()}_{rr_id}_{digest}'
        body = ReviewDecisionInput(review_request_id=rr_id, submission_id=_submission_id(suffix), decisions=items)
        try:
            response = common.get_backend().submit_review_decisions(common.token(), body)
        except BackendError as error:
            errors.append({'review_request_id': rr_id, 'code': error.error.code.value,
                           'message': error.error.safe_message})
            continue
        responses.append(response.model_dump(mode='json'))
        st.session_state.pop(f'tm_submission_{suffix}', None)

    st.session_state[LAST_RESPONSE_KEY] = {'responses': responses, 'errors': errors}
    st.session_state[_CLEAR_SELECTION_KEY] = True
    st.rerun()


def _render_header(pending_count: int, done_count: int) -> str:
    with st.container(key='tm_review_header'):
        left, right = st.columns([2, 1], vertical_alignment='center')
        with left:
            title, info, _ = st.columns([1.8, 0.25, 1], vertical_alignment='center')
            with title:
                st.title('Phê duyệt')
            with info:
                with st.popover('ⓘ', help='Cách phê duyệt hoạt động'):
                    st.markdown(
                        '- AI chỉ đề xuất; chưa ghi vào Plane cho tới khi bạn duyệt.\n'
                        '- Quyền và dữ liệu được kiểm tra lại trước khi thực thi.\n'
                        '- Mọi quyết định được lưu ở Trace & Audit.'
                    )
            st.markdown('<div class="tm-review-subtitle">Xem lại các thay đổi AI đề xuất trước khi '
                        'chúng được ghi vào dự án.</div>', unsafe_allow_html=True)
        with right:
            selected = st.radio(
                'Lọc đề xuất',
                ['pending', 'done'],
                format_func=lambda value: (f'Chờ duyệt ({pending_count})' if value == 'pending'
                                           else f'Đã xử lý ({done_count})'),
                horizontal=True,
                label_visibility='collapsed',
                key='tm_review_filter',
            )
    return selected


def _operation_label(av: ActionView) -> str:
    labels = {
        Operation.CREATE_WORK_ITEM: 'Tạo Work Item',
        Operation.UPDATE_WORK_ITEM: 'Cập nhật Work Item',
        Operation.ASSIGN: 'Giao người phụ trách',
        Operation.ATTACH_CYCLE: 'Gắn vào Sprint',
    }
    return labels.get(av.action.operation, av.action.operation.value)


def _priority_label(value: object) -> str:
    priority = getattr(value, 'value', value)
    return {'none': 'Chưa đặt', 'low': 'Thấp', 'medium': 'Trung bình', 'high': 'Cao',
            'urgent': 'Khẩn cấp'}.get(str(priority), '—' if priority is None else str(priority))


def _field_rows(av: ActionView, opts: EditOptions) -> list[tuple[str, str, str]]:
    action, payload = av.action, av.action.payload
    is_create = action.operation == Operation.CREATE_WORK_ITEM
    current = '—' if is_create else 'Chưa có dữ liệu gốc'
    cycle_names = dict(opts.cycles)
    fields: list[tuple[str, object]] = []
    if action.operation == Operation.CREATE_WORK_ITEM:
        fields = [('Tiêu đề', payload.title), ('Người phụ trách', ', '.join(av.assignee_names) or 'Chưa giao'),
                  ('Ưu tiên', _priority_label(payload.priority)),
                  ('Sprint', av.cycle_name or cycle_names.get(payload.cycle_id, 'Không gắn Sprint')),
                  ('Hạn chót', common.fmt_date(payload.due_date))]
        if payload.description:
            fields.append(('Mô tả', payload.description))
        if payload.acceptance_criteria:
            fields.append(('Tiêu chí chấp nhận', '; '.join(payload.acceptance_criteria)))
    elif action.operation == Operation.UPDATE_WORK_ITEM:
        fields.append(('Work Item', payload.work_item_id))
        for field, label in [('title', 'Tiêu đề'), ('description', 'Mô tả'), ('acceptance_criteria', 'Tiêu chí chấp nhận'),
                             ('priority', 'Ưu tiên'), ('due_date', 'Hạn chót'), ('label_ids', 'Nhãn')]:
            if field not in payload.model_fields_set:
                continue
            value = getattr(payload, field)
            if field == 'priority':
                value = _priority_label(value)
            elif field == 'due_date':
                value = common.fmt_date(value)
            elif field in ('acceptance_criteria', 'label_ids'):
                value = ', '.join(value or []) or 'Không có'
            fields.append((label, value))
    elif action.operation == Operation.ASSIGN:
        fields = [('Work Item', payload.work_item_id),
                  ('Người phụ trách', ', '.join(av.assignee_names) or 'Chưa giao')]
    elif action.operation == Operation.ATTACH_CYCLE:
        fields = [('Work Item', payload.work_item_id),
                  ('Sprint', av.cycle_name or cycle_names.get(payload.cycle_id, payload.cycle_id))]
    return [(label, current, ' '.join(str(value).split()) or '—') for label, value in fields]


def _render_field_table(av: ActionView, opts: EditOptions) -> None:
    rows = ''.join(
        f'<tr><td>{ui.esc(label)}</td><td class="tm-review-current">{ui.esc(current)}</td>'
        f'<td><strong>{ui.esc(after)}</strong></td></tr>'
        for label, current, after in _field_rows(av, opts)
    )
    ui.html(
        '<table class="tm-review-fields"><thead><tr><th>Trường</th><th>Hiện tại</th>'
        f'<th>Sau khi duyệt</th></tr></thead><tbody>{rows}</tbody></table>'
    )


def _selected_candidates(av: ActionView):
    recommendation = av.recommendation
    if recommendation is None:
        return []
    candidates = recommendation.recommendation.candidates
    assignees = getattr(av.action.payload, 'assignee_ids', None) or []
    if assignees:
        selected = [candidate for candidate in candidates if candidate.member_id in assignees]
        return selected or candidates[:1]
    return candidates[:3]


def _member_options(av: ActionView, opts: EditOptions) -> tuple[list[str], dict[str, str]]:
    labels = {NO_VALUE: '(chưa giao)'}
    order = [NO_VALUE]
    recommendation = av.recommendation
    if recommendation is not None and recommendation.verified:
        for candidate in recommendation.recommendation.candidates:
            labels[candidate.member_id] = (
                f'F03 #{candidate.rank} — {candidate.display_name} '
                f'({common.FIT_LABEL[candidate.fit_level.value]})'
            )
            order.append(candidate.member_id)
    for member_id, name in opts.members:
        if member_id not in labels:
            labels[member_id] = name
            order.append(member_id)
    for member_id in getattr(av.action.payload, 'assignee_ids', None) or []:
        if member_id not in labels:
            labels[member_id] = ', '.join(av.assignee_names) or member_id
            order.append(member_id)
    return order, labels


def _render_reason(av: ActionView) -> list[str]:
    recommendation = av.recommendation
    messages = []
    if recommendation is not None and recommendation.verified:
        ui.html(common.f03_candidates_html(recommendation))
        for candidate in _selected_candidates(av):
            workload = candidate.workload_snapshot
            skills = ', '.join(recommendation.recommendation.requirements) or 'chưa có kỹ năng yêu cầu'
            evidence = ', '.join(candidate.skill_evidence_refs) or 'không có mã bằng chứng kỹ năng'
            ui.html(
                f'<div class="tm-review-reason"><strong>Vì sao AI đề xuất:</strong> '
                f'{ui.esc(candidate.rationale)}<br><span>Kỹ năng: {ui.esc(skills)} · '
                f'Bằng chứng: {ui.esc(evidence)} · {workload.open_count} Work Item đang mở'
                f' ({workload.overdue_count} quá hạn, {workload.due_soon_count} sắp đến hạn).</span></div>'
            )
            leave_notes = [note for note in [*candidate.gaps, *candidate.limitations]
                           if 'nghỉ' in note.casefold() or 'leave' in note.casefold()]
            if leave_notes:
                messages.extend(leave_notes)
            elif getattr(av.action.payload, 'assignee_ids', None):
                ui.html('<div class="tm-review-reason"><strong>Lịch nghỉ:</strong> '
                        'F03 không trả về cảnh báo nghỉ phép cho người được đề xuất.</div>')
    else:
        evidence = [ref.excerpt for ref in av.action.evidence_refs if ref.excerpt]
        reason = ' '.join(evidence) or av.action.source_feature.value
        ui.html(f'<div class="tm-review-reason"><strong>Vì sao AI đề xuất:</strong> {ui.esc(reason)}</div>')
        if recommendation is not None:
            messages.append('F07 chưa xác minh được gợi ý F03; cần kiểm tra lại trước khi duyệt.')
    return messages


def _warnings(av: ActionView, reason_messages: list[str]) -> list[str]:
    warnings = list(reason_messages)
    if av.validation is not None and not av.validation.passed:
        warnings.extend(f'{error.policy_rule_id}: {error.safe_message}' for error in av.validation.errors)
    if av.due_date_in_past:
        warnings.append('Hạn chót đã ở quá khứ; đề xuất cần được xem xét kỹ.')
    if av.action.duplicate_candidates:
        warnings.extend(f'Có thể trùng với {duplicate.work_item_id}: {duplicate.title}'
                        for duplicate in av.action.duplicate_candidates[:3])
    if av.recommendation is not None:
        rec = av.recommendation.recommendation
        if not av.recommendation.verified:
            warnings.extend(error.safe_message for error in av.recommendation.verify_errors)
        warnings.extend(rec.limitations)
    if av.note:
        warnings.append(av.note)
    return list(dict.fromkeys(warnings))


def _role_label(role: object) -> str:
    value = getattr(role, 'value', role)
    return {'MEMBER': 'Thành viên', 'OWNER': 'Owner', 'AUTHORIZED_ROLE': 'vai trò được ủy quyền'}.get(
        str(value), str(value)
    )


def _review_badge(text: str, tone: str) -> str:
    legacy_tone = {'success': 'green', 'warning': 'orange', 'danger': 'red', 'primary': 'blue',
                   'neutral': 'gray'}.get(tone, 'gray')
    return ui.badge(text, legacy_tone)


def _status_for_action(av: ActionView) -> tuple[str, str]:
    status = av.action.status
    if status == ActionStatus.REJECTED:
        return 'Đã từ chối', 'danger'
    if status in (ActionStatus.SUCCESS, ActionStatus.PARTIAL_SUCCESS):
        return ('Đã tạo' if status == ActionStatus.SUCCESS else 'Đã tạo một phần'), (
            'success' if status == ActionStatus.SUCCESS else 'warning'
        )
    if status in (ActionStatus.APPROVED, ActionStatus.EXECUTING):
        return 'Đã duyệt · đang ghi vào Plane', 'primary'
    if status == ActionStatus.EXPIRED:
        return 'Đã hết hạn', 'warning'
    if status in (ActionStatus.INVALIDATED, ActionStatus.FAILED, ActionStatus.UNKNOWN_RESULT,
                  ActionStatus.RECONCILING, ActionStatus.RETRY_ALLOWED, ActionStatus.NEEDS_MANUAL_CHECK):
        return 'Cần đối soát', 'warning'
    return 'Đã xử lý', 'neutral'


def _trace_target(av: ActionView) -> str:
    return av.trace_id or av.action.action_id


def _open_trace(target: str) -> None:
    from ui.views.trace import QUERY_KEY
    st.session_state[QUERY_KEY] = target
    common.go('trace')


def _render_trace_button(av: ActionView, *, label: str = 'Xem trace') -> None:
    if st.button(label, key=f'tm_review_trace_{ui.safe_key(av.action.action_id)}', type='tertiary'):
        _open_trace(_trace_target(av))


def _render_edit_form(rr_id: str, av: ActionView, opts: EditOptions, blocked: bool) -> None:
    action = av.action
    if action.operation != Operation.CREATE_WORK_ITEM or not av.can_decide or blocked:
        return
    key = f'{_EDIT_PREFIX}{ui.safe_key(action.action_id)}_{action.revision}'
    if not st.session_state.get(key, False):
        return
    payload = action.payload
    member_order, member_labels = _member_options(av, opts)

    cycle_labels = {NO_VALUE: '(không gắn Sprint)', **dict(opts.cycles)}
    cycle_order = list(cycle_labels)
    current_assignee = (payload.assignee_ids or [NO_VALUE])[0]
    current_cycle = payload.cycle_id or NO_VALUE
    with st.form(key=f'{key}_form', border=False):
        st.markdown('**Chỉnh sửa đề xuất**')
        title = st.text_input('Tiêu đề', value=payload.title, key=f'{key}_title')
        description = st.text_area('Mô tả', value=payload.description or '', key=f'{key}_description')
        criteria = st.text_area('Tiêu chí chấp nhận (mỗi dòng một tiêu chí)',
                                value='\n'.join(payload.acceptance_criteria or []), key=f'{key}_criteria')
        col_a, col_b = st.columns(2)
        priority = col_a.selectbox(
            'Mức ưu tiên', _PRIORITY_OPTIONS,
            index=_PRIORITY_OPTIONS.index(
                payload.priority.value if payload.priority and payload.priority != Priority.NONE else NO_VALUE
            ),
            format_func=lambda value: 'Chưa đặt' if value == NO_VALUE else _priority_label(value),
            key=f'{key}_priority',
        )
        has_due_date = col_b.checkbox('Đặt hạn chót', value=payload.due_date is not None,
                                      key=f'{key}_has_due_date')
        due_date = col_b.date_input('Hạn chót', value=payload.due_date, format='DD/MM/YYYY',
                                    key=f'{key}_due_date', disabled=not has_due_date)
        assignee = col_a.selectbox('Người phụ trách', member_order, index=member_order.index(current_assignee),
                                   format_func=lambda value: member_labels[value], key=f'{key}_assignee')
        cycle = col_b.selectbox('Sprint', cycle_order,
                                index=cycle_order.index(current_cycle) if current_cycle in cycle_order else 0,
                                format_func=lambda value: cycle_labels[value], key=f'{key}_cycle')
        st.caption('Lưu sẽ gửi EDIT qua backend, tạo revision mới và chạy kiểm tra F07. Mức quyền duyệt hiện có '
                   'không bị hạ sau khi sửa.')
        saved = st.form_submit_button(EDIT_SAVE_LABEL)
    if not saved:
        return
    try:
        edited = CreateWorkItemPayload(
            title=title.strip(),
            description=description.strip() or None,
            acceptance_criteria=[line.strip() for line in criteria.splitlines() if line.strip()] or None,
            priority=None if priority == NO_VALUE else Priority(priority),
            due_date=due_date if has_due_date and isinstance(due_date, date) else None,
            assignee_ids=None if assignee == NO_VALUE else [assignee],
            cycle_id=None if cycle == NO_VALUE else cycle,
            label_ids=payload.label_ids,
        )
    except ValidationError:
        st.error('Bản sửa không hợp lệ. Hãy kiểm tra tiêu đề và các trường đã nhập.')
        return
    if edited.model_dump(mode='json') == payload.model_dump(mode='json'):
        st.info('Không có thay đổi; chưa tạo revision mới.')
        return
    st.session_state[key] = False
    _submit(rr_id, [_item(av, ReviewDecision.EDIT, edited)], f'edit_{action.action_id}_{action.revision}')


def _render_action_card(group: ReviewGroup, av: ActionView, opts: EditOptions, changed_ids: set[str],
                        selectable_ids: tuple[str, ...]) -> None:
    action = av.action
    action_id = action.action_id
    pending = action.status == ActionStatus.PENDING_REVIEW and group.review.status == 'PENDING'
    blocked = action_id in changed_ids
    card_key = f'tm_review_card_{ui.safe_key(action_id)}'
    with st.container(border=True, key=card_key):
        top_left, top_right = st.columns([4, 1], vertical_alignment='top')
        with top_left:
            header_cols = st.columns([0.12, 0.88], vertical_alignment='center') if pending else [st.container()]
            if pending:
                with header_cols[0]:
                    st.checkbox(
                        'Chọn',
                        key=_selected_key(action_id),
                        disabled=not av.can_decide,
                        on_change=_sync_select_all,
                        args=(selectable_ids,),
                    )
                details = header_cols[1]
            else:
                details = header_cols[0]
            with details:
                operation_tone = {
                    Operation.CREATE_WORK_ITEM: 'blue',
                    Operation.UPDATE_WORK_ITEM: 'orange',
                    Operation.ASSIGN: 'violet',
                    Operation.ATTACH_CYCLE: 'green',
                }.get(action.operation, 'gray')
                ui.html(f'<div class="tm-review-meta">{ui.badge(_operation_label(av), operation_tone)}'
                        f'<span>{ui.esc(action.action_id)}</span></div>')
                st.markdown(f'**{common.md_inline(common.action_title(av))}**')
        with top_right:
            if pending:
                valid = av.validation is not None and av.validation.passed and (
                    av.recommendation is None or av.recommendation.verified
                )
                badge_text, tone = ('Kiểm tra hợp lệ', 'success') if valid else ('Cần xem lại', 'warning')
            else:
                badge_text, tone = _status_for_action(av)
            ui.html(_review_badge(badge_text, tone))

        _render_field_table(av, opts)
        reason_warnings = _render_reason(av)
        warnings = _warnings(av, reason_warnings)
        if warnings:
            ui.html('<div class="tm-review-warning"><strong>Cần xem lại</strong><ul>' +
                    ''.join(f'<li>{ui.esc(message)}</li>' for message in warnings) + '</ul></div>')
        if blocked:
            st.warning('Nội dung đề xuất đã thay đổi kể từ lần hiển thị trước. Hãy xem lại bản mới trước khi quyết định.')

        if pending:
            role = _role_label(av.required_role)
            permission = 'bạn có quyền này' if av.can_decide else 'bạn không có quyền này'
            left, right = st.columns([2, 3], vertical_alignment='center')
            with left:
                st.caption(f'Cần quyền {role} · {permission}')
            with right:
                reject_col, edit_col, approve_col = st.columns(3)
                if reject_col.button(
                    'Từ chối', key=f'tm_reject_submit_{ui.safe_key(action_id)}_{action.revision}',
                    disabled=not av.can_decide or blocked, type='tertiary',
                ):
                    _submit(group.review.review_request_id, [_item(av, ReviewDecision.REJECT)],
                            f'{action_id}_{action.revision}_reject')
                edit_key = f'{_EDIT_PREFIX}{ui.safe_key(action_id)}_{action.revision}'
                edit_col.button(
                    'Sửa', key=f'tm_edit_toggle_{ui.safe_key(action_id)}_{action.revision}',
                    disabled=not av.can_decide or blocked or action.operation != Operation.CREATE_WORK_ITEM,
                    type='secondary', on_click=lambda key=edit_key: st.session_state.__setitem__(
                        key, not st.session_state.get(key, False)
                    ),
                )
                if av.can_decide:
                    if approve_col.button(
                        'Duyệt', key=f'tm_approve_{ui.safe_key(action_id)}_{action.revision}',
                        disabled=blocked, type='primary',
                    ):
                        _submit(group.review.review_request_id, [_item(av, ReviewDecision.APPROVE)],
                                f'{action_id}_{action.revision}_approve')
            _render_edit_form(group.review.review_request_id, av, opts, blocked)
        else:
            _render_trace_button(av)
            if av.execution is not None:
                common.render_execution(av.execution)


def _batch_actions(groups: list[ReviewGroup]) -> list[tuple[ReviewGroup, ActionView]]:
    return [(group, av) for group in groups if group.review.status == 'PENDING'
            for av in group.actions if av.action.status == ActionStatus.PENDING_REVIEW]


def _render_batch_toolbar(groups: list[ReviewGroup], changed_ids: set[str]) -> None:
    pending = _batch_actions(groups)
    selectable_ids = tuple(av.action.action_id for _, av in pending if av.can_decide)
    selected_ids = [action_id for action_id in selectable_ids if st.session_state.get(_selected_key(action_id), False)]
    with st.container(border=True, key='tm_review_batch_toolbar'):
        left, middle, right = st.columns([1.2, 1, 2], vertical_alignment='center')
        with left:
            st.checkbox('Chọn tất cả', key=_SELECT_ALL_KEY, on_change=_select_all, args=(selectable_ids,))
        with middle:
            st.markdown(f'**Đã chọn {len(selected_ids)}/{len(selectable_ids)}**')
        with right:
            reject_col, approve_col = st.columns(2)
            if reject_col.button('Từ chối mục đã chọn', key='tm_review_reject_selected',
                                 disabled=not selected_ids, type='tertiary'):
                _submit_selected(groups, selected_ids, ReviewDecision.REJECT, changed_ids)
            if approve_col.button(f'Duyệt {len(selected_ids)} mục đã chọn',
                                  key='tm_review_approve_selected', disabled=not selected_ids, type='primary'):
                _submit_selected(groups, selected_ids, ReviewDecision.APPROVE, changed_ids)
    if pending and not selectable_ids:
        st.caption('Không có mục nào bạn đủ quyền quyết định. Các mục cần quyền cao hơn vẫn chờ người có quyền.')


def _render_last_response() -> None:
    last = st.session_state.pop(LAST_RESPONSE_KEY, None)
    if not last:
        return
    if isinstance(last, dict) and 'responses' in last:
        for response in last['responses']:
            ok = response['status'] in ('ACCEPTED', 'ALREADY_PROCESSED')
            (st.success if ok else st.error)(
                f'Phản hồi backend: **{response["status"]}** · resume: {response["resume_status"]}'
            )
            for result in response['action_results']:
                st.markdown(f'- {common.md_code(result["action_id"])} → '
                            f'**{common.md_inline(result["decision_status"])}**')
        for error in last['errors']:
            st.error(f'{error["code"]} — {error["message"]}')
        return
    ok = last['status'] in ('ACCEPTED', 'ALREADY_PROCESSED')
    (st.success if ok else st.error)(f'Phản hồi backend: **{last["status"]}** · resume: {last["resume_status"]}')
    for result in last['action_results']:
        error = f' · lỗi `{result["safe_error_code"]}`' if result.get('safe_error_code') else ''
        st.markdown(f'- {common.md_code(result["action_id"])} → '
                    f'**{common.md_inline(result["decision_status"])}**{error}')
    if last['status'] == 'CONFLICT':
        st.caption('Submission đã được dùng cho một quyết định khác. Hãy kiểm tra trạng thái rồi gửi lại nếu cần.')
    elif last['status'] == 'ALREADY_PROCESSED':
        st.caption('Request trùng được nhận diện; backend trả kết quả cũ và không tạo approval mới.')


def _trace_group(group: ReviewGroup) -> None:
    if group.actions:
        _open_trace(_trace_target(group.actions[0]))


def _render_batch_summary(groups: list[ReviewGroup], pending_actions: list[tuple[ReviewGroup, ActionView]],
                          processed_actions: list[tuple[ReviewGroup, ActionView]]) -> None:
    all_actions = [av for group in groups for av in group.actions]
    pending_count = len(pending_actions)
    approved_count = sum(
        av.action.status in _APPROVED_STATUSES and av.action.status != ActionStatus.REJECTED
        for av in all_actions
    )
    rejected_count = sum(av.action.status == ActionStatus.REJECTED for av in all_actions)
    source_group = next((group for group, _ in pending_actions), groups[0] if groups else None)
    with st.container(border=True, key='tm_review_batch_summary'):
        st.subheader('Lô đề xuất')
        if source_group:
            first_action = source_group.actions[0] if source_group.actions else None
            session_name = source_group.review.review_summary or (
                source_group.batch.source_ref if source_group.batch else 'Phiên AI'
            )
            requester = first_action.requester_name if first_action else None
            st.markdown(f'**{common.md_inline(session_name)}**')
            st.caption(f'Người yêu cầu: {common.md_inline(requester or "Không có dữ liệu")} · '
                       f'{common.fmt_dt(source_group.review.issued_at)}')
        stats = st.columns(3)
        for col, label, value in zip(
            stats, ('Chờ duyệt', 'Đã duyệt', 'Từ chối'), (pending_count, approved_count, rejected_count)
        ):
            with col:
                st.metric(label, value)
        st.divider()
        st.markdown('**Ảnh hưởng tới Sprint**')
        creates = [av for _, av in pending_actions if av.action.operation == Operation.CREATE_WORK_ITEM]
        cycles = list(dict.fromkeys(av.cycle_name for av in creates if av.cycle_name))
        cycle_text = ', '.join(cycles) or 'Chưa gắn Sprint'
        conflicts = sum(bool(_leave_messages(av)) for av in creates)
        st.markdown(f'- Work Item thêm: **{len(creates)}** · {common.md_inline(cycle_text)}')
        st.markdown('- Điểm ước lượng / sức chứa: **Chưa có dữ liệu** (không có trường này trong đề xuất hiện tại).')
        st.markdown(f'- Xung đột lịch nghỉ đã biết: **{conflicts}**')
def _leave_messages(av: ActionView) -> list[str]:
    messages = []
    recommendation = av.recommendation
    if recommendation is None:
        return messages
    assignees = getattr(av.action.payload, 'assignee_ids', None) or []
    candidates = recommendation.recommendation.candidates
    relevant = [candidate for candidate in candidates if candidate.member_id in assignees] if assignees else []
    for candidate in relevant:
        messages.extend(note for note in [*candidate.gaps, *candidate.limitations]
                        if 'nghỉ' in note.casefold() or 'leave' in note.casefold())
    return messages


def _render_before_approve(groups: list[ReviewGroup], pending_actions: list[tuple[ReviewGroup, ActionView]]) -> None:
    with st.container(border=True, key='tm_review_before_approve'):
        st.subheader('Trước khi duyệt')
        st.markdown(
            '- Xem các mục có nhãn **Cần xem lại** trước khi quyết định.\n'
            '- Dùng **Sửa** để cập nhật đề xuất; hệ thống sẽ kiểm tra F07 lại.\n'
            '- Mọi quyết định và kết quả được lưu trong Trace & Audit.'
        )
        source_group = next((group for group, _ in pending_actions), groups[0] if groups else None)
        if source_group:
            if st.button('Xem trace của lô này', key='tm_review_side_trace', type='tertiary'):
                _trace_group(source_group)


def _render_empty_state(title: str, text: str, *, cta: bool = False) -> None:
    ui.html(ui.empty(title, text))
    if cta:
        st.button('Mở AI Workspace', type='primary', key='tm_review_empty_workspace',
                  on_click=lambda: common.go('chat'))


def _apply_deferred_selection_clear() -> None:
    if not st.session_state.pop(_CLEAR_SELECTION_KEY, False):
        return
    st.session_state[_SELECT_ALL_KEY] = False
    for key in list(st.session_state):
        if key.startswith(_SELECTED_PREFIX):
            st.session_state[key] = False


_REVIEW_CSS = """
.st-key-tm_review_header { margin-bottom: 20px; }
.st-key-tm_review_header [role="radiogroup"] { justify-content: flex-end; gap: 0; background: #F1F5F9;
  padding: 4px; border-radius: 10px; }
.st-key-tm_review_header [role="radiogroup"] label { padding: 7px 12px; border-radius: 8px; }
.st-key-tm_review_header [role="radiogroup"] label:has(input:checked) { background: #FFFFFF;
  box-shadow: 0 1px 3px rgba(15,23,42,.12); }
.tm-review-subtitle { color: #64748B; font-size: 16px; line-height: 24px; margin-top: -6px; }
.st-key-tm_review_batch_toolbar, .st-key-tm_review_batch_summary, .st-key-tm_review_before_approve,
[class*="st-key-tm_review_card_"] { background: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 12px;
  padding: 18px 20px; margin-bottom: 16px; }
.st-key-tm_review_batch_toolbar { padding: 12px 16px; }
.tm-review-meta { display: flex; align-items: center; gap: 10px; color: #64748B; font-size: 14px; }
.tm-review-fields { border-collapse: collapse; width: 100%; margin: 14px 0; table-layout: fixed; }
.tm-review-fields th { color: #64748B; font-size: 14px; text-align: left; font-weight: 600; }
.tm-review-fields td, .tm-review-fields th { padding: 9px 8px; border-bottom: 1px solid #F1F5F9; overflow-wrap: anywhere; }
.tm-review-fields td:first-child, .tm-review-fields th:first-child { width: 28%; }
.tm-review-fields td:nth-child(2), .tm-review-fields th:nth-child(2) { width: 29%; }
.tm-review-current { color: #64748B; }
.tm-review-reason { background: #F8FAFC; border-radius: 8px; padding: 12px 14px; margin: 10px 0; color: #334155; }
.tm-review-reason span { color: #64748B; font-size: 14px; }
.tm-review-warning { background: #FFFBEB; border: 1px solid #FDE68A; border-radius: 8px;
  padding: 12px 14px; margin: 12px 0; color: #92400E; }
.tm-review-warning ul { margin: 6px 0 0; padding-left: 20px; }
.st-key-tm_review_batch_summary [data-testid="stMetric"] { background: #F8FAFC; border-radius: 8px; padding: 12px; }
.st-key-tm_review_batch_summary [data-testid="stMetricValue"] { font-size: 24px; }
@media (max-width: 900px) {
  .st-key-tm_review_header [role="radiogroup"] { justify-content: flex-start; }
  .tm-review-fields { table-layout: auto; }
}
@media (max-width: 1100px) {
  main [data-testid="stHorizontalBlock"]:has(.st-key-tm_review_batch_summary) {
    flex-direction: column !important; align-items: stretch !important; gap: 16px !important;
  }
  main [data-testid="stHorizontalBlock"]:has(.st-key-tm_review_batch_summary) > [data-testid="stColumn"] {
    width: 100% !important; min-width: 0 !important; flex: 1 1 100% !important;
  }
  .st-key-tm_review_header [data-testid="stHorizontalBlock"]:first-of-type {
    flex-direction: column !important; align-items: stretch !important;
  }
  .st-key-tm_review_header [data-testid="stColumn"] {
    width: 100% !important; min-width: 0 !important; flex: 1 1 100% !important;
  }
}
"""


def render() -> None:
    common.require_actor()
    _apply_deferred_selection_clear()
    st.markdown(f'<style>{_REVIEW_CSS}</style>', unsafe_allow_html=True)
    try:
        view = common.get_backend().get_review_view(common.token())
    except BackendError as error:
        common.handle_error(error)
        return

    groups = view.groups
    pending_actions = _batch_actions(groups)
    processed_actions = [(group, av) for group in groups for av in group.actions
                         if av.action.status in _STATUS_PROCESSED]
    selected_tab = _render_header(len(pending_actions), len(processed_actions))
    _render_last_response()
    changed_ids = _capture_snapshots(groups)

    with st.container(key='tm_review_layout'):
        main, side = st.columns([2, 1], gap='large')
        with main:
            if selected_tab == 'pending':
                if not pending_actions:
                    _render_empty_state('Không còn đề xuất nào chờ duyệt',
                                        'Các đề xuất mới từ AI Workspace sẽ xuất hiện tại đây.', cta=True)
                else:
                    selectable_ids = tuple(av.action.action_id for _, av in pending_actions if av.can_decide)
                    _render_batch_toolbar(groups, changed_ids)
                    for group, av in pending_actions:
                        _render_action_card(group, av, view.edit_options, changed_ids, selectable_ids)
            else:
                if not processed_actions:
                    _render_empty_state('Chưa có mục nào đã xử lý',
                                        'Các quyết định đã duyệt hoặc từ chối sẽ được lưu tại đây.')
                for group, av in processed_actions:
                    _render_action_card(group, av, view.edit_options, changed_ids, ())
        with side:
            _render_batch_summary(groups, pending_actions, processed_actions)
            _render_before_approve(groups, pending_actions)
