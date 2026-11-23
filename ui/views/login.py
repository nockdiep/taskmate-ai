"""Trang chọn actor/project — ĐĂNG NHẬP GIẢ LẬP cho demo."""
from __future__ import annotations

import streamlit as st

from ui.demo_backend import BackendError
from ui.views import common, layout
from ui.views import ui_kit as ui


def render() -> None:
    _, mid, _ = st.columns([1, 2.2, 1])
    with mid:
        layout.page_header(None, 'TaskMate AI — Demo sandbox',
                           'Chọn actor và dự án để bắt đầu phiên sandbox (dữ liệu mô phỏng).')
        st.warning('**Mô phỏng đăng nhập cho demo.** Chọn actor và project để tạo phiên phía server. '
                   'Đây KHÔNG phải xác thực hay RBAC production: không mật khẩu, không IdP, dữ liệu mock.')
        flash = st.session_state.pop(common.FLASH_KEY, None)
        if flash:
            st.info(flash)

        backend = common.get_backend()
        try:
            options = backend.list_login_options()
        except BackendError as e:
            common.handle_error(e)
            return
        if not options:
            st.error('Mock không có project nào.')
            return

        with ui.card('login'):
            ui.html(ui.card_head('Vào sandbox', 'user'))
            by_project = {o.project.project_id: o for o in options}
            project_id = st.selectbox('Project', list(by_project),
                                      format_func=lambda pid: f'{by_project[pid].project.name}  ({pid})')
            opt = by_project[project_id]
            if not opt.actors:
                st.info('Project này chưa có actor demo.')
                return
            by_actor = {a[0]: a for a in opt.actors}
            actor_id = st.selectbox('Đăng nhập với vai trò', list(by_actor),
                                    format_func=lambda aid: f'{by_actor[aid][1]} — {by_actor[aid][2].value}  ({aid})')

            if st.button('Vào sandbox', type='primary', width='stretch'):
                try:
                    # Điểm duy nhất UI gửi actor_id: để CHỌN danh tính demo. Backend kiểm tra membership,
                    # tự xây ActorContext và chỉ trả lại token opaque.
                    new_token = backend.login_sandbox(actor_id, project_id)
                    common.clear_ui_session()  # không mang state UI của phiên trước sang actor/project mới
                    st.session_state[common.TOKEN_KEY] = new_token
                    st.rerun()
                except BackendError as e:
                    common.handle_error(e)

        with st.expander('Danh tính hoạt động thế nào trong demo?', icon=':material/help:'):
            st.markdown(
                '1. Bạn chọn actor + project → backend kiểm tra actor có membership trong project (mock Plane members).\n'
                '2. Backend tạo phiên phía server và trả một **session token ngẫu nhiên**; UI chỉ giữ token này.\n'
                '3. Mọi lệnh sau đó (đọc review, gửi quyết định) chỉ gửi token; backend tự tra actor/project/vai trò.\n'
                '4. Body quyết định (`ReviewDecisionInput`) **không có** `actor_id`; gửi kèm sẽ bị từ chối '
                '(`extra=forbid`).\n'
                '5. Production: thay bước 1 bằng xác thực thật; F07/F06 kiểm tra quyền TaskMate ∩ Plane thật.')
