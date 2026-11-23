"""AI Workspace — MỘT ô chat thống nhất với Agent.

Người dùng không chọn chức năng: Agent LangGraph (runtime thật) tự nhận diện theo nội dung — tạo một việc (F05),
mục tiêu cần phân rã (F01 Goal-to-Work), biên bản họp (F02, lô nhiều đề xuất), câu hỏi dữ liệu (READ/F03). Bản demo
mock chỉ xử lý F05 và câu hỏi chỉ đọc.
Agent chỉ đọc (READ + F03) và lập ProposedAction; F07 kiểm tra; đề xuất hợp lệ chuyển sang Phê duyệt (F06).
Workspace không bao giờ ghi Plane. Câu hỏi lại (trùng tên, thiếu tiêu đề, trùng Work Item...) hiển thị kèm nút chọn;
khi đang có câu hỏi chờ, tin nhắn gửi đi là CÂU TRẢ LỜI (ô nhập ghi rõ) — muốn yêu cầu mới thì bấm "Hủy câu hỏi".
Tin nhắn dài (biên bản họp) không bị cắt: vượt giới hạn kỹ thuật thì backend từ chối rõ ràng.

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
AGENT_EXAMPLES = [
    'Mục tiêu: hệ thống có giám sát lỗi production trước khi demo',
    'Biên bản họp 23/11\n1. Chốt: An hoàn thiện Dashboard trước 28/11.\n2. Đã thống nhất: viết tài liệu staging.',
]
PROMPT_NEW = 'Nhập yêu cầu, mục tiêu hoặc dán biên bản họp — Agent tự nhận diện'
PROMPT_REPLY = 'Trả lời câu hỏi của Agent (muốn gửi yêu cầu mới: bấm “Hủy câu hỏi”)'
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


def _capability_note() -> None:
    """Thông tin (không phải lựa chọn): người dùng không phải chọn chức năng trước khi gửi."""
    if common.backend_mode() == 'agent':
        ui.html(ui.note('<b>Một ô chat cho mọi yêu cầu.</b> Agent tự nhận diện: tạo một việc, mục tiêu cần phân rã '
                        '(Goal-to-Work), biên bản họp (Meeting-to-Work — nhiều đề xuất trong một lô) hoặc câu hỏi về dữ '
                        'liệu dự án. Mọi đề xuất qua F07 và phê duyệt từng action trước khi ghi.', 'info', 'info'))
        return
    ui.html(ui.note('<b>Bản demo (Agent mock theo luật).</b> Chỉ xử lý tạo một việc và câu hỏi chỉ đọc; Goal-to-Work '
                    'và biên bản họp mới cần Agent thật (LangGraph). Sandbox có sẵn một lô F02 mẫu ở trang Phê duyệt.',
                    'info', 'info'))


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
        # Agent runtime thật: thẻ tóm tắt lấy từ draft_actions của các thread của PHIÊN (mới nhất trước), không đọc
        # Plane (thẻ chỉ cần tiêu đề/thao tác/trạng thái). Chế độ demo: lọc trace của result view như trước.
        session_views = getattr(backend, 'session_proposal_views', None)
        if callable(session_views):
            found = session_views(common.token())
            total = len(found)
        else:
            res = backend.get_result_view(common.token())
            session_ids = getattr(backend, 'session_proposal_ids', None)
            ids = session_ids(common.token()) if callable(session_ids) else chat_proposal_ids(res, actor)
            found = [av for av in (res.find(aid) for aid in ids[:CHAT_PROPOSALS_SHOWN]) if av is not None]
            total = len(ids)
    except BackendError as e:
        common.handle_error(e)
        return
    if not total:
        return
    ui.html(f'<div class="tm-section-label">Đề xuất từ hội thoại ({total})</div>')
    for av in found[:CHAT_PROPOSALS_SHOWN]:
        _summary_card(av)
    if total > CHAT_PROPOSALS_SHOWN:
        st.caption(f'Hiển thị {CHAT_PROPOSALS_SHOWN}/{total} đề xuất mới nhất — xem tất cả ở trang Phê duyệt.')


def _chat_panel(backend, actor) -> None:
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
        pending = _render_clarification(backend)
        _chat_proposals(backend, actor)
        with st.expander('Câu mẫu để demo', icon=':material/lightbulb:'):
            for ex in [*EXAMPLES, *(AGENT_EXAMPLES if common.backend_mode() == 'agent' else [])]:
                st.code(ex, language=None)
        # MỘT ô nhập duy nhất; không có mode/tab quyết định nghiệp vụ — Agent tự nhận diện. Mọi tin nhắn đi qua
        # backend.send_chat (đang có câu hỏi chờ → tiếp tục đúng thread đó; không → yêu cầu mới, thread mới).
        prompt = st.chat_input(PROMPT_REPLY if pending is not None else PROMPT_NEW, key='tm_ws_chat_input')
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
    _capability_note()
    with st.container(key='tm_ws_main'):
        _chat_panel(backend, actor)
