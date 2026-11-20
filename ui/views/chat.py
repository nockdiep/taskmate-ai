"""Trang Chat — gửi yêu cầu cho Agent F05 (MOCK, theo luật, không gọi LLM).

Agent chỉ đọc (READ + F03) và lập đề xuất; F07 kiểm tra; đề xuất hợp lệ chuyển sang Review. Chat không bao giờ
ghi Plane. Câu hỏi lại (trùng tên, thiếu tiêu đề, trùng Work Item...) hiển thị kèm nút lựa chọn.
"""
from __future__ import annotations

import streamlit as st

from ui.demo_backend import BackendError
from ui.views import common

_ROLE = {'USER': 'user', 'ASSISTANT': 'assistant'}
EXAMPLES = [
    'Tạo task viết API xuất báo cáo eval, ưu tiên thấp',
    'Tạo task kiểm thử màn hình Result, giao cho tôi',
    'Giao cho Minh làm test API đăng nhập',
    'Tạo task chuẩn bị slide demo, giao cho Chi, ưu tiên cao, hạn 28/11',
    'Tạo task kiểm thử tích hợp F07 vào Sprint 2',
    'Tình hình?',
]


def _render_clarification(backend) -> None:
    try:
        pending = backend.get_pending_clarification(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    if pending is None:
        return
    with st.container(border=True):
        st.markdown(f'**❓ Agent cần bạn trả lời:** {common.md_inline(pending.question)}')
        if pending.options:
            cols = st.columns(min(len(pending.options), 4))
            for i, (value, label) in enumerate(pending.options):
                if cols[i % len(cols)].button(label, key=f'tm_clarify_{pending.kind}_{i}'):
                    _answer(backend, value)
        else:
            st.caption('Gõ câu trả lời vào ô chat bên dưới.')
        if pending.kind != 'DUPLICATE' and st.button('Hủy yêu cầu', key=f'tm_clarify_{pending.kind}_cancel'):
            _answer(backend, 'cancel')


def _answer(backend, value: str) -> None:
    try:
        backend.answer_clarification(common.token(), value)
    except BackendError as e:
        common.handle_error(e)
        return
    st.rerun()


def render() -> None:
    actor = common.current_actor()
    if actor is None:
        st.rerun()
    backend = common.get_backend()

    st.title('💬 Chat')
    common.demo_banner()
    st.caption(f'Đang làm việc trong project **{common.md_inline(actor.project_name)}** với tư cách '
               f'**{common.md_inline(actor.display_name)}**. Agent F05 (mock) chỉ đọc dữ liệu và lập đề xuất; '
               'mọi thay đổi phải qua Review.')

    try:
        messages = backend.get_chat(common.token())
    except BackendError as e:
        common.handle_error(e)
        return

    for m in messages:
        with st.chat_message(_ROLE.get(m['role'], 'assistant')):
            st.markdown(common.md(m['content']))  # nội dung người dùng / Agent: không render Markdown

    _render_clarification(backend)

    with st.expander('💡 Câu mẫu để demo'):
        for ex in EXAMPLES:
            st.code(ex, language=None)

    if 'review' in common.pages():
        st.page_link(common.pages()['review'], label='Mở trang Review →', icon='📝')

    prompt = st.chat_input('Nhập yêu cầu (ví dụ: "Tạo task …, giao cho …, ưu tiên …, hạn dd/mm")')
    if prompt:
        try:
            backend.send_chat(common.token(), prompt)
        except BackendError as e:
            common.handle_error(e)
            return
        st.rerun()
