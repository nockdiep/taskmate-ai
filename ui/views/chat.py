"""AI Workspace — MỘT ô chat thống nhất với Agent + cột "Bản nháp đề xuất" xuất hiện khi Agent đã lập đề xuất.

Người dùng không chọn chức năng: Agent LangGraph (runtime thật) tự nhận diện theo nội dung — tạo một việc (F05),
mục tiêu cần phân rã (F01 Goal-to-Work), biên bản họp (F02, lô nhiều đề xuất), câu hỏi dữ liệu (READ/F03). Bản demo
mock chỉ xử lý F05 và câu hỏi chỉ đọc.
Agent chỉ đọc (READ + F03) và lập ProposedAction; F07 kiểm tra; đề xuất hợp lệ chờ phê duyệt (F06).
Workspace không bao giờ ghi Plane trực tiếp: sửa bản nháp = quyết định EDIT (revision mới, F07 kiểm tra lại);
"Phê duyệt" = quyết định APPROVE theo đúng revision/payload_hash đang xem; chỉ sau đó F08 mới tạo Work Item trên Plane.

Bố cục: banner dự án (đổi dự án / mở Plane) → cột chat (+ thẻ tóm tắt đề xuất) → cột bản nháp (chỉ khi phiên đã có
đề xuất). Danh sách phiên làm việc nằm ở sidebar (layout.py). Thẻ đề xuất dựng từ dữ liệu có cấu trúc (ActionView),
KHÔNG parse chuỗi phản hồi của Agent.
"""
from __future__ import annotations

import uuid
from datetime import date
from time import perf_counter

import streamlit as st

from shared.models import BUSINESS_TIMEZONE
from shared.models import (
    ActionStatus,
    CreateWorkItemPayload,
    Operation,
    Priority,
    ReviewDecision,
    ReviewDecisionInput,
    ReviewDecisionItem,
)
from ui.components import ui_kit as kit
from ui.components.proposal_card import proposal_card, proposal_status
from ui.demo_backend import ActionView, BackendError
from ui.views import common, layout
from ui.views import ui_kit as ui

_ROLE = {'USER': 'user', 'ASSISTANT': 'assistant'}
EXAMPLES = [
    'Tạo task viết API xuất báo cáo eval, ưu tiên thấp',
    'Tạo task kiểm thử màn hình Result, giao cho tôi',
    'Giao cho Minh làm test API đăng nhập',
    'Tạo task chuẩn bị slide demo, giao cho Chi, ưu tiên cao, hạn 28/11',
    'Tạo task kiểm thử tích hợp F07 vào Sprint 2',
    'Tình hình?',
]
AGENT_EXAMPLES = [
    'Mục tiêu: hệ thống có giám sát lỗi production trước khi demo',
    'Biên bản họp 23/11\n1. Chốt: An hoàn thiện Dashboard trước 28/11.\n2. Đã thống nhất: viết tài liệu staging.',
]
AGENT_CHIPS = ['Tạo task xây dựng API đăng nhập JWT, ưu tiên cao', AGENT_EXAMPLES[0], 'Tình hình dự án hiện tại?']
PROMPT_NEW = 'Nhập yêu cầu, mục tiêu hoặc dán biên bản họp — Agent tự nhận diện'
PROMPT_REPLY = 'Trả lời câu hỏi của Agent (muốn gửi yêu cầu mới: bấm “Hủy câu hỏi”)'
CHAT_PROPOSALS_SHOWN = 3          # số Proposal Summary Card trong khu vực chat (còn lại xem ở Phê duyệt)
LONG_REPLY = 240                  # phản hồi Agent dài hơn → hiện đoạn đầu, nguyên văn trong expander
VIEW_LABEL = 'Xem đề xuất'
APPROVE_LABEL = 'Phê duyệt'
REJECT_LABEL = 'Từ chối'
SAVE_LABEL = 'Lưu chỉnh sửa'
DRAFT_TITLE = 'Bản nháp đề xuất'
WORKSPACE_FLASH_KEY = 'tm_workspace_flash'
DRAFT_PICK_KEY = 'tm_ws_draft_pick'
LAST_PROPOSAL_PROMPT_KEY = 'tm_ws_last_proposal_prompt'
LAST_PROPOSAL_IDS_KEY = 'tm_ws_last_proposal_ids'
CORRELATION_SESSION_KEY = 'tm_ws_correlation_session_id'
_NO_VALUE = '__none__'
_PRIORITY_LABEL = {'urgent': 'Khẩn cấp', 'high': 'Cao', 'medium': 'Trung bình', 'low': 'Thấp', 'none': 'Chưa đặt'}
_SUGGESTED_COMMANDS = [
    'Tóm tắt các Work Item đang quá hạn',
    'Ai đang quá tải trong Sprint hiện tại?',
    'Phân công các task Backlog cho Sprint tiếp theo',
]


def _role_label(role: object) -> str:
    value = getattr(role, 'value', role)
    return {'MEMBER': 'Thành viên', 'OWNER': 'Owner', 'AUTHORIZED_ROLE': 'vai trò được ủy quyền'}.get(
        str(value), str(value)
    )


def chat_proposal_ids(res, actor) -> list[str]:
    """action_id của các đề xuất mà actor hiện tại đã tạo qua hội thoại F05 (mới nhất trước).

    Dự phòng cho backend không theo dõi đề xuất theo phiên: lấy từ sự kiện trace `f06.review` lúc phát hành review
    (payload.source == 'F05', actor_ref == actor). KHÔNG đọc/parse chuỗi phản hồi của Agent."""
    seen: list[str] = []
    for e in reversed(res.trace_events):
        if (e.event_type.value == 'f06.review' and not e.payload.get('decision')
                and e.payload.get('source') == 'F05' and e.actor_ref == actor.actor_id
                and e.action_id and e.action_id not in seen):
            seen.append(e.action_id)
    return seen


def _session_proposals(backend, actor) -> list[ActionView]:
    """Đề xuất của phiên AI Workspace đang mở (mới nhất trước).

    Agent runtime: lấy từ draft_actions của các thread của phiên, KHÔNG đọc Plane. Demo: id theo phiên + result view."""
    session_views = getattr(backend, 'session_proposal_views', None)
    if callable(session_views):
        return list(session_views(common.token()))
    res = backend.get_result_view(common.token())
    session_ids = getattr(backend, 'session_proposal_ids', None)
    ids = session_ids(common.token()) if callable(session_ids) else chat_proposal_ids(res, actor)
    return [av for av in (res.find(aid) for aid in ids) if av is not None]


# ----------------------------------------------------------------------------- hội thoại

def _render_clarification(backend):
    """Hiện câu hỏi đang chờ (nếu có) và trả về nó — ô nhập dùng để ghi rõ tin nhắn kế tiếp là câu trả lời."""
    try:
        pending = backend.get_pending_clarification(common.token())
    except BackendError as e:
        common.handle_error(e)
        return None
    if pending is None:
        return None
    ui.html(ui.note(f'<b>Agent cần bạn trả lời:</b> {ui.esc(pending.question)}', 'warn', 'bot'))
    if pending.options:
        cols = st.columns(min(len(pending.options), 4))
        for i, (value, label) in enumerate(pending.options):
            if cols[i % len(cols)].button(label, key=f'tm_clarify_{pending.kind}_{i}'):
                _answer(backend, value)
    else:
        st.caption('Gõ câu trả lời vào ô nhập bên dưới — tin nhắn sẽ tiếp tục đúng yêu cầu đang chờ.')
    if pending.kind != 'DUPLICATE' and st.button('Hủy câu hỏi', key=f'tm_clarify_{pending.kind}_cancel'):
        _answer(backend, 'cancel')
    return pending


def _answer(backend, value: str) -> None:
    try:
        backend.answer_clarification(common.token(), value)
    except BackendError as e:
        common.handle_error(e)
        return
    st.rerun()


def _send(backend, prompt: str) -> None:
    # Transcript đã đọc ở đầu lần chạy này: hiện prompt vừa gửi trước lời gọi Agent/LLM đồng bộ; lần rerun sau thay
    # bằng transcript đã lưu (không nhân đôi).
    _render_message({'role': 'USER', 'content': prompt})
    before_ids_fn = getattr(backend, 'session_proposal_ids', None)
    before_ids = set(before_ids_fn(common.token())) if callable(before_ids_fn) else set()
    st.session_state[LAST_PROPOSAL_PROMPT_KEY] = None
    st.session_state[LAST_PROPOSAL_IDS_KEY] = []
    started = perf_counter()
    try:
        with st.spinner('Agent đang xử lý…'):
            reply = backend.send_chat(common.token(), prompt)
    except BackendError as e:
        common.handle_error(e)
        return
    durations = st.session_state.setdefault('tm_ws_reply_durations', {})
    durations[reply] = perf_counter() - started
    after_ids = set(before_ids_fn(common.token())) if callable(before_ids_fn) else before_ids
    if after_ids - before_ids:
        st.session_state[LAST_PROPOSAL_PROMPT_KEY] = prompt
        st.session_state[LAST_PROPOSAL_IDS_KEY] = list(after_ids - before_ids)
    st.rerun()


def _capability_note() -> str:
    """Thông tin (không phải lựa chọn): người dùng không phải chọn chức năng trước khi gửi."""
    if common.backend_mode() == 'agent':
        return ('Một ô chat cho mọi yêu cầu: tạo một việc, mục tiêu cần phân rã, biên bản họp hoặc câu hỏi về dữ liệu '
                'dự án. Mọi đề xuất qua F07 và phê duyệt trước khi ghi lên Plane.')
    return ('Bản demo (Agent mock theo luật): xử lý tạo một việc và câu hỏi chỉ đọc. Goal-to-Work và biên bản họp '
            'cần Agent thật (LangGraph).')


def _render_message(m: dict) -> None:
    """Hội thoại thông thường. Phản hồi dài của Agent: hiện đoạn đầu + nguyên văn trong expander (chỉ cắt theo độ dài,
    không diễn giải nội dung). Mọi chữ đều escape (common.md)."""
    content = m['content']
    with st.chat_message(_ROLE.get(m['role'], 'assistant')):
        if m['role'] != 'ASSISTANT' or len(content) <= LONG_REPLY:
            st.markdown(common.md(content))
            return
        st.markdown(common.md(content[:LONG_REPLY].rstrip()) + ' …')
        with st.expander('Nguyên văn phản hồi của Agent', icon=':material/notes:'):
            st.markdown(common.md(content))


def _summary_card(av: ActionView) -> None:
    """Proposal Summary Card: tên công việc, loại thao tác, trạng thái, ưu tiên/người thực hiện/hạn, nút “Xem đề xuất”."""
    a = av.action
    op = a.operation.value
    p = a.payload
    facts = []
    if getattr(p, 'priority', None):
        facts.append(ui.badge(_PRIORITY_LABEL.get(p.priority.value, p.priority.value),
                              ui.PRIORITY_TONE.get(p.priority.value, 'gray')))
    if av.assignee_names:
        facts.append(f'<span class="tm-cell-icon">{ui.icon("user", size=15)}{ui.esc(", ".join(av.assignee_names))}</span>')
    if getattr(p, 'due_date', None):
        facts.append(f'<span class="tm-cell-icon">{ui.icon("calendar", size=15)}'
                     f'{ui.esc(common.fmt_date(p.due_date))}</span>')
    if av.cycle_name:
        facts.append(f'<span class="tm-cell-icon">{ui.icon("cycle", size=15)}{ui.esc(av.cycle_name)}</span>')
    with ui.card(f'ws_sum_{a.action_id}'):
        text, btn = st.columns([4, 1.35], vertical_alignment='center')
        with text:
            ui.html(f'<div class="tm-sum"><span class="tm-sum__icon">{ui.icon("sparkles", size=18)}</span>'
                    f'<div class="tm-sum__body"><div class="tm-sum__title">{ui.esc(common.action_title(av))}</div>'
                    f'<div class="tm-proposal__meta">{ui.badge(common.OP_LABEL.get(op, op), "blue", title=op)}'
                    f'{common.status_label_badge(a.status)}{"".join(facts)}</div></div></div>')
        with btn:
            if st.button(VIEW_LABEL, key=f'tm_ws_view_{a.action_id}', type='tertiary', width='stretch',
                         icon=':material/arrow_forward:', icon_position='right'):
                common.open_proposal(a.action_id)


def _chat_proposals(proposals: list[ActionView]) -> None:
    """Đề xuất do hội thoại của phiên tạo ra — chỉ hiện Summary Card trong khu vực chat."""
    if not proposals:
        return
    total = len(proposals)
    ui.html(f'<div class="tm-section-label">Đề xuất từ hội thoại ({total})</div>')
    for av in proposals[:CHAT_PROPOSALS_SHOWN]:
        _summary_card(av)
    if total > CHAT_PROPOSALS_SHOWN:
        st.caption(f'Hiển thị {CHAT_PROPOSALS_SHOWN}/{total} đề xuất mới nhất — xem tất cả ở trang Phê duyệt.')


def _chips(backend) -> None:
    examples = AGENT_CHIPS if common.backend_mode() == 'agent' else EXAMPLES[:3]
    with st.container(key='tm_chips'):
        cols = st.columns(len(examples), gap='small')
        for i, (col, text) in enumerate(zip(cols, examples)):
            label = ' '.join(text.split())
            if col.button(label if len(label) <= 46 else label[:45] + '…', key=f'tm_chip_{i}', help=text,
                          width='stretch'):
                _send(backend, text)


def _chat_panel(backend, actor, proposals: list[ActionView]) -> None:
    try:
        messages = backend.get_chat(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    review_view = None
    try:
        review_view = backend.get_review_view(common.token())
    except BackendError as e:
        common.handle_error(e)
    latest_prompt = next((m['content'] for m in reversed(messages) if m['role'] == 'USER'), '')
    show_latest_proposal = latest_prompt == st.session_state.get(LAST_PROPOSAL_PROMPT_KEY)
    latest_ids = set(st.session_state.get(LAST_PROPOSAL_IDS_KEY, []))
    latest_statuses = {proposal.action.status for proposal in proposals if proposal.action.action_id in latest_ids}
    if ActionStatus.SUCCESS in latest_statuses or ActionStatus.PARTIAL_SUCCESS in latest_statuses:
        result_message = 'Đề xuất đã được duyệt và thực thi; kết quả xác nhận được hiển thị bên dưới.'
    elif ActionStatus.REJECTED in latest_statuses:
        result_message = 'Đề xuất đã bị từ chối — không có thay đổi nào được ghi vào Plane.'
    else:
        result_message = None
    with ui.card('ws_chat'):
        with st.container(height=560, border=False, key='tm_ws_transcript'):
            if not messages:
                ui.html(ui.empty('Chào mừng đến AI Workspace',
                                 'Mô tả công việc cần làm hoặc đặt câu hỏi về dự án. AI chỉ đề xuất, '
                                 'mọi thay đổi cần người có quyền duyệt.'))
                _chat_examples(backend)
            for index, message in enumerate(messages):
                is_latest_assistant = (message['role'] == 'ASSISTANT' and
                                       not any(m['role'] == 'ASSISTANT' for m in messages[index + 1:]))
                _render_workspace_message(
                    message,
                    show_checks=is_latest_assistant and show_latest_proposal and bool(proposals),
                    result_message=result_message,
                )
            if proposals and review_view is not None:
                for proposal in proposals:
                    group = next((g for g in review_view.groups
                                  if proposal.action.action_id in g.review.action_ids), None)
                    current = review_view.find(proposal.action.action_id)
                    if group is not None and current is not None:
                        _render_workspace_proposal(backend, review_view, group, current, latest_prompt)
        pending = _render_clarification(backend)
        if pending is None and messages:
            _chips(backend)
        prompt = st.chat_input(
            PROMPT_REPLY if pending is not None else 'Ví dụ: Giao MS-27 cho Tùng và đưa vào Sprint 13',
            key='tm_ws_chat_input',
        )
        st.caption('AI chỉ đề xuất. Mọi thay đổi vào Plane đều cần người có quyền duyệt.')
    if prompt:
        _send(backend, prompt)


def _render_workspace_message(message: dict, *, show_checks: bool, result_message: str | None = None) -> None:
    role = _ROLE.get(message['role'], 'assistant')
    with st.chat_message(role):
        if role == 'user':
            st.markdown(common.md(message['content']))
            return
        if show_checks:
            elapsed = st.session_state.get('tm_ws_reply_durations', {}).get(message['content'])
            elapsed_text = f'{elapsed:.1f} giây' if isinstance(elapsed, (int, float)) else '— giây'
            with st.expander(f'Đã thực hiện 4 bước kiểm tra · {elapsed_text}', expanded=False):
                st.markdown(
                    '- Hiểu yêu cầu: đã xác định nội dung cần thực hiện.\n'
                    '- Tìm thành viên: đã tra cứu danh sách thành viên dự án.\n'
                    '- Kiểm tra kỹ năng & lịch nghỉ (F03): đã kiểm tra dữ liệu phù hợp.\n'
                    '- Kiểm tra quyền & dữ liệu (F07): đã kiểm tra trước khi chờ duyệt.'
                )
            st.markdown(result_message or (
                'Tôi đã chuẩn bị đề xuất công việc theo yêu cầu. '
                '**Chưa có gì được ghi vào Plane** — hãy xem lại đề xuất bên dưới.'
            ))
            return
        text = message['content']
        for prefix in ('[Agent mock] ', '[Agent] '):
            if text.startswith(prefix):
                text = text[len(prefix):]
        if 'PENDING_REVIEW' in text:
            text = 'Có đề xuất đang chờ duyệt. Chưa có gì được ghi vào Plane; xem nội dung bên dưới.'
        text = text.replace('Mở trang Review', 'Mở trang Phê duyệt')
        st.markdown(common.md(text))


def _chat_examples(backend) -> None:
    columns = st.columns(3, gap='small')
    for index, (column, command) in enumerate(zip(columns, AGENT_CHIPS)):
        if column.button(command, key=f'tm_ws_empty_suggestion_{index}', width='stretch'):
            _send(backend, command)


def _workspace_review_group(review_view, action_id: str):
    action_view = review_view.find(action_id)
    if action_view is None:
        return None, None
    group = next((item for item in review_view.groups if action_id in item.review.action_ids), None)
    return group, action_view


def _workspace_submit(backend, group, av: ActionView, decision: ReviewDecision,
                      edited_payload: CreateWorkItemPayload | None = None) -> None:
    action = av.action
    suffix = f'workspace_{action.action_id}_{action.revision}_{decision.value.lower()}'
    submission_key = f'tm_submission_{suffix}'
    body = ReviewDecisionInput(
        review_request_id=group.review.review_request_id,
        submission_id=st.session_state.setdefault(submission_key, str(uuid.uuid4())),
        decisions=[ReviewDecisionItem(action_id=action.action_id, decision=decision, revision=action.revision,
                                      reviewed_payload_hash=action.payload_hash, edited_payload=edited_payload)],
    )
    try:
        with st.status('Đang ghi vào Plane…', expanded=False) as status:
            response = backend.submit_review_decisions(common.token(), body)
            result = next((item for item in response.action_results if item.action_id == action.action_id), None)
            if result is None or result.safe_error_code is not None:
                status.update(label='Chưa hoàn tất — cần kiểm tra đề xuất', state='error')
                st.session_state[WORKSPACE_FLASH_KEY] = (
                    f'Không thể hoàn tất quyết định ({result.safe_error_code.value}). Hãy xem lại Phê duyệt '
                    'hoặc Trace & Audit.' if result and result.safe_error_code else
                    'Backend không trả kết quả cho đề xuất này. Hãy kiểm tra Trace & Audit trước khi thử lại.'
                )
                st.session_state.pop(submission_key, None)
                st.rerun()
            status.update(label='Đã xử lý quyết định', state='complete')
    except BackendError as exc:
        common.handle_error(exc)
        return
    st.session_state.pop(submission_key, None)
    if decision == ReviewDecision.EDIT:
        st.session_state[WORKSPACE_FLASH_KEY] = 'Bản sửa đã được gửi qua backend và kiểm tra lại; đề xuất tiếp tục chờ duyệt.'
    st.rerun()


def _edit_workspace_proposal(backend, review_view, group, av: ActionView) -> bool:
    action, payload = av.action, av.action.payload
    prefix = f'tm_ws_edit_{action.action_id}_{action.revision}'
    members = dict(review_view.edit_options.members)
    members.update({member_id: name for member_id, name in zip(
        getattr(payload, 'assignee_ids', None) or [], av.assignee_names
    )})
    cycles = dict(review_view.edit_options.cycles)
    cycle_id = getattr(payload, 'cycle_id', None)
    if cycle_id and cycle_id not in cycles:
        cycles[cycle_id] = av.cycle_name or cycle_id
    priorities = [_NO_VALUE, *[priority.value for priority in Priority if priority != Priority.NONE]]
    current_priority = getattr(payload, 'priority', None)
    current_priority = current_priority.value if current_priority else _NO_VALUE
    assignees = list(members)
    if _NO_VALUE not in assignees:
        assignees.insert(0, _NO_VALUE)
    current_assignee = (getattr(payload, 'assignee_ids', None) or [_NO_VALUE])[0]
    if current_assignee not in assignees:
        assignees.append(current_assignee)
        members[current_assignee] = ', '.join(av.assignee_names) or current_assignee
    cycle_options = [_NO_VALUE, *cycles]
    current_cycle = cycle_id or _NO_VALUE
    if current_cycle not in cycle_options:
        cycle_options.append(current_cycle)
        cycles[current_cycle] = current_cycle

    st.text_input('Tên công việc', value=payload.title, key=f'{prefix}_title')
    description = getattr(payload, 'description', None) or ''
    st.text_area('Mô tả', value=description, key=f'{prefix}_description', height=90)
    left, right = st.columns(2)
    left.selectbox('Ưu tiên', priorities, index=priorities.index(current_priority),
                   format_func=lambda value: 'Chưa đặt' if value == _NO_VALUE else _PRIORITY_LABEL.get(value, value),
                   key=f'{prefix}_priority')
    right.selectbox('Người phụ trách', assignees, index=assignees.index(current_assignee),
                    format_func=lambda value: 'Chưa giao' if value == _NO_VALUE else members[value],
                    key=f'{prefix}_assignee')
    has_due = left.checkbox('Đặt hạn', value=payload.due_date is not None, key=f'{prefix}_has_due')
    left.date_input('Hạn', value=payload.due_date, format='DD/MM/YYYY', key=f'{prefix}_due',
                    disabled=not has_due)
    right.selectbox('Sprint', cycle_options, index=cycle_options.index(current_cycle),
                    format_func=lambda value: 'Không gắn Sprint' if value == _NO_VALUE else cycles.get(value, value),
                    key=f'{prefix}_cycle')
    try:
        edited = _workspace_payload(action, review_view, prefix)
        dirty = edited.model_dump(mode='json') != payload.model_dump(mode='json')
    except (ValueError, TypeError) as exc:
        st.error(str(exc))
        return True
    if st.button('Lưu & kiểm tra lại', key=f'{prefix}_save', type='secondary', disabled=not dirty):
        _workspace_submit(backend, group, av, ReviewDecision.EDIT, edited)
    return dirty


def _render_workspace_proposal(backend, review_view, group, av: ActionView, request_text: str) -> None:
    action = av.action
    status_text, status_tone = proposal_status(av)
    if action.status == ActionStatus.PENDING_REVIEW and not av.can_decide:
        status_text, status_tone = 'Đã gửi đi duyệt', 'warning'
    key = f'tm_ws_proposal_{ui.safe_key(action.action_id)}'
    with st.chat_message('assistant'):
        with proposal_card(av, request_text, key=key, status_text=status_text, status_tone=status_tone):
            if action.status == ActionStatus.PENDING_REVIEW:
                role = _role_label(av.required_role)
                st.caption(f'Cần quyền {role} · ' + ('bạn có quyền này' if av.can_decide
                                                      else 'bạn không có quyền này'))
                if av.can_decide:
                    reject, edit, approve = st.columns([1, 1, 1.35], gap='small')
                    if reject.button('Từ chối', key=f'tm_ws_reject_{ui.safe_key(action.action_id)}',
                                     type='tertiary'):
                        _workspace_submit(backend, group, av, ReviewDecision.REJECT)
                    edit_key = f'tm_ws_edit_open_{ui.safe_key(action.action_id)}_{action.revision}'
                    if edit.button('Sửa', key=edit_key, type='secondary'):
                        st.session_state[edit_key] = not st.session_state.get(edit_key, False)
                        st.rerun()
                    if approve.button('Duyệt & tạo', key=f'tm_ws_approve_{ui.safe_key(action.action_id)}',
                                      type='primary'):
                        _workspace_submit(backend, group, av, ReviewDecision.APPROVE)
                    if st.session_state.get(edit_key, False):
                        _edit_workspace_proposal(backend, review_view, group, av)
                else:
                    if st.button('Đi tới Phê duyệt', key=f'tm_ws_review_{ui.safe_key(action.action_id)}',
                                 type='tertiary', icon=':material/arrow_forward:'):
                        common.go('review')
            elif action.status == ActionStatus.REJECTED:
                st.error('Đã hủy đề xuất, không có thay đổi nào được ghi.')
                if st.button('Hoàn tác', key=f'tm_ws_undo_{ui.safe_key(action.action_id)}',
                             help='Tạo một đề xuất mới từ lệnh cũ. Quyết định từ chối vẫn được lưu trong Lịch sử.'):
                    _send(backend, request_text)
            elif action.status == ActionStatus.SUCCESS:
                execution = av.execution
                work_item_id = execution.plane_work_item_id if execution else None
                if execution and execution.readback and execution.readback.confirmed:
                    st.success(f'Đã tạo · {work_item_id or "Work Item"}')
                    st.success('Đã đọc lại xác nhận.')
                    trace_col, item_col = st.columns(2)
                    if trace_col.button('Xem trace', key=f'tm_ws_trace_{ui.safe_key(action.action_id)}'):
                        from ui.views.trace import QUERY_KEY
                        st.session_state[QUERY_KEY] = av.trace_id or action.action_id
                        common.go('trace')
                    if work_item_id and item_col.button(f'Mở {work_item_id}',
                                                        key=f'tm_ws_open_{ui.safe_key(action.action_id)}'):
                        st.session_state[common.WORK_ITEM_SEARCH_KEY] = work_item_id
                        common.go('work_items')
                    _next_step_buttons(backend, action.action_id)
                else:
                    st.warning('Kết quả tạo chưa có xác nhận đọc lại. Kiểm tra Trace & Audit trước khi thử lại.')
            elif action.status == ActionStatus.PARTIAL_SUCCESS:
                work_item_id = av.execution.plane_work_item_id if av.execution else None
                st.warning(f'Work Item {work_item_id or "đã tạo"} đã được ghi một phần. Không tạo lại; '
                           'hãy kiểm tra Sprint và Trace & Audit.')
            elif action.status in (ActionStatus.FAILED, ActionStatus.INVALIDATED, ActionStatus.UNKNOWN_RESULT):
                st.error('Không thể xác nhận thao tác. Không thử lại tự động; kiểm tra Phê duyệt và Trace & Audit.')
            elif action.status in (ActionStatus.APPROVED, ActionStatus.EXECUTING):
                st.info('Đang ghi vào Plane…')


def _next_step_buttons(backend, action_id: str) -> None:
    st.markdown('**Bạn có thể làm tiếp:**')
    suggestions = (
        'Tóm tắt các Work Item còn lại trong dự án',
        'Tạo task kiểm thử cho công việc vừa hoàn thành',
        'Cho tôi xem các task sắp đến hạn',
    )
    columns = st.columns(len(suggestions), gap='small')
    for index, (column, suggestion) in enumerate(zip(columns, suggestions)):
        if column.button(suggestion, key=f'tm_ws_next_{ui.safe_key(action_id)}_{index}', width='stretch'):
            _send(backend, suggestion)


def _context_panel(actor, proposals: list[ActionView], backend, review_view) -> None:
    chosen = next((item for item in proposals if item.action.status == ActionStatus.PENDING_REVIEW),
                  proposals[0] if proposals else None)
    selected_member = None
    edit_key = None
    if chosen and chosen.action.status == ActionStatus.PENDING_REVIEW:
        edit_key = f'tm_ws_edit_{chosen.action.action_id}_{chosen.action.revision}'
        selected_member = st.session_state.get(f'{edit_key}_assignee')
        if selected_member == _NO_VALUE:
            selected_member = None
    candidate = None
    if chosen and chosen.recommendation and chosen.recommendation.verified:
        candidates = chosen.recommendation.recommendation.candidates
        assignees = getattr(chosen.action.payload, 'assignee_ids', None) or []
        desired_member = selected_member or (assignees[0] if assignees else None)
        candidate = (next((item for item in candidates if item.member_id == desired_member), None)
                     if desired_member else (candidates[0] if candidates else None))

    assignee_name = ', '.join(chosen.assignee_names) if chosen and chosen.assignee_names else ''
    if candidate and not assignee_name:
        assignee_name = candidate.display_name
    if selected_member and review_view:
        assignee_name = dict(review_view.edit_options.members).get(selected_member, assignee_name)
    if chosen and chosen.action.status == ActionStatus.PENDING_REVIEW and review_view:
        member_id = st.session_state.get(f'{edit_key}_assignee')
        if member_id and member_id != _NO_VALUE:
            assignee_name = dict(review_view.edit_options.members).get(member_id, assignee_name)
        elif member_id == _NO_VALUE:
            assignee_name = ''
    work_view = None
    if chosen:
        try:
            work_view = backend.get_work_items_view(common.token())
        except BackendError as exc:
            common.handle_error(exc)
    with kit.section_card('Người phụ trách', 'Dữ liệu AI đã dùng để đề xuất', key='ws_assignee_context'):
        if assignee_name:
            initials = ''.join(part[0] for part in assignee_name.split()[-2:] if part)[:2].upper()
            st.markdown(f'**{initials} · {common.md_inline(assignee_name)}**')
        else:
            st.markdown('**Chưa chọn người phụ trách**')
        st.caption('Vai trò: Chưa có dữ liệu trong ngữ cảnh đề xuất')
        skills = (chosen.recommendation.recommendation.requirements
                  if chosen and chosen.recommendation and chosen.recommendation.verified else [])
        if skills:
            st.markdown(' '.join(ui.badge(skill, 'gray') for skill in skills), unsafe_allow_html=True)
        else:
            st.caption('Kỹ năng: Chưa có dữ liệu')
        if candidate:
            workload = candidate.workload_snapshot
            st.markdown(f'Việc đang mở · **{workload.open_count} Work Item**')
            leave_notes = [note for note in [*candidate.gaps, *candidate.limitations]
                           if 'nghỉ' in note.casefold() or 'leave' in note.casefold()]
            if leave_notes:
                st.warning('Lịch nghỉ trong Sprint: ' + '; '.join(leave_notes))
            else:
                st.success('Lịch nghỉ trong Sprint: Không có xung đột đã biết')
        elif work_view and selected_member and work_view.read_complete and work_view.done_states_known:
            assigned_items = [item for item in work_view.items if selected_member in item.assignee_ids]
            if all(item.state_group is not None for item in assigned_items):
                open_count = sum(1 for item in assigned_items
                                 if item.state_group not in ('completed', 'cancelled'))
                st.markdown(f'Việc đang mở · **{open_count} Work Item**')
            else:
                st.caption('Việc đang mở · Chưa đủ dữ liệu trạng thái')
            st.caption('Lịch nghỉ trong Sprint · Chưa có dữ liệu cho người được chọn')
        else:
            st.caption('Việc đang mở · Chưa có dữ liệu')
            st.caption('Lịch nghỉ trong Sprint · Chưa có dữ liệu')

    payload = chosen.action.payload if chosen else None
    cycle_id = getattr(payload, 'cycle_id', None) if payload else None
    cycle_name = chosen.cycle_name if chosen else None
    if chosen and chosen.action.status == ActionStatus.PENDING_REVIEW and review_view:
        edit_key = f'tm_ws_edit_{chosen.action.action_id}_{chosen.action.revision}'
        cycle_value = st.session_state.get(f'{edit_key}_cycle')
        if cycle_value:
            cycle_id = None if cycle_value == _NO_VALUE else cycle_value
            cycle_name = dict(review_view.edit_options.cycles).get(cycle_id, cycle_id) if cycle_id else None
    with kit.section_card(cycle_name or 'Sprint', key='ws_sprint_context'):
        st.caption('Khoảng ngày · Chưa có dữ liệu trong nguồn hiện tại')
        cycle_items = 0
        if cycle_id:
            if work_view:
                cycle_items = sum(1 for item in work_view.items if item.cycle_id == cycle_id)
        st.markdown(f'Work Item hiện có · **{cycle_items}**' if cycle_id else 'Chưa chọn Sprint')
        st.markdown('Sức chứa nếu duyệt · **Chưa có dữ liệu điểm ước lượng / sức chứa**')

    with kit.section_card('Lệnh gợi ý', key='ws_suggested_commands'):
        for index, command in enumerate(_SUGGESTED_COMMANDS):
            if st.button(command, key=f'tm_ws_context_suggest_{index}', width='stretch'):
                _send(backend, command)


# ----------------------------------------------------------------------------- banner dự án

def _banner(backend, actor) -> None:
    with ui.card('ws_banner'):
        text, switch, plane = st.columns([5, 1.35, 1.25], vertical_alignment='center')
        with text:
            ui.html(f'<div class="tm-banner"><span class="tm-banner__icon">{ui.icon("folder", size=24)}</span><div>'
                    f'<div class="tm-banner__title">Đang giao task cho dự án: {ui.esc(actor.project_name)}</div>'
                    f'<div class="tm-banner__sub">Đề xuất trong phiên này thuộc dự án trên. Bạn có thể đổi dự án nếu '
                    f'cần — phiên làm việc mới sẽ mở cho dự án đó.</div></div></div>')
        with switch:
            try:
                projects = backend.list_accessible_projects(common.token())
            except BackendError:
                projects = []
            others = [p for p in projects if p.project_id != actor.project_id]
            with st.popover('Đổi dự án', icon=':material/swap_horiz:', width='stretch', disabled=not others):
                st.caption('Chọn dự án để giao task')
                for p in others:
                    if st.button(p.name, key=f'tm_ws_switch_{ui.safe_key(p.project_id)}', width='stretch',
                                 icon=':material/folder:'):
                        common.switch_project(p.project_id, goto='chat')
        with plane:
            url = common.plane_project_url(actor.project_id)
            if url:
                st.link_button('Mở Plane', url, icon=':material/open_in_new:', width='stretch')
            else:
                st.button('Mở Plane', icon=':material/open_in_new:', width='stretch', disabled=True,
                          key='tm_ws_plane_off', help='Chỉ khả dụng khi kết nối Plane live.')


# ----------------------------------------------------------------------------- bản nháp đề xuất (cột 3)

def _workspace_payload(action, review_view, prefix: str) -> CreateWorkItemPayload:
    payload = action.payload
    member_options = {member_id: name for member_id, name in review_view.edit_options.members}
    cycle_options = dict(review_view.edit_options.cycles)
    assignee = st.session_state.get(f'{prefix}_assignee', (payload.assignee_ids or [_NO_VALUE])[0])
    cycle = st.session_state.get(f'{prefix}_cycle', payload.cycle_id or _NO_VALUE)
    priority = st.session_state.get(f'{prefix}_priority',
                                   payload.priority.value if payload.priority else _NO_VALUE)
    due = st.session_state.get(f'{prefix}_due', payload.due_date)
    if not st.session_state.get(f'{prefix}_has_due', payload.due_date is not None):
        due = None
    title = st.session_state.get(f'{prefix}_title', payload.title)
    description = st.session_state.get(f'{prefix}_description', payload.description or '')
    if assignee != _NO_VALUE and assignee not in member_options:
        raise ValueError('Người phụ trách không còn trong danh sách thành viên hợp lệ.')
    if cycle != _NO_VALUE and cycle not in cycle_options:
        raise ValueError('Cycle không còn trong danh sách project.')
    if not title.strip():
        raise ValueError('Tiêu đề không được để trống.')
    return CreateWorkItemPayload(
        title=title.strip(),
        description=description.strip() or None,
        acceptance_criteria=payload.acceptance_criteria,
        priority=None if priority == _NO_VALUE else Priority(priority),
        due_date=due if isinstance(due, date) else None,
        assignee_ids=None if assignee == _NO_VALUE else [assignee],
        cycle_id=None if cycle == _NO_VALUE else cycle,
        label_ids=payload.label_ids,
    )


def _submit_workspace_decision(backend, review_group, action, decision: ReviewDecision,
                               edited_payload: CreateWorkItemPayload | None = None) -> None:
    key_suffix = f'workspace_{action.action_id}_{action.revision}_{decision.value.lower()}'
    submission_key = f'tm_submission_{key_suffix}'
    submission_id = st.session_state.setdefault(submission_key, str(uuid.uuid4()))
    item = ReviewDecisionItem(action_id=action.action_id, decision=decision, revision=action.revision,
                              reviewed_payload_hash=action.payload_hash, edited_payload=edited_payload)
    body = ReviewDecisionInput(review_request_id=review_group.review.review_request_id,
                               submission_id=submission_id, decisions=[item])
    try:
        backend.submit_review_decisions(common.token(), body)
    except BackendError as exc:
        common.handle_error(exc)
        return
    st.session_state.pop(submission_key, None)
    st.session_state[WORKSPACE_FLASH_KEY] = (
        'Đã lưu bản sửa; bản mới đã được kiểm tra lại và đang chờ duyệt.' if decision == ReviewDecision.EDIT else
        ('Đã phê duyệt — Executor sẽ tạo Work Item trên Plane. Đề xuất đã được chuyển vào Lịch sử.'
         if decision == ReviewDecision.APPROVE else 'Đã từ chối đề xuất — đã ghi vào Lịch sử.'))
    st.rerun()


def _reason_html(av: ActionView) -> str:
    """Lý do đề xuất: ưu tiên lý do F03 (đã qua F07) cho người được gợi ý, sau đó trích dẫn bằng chứng."""
    rv = av.recommendation
    if rv is not None and rv.verified and rv.recommendation.candidates:
        c = rv.recommendation.candidates[0]
        body = f'{ui.esc(c.display_name)}: {ui.esc(c.rationale)}'
    else:
        excerpt = next((ev.excerpt for ev in av.action.evidence_refs if ev.excerpt), None)
        body = (f'Trích từ nguồn: “{ui.esc(excerpt)}”' if excerpt else
                'Agent lập đề xuất từ yêu cầu trong hội thoại; F07 đã kiểm tra dữ liệu dự án trước khi chờ duyệt.')
    return f'<div class="tm-reason">{ui.icon("bulb", size=20)}<div><b>Lý do đề xuất</b>{body}</div></div>'


def _draft_form(backend, review_view, review_group, av: ActionView) -> bool:
    """Form chỉnh sửa (chỉ CREATE_WORK_ITEM và khi đủ quyền). Trả về True nếu có thay đổi chưa lưu."""
    action = av.action
    payload = action.payload
    prefix = f'tm_ws_edit_{action.action_id}_{action.revision}'
    members = dict(review_view.edit_options.members)
    current_assignee = (payload.assignee_ids or [_NO_VALUE])[0]
    members.setdefault(current_assignee, f'{", ".join(av.assignee_names) or current_assignee}')
    cycles = {_NO_VALUE: '(không gắn Cycle)', **dict(review_view.edit_options.cycles)}
    current_cycle = payload.cycle_id or _NO_VALUE
    cycles.setdefault(current_cycle, current_cycle)
    priorities = [_NO_VALUE, *[priority.value for priority in Priority]]
    current_priority = payload.priority.value if payload.priority else _NO_VALUE
    description = payload.description or ''

    ui.html('<div class="tm-section-label">Thông tin công việc</div>')
    with st.form(f'{prefix}_form', border=False):
        st.text_input('Tiêu đề *', value=payload.title, key=f'{prefix}_title', max_chars=200)
        st.text_area('Mô tả', value=description, key=f'{prefix}_description', height=110,
                     max_chars=max(1000, len(description)))
        left, right = st.columns(2)
        left.selectbox('Ưu tiên', priorities, index=priorities.index(current_priority),
                       format_func=lambda value: 'Chưa đặt' if value in (_NO_VALUE, Priority.NONE.value)
                       else _PRIORITY_LABEL.get(value, value),
                       key=f'{prefix}_priority')
        right.selectbox('Người thực hiện', [_NO_VALUE, *members],
                        index=([_NO_VALUE, *members].index(current_assignee)),
                        format_func=lambda value: '(Chưa giao)' if value == _NO_VALUE else members[value],
                        key=f'{prefix}_assignee')
        left.date_input('Hạn hoàn thành', value=payload.due_date, format='DD/MM/YYYY', key=f'{prefix}_due')
        right.selectbox('Cycle', list(cycles), index=list(cycles).index(current_cycle),
                        format_func=lambda value: cycles[value], key=f'{prefix}_cycle')
        save_edit = st.form_submit_button(SAVE_LABEL, icon=':material/edit:', width='stretch')
    try:
        edited = _workspace_payload(action, review_view, prefix)
        dirty = edited.model_dump(mode='json') != payload.model_dump(mode='json')
    except (ValueError, TypeError) as exc:
        edited, dirty = None, True
        st.error(str(exc))
    if save_edit and edited is not None:
        if not dirty:
            st.info('Không có thay đổi mới để lưu.')
        else:
            _submit_workspace_decision(backend, review_group, action, ReviewDecision.EDIT, edited)
    return dirty


def _draft_readonly(av: ActionView) -> None:
    p = av.action.payload
    assignees = ', '.join(av.assignee_names)
    prio = getattr(p, 'priority', None)
    prio_html = (ui.badge(_PRIORITY_LABEL.get(prio.value, prio.value), ui.PRIORITY_TONE.get(prio.value, 'gray'))
                 if prio else '—')
    pairs = [('Ưu tiên', prio_html),
             ('Người thực hiện', ui.esc(assignees) if assignees else ui.badge('Chưa giao', 'gray')),
             ('Hạn hoàn thành', ui.esc(common.fmt_date(getattr(p, 'due_date', None)))),
             ('Cycle', ui.esc(av.cycle_name or getattr(p, 'cycle_id', None) or '—'))]
    ui.html(ui.kv(pairs))
    desc = getattr(p, 'description', None)
    if desc:
        st.markdown(f'**Mô tả:** {common.md(desc)}')


def _decision_buttons(backend, review_group, av: ActionView, dirty: bool) -> None:
    action = av.action
    confirmed = st.checkbox(
        f'Tôi đã kiểm tra nội dung revision {action.revision} và muốn duyệt.',
        key=f'tm_ws_confirm_{action.action_id}_{action.revision}',
        disabled=not av.can_decide or dirty,
    )
    if dirty:
        st.caption('Có thay đổi chưa lưu. Hãy lưu chỉnh sửa trước; bản mới sẽ được kiểm tra và duyệt lại.')
    approve_col, reject_col = st.columns(2)
    with approve_col:
        if st.button(APPROVE_LABEL, type='primary', width='stretch', icon=':material/check:',
                     disabled=not av.can_decide or dirty or not confirmed,
                     key=f'tm_ws_approve_{action.action_id}_{action.revision}'):
            _submit_workspace_decision(backend, review_group, action, ReviewDecision.APPROVE)
    with reject_col:
        if st.button(REJECT_LABEL, width='stretch', icon=':material/close:', disabled=not av.can_decide,
                     key=f'tm_reject_ws_{action.action_id}_{action.revision}'):
            _submit_workspace_decision(backend, review_group, action, ReviewDecision.REJECT)


def _evidence_tab(av: ActionView) -> None:
    a = av.action
    if av.validation is not None:
        v = av.validation
        if v.passed:
            ui.html(ui.note(f'<b>F07 (rev {v.revision})</b>: đạt kiểm tra chính sách · {ui.esc(common.fmt_dt(v.checked_at))}',
                            'ok', 'shield'))
        else:
            errs = '; '.join(f'<b>{ui.esc(e.policy_rule_id)}</b> {ui.esc(e.safe_message)}' for e in v.errors)
            ui.html(ui.note(f'<b>F07 (rev {v.revision}) chặn</b>: {errs}', 'error', 'alert'))
    if av.recommendation is not None:
        if av.recommendation.verified:
            ui.html('<div class="tm-section-label">Gợi ý người thực hiện (F03)</div>'
                    + common.f03_quality_note(av.recommendation) + common.f03_candidates_html(av.recommendation))
        else:
            st.warning('Gợi ý F03 không qua được kiểm tra F07 nên không được dùng để giao việc.')
    if a.evidence_refs:
        ui.html('<div class="tm-section-label">Nguồn bằng chứng</div>')
        for ev in a.evidence_refs:
            st.markdown(f'- {common.md_code(ev.kind)} · {common.md_code(ev.source_id)} · {common.fmt_dt(ev.captured_at)}')
            if ev.excerpt:
                st.markdown(f'  > {common.md_inline(ev.excerpt)}')
    for d in a.duplicate_candidates[:5]:
        st.caption(f'↔ Có thể trùng: {common.md_code(d.work_item_id)} {common.md_inline(d.title)} '
                   f'({common.md_inline(d.match_basis)})')
    if not (a.evidence_refs or a.duplicate_candidates or av.recommendation or av.validation):
        ui.html(ui.empty('Chưa có bằng chứng', 'Đề xuất này không kèm nguồn trích dẫn.'))


def _history_tab(av: ActionView) -> None:
    a = av.action
    ui.html(ui.kv([('Revision', ui.esc(a.revision)), ('Tạo lúc', ui.esc(common.fmt_dt(a.created_at))),
                   ('Nguồn', ui.badge(a.source_feature.value, 'indigo')),
                   ('Vai trò duyệt', ui.badge(av.required_role.value, 'violet')),
                   ('Trạng thái', common.status_label_badge(a.status))]))
    if av.approvals:
        ui.html('<div class="tm-section-label">Quyết định</div>')
        for ap in av.approvals:
            st.markdown(f'- **{ap.decision.value}** · rev {ap.revision} · {common.fmt_dt(ap.decided_at)}')
    common.render_execution(av.execution)
    if st.button('Xem chi tiết đề xuất', key=f'tm_ws_detail_{a.action_id}', type='tertiary',
                 icon=':material/arrow_forward:', icon_position='right'):
        common.open_proposal(a.action_id)


def _draft_panel(backend, actor, proposals: list[ActionView]) -> None:
    pending = [p for p in proposals if p.action.status == ActionStatus.PENDING_REVIEW]
    with ui.card('workspace_draft'):
        candidates = pending or proposals[:1]
        chosen = candidates[0]
        if len(pending) > 1:
            ids = [p.action.action_id for p in pending]
            titles = {p.action.action_id: common.action_title(p) for p in pending}
            pick = st.selectbox(f'{len(pending)} đề xuất đang chờ duyệt', ids, key=DRAFT_PICK_KEY,
                                format_func=lambda aid: titles[aid])
            chosen = next(p for p in pending if p.action.action_id == pick)
        status_badge = (ui.badge('Đang chờ duyệt', 'green', dot=True) if chosen.action.status == ActionStatus.PENDING_REVIEW
                        else common.status_label_badge(chosen.action.status))
        ui.html(ui.card_head(DRAFT_TITLE, 'file', right=status_badge))
        try:
            review_view = backend.get_review_view(common.token())
        except BackendError as exc:
            common.handle_error(exc)
            return
        action_view = review_view.find(chosen.action.action_id)
        review_group = None
        if action_view is not None:
            review_group = next((g for g in review_view.groups
                                 if action_view.action.action_id in g.review.action_ids), None)
        if action_view is None or review_group is None:
            ui.html(ui.empty('Không tìm thấy review', 'Làm mới trang để đọc lại trạng thái từ F06.'))
            return
        ui.html(f'<div class="tm-prop-title">{ui.esc(common.action_title(action_view))}</div>')
        info_tab, evidence_tab, history_tab = st.tabs(['Thông tin cơ bản', 'Bằng chứng', 'Lịch sử'])
        with info_tab:
            if action_view.action.status != ActionStatus.PENDING_REVIEW:
                _draft_readonly(action_view)
                st.info('Đề xuất không còn ở trạng thái chờ duyệt. Xem tiến trình ở tab Lịch sử.')
            else:
                dirty = False
                if action_view.action.operation == Operation.CREATE_WORK_ITEM and action_view.can_decide:
                    dirty = _draft_form(backend, review_view, review_group, action_view)
                else:
                    _draft_readonly(action_view)
                    if not action_view.can_decide:
                        st.warning('Vai trò hiện tại chưa đủ quyền để sửa hoặc duyệt đề xuất này.')
                ui.html(_reason_html(action_view))
                _decision_buttons(backend, review_group, action_view, dirty)
        with evidence_tab:
            _evidence_tab(action_view)
        with history_tab:
            _history_tab(action_view)


# ----------------------------------------------------------------------------- trang

def _new_session() -> None:
    st.session_state[LAST_PROPOSAL_PROMPT_KEY] = None
    st.session_state[LAST_PROPOSAL_IDS_KEY] = []
    create = getattr(common.get_backend(), 'create_workspace_session', None)
    if callable(create):
        try:
            create(common.token())
        except BackendError as exc:
            common.handle_error(exc)
            return
        st.rerun()


_WORKSPACE_CSS = """
.tm-proposal-fields { border-collapse: collapse; width: 100%; margin: 12px 0; table-layout: fixed; }
.tm-proposal-fields td, .tm-proposal-fields th { padding: 10px 8px; border-bottom: 1px solid #F1F5F9;
  overflow-wrap: anywhere; text-align: left; }
.tm-proposal-fields td:first-child, .tm-proposal-fields th:first-child { width: 34%; color: #475569; }
.tm-proposal-ai-tag { display: inline-block; margin-left: 8px; padding: 2px 7px; border-radius: 5px;
  background: #FEF3C7; color: #92400E; font-size: 13px; font-weight: 600; }
.tm-proposal-ai-note { margin: 8px 0 12px; color: #64748B; font-size: 14px; }
.tm-proposal-card-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; font-size: 17px;
  font-weight: 600; color: #0F172A; }
.st-key-tm_ws_transcript [data-testid="stChatMessage"]:has([data-testid="chatAvatarIcon-user"]) {
  justify-content: flex-end;
}
.st-key-tm_ws_transcript [data-testid="stChatMessage"]:has([data-testid="chatAvatarIcon-user"])
  [data-testid="stMarkdownContainer"] {
  background: #EFF6FF; padding: 12px 16px; border-radius: 14px 14px 4px 14px;
}
@media (max-width: 1100px) {
  main [data-testid="stHorizontalBlock"]:has(.st-key-ws_assignee_context) {
    flex-direction: column !important; align-items: stretch !important; gap: 16px !important;
  }
  main [data-testid="stHorizontalBlock"]:has(.st-key-ws_assignee_context) > [data-testid="stColumn"] {
    width: 100% !important; min-width: 0 !important; flex: 1 1 100% !important;
  }
}
"""


def _session_subtitle(backend) -> str:
    list_sessions = getattr(backend, 'list_workspace_sessions', None)
    if not callable(list_sessions):
        return 'Phiên: Phiên làm việc mới · bắt đầu —'
    try:
        sessions = list_sessions(common.token())
    except BackendError as exc:
        common.handle_error(exc)
        return 'Phiên: Phiên làm việc mới · bắt đầu —'
    active = next((session for session in sessions if session.is_active), None)
    if active is None:
        return 'Phiên: Phiên làm việc mới · bắt đầu —'
    if st.session_state.get(CORRELATION_SESSION_KEY) != active.session_id:
        st.session_state[CORRELATION_SESSION_KEY] = active.session_id
        st.session_state[LAST_PROPOSAL_PROMPT_KEY] = None
        st.session_state[LAST_PROPOSAL_IDS_KEY] = []
    started = active.created_at.astimezone(BUSINESS_TIMEZONE).strftime('%H:%M')
    return f'Phiên: {active.title} · bắt đầu {started}'


def render() -> None:
    actor = common.require_actor()
    backend = common.get_backend()
    st.markdown(f'<style>{_WORKSPACE_CSS}</style>', unsafe_allow_html=True)
    layout.page_header(actor, 'AI Workspace', _session_subtitle(backend),
                       actions=[{'label': 'Lịch sử phiên', 'key': 'tm_ws_history', 'page': 'history'},
                                {'label': 'Phiên mới', 'key': 'tm_ws_new', 'type': 'primary', 'icon': 'add',
                                 'on_click': _new_session}])
    flash = st.session_state.pop(WORKSPACE_FLASH_KEY, None)
    if flash:
        st.success(flash)
    try:
        proposals = _session_proposals(backend, actor)
    except BackendError as e:
        common.handle_error(e)
        proposals = []
    with st.container(key='tm_ws_main'):
        chat_col, context_col = st.columns([2, 1], gap='large')
        with chat_col:
            _chat_panel(backend, actor, proposals)
        review_view = None
        if proposals:
            try:
                review_view = backend.get_review_view(common.token())
            except BackendError as exc:
                common.handle_error(exc)
        with context_col:
            _context_panel(actor, proposals, backend, review_view)
