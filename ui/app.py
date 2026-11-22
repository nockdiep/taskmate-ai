"""TaskMate AI — Streamlit UI demo (Nhánh 4): Dashboard / AI Workspace / Phê duyệt / Work Items / Trace & Audit /
Cài đặt demo, nối service MOCK.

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

from ui.views import (  # noqa: E402
    chat,
    common,
    dashboard,
    layout,
    login,
    proposal,
    review,
    settings,
    theme,
    trace,
    work_items,
)

st.set_page_config(page_title='TaskMate AI', page_icon='✨', layout='wide', initial_sidebar_state='auto')
theme.inject_css()

_RENDER = {
    'dashboard': dashboard.render, 'chat': chat.render, 'review': review.render,
    'work_items': work_items.render, 'trace': trace.render, 'settings': settings.render,
}

actor = common.current_actor()
if actor is None:
    common.set_pages({})
    layout.render_login_sidebar()
    nav = st.navigation([st.Page(login.render, title='Đăng nhập sandbox', icon=':material/login:', url_path='login')],
                        position='hidden')
else:
    pages = {key: st.Page(_RENDER[key], title=title, icon=f':material/{icon}:', url_path=key,
                          default=(key == 'dashboard'))
             for key, title, icon in layout.NAV}
    # Trang chi tiết đề xuất: có trong navigation (điều hướng thật, giữ session) nhưng không hiện trên menu.
    pages['proposal'] = st.Page(proposal.render, title='Chi tiết đề xuất', icon=':material/description:',
                                url_path='proposal')
    common.set_pages(pages)  # registry theo phiên (st.session_state), không dùng biến module chung
    nav = st.navigation(list(pages.values()), position='hidden')
    current = next((k for k, p in pages.items() if p.title == nav.title), None)
    layout.render_sidebar(actor, current)

nav.run()
