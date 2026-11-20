"""Trang Chat — agent giả (mock), chưa nối LangGraph/LLM."""
from __future__ import annotations

import streamlit as st

from ui.demo_backend import BackendError
from ui.views import common

_ROLE = {'USER': 'user', 'ASSISTANT': 'assistant'}


def render() -> None:
    actor = common.current_actor()
    if actor is None:
        st.rerun()
    backend = common.get_backend()

    st.title('💬 Chat')
    common.demo_banner()
    st.caption(f'Đang làm việc trong project **{common.md_inline(actor.project_name)}** với tư cách '
               f'**{common.md_inline(actor.display_name)}**. '
               'Agent ở đây là mock: không gọi LLM, không tạo đề xuất mới, không ghi Plane.')

    try:
        messages = backend.get_chat(common.token())
    except BackendError as e:
        common.handle_error(e)
        return

    for m in messages:
        with st.chat_message(_ROLE.get(m['role'], 'assistant')):
            st.markdown(common.md(m['content']))  # nội dung người dùng / LLM: không render Markdown

    if 'review' in common.pages():
        st.page_link(common.pages()['review'], label='Mở trang Review →', icon='📝')

    prompt = st.chat_input('Nhập yêu cầu (ví dụ: "Tình hình đề xuất thế nào?")')
    if prompt:
        try:
            backend.send_chat(common.token(), prompt)
        except BackendError as e:
            common.handle_error(e)
            return
        st.rerun()
