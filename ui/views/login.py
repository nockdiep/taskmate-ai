"""Trang chọn actor/project — ĐĂNG NHẬP GIẢ LẬP cho demo."""
from __future__ import annotations

import streamlit as st

from ui.demo_backend import BackendError
from ui.views import common, layout
from ui.views import ui_kit as ui


def render() -> None:
    _, mid, _ = st.columns([1, 2.2, 1])
    with mid:
        layout.page_header(None, 'TaskMate AI — Demo sandbox', icon_name='user')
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

        _identity_help()


def render_member() -> None:
    """Workspace mode (bản redesign): chỉ chọn thành viên (Full name) rồi vào thẳng Dashboard 'Tất cả dự án'.
    Thông điệp phản ánh ĐÚNG nguồn danh tính: Plane (PlaneRoleDirectory) hoặc danh bạ phiên (ActorDirectory)."""
    backend = common.get_backend()
    _, mid, _ = st.columns([1, 2.2, 1])
    with mid:
        layout.page_header(None, 'TaskMate AI', icon_name='user')
        try:
            cache_key = "_workspace_login_members"
            if st.button("L\u00e0m m\u1edbi danh s\u00e1ch th\u00e0nh vi\u00ean"):
                st.session_state.pop(cache_key, None)
            view = st.session_state.get(cache_key)
            if view is None:
                view = backend.list_login_members()
                if view.members and view.names_verified:
                    st.session_state[cache_key] = view
        except BackendError as e:
            common.handle_error(e)
            return
        plane = view.source == 'plane'
        st.warning('**Đăng nhập sandbox, không phải xác thực production** (không mật khẩu, không IdP). '
                   + ('Danh sách thành viên và quyền theo từng dự án đọc trực tiếp từ Plane.' if plane else
                      'Danh sách thành viên lấy từ danh bạ phiên đã cấu hình.'))
        flash = st.session_state.pop(common.FLASH_KEY, None)
        if flash:
            st.info(flash)
        if not view.members:
            if plane:
                st.error('Không đọc được danh sách dự án / thành viên từ Plane, nên chưa có thành viên nào để đăng '
                         'nhập. Kiểm tra token READ của Plane (PLANE_API_TOKEN) và kết nối mạng rồi tải lại trang. '
                         'Không cần khai báo danh bạ thủ công.'
                         + (f' Chi tiết: {common.md_inline(view.error)}' if view.error else ''))
            else:
                st.error('Danh bạ phiên chưa có thành viên nào (hoặc không đọc được danh bạ).'
                         + (f' Chi tiết: {common.md_inline(view.error)}' if view.error else ''))
            return
        with ui.card('login'):
            ui.html(ui.card_head('Vào TaskMate', 'user'))
            by_id = {m.member_id: m for m in view.members}
            member_id = st.selectbox('Thành viên', list(by_id), format_func=lambda mid_: by_id[mid_].full_name)
            if not view.names_verified:
                st.caption('Một số dự án chưa đọc đủ dữ liệu thành viên trên Plane — danh sách có thể chưa đầy đủ.'
                           if plane else 'Một số tên chưa đọc được từ Plane — đang hiển thị tên trong danh bạ phiên.')
            if st.button('\u0110\u0103ng nh\u1eadp', type='primary', width='stretch'):
                try:
                    new_token = backend.login_member(member_id)
                    st.session_state.pop("_workspace_login_members", None)
                    common.clear_member_session()
                    st.session_state[common.MEMBER_TOKEN_KEY] = new_token
                    st.rerun()
                except BackendError as e:
                    common.handle_error(e)
        _identity_help(workspace=True)


def _identity_help(workspace: bool = False) -> None:
    first = ('1. Bạn chọn thành viên; khi chọn một dự án, backend kiểm tra quyền của bạn trong dự án đó (vai trò '
             'dự án trên Plane, đọc đầy đủ) rồi mới mở dự án.\n' if workspace else
             '1. Bạn chọn actor + project → backend kiểm tra actor có membership trong project (mock Plane members).\n')
    with st.expander('Danh tính hoạt động thế nào trong demo?', icon=':material/help:'):
        st.markdown(
            first +
            '2. Backend tạo phiên phía server và trả một **session token ngẫu nhiên**; UI chỉ giữ token này.\n'
            '3. Mọi lệnh sau đó (đọc review, gửi quyết định) chỉ gửi token; backend tự tra actor/project/vai trò.\n'
            '4. Body quyết định (`ReviewDecisionInput`) **không có** `actor_id`; gửi kèm sẽ bị từ chối '
            '(`extra=forbid`).\n'
            '5. Production: thay bước 1 bằng xác thực thật; F07/F06 kiểm tra quyền TaskMate ∩ Plane thật.')
