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

import streamlit as st

from shared.models import (
    ActionStatus,
    CreateWorkItemPayload,
    Operation,
    Priority,
    ReviewDecision,
    ReviewDecisionInput,
    ReviewDecisionItem,
)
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
_NO_VALUE = '__none__'
_PRIORITY_LABEL = {'urgent': 'Khẩn cấp', 'high': 'Cao', 'medium': 'Trung bình', 'low': 'Thấp', 'none': 'Chưa đặt'}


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
    try:
        with st.spinner('Agent đang xử lý…'):
            backend.send_chat(common.token(), prompt)
    except BackendError as e:
        common.handle_error(e)
        return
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
    with ui.card('ws_chat'):
        with st.container(height=470, border=False):
            if not messages:
                ui.html(ui.empty('Bắt đầu cuộc trò chuyện', f'{_capability_note()} Thử một gợi ý bên dưới.'))
            for m in messages:
                _render_message(m)
        pending = _render_clarification(backend)
        _chat_proposals(proposals)
        if pending is None:
            _chips(backend)
        # MỘT ô nhập duy nhất; không có mode/tab quyết định nghiệp vụ — Agent tự nhận diện. Mọi tin nhắn đi qua
        # backend.send_chat (đang có câu hỏi chờ → tiếp tục đúng thread đó; không → yêu cầu mới, thread mới).
        prompt = st.chat_input(PROMPT_REPLY if pending is not None else PROMPT_NEW, key='tm_ws_chat_input')
    if prompt:
        _send(backend, prompt)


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
    create = getattr(common.get_backend(), 'create_workspace_session', None)
    if callable(create):
        try:
            create(common.token())
        except BackendError:
            pass


def render() -> None:
    actor = common.require_actor()
    backend = common.get_backend()
    layout.page_header(actor, 'AI Workspace',
                       'Trò chuyện với Agent để lập đề xuất Work Item. Mọi thay đổi chỉ thực hiện sau khi phê duyệt.',
                       actions=[{'label': 'Lịch sử phiên', 'key': 'tm_ws_history', 'page': 'history'},
                                {'label': 'Phiên mới', 'key': 'tm_ws_new', 'type': 'primary', 'icon': 'add',
                                 'on_click': _new_session}])
    flash = st.session_state.pop(WORKSPACE_FLASH_KEY, None)
    if flash:
        st.success(flash)
    _banner(backend, actor)
    try:
        # Chỉ đề xuất còn CHỜ DUYỆT ở lại Workspace. Đã duyệt / từ chối → rời Workspace (bản nháp và thẻ đề xuất biến
        # mất, khung chat trở lại toàn bề rộng) và được tra cứu ở trang Lịch sử.
        proposals = [p for p in _session_proposals(backend, actor) if p.action.status == ActionStatus.PENDING_REVIEW]
    except BackendError as e:
        common.handle_error(e)
        proposals = []
    with st.container(key='tm_ws_main'):
        if proposals:
            with st.container(key='tm_stack_ws'):
                chat_col, draft_col = st.columns([1.35, 1], gap='medium')
                with chat_col:
                    _chat_panel(backend, actor, proposals)
                with draft_col:
                    _draft_panel(backend, actor, proposals)
        else:
            _chat_panel(backend, actor, proposals)
