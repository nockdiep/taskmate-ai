"""TaskMate AI — Streamlit UI demo (Nhánh 4): Chat / Review / Result / Trace Viewer nối service MOCK.

Chạy từ thư mục gốc repo:
    streamlit run ui/app.py

Mô phỏng cho demo: phiên đăng nhập giả lập + Agent/F03/F07/Executor/Plane MOCK (ui/services).
KHÔNG phải xác thực/RBAC production, không ghi Plane thật.
"""
from __future__ import annotations

import sys
from pathlib import Path

# `streamlit run ui/app.py` chỉ thêm thư mục ui/ vào sys.path; thêm gốc repo để import shared/ và ui/.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st  # noqa: E402

from ui.views import chat, common, login, result, review, trace  # noqa: E402

st.set_page_config(page_title='TaskMate AI — Demo', page_icon='✅', layout='wide')

actor = common.current_actor()
if actor is None:
    common.set_pages({})
    nav = st.navigation([st.Page(login.render, title='Chọn actor (sandbox)', icon='🔑', url_path='login')])
else:
    pages = {
        'chat': st.Page(chat.render, title='Chat', icon='💬', url_path='chat', default=True),
        'review': st.Page(review.render, title='Review', icon='📝', url_path='review'),
        'result': st.Page(result.render, title='Result', icon='📊', url_path='result'),
        'trace': st.Page(trace.render, title='Trace Viewer', icon='🔎', url_path='trace'),
    }
    common.set_pages(pages)  # registry theo phiên (st.session_state), không dùng biến module chung
    common.render_sidebar(actor)
    nav = st.navigation({'TaskMate': list(pages.values())})

nav.run()
