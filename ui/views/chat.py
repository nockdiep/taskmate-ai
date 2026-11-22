"""AI Workspace — làm việc với Agent (MOCK, theo luật, không gọi LLM).

Agent chỉ đọc (READ + F03) và lập ProposedAction; F07 kiểm tra; đề xuất hợp lệ chuyển sang Phê duyệt (F06).
Workspace không bao giờ ghi Plane. Câu hỏi lại (trùng tên, thiếu tiêu đề, trùng Work Item...) hiển thị kèm nút chọn.

Sau khi Agent lập đề xuất, khu vực chat chỉ hiện một Proposal Summary Card (tên, loại thao tác, trạng thái, nút
“Xem đề xuất”). Nút điều hướng THẬT sang trang chi tiết đề xuất (views/proposal.py) với `?action=<action_id>`.
Card dựng từ dữ liệu có cấu trúc (ActionView + trace `f06.review`), KHÔNG parse chuỗi phản hồi của Agent.
"""
from __future__ import annotations

import streamlit as st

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
MODE_KEY = 'tm_ws_mode'
MODES = {
    'F05': 'F05 · Chat-to-Work',
    'F01': 'F01 · Goal-to-Work',
    'F02': 'F02 · Meeting-to-Work',
}
CHAT_PROPOSALS_SHOWN = 3          # số Proposal Summary Card trong khu vực chat (còn lại xem ở Phê duyệt)
LONG_REPLY = 240                  # phản hồi Agent dài hơn → hiện đoạn đầu, nguyên văn trong expander
VIEW_LABEL = 'Xem đề xuất'


def chat_proposal_ids(res, actor) -> list[str]:
    """action_id của các đề xuất mà actor hiện tại đã tạo qua hội thoại F05 (mới nhất trước).

    Lấy từ dữ liệu CÓ CẤU TRÚC: sự kiện trace `f06.review` lúc phát hành review (payload.source == 'F05',
    actor_ref == actor). KHÔNG đọc/parse chuỗi phản hồi của Agent. Giới hạn: phạm vi theo actor (không theo
    phiên) — backend chưa trả thread_id của phiên; cùng actor mở hai tab sẽ thấy đề xuất của nhau."""
    seen: list[str] = []
    for e in reversed(res.trace_events):
        if (e.event_type.value == 'f06.review' and not e.payload.get('decision')
                and e.payload.get('source') == 'F05' and e.actor_ref == actor.actor_id
                and e.action_id and e.action_id not in seen):
            seen.append(e.action_id)
    return seen


def _render_clarification(backend) -> None:
    try:
        pending = backend.get_pending_clarification(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    if pending is None:
        return
    ui.html(ui.note(f'<b>Agent cần bạn trả lời:</b> {ui.esc(pending.question)}', 'warn', 'bot'))
    if pending.options:
        cols = st.columns(min(len(pending.options), 4))
        for i, (value, label) in enumerate(pending.options):
            if cols[i % len(cols)].button(label, key=f'tm_clarify_{pending.kind}_{i}'):
                _answer(backend, value)
    else:
        st.caption('Gõ câu trả lời vào ô nhập bên dưới.')
    if pending.kind != 'DUPLICATE' and st.button('Hủy yêu cầu', key=f'tm_clarify_{pending.kind}_cancel'):
        _answer(backend, 'cancel')


def _answer(backend, value: str) -> None:
    try:
        backend.answer_clarification(common.token(), value)
    except BackendError as e:
        common.handle_error(e)
        return
    st.rerun()


def _mode_note(mode: str) -> None:
    if common.backend_mode() == 'agent':
        if mode == 'F01':
            ui.html(ui.note('<b>F01 Goal-to-Work: BLOCKED.</b> Agent runtime chưa có logic F01 (KEEP/PARTIAL/CREATE/'
                            'CLARIFY) — không giả lập kết quả.', 'warn', 'alert'))
        elif mode == 'F02':
            ui.html(ui.note('<b>F02 Meeting-to-Work (Agent thật).</b> Dán biên bản họp; Agent chỉ đề xuất mục ACTION/'
                            'DECISION đã chốt, kèm span/hash bằng chứng. Mọi đề xuất qua F07 và phê duyệt từng action.',
                            'info', 'info'))
        return
    if mode == 'F01':
        ui.html(ui.note('<b>F01 Goal-to-Work chưa có trong bản demo.</b> Agent mock hiện chỉ xử lý F05 '
                        '(Chat-to-Work) và câu hỏi chỉ đọc. F01 (KEEP/PARTIAL/CREATE/CLARIFY) chờ Agent thật '
                        '(LangGraph) — không giả lập kết quả.', 'warn', 'alert'))
    elif mode == 'F02':
        ui.html(ui.note('<b>F02 Meeting-to-Work chưa nhận biên bản mới trong bản demo.</b> Sandbox có sẵn một lô '
                        'F02 mẫu (biên bản họp, có span/hash bằng chứng) đang chờ duyệt ở trang Phê duyệt. Trích '
                        'biên bản mới chờ Agent thật.', 'info', 'info'))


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
    """Proposal Summary Card: tên công việc, loại thao tác, trạng thái dễ hiểu, nút “Xem đề xuất”."""
    a = av.action
    op = a.operation.value
    with ui.card(f'ws_sum_{a.action_id}'):
        text, btn = st.columns([4, 1.25], vertical_alignment='center')
        with text:
            ui.html(f'<div class="tm-sum"><span class="tm-sum__icon">{ui.icon("sparkles", size=18)}</span>'
                    f'<div class="tm-sum__body"><div class="tm-sum__title">{ui.esc(common.action_title(av))}</div>'
                    f'<div class="tm-proposal__meta">{ui.badge(common.OP_LABEL.get(op, op), "blue", title=op)}'
                    f'{common.status_label_badge(a.status)}</div></div></div>')
        with btn:
            if st.button(VIEW_LABEL, key=f'tm_ws_view_{a.action_id}', type='primary', width='stretch',
                         icon=':material/arrow_forward:', icon_position='right'):
                common.open_proposal(a.action_id)


def _chat_proposals(backend, actor) -> None:
    """Đề xuất do hội thoại của actor tạo ra — chỉ hiện Summary Card trong khu vực chat."""
    try:
        res = backend.get_result_view(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    # Agent runtime thật: backend trả action_id từ draft_actions của các thread của phiên (payload trace f06.review
    # của Agent không mang 'source'). Chế độ demo: lọc trace như trước.
    session_ids = getattr(backend, 'session_proposal_ids', None)
    ids = session_ids(common.token()) if callable(session_ids) else chat_proposal_ids(res, actor)
    if not ids:
        return
    ui.html(f'<div class="tm-section-label">Đề xuất từ hội thoại ({len(ids)})</div>')
    for aid in ids[:CHAT_PROPOSALS_SHOWN]:
        av = res.find(aid)
        if av is not None:
            _summary_card(av)
    if len(ids) > CHAT_PROPOSALS_SHOWN:
        st.caption(f'Hiển thị {CHAT_PROPOSALS_SHOWN}/{len(ids)} đề xuất mới nhất — xem tất cả ở trang Phê duyệt.')


MEETING_KEY = 'tm_ws_meeting_text'


def _meeting_form(backend) -> None:
    """F02 (chỉ backend có submit_meeting — Agent runtime): gửi nguyên văn biên bản; backend cấp source_ref."""
    text = st.text_area('Biên bản họp (F02)', key=MEETING_KEY, height=180,
                        placeholder='Dán biên bản họp. Chỉ mục đã CHỐT (ACTION/DECISION) mới thành đề xuất.')
    # Không disable theo nội dung: text_area chỉ commit khi blur → nút disable sẽ nuốt lần bấm đầu. Trống → backend
    # trả VALIDATION_FAILED và UI hiển thị lỗi.
    if st.button('Gửi biên bản cho Agent', key='tm_ws_meeting_send', type='primary', icon=':material/upload:'):
        try:
            with st.spinner('Agent đang xử lý biên bản…'):
                backend.submit_meeting(common.token(), text)
        except BackendError as e:
            common.handle_error(e)
            return
        st.session_state.pop(MEETING_KEY, None)
        st.rerun()


def _chat_panel(backend, mode: str, actor) -> None:
    try:
        messages = backend.get_chat(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    with ui.card('ws_chat'):
        ui.html(ui.card_head('Trò chuyện với Agent', 'bot',
                             sub='Agent đọc dữ liệu dự án và lập đề xuất — mọi thay đổi chỉ thực hiện sau khi được '
                                 'phê duyệt.'))
        with st.container(height=460, border=False):
            if not messages:
                ui.html(ui.empty('Chưa có tin nhắn', 'Thử một câu mẫu bên dưới, ví dụ “Tạo task …, ưu tiên cao”.'))
            for m in messages:
                _render_message(m)
        _render_clarification(backend)
        _chat_proposals(backend, actor)
        with st.expander('Câu mẫu để demo', icon=':material/lightbulb:'):
            for ex in EXAMPLES:
                st.code(ex, language=None)
        if mode == 'F02' and callable(getattr(backend, 'submit_meeting', None)):
            _meeting_form(backend)
        prompt = st.chat_input('Nhập yêu cầu (ví dụ: "Tạo task …, giao cho …, ưu tiên …, hạn dd/mm")',
                               disabled=(mode != 'F05'))
    if prompt:
        # The transcript was read at the start of this Streamlit run. Show the
        # accepted prompt before the synchronous Agent/LLM call; the following
        # rerun replaces it with the persisted transcript rather than duplicating it.
        _render_message({'role': 'USER', 'content': prompt})
        try:
            with st.spinner('Agent đang xử lý…'):
                backend.send_chat(common.token(), prompt)
        except BackendError as e:
            common.handle_error(e)
            return
        st.rerun()


def render() -> None:
    actor = common.require_actor()
    backend = common.get_backend()
    layout.page_header(actor, 'AI Workspace',
                       'Trò chuyện với Agent để lập đề xuất Work Item. Mọi thay đổi chỉ được thực hiện sau khi phê duyệt.')
    mode = st.segmented_control('Chế độ Agent', list(MODES), format_func=lambda k: MODES[k], default='F05',
                                key=MODE_KEY, label_visibility='collapsed') or 'F05'
    _mode_note(mode)
    with st.container(key='tm_ws_main'):
        _chat_panel(backend, mode, actor)
