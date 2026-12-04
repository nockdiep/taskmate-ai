"""Thành phần dùng chung cho các trang Streamlit.

UI chỉ giữ `session_token` (opaque) trong st.session_state. Không lưu/gửi actor_id: mọi danh tính
do backend tra từ token.
"""
from __future__ import annotations

import os
import re
from datetime import date, datetime, timezone

import streamlit as st

from shared.models import BUSINESS_TIMEZONE, ActionStatus, ErrorCode, Execution
from ui.demo_backend import ActionView, ActorContext, BackendError, DemoBackend, RecommendationView
from ui.views import ui_kit as ui

TOKEN_KEY = 'tm_session_token'
INCOMPLETE_LABEL = 'Dữ liệu chưa đầy đủ'   # cảnh báo ngắn, dùng chung khi đọc chưa đủ dữ liệu
# Khóa widget bộ lọc Work Items (giữ đúng key baseline 'tm_wi_*'; dùng chung với trang Work Items redesign).
WORK_ITEM_SEARCH_KEY = 'tm_wi_q'
WORK_ITEM_STATE_KEY = 'tm_wi_state'
WORK_ITEM_ASSIGNEE_KEY = 'tm_wi_assignee'
WORK_ITEM_CYCLE_KEY = 'tm_wi_cycle'
WORK_ITEM_PRIORITY_KEY = 'tm_wi_prio'
UPCOMING_DUE_FILTER_KEY = 'tm_wi_due_filter'
UI_STATE_PREFIX = 'tm_'          # mọi state UI gắn với một phiên đăng nhập đều có tiền tố này
FLASH_KEY = 'tm_flash'           # thông báo một lần cho trang đăng nhập (đặt SAU khi dọn phiên)
# Registry st.Page để dùng với st.page_link. Lưu trong st.session_state (theo từng phiên trình duyệt),
# KHÔNG dùng biến module: module được import một lần cho cả process nên dict toàn cục bị mọi phiên
# Streamlit (mỗi phiên một thread) ghi đè/clear lẫn nhau.
PAGES_KEY = '_tm_pages'


def set_pages(pages: dict[str, object]) -> None:
    st.session_state[PAGES_KEY] = dict(pages)


def pages() -> dict[str, object]:
    return st.session_state.get(PAGES_KEY) or {}


# Ký tự có nghĩa trong Markdown của Streamlit (CommonMark + GFM + directive màu `:red[..]` + LaTeX `$`).
_MD_SPECIAL = re.compile(r'([\\`*_{}\[\]()#+\-=.!|<>~:$])')


def md(text: object) -> str:
    """Escape nội dung KHÔNG tin cậy trước khi đưa vào st.markdown/st.caption.

    Payload/evidence/chat đến từ LLM (Agent F05), biên bản họp (F02) hoặc tên từ Plane: không được để chúng
    tạo ảnh tải từ URL ngoài (`![](http://..)`), link giả, tiêu đề hay chữ màu giả trên màn hình duyệt."""
    s = '' if text is None else str(text)
    return _MD_SPECIAL.sub(r'\\\1', s.replace('\r\n', '\n').replace('\r', '\n'))


def md_inline(text: object) -> str:
    """Như md() nhưng gộp xuống dòng thành khoảng trắng — dùng trong tiêu đề, mục danh sách, trích dẫn."""
    return md(' '.join(('' if text is None else str(text)).split()))


def md_code(text: object) -> str:
    """Code span cho ID: backtick trong giá trị không được đóng sớm code span."""
    return '`' + ('' if text is None else str(text)).replace('`', "'").replace('\n', ' ') + '`'


def clear_ui_session() -> None:
    """Xóa MỌI state UI gắn với phiên cũ (token, submission_id, phản hồi chờ hiển thị, xác nhận reset...).

    Gọi mỗi khi token bị bỏ (đăng xuất, token hỏng/hết hạn, AUTH_FAILED) và trước khi đăng nhập phiên mới,
    để không có gì của actor/project trước lọt sang actor/project sau."""
    for k in list(st.session_state.keys()):
        if isinstance(k, str) and k.startswith(UI_STATE_PREFIX):
            del st.session_state[k]


DECISION_LABEL = {'APPROVE': '✅ Duyệt', 'REJECT': '❌ Từ chối', 'EDIT': '✏️ Sửa'}
# §5.5: nhãn hiển thị fit_level (không xuất điểm 0–100).
FIT_LABEL = {'HIGH': 'Phù hợp cao', 'MEDIUM': 'Phù hợp khá', 'LOW': 'Ít phù hợp',
             'INSUFFICIENT_DATA': 'Cần xác minh (thiếu dữ liệu)'}


BACKEND_ENV = 'TASKMATE_UI_BACKEND'


def backend_mode() -> str:
    """'demo' (mặc định: orchestration MOCK trong ui/services) | 'agent' (Agent runtime thật qua ui.agent_backend)."""
    return 'agent' if (os.getenv(BACKEND_ENV) or 'demo').strip().lower() == 'agent' else 'demo'


@st.cache_resource(show_spinner=False)
def get_backend() -> DemoBackend:
    """Một backend cho cả process Streamlit (giống một server dùng chung cho mọi phiên)."""
    if backend_mode() == 'agent':
        from ui.agent_backend import AgentBackend   # chỉ nạp khi bật: không ảnh hưởng chế độ demo
        return AgentBackend.from_env()
    return DemoBackend.from_fixture()


def is_agent_backend() -> bool:
    return getattr(get_backend(), 'mode', 'demo') == 'agent'


def is_live_plane() -> bool:
    return is_agent_backend() and bool(getattr(get_backend(), 'plane_live', False))


def token() -> str | None:
    return st.session_state.get(TOKEN_KEY)


def current_actor() -> ActorContext | None:
    """Hỏi backend actor của token hiện tại; token hỏng/hết hạn thì xóa khỏi phiên UI."""
    t = token()
    if not t:
        return None
    try:
        return get_backend().whoami(t)
    except BackendError:
        clear_ui_session()
        st.session_state[FLASH_KEY] = 'Phiên sandbox không còn hiệu lực (đã đăng xuất hoặc hết hạn). Hãy chọn lại actor.'
        return None


def handle_error(e: BackendError) -> None:
    err = e.error
    if err.code == ErrorCode.AUTH_FAILED:
        # Phiên mất giữa chừng: dọn toàn bộ state của phiên cũ rồi quay về trang đăng nhập. Không vẽ thêm
        # widget ở đây (handle_error có thể bị gọi nhiều lần trong một lần chạy → trùng element ID).
        clear_ui_session()
        st.session_state[FLASH_KEY] = err.safe_message
        st.rerun()
    rule = f' · rule `{err.policy_rule_id}`' if err.policy_rule_id else ''
    st.error(f'**{err.code.value}** — {err.safe_message}{rule}')
    if err.details:
        st.caption(f'Chi tiết: {md_inline(err.details)}')  # details.fields có thể chứa tên field do client gửi


def fmt_dt(dt: datetime | None) -> str:
    """D08: backend lưu UTC; UI hiển thị giờ địa phương."""
    if dt is None:
        return '—'
    return dt.astimezone(BUSINESS_TIMEZONE).strftime('%d/%m/%Y %H:%M') + ' (GMT+7)'


def fmt_date(d: date | None) -> str:
    return d.strftime('%d/%m/%Y') if d else '—'


def fmt_remaining(expires_at: datetime) -> str:
    secs = int((expires_at - datetime.now(timezone.utc)).total_seconds())
    if secs <= 0:
        return 'đã hết hạn'
    h, rem = divmod(secs, 3600)
    return f'còn {h} giờ {rem // 60} phút'


# Nhãn hiển thị thân thiện cho enum trạng thái CÓ SẴN (schema 1.2.0) — không thêm trạng thái mới; giá trị enum gốc
# vẫn có trong tooltip và mục "Chi tiết kỹ thuật".
STATUS_LABEL = {
    'DRAFT': 'Bản nháp', 'VALIDATED': 'Đã kiểm tra', 'PENDING_REVIEW': 'Đang chờ phê duyệt',
    'APPROVED': 'Đã duyệt — chờ thực thi', 'REJECTED': 'Đã từ chối', 'EXPIRED': 'Hết hạn phê duyệt',
    'INVALIDATED': 'Đã vô hiệu — không thực thi', 'EXECUTING': 'Đang thực thi',
    'SUCCESS': 'Đã thực thi', 'PARTIAL_SUCCESS': 'Thực thi một phần',
    'UNKNOWN_RESULT': 'Chưa xác định kết quả — cần đối soát', 'RECONCILING': 'Đang đối soát',
    'RETRY_ALLOWED': 'Được phép thử lại', 'NEEDS_MANUAL_CHECK': 'Cần kiểm tra thủ công',
    'FAILED': 'Thực thi thất bại',
}
OP_LABEL = {'CREATE_WORK_ITEM': 'Tạo Work Item mới', 'UPDATE_WORK_ITEM': 'Cập nhật Work Item',
            'ASSIGN': 'Giao người thực hiện', 'ATTACH_CYCLE': 'Gắn vào Cycle'}
PROPOSAL_PARAM = 'action'                  # query param của trang chi tiết đề xuất
PROPOSAL_STATE_KEY = 'tm_proposal_action'  # dự phòng khi URL không còn query param (xóa khi đăng xuất)


def status_label_badge(status: object) -> str:
    """Badge trạng thái dễ hiểu; tooltip giữ giá trị enum gốc."""
    s = str(getattr(status, 'value', status))
    return ui.badge(STATUS_LABEL.get(s, s), ui.STATUS_TONE.get(s, 'gray'), dot=True, title=s)


# ----------------------------------------------------------------------------- trạng thái nghiệp vụ (chỉ hiển thị)

_APPROVED_LIKE = {ActionStatus.APPROVED, ActionStatus.EXECUTING, ActionStatus.SUCCESS, ActionStatus.PARTIAL_SUCCESS,
                  ActionStatus.UNKNOWN_RESULT, ActionStatus.RECONCILING, ActionStatus.RETRY_ALLOWED,
                  ActionStatus.NEEDS_MANUAL_CHECK, ActionStatus.FAILED, ActionStatus.INVALIDATED}


def group_progress(actions: list[ActionView]) -> dict[str, int]:
    """Tiến độ xét duyệt của một nhóm đề xuất, đếm từ trạng thái THẬT của từng action (không đổi quy tắc duyệt lô)."""
    out = {'total': len(actions), 'approved': 0, 'rejected': 0, 'undecided': 0, 'expired': 0}
    for av in actions:
        s = av.action.status
        if s == ActionStatus.PENDING_REVIEW:
            out['undecided'] += 1
        elif s == ActionStatus.REJECTED:
            out['rejected'] += 1
        elif s == ActionStatus.EXPIRED:
            out['expired'] += 1
        elif s in _APPROVED_LIKE:
            out['approved'] += 1
    return out


def batch_siblings(av: ActionView, actions: list[ActionView]) -> list[ActionView]:
    """Các đề xuất cùng nhóm (cùng batch_id) với av, lấy từ danh sách đã có — không đọc thêm dữ liệu."""
    bid = av.action.batch_id
    return [x for x in actions if bid and x.action.batch_id == bid] or [av]


def action_state_text(av: ActionView, group: list[ActionView] | None = None) -> tuple[str, str]:
    """(câu trạng thái nghiệp vụ, tone) dựng từ trạng thái thật: action, execution, readback và tiến độ nhóm.

    Không bao giờ nói "đang thực thi" khi chưa có lần thực thi được nhận, hay "đã xác minh" khi chưa có readback hợp
    lệ. Thay cho ghi chú kỹ thuật cố định của backend về process thực thi."""
    a, ex = av.action, av.execution
    s = a.status
    if ex is not None:
        es = ex.status.value
        if es == 'SUCCESS':
            if ex.readback is not None and ex.readback.confirmed:
                return 'Đã thực hiện và xác minh thành công.', 'ok'
            return 'Đã thực hiện nhưng chưa xác minh được kết quả — cần kiểm tra lại.', 'warn'
        if es == 'EXECUTING':
            return 'Đang thực thi.', 'info'
        if es == 'FAILED':
            return 'Thực thi thất bại — chưa có thay đổi được xác nhận trên Plane.', 'error'
        return 'Cần kiểm tra lại kết quả thực thi.', 'warn'
    if s == ActionStatus.PENDING_REVIEW:
        return 'Chờ phê duyệt. Chưa có thay đổi nào trên Plane.', 'info'
    if s == ActionStatus.APPROVED:
        undecided = group_progress(group)['undecided'] if group else 0
        if undecided:
            return (f'Đã duyệt công việc này. Còn {undecided} công việc trong nhóm chưa được quyết định. Hệ thống sẽ '
                    'thực thi các công việc đã duyệt sau khi hoàn tất xét duyệt cả nhóm.', 'info')
        return 'Đã duyệt — chờ hệ thống thực thi. Chưa có thay đổi nào trên Plane.', 'info'
    if s == ActionStatus.REJECTED:
        return 'Đã từ chối — không có thay đổi nào được ghi.', 'error'
    if s == ActionStatus.EXPIRED:
        return 'Hết hạn phê duyệt — không thực thi.', 'error'
    if s == ActionStatus.INVALIDATED:
        return 'Đề xuất không còn hợp lệ khi kiểm tra lại — không thực thi.', 'error'
    if s in (ActionStatus.UNKNOWN_RESULT, ActionStatus.RECONCILING, ActionStatus.NEEDS_MANUAL_CHECK,
             ActionStatus.PARTIAL_SUCCESS):
        return 'Cần kiểm tra lại kết quả thực thi.', 'warn'
    return STATUS_LABEL.get(s.value, 'Chưa xác định') + '.', 'info'


def business_note(av: ActionView) -> str | None:
    """Ghi chú backend chỉ hiển thị khi không bị thay bằng câu trạng thái thật (ghi chú cho APPROVED mô tả process
    thực thi cũ — đã lỗi thời với launcher + worker; câu thay thế: action_state_text)."""
    # Lý do bản sửa bị từ chối (F07) luôn hiển thị, kể cả với action đã duyệt.
    if av.note and (av.action.status != ActionStatus.APPROVED or av.note.startswith(EDIT_REJECTED_PREFIX)):
        return av.note
    return None


EDIT_REJECTED_PREFIX = 'Bản sửa'


_STOP_TEXT = {
    'LIMIT_REACHED': 'Yêu cầu chưa hoàn tất vì vượt giới hạn xử lý của một lượt.',
    'LLM_UNAVAILABLE': 'Dịch vụ AI tạm thời không phản hồi, yêu cầu chưa được xử lý.',
    'READ_FAILED': 'Chưa đọc được dữ liệu dự án cần thiết, yêu cầu chưa được xử lý.',
    'BLOCKED': 'Yêu cầu bị dừng vì đề xuất chưa đáp ứng điều kiện an toàn.',
}
_AGENT_STOP = re.compile(r'^\[Agent\] Dừng \(([A-Z_]+)(?: · [a-z_]+)?\)')
_AGENT_PROPOSED = re.compile(r'^\[Agent\] Đã lập (\d+) đề xuất \(F07 đạt\), đang chờ phê duyệt: .*Chưa có thay đổi nào '
                             r'trên Plane\.$', re.S)


def agent_message(content: str) -> tuple[str, str | None]:
    """(nội dung hiển thị, chi tiết kỹ thuật giữ lại cho chẩn đoán | None) cho tin nhắn của trợ lý.

    Chỉ diễn đạt lại các câu TRẠNG THÁI do hệ thống dựng (tiền tố, mã dừng, "F07 đạt"); câu trả lời nghiệp vụ của Agent
    giữ nguyên văn. Nguyên văn kỹ thuật luôn còn trong `chi tiết kỹ thuật`, không bị che."""
    text = content or ''
    m = _AGENT_PROPOSED.match(text)
    if m:
        return (f'Tôi đã lập {m.group(1)} đề xuất công việc. Các đề xuất đã qua kiểm tra an toàn và đang chờ bạn '
                'phê duyệt — chi tiết ở bên dưới. Chưa có thay đổi nào trên Plane.'), None
    m = _AGENT_STOP.match(text)
    if m:
        return _STOP_TEXT.get(m.group(1), 'Yêu cầu chưa hoàn tất.') + ' Bạn có thể thử lại hoặc diễn đạt yêu cầu ngắn gọn hơn.', text
    if text.startswith('[Agent] '):
        return text[len('[Agent] '):], None
    return text, None


def go(page_key: str, **query: str) -> None:
    """Điều hướng THẬT sang trang khác trong app (giữ session). Không có trang đích (vd. render độc lập) → báo lỗi."""
    page = pages().get(page_key)
    if page is None:
        st.error('Không tìm thấy trang đích để điều hướng.')
        return
    st.switch_page(page, query_params=query or None)


def open_proposal(action_id: str, *, origin: str = 'chat') -> None:
    st.session_state[PROPOSAL_STATE_KEY] = action_id
    st.session_state['tm_proposal_origin'] = origin
    st.session_state['tm_proposal_origin_scope'] = st.query_params.get('scope')
    go('proposal', **{PROPOSAL_PARAM: action_id})


def logout() -> None:
    """Thu hồi phiên phía server rồi xóa toàn bộ state UI của phiên (dùng chung cho sidebar và header)."""
    if is_workspace_mode():
        logout_member()
        return
    get_backend().logout(token())
    clear_ui_session()
    st.rerun()


# ----------------------------------------------------------------------------- workspace mode (member → dự án)

# Token phiên MEMBER: KHÔNG có tiền tố tm_ → clear_ui_session() (đổi dự án / phiên project hỏng) không đăng xuất member.
MEMBER_TOKEN_KEY = 'tmw_member_token'
PROJECTS_VIEW_KEY = 'tmw_projects_view'   # danh sách "Dự án của tôi" đã đọc; chỉ đọc lại khi bấm Làm mới


def is_workspace_mode() -> bool:
    return bool(getattr(get_backend(), 'workspace_mode', False))


def member_token() -> str | None:
    return st.session_state.get(MEMBER_TOKEN_KEY)


def clear_member_session() -> None:
    clear_ui_session()
    for k in (MEMBER_TOKEN_KEY, PROJECTS_VIEW_KEY, OVERVIEW_CACHE_KEY):
        st.session_state.pop(k, None)


# ----------------------------------------------------------------------------- redesign: chọn dự án + Tổng quan

PROJECT_SELECTOR_KEY = 'tm_project_selector'   # widget bộ chọn dự án ở sidebar (state hiển thị, xóa khi đổi dự án)
OVERVIEW_CACHE_KEY = 'tmw_overview_cache'      # cache Dashboard tổng hợp (theo phiên member; xóa khi đăng xuất)
OVERVIEW_TTL_S = 60.0


def my_projects_view():
    """Danh sách dự án phục vụ hiển thị sidebar."""
    from ui.agent_backend import MyProjectsView

    view = st.session_state.get(PROJECTS_VIEW_KEY)
    if view is not None:
        return view

    if is_all_scope():
        data = workspace_overview()
        view = MyProjectsView(
            member=data.member,
            projects=sorted(
                [entry.project for entry in data.entries],
                key=lambda p: p.name.casefold(),
            ),
            unverified=data.unverified,
            names_complete=data.names_complete,
            directory_error=data.directory_error,
        )
    else:
        view = get_backend().list_my_projects(member_token())

    st.session_state[PROJECTS_VIEW_KEY] = view
    return view


def open_project(project_id: str, *, goto: str | None = None) -> None:
    """Workspace mode: mở / chuyển sang dự án `project_id`. Backend xác lập project context sau khi kiểm tra quyền
    (select_project của Phase 1B); quay lại dự án đã mở dùng lại đúng phiên cũ (giữ hội thoại, đề xuất)."""
    try:
        new_token = get_backend().select_project(member_token(), project_id)
    except BackendError as e:
        # Quyền không còn xác minh được: bỏ mọi dữ liệu hiển thị đã cache của các dự án.
        st.session_state.pop(PROJECTS_VIEW_KEY, None)
        st.session_state.pop(OVERVIEW_CACHE_KEY, None)
        handle_error(e)
        return
    clear_ui_session()                 # không mang state hiển thị của dự án trước sang dự án mới
    st.session_state[TOKEN_KEY] = new_token
    page = pages().get(goto) if goto else None
    if page is not None:
        st.switch_page(page)
    st.rerun()


ALL_SCOPE_LABEL = 'Tất cả dự án'
"""Phạm vi giao diện 'Tất cả dự án' = KHÔNG có token dự án trong phiên trình duyệt. Không phải project ID: không bao
giờ truyền xuống backend / Agent / Plane."""


def is_all_scope() -> bool:
    """Workspace mode, chưa chọn dự án cụ thể (hoặc đã quay về 'Tất cả dự án')."""
    return is_workspace_mode() and not token()


def open_all_scope() -> None:
    """Về phạm vi 'Tất cả dự án': chỉ bỏ token dự án khỏi trình duyệt. Phiên dự án phía server được GIỮ (quay lại
    dự án → dùng lại đúng phiên, hội thoại còn nguyên)."""
    clear_ui_session()
    st.rerun()


def require_project():
    """Trang cần MỘT dự án cụ thể. Workspace mode ở phạm vi 'Tất cả dự án' → hiện bảng chọn dự án (không tự chọn
    ngầm) rồi dừng trang. Chế độ cũ: như require_actor."""
    if is_all_scope():
        _project_chooser()
        st.stop()
    return require_actor()


def _project_chooser() -> None:
    st.title('Chọn dự án')
    try:
        view = my_projects_view()
    except BackendError as e:
        handle_error(e)
        return
    if not view.projects:
        st.info('Chưa có dự án nào.')
        return
    for p in view.projects:
        if st.button(p.name, key=f'tmw_choose_{p.project_id}', icon=':material/folder:'):
            open_project(p.project_id)


def open_conversation(conversation_id: str) -> None:
    """Mở lại một cuộc trò chuyện (backend kiểm tra đúng member + dự án) rồi chuyển tới AI Workspace."""
    try:
        get_backend().select_conversation(token(), conversation_id)
    except BackendError as e:
        handle_error(e)
        return
    page = pages().get('chat')
    if page is not None:
        st.switch_page(page)
    st.rerun()


def _overview_owner() -> str:
    import hashlib
    return hashlib.sha256((member_token() or '').encode('utf-8')).hexdigest()


def workspace_overview(*, force: bool = False):
    """Dashboard tổng hợp: cache theo phiên member (khóa = băm token member), TTL OVERVIEW_TTL_S; hết hạn hoặc
    force → đọc lại toàn bộ và THAY THẾ toàn bộ (không giữ số liệu cũ của dự án nào). Chỉ để hiển thị."""
    import time
    owner = _overview_owner()
    cache = st.session_state.get(OVERVIEW_CACHE_KEY)
    if (not force and isinstance(cache, dict) and cache.get('owner') == owner
            and time.monotonic() - cache.get('at', float('-inf')) < OVERVIEW_TTL_S):
        return cache['data']
    st.session_state.pop(OVERVIEW_CACHE_KEY, None)
    data = get_backend().workspace_overview_views(member_token())
    return store_workspace_overview(data)


def store_workspace_overview(data):
    import time
    owner = _overview_owner()
    st.session_state[OVERVIEW_CACHE_KEY] = {
    'owner': owner,
    'at': time.monotonic(),
    'data': data,
}

    from ui.agent_backend import MyProjectsView

    st.session_state[PROJECTS_VIEW_KEY] = MyProjectsView(
        member=data.member,
        projects=sorted(
            [entry.project for entry in data.entries],
            key=lambda p: p.name.casefold(),
    ),
        unverified=data.unverified,
        names_complete=data.names_complete,
        directory_error=data.directory_error,
    )

    return data


def current_member():
    """Member của phiên workspace (backend tra từ token); token hỏng/hết hạn → xóa mọi state phiên."""
    t = member_token()
    if not t:
        return None
    try:
        return get_backend().whoami_member(t)
    except BackendError:
        clear_member_session()
        st.session_state[FLASH_KEY] = 'Phiên đăng nhập không còn hiệu lực. Hãy đăng nhập lại.'
        return None


def switch_project() -> None:
    """Rời dự án đang mở về "Dự án của tôi". Phiên project phía server được GIỮ (quay lại thấy đúng dữ liệu cũ);
    chỉ state hiển thị của dự án cũ bị xóa khỏi trình duyệt để không lọt sang dự án mới."""
    clear_ui_session()
    st.session_state.pop(PROJECTS_VIEW_KEY, None)
    st.rerun()


def logout_member() -> None:
    get_backend().logout_member(member_token())
    clear_member_session()
    st.rerun()


def require_actor() -> ActorContext:
    actor = current_actor()
    if actor is None:
        if is_workspace_mode() and member_token():
            _project_chooser()       # phiên dự án không còn: chọn lại dự án (không tự chọn ngầm)
            st.stop()
        st.rerun()
    return actor


# ----------------------------------------------------------------------------- thẻ ProposedAction (design system)

def action_title(av: ActionView) -> str:
    a = av.action
    return getattr(a.payload, 'title', None) or OP_LABEL.get(a.operation.value, 'Thay đổi công việc')


def pipeline_steps(av: ActionView) -> list[tuple[str, str]]:
    """Tiến trình Proposal → F07 → F06 → F07 revalidate → F08 → read-back, suy ra từ trạng thái THẬT của action
    (không giả lập). state: done | wait | fail | skip | todo."""
    a, ex = av.action, av.execution
    s = a.status
    source = f'Agent {a.source_feature.value}'
    v_state = 'todo' if av.validation is None else ('done' if av.validation.passed else 'fail')
    decided = {ActionStatus.APPROVED, ActionStatus.EXECUTING, ActionStatus.SUCCESS, ActionStatus.PARTIAL_SUCCESS,
               ActionStatus.UNKNOWN_RESULT, ActionStatus.RECONCILING, ActionStatus.RETRY_ALLOWED,
               ActionStatus.NEEDS_MANUAL_CHECK, ActionStatus.FAILED, ActionStatus.INVALIDATED}
    if s == ActionStatus.PENDING_REVIEW:
        review = 'wait'
    elif s in (ActionStatus.REJECTED, ActionStatus.EXPIRED):
        review = 'fail'
    elif s in decided:
        review = 'done'
    else:
        review = 'todo'
    stopped = review in ('fail', 'wait', 'todo')
    if stopped:
        reval = f08 = rb = 'skip' if review == 'fail' else 'todo'
    elif s == ActionStatus.INVALIDATED and ex is None:
        reval, f08, rb = 'fail', 'skip', 'skip'
    else:
        reval = 'done' if ex is not None else ('wait' if s == ActionStatus.APPROVED else 'todo')
        if ex is None:
            f08 = rb = 'todo'
        else:
            f08 = {'SUCCESS': 'done', 'FAILED': 'fail', 'EXECUTING': 'wait'}.get(ex.status.value, 'wait')
            rb = 'todo' if ex.readback is None else ('done' if ex.readback.confirmed else 'fail')
    return [(source, 'done'), ('F07 validate', v_state), ('F06 phê duyệt', review), ('F07 revalidate', reval),
            ('F08 Executor', f08), ('Read-back', rb)]


def render_action_card(av: ActionView) -> None:
    """Nội dung một ProposedAction: tiêu đề, trạng thái, trường payload, F07, quyền duyệt, toàn vẹn (revision/hash).

    Không tạo container — caller bọc trong `ui.card(...)` để thêm form quyết định vào cùng thẻ."""
    a = av.action
    p = a.payload
    ui.html(f'<div class="tm-proposal__meta">{ui.op_badge(a.operation)}{ui.status_badge(a.status)}'
            f'</div><div class="tm-card-title" style="margin:.55rem 0 .7rem">{ui.esc(action_title(av))}</div>')

    assignees = ', '.join(av.assignee_names)
    pairs = [('Mức ưu tiên', ui.priority_badge(getattr(p, 'priority', None))),
             ('Hạn chót', ui.esc(fmt_date(getattr(p, 'due_date', None)))),
             ('Người được giao', ui.esc(assignees) if assignees else ui.badge('Chưa giao', 'gray'))]
    if av.cycle_name or getattr(p, 'cycle_id', None):
        pairs.append(('Cycle', ui.esc(av.cycle_name or 'Chưa rõ tên')))
    pairs += [('Dữ liệu đối chiếu', ui.badge('Đầy đủ', 'green') if a.read_complete else ui.badge('Chưa đầy đủ', 'red')),
              ('Ứng viên trùng', str(len(a.duplicate_candidates)))]
    ui.html(ui.kv(pairs))
    if av.due_date_in_past:
        st.warning('Hạn chót đã ở quá khứ (theo giờ Việt Nam) — cần Owner phê duyệt.')

    desc = getattr(p, 'description', None)
    if desc:
        st.markdown(f'**Mô tả:** {md(desc)}')
    ac = getattr(p, 'acceptance_criteria', None)
    if ac:
        st.markdown('**Tiêu chí chấp nhận:**\n' + '\n'.join(f'- {md_inline(x)}' for x in ac))
    for d in a.duplicate_candidates[:5]:
        st.caption(f'Có thể trùng: {md_inline(d.title)}')

    if av.validation is not None:
        v = av.validation
        if v.passed:
            ui.html(ui.note('<b>Đã kiểm tra an toàn.</b> Đề xuất đủ điều kiện để phê duyệt.', 'ok', 'shield'))
        else:
            errs = '; '.join(ui.esc(e.safe_message) for e in v.errors)
            ui.html(ui.note(f'<b>Đề xuất chưa đạt kiểm tra an toàn:</b> {errs}', 'error', 'alert'))
    if business_note(av):
        st.warning(md_inline(business_note(av)))

    why = f' (vì {md_inline(", ".join(av.role_reasons))})' if av.role_reasons else ''
    role_txt = f'Cần vai trò tối thiểu: **{av.required_role.value}**{why} — {md_inline(av.permission_note)}'
    st.caption('Quyền phê duyệt:')
    (st.success if av.role_ok else st.warning)(role_txt)
    if a.evidence_refs:
        with st.expander(f'Bằng chứng ({len(a.evidence_refs)})', icon=':material/attach_file:'):
            for ev in a.evidence_refs:
                st.markdown(f'- Thu thập lúc {fmt_dt(ev.captured_at)}')
                if ev.excerpt:
                    st.markdown(f'  > {md_inline(ev.excerpt)}')


F03_EXPANDER_PREFIX = 'Gợi ý người thực hiện'


def render_recommendation(rv: RecommendationView | None, *, expanded: bool = False) -> None:
    """F03 (§5.5) — CHỈ hiện khi Agent đã gọi F03 cho Work Item chưa giao người. Tối đa 3 ứng viên, nhãn
    fit_level, lý do, bằng chứng (Work Item/skill), workload, gaps, limitations. Không có điểm %, không tự giao."""
    if rv is None:
        return
    rec = rv.recommendation
    with st.expander(f'{F03_EXPANDER_PREFIX} — {len(rec.candidates)} ứng viên', expanded=expanded,
                     icon=':material/group:'):
        if not rv.verified:
            st.error('Gợi ý này chưa đạt kiểm tra an toàn: ' + '; '.join(md_inline(e.safe_message)
                                                                        for e in rv.verify_errors))
            return
        ui.html(f'<div class="tm-cell-muted">Yêu cầu kỹ năng: {ui.esc(", ".join(rec.requirements) or "—")} · '
                f'đã xét {len(rec.evaluated_member_ids)}/{len(rec.eligible_member_ids)} thành viên đủ điều kiện · '
                f'{("Dữ liệu đầy đủ" if rec.data_complete else "Dữ liệu chưa đầy đủ")}</div>')
        ui.html(f03_quality_note(rv) + f03_candidates_html(rv))


F03_MAX = 3   # §5.5


def f03_quality_note(rv: RecommendationView) -> str:
    """Cảnh báo chất lượng dữ liệu F03, diễn đạt thân thiện nhưng KHÔNG che giới hạn: luôn nêu nguyên văn limitations."""
    rec = rv.recommendation
    if rec.data_complete and not rec.limitations:
        return ''
    lead = ('Gợi ý dựa trên dữ liệu chưa đầy đủ — hãy xác minh trước khi giao việc.' if not rec.data_complete
            else 'Lưu ý về nguồn dữ liệu của gợi ý:')
    lim = f'<br>{ui.esc(" ".join(rec.limitations))}' if rec.limitations else ''
    return ui.note(f'<b>{lead}</b>{lim}', 'warn', 'alert')


def f03_fit_label(fit_level: object) -> str:
    """Nhãn §5.5 của fit_level (không điểm %). Giá trị lạ → nguyên văn (không đoán)."""
    value = str(getattr(fit_level, 'value', fit_level) or '')
    return FIT_LABEL.get(value, value or 'Chưa xác định')


def f03_candidate_body_html(candidate: dict, *, show_ids: bool) -> str:
    """Thân MỘT ứng viên F03, chia mục + gạch đầu dòng (chuẩn trình bày của AI Workspace) — dùng chung cho Chat,
    Phê duyệt và Chi tiết đề xuất. Chỉ trình bày đúng dữ liệu Recommendation đã xác minh: không suy diễn, không xếp
    hạng lại, không đổi fit_level. `show_ids`: hiện mã Work Item / Skill Profile (trang duyệt) hay chỉ số lượng
    (Chat — không hiện ID nội bộ). Mọi chuỗi đã escape."""
    sections: list[str] = []

    def section(title: str, bullets: list[str]) -> None:
        items = [b for b in bullets if b]
        if items:
            sections.append(f'<div class="tm-cand__sec"><div class="tm-cand__sec-title">{ui.esc(title)}</div>'
                            '<ul class="tm-cand__ul">' + ''.join(f'<li>{ui.esc(b)}</li>' for b in items)
                            + '</ul></div>')

    section('Lý do đề xuất', [str(candidate.get('rationale') or '')])
    evidence = [str(x) for x in candidate.get('related_experience') or []]
    ids = [str(x) for x in candidate.get('evidence_work_item_ids') or []]
    if ids:
        evidence.append(f'Mã Work Item: {", ".join(ids)}' if show_ids
                        else f'{len(ids)} Work Item làm bằng chứng')
    section('Bằng chứng Work Item', evidence)
    skills = [str(x) for x in candidate.get('skill_evidence_refs') or []]
    if skills:
        section('Skill Profile', [f'Tham chiếu: {", ".join(skills)}' if show_ids
                                  else f'{len(skills)} tham chiếu bằng chứng'])
    w = candidate.get('workload_snapshot') or {}
    if w:
        section('Khối lượng việc', [f'{w.get("open_count")} việc đang mở', f'{w.get("overdue_count")} việc quá hạn',
                                    f'{w.get("due_soon_count")} việc sắp đến hạn'])
    section('Cần cân nhắc', [str(x) for x in [*(candidate.get('gaps') or []), *(candidate.get('limitations') or [])]])
    return ''.join(sections)


def f03_candidates_html(rv: RecommendationView) -> str:
    """Ứng viên F03 xếp DỌC (tối đa 3): thứ hạng, tên, nhãn phù hợp, rồi các mục chia gạch đầu dòng
    (f03_candidate_body_html). Chỉ dữ liệu có trong Recommendation; không điểm %, không tự giao."""
    rec = rv.recommendation
    rows = []
    for c in list(rec.candidates)[:F03_MAX]:
        fit = c.fit_level.value
        rows.append(f'<div class="tm-cand tm-cand--row"><div class="tm-cand__head">'
                    f'<span class="tm-cand__name">#{c.rank} {ui.esc(c.display_name)}</span>'
                    f'{ui.badge(f03_fit_label(fit), ui.FIT_TONE.get(fit, "gray"))}</div>'
                    f'{f03_candidate_body_html(c.model_dump(mode="json"), show_ids=True)}</div>')
    if not rows:
        return ui.empty('Không có ứng viên phù hợp', 'Chưa tìm thấy ứng viên có đủ bằng chứng.')
    return f'<div class="tm-cand-list">{"".join(rows)}</div>'


def render_execution(ex: Execution | None) -> None:
    if ex is None:
        return
    rb = ex.readback
    step_state = {'SUCCESS': 'done', 'FAILED': 'fail'}
    steps = [(f'{s.step}' + (f' ({s.error_code.value})' if s.error_code else ''), step_state.get(s.status, 'wait'))
             for s in ex.steps]
    rb_txt = ''
    if rb is not None:
        rb_txt = (f'<div class="tm-cell-muted" style="margin-top:.4rem">Read-back: confirmed={ui.esc(rb.confirmed)} · '
                  f'đối soát={ui.esc(rb.reconciliation_status or "—")} · {ui.esc(fmt_dt(rb.checked_at))}</div>')
    ui.html(f'<div style="margin:.4rem 0 .2rem"><div class="tm-proposal__meta" style="margin-bottom:.45rem">'
            f'<b style="color:#171936">Kết quả thực thi</b>{ui.status_badge(ex.status.value)}'
            f'</div>{ui.steps(steps)}{rb_txt}</div>')
