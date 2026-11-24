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
UI_STATE_PREFIX = 'tm_'          # mọi state UI gắn với một phiên đăng nhập đều có tiền tố này
PROJECT_SELECTOR_KEY = 'tm_project_selector'
PROJECT_SWITCH_CLEANUP_KEY = 'tm_project_switch_cleanup'
FLASH_KEY = 'tm_flash'           # thông báo một lần cho trang đăng nhập (đặt SAU khi dọn phiên)
WORK_ITEM_SEARCH_KEY = 'tm_wi_q'
WORK_ITEM_STATE_KEY = 'tm_wi_state'
WORK_ITEM_ASSIGNEE_KEY = 'tm_wi_assignee'
WORK_ITEM_CYCLE_KEY = 'tm_wi_cycle'
WORK_ITEM_PRIORITY_KEY = 'tm_wi_prio'
UPCOMING_DUE_FILTER_KEY = 'tm_wi_due_filter'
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


DECISION_LABEL = {'APPROVE': 'Duyệt', 'REJECT': 'Từ chối', 'EDIT': 'Sửa'}
# §5.5: nhãn hiển thị fit_level (không xuất điểm 0–100).
FIT_LABEL = {'HIGH': 'Phù hợp cao', 'MEDIUM': 'Phù hợp khá', 'LOW': 'Ít phù hợp',
             'INSUFFICIENT_DATA': 'Cần xác minh (thiếu dữ liệu)'}


BACKEND_ENV = 'TASKMATE_UI_BACKEND'
_TRUE_VALUES = {'1', 'true', 'yes', 'on'}
_FALSE_VALUES = {'0', 'false', 'no', 'off'}


def _use_mock_plane() -> bool:
    raw = os.getenv('USE_MOCK_PLANE')
    if raw is None or not raw.strip():
        return True
    value = raw.strip().lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    raise ValueError('USE_MOCK_PLANE phải là true/false')


def backend_mode() -> str:
    """Resolve the UI backend without silently treating invalid/live settings as the demo."""
    configured = os.getenv(BACKEND_ENV)
    mode = configured.strip().lower() if configured and configured.strip() else 'demo'
    if mode not in {'demo', 'agent'}:
        raise ValueError(f'{BACKEND_ENV} phải là demo hoặc agent')
    if mode == 'demo' and not _use_mock_plane():
        raise ValueError('USE_MOCK_PLANE=false không dùng được với backend demo; chọn backend agent và Plane live')
    return mode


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
    'SUCCESS': 'Đã tạo trên Plane (MOCK)', 'PARTIAL_SUCCESS': 'Thực thi một phần',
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


def go(page_key: str, **query: str) -> None:
    """Điều hướng THẬT sang trang khác trong app (giữ session). Không có trang đích (vd. render độc lập) → báo lỗi."""
    page = pages().get(page_key)
    if page is None:
        st.error('Không tìm thấy trang đích để điều hướng.')
        return
    st.switch_page(page, query_params=query or None)


def open_proposal(action_id: str) -> None:
    st.session_state[PROPOSAL_STATE_KEY] = action_id
    go('proposal', **{PROPOSAL_PARAM: action_id})


def logout() -> None:
    """Thu hồi phiên phía server rồi xóa toàn bộ state UI của phiên (dùng chung cho sidebar và header)."""
    get_backend().logout(token())
    clear_ui_session()
    st.rerun()


def switch_project(project_id: str, *, goto: str | None = None, **query: str) -> None:
    """Đổi project bằng mapping server-side của cùng actor; không nhận actor_id từ UI.

    `goto`: mở trang này (vd. 'project', 'chat') ngay sau khi đổi; mặc định ở lại trang hiện tại."""
    backend = get_backend()
    old_token = token()
    try:
        new_token = backend.switch_project(old_token, project_id)
    except BackendError as e:
        handle_error(e)
        return
    st.session_state[PROJECT_SWITCH_CLEANUP_KEY] = True
    st.session_state[TOKEN_KEY] = new_token
    page = pages().get(goto) if goto else None
    if page is not None:
        st.switch_page(page, query_params=query or None)
    st.rerun()


def cleanup_project_switch_state() -> None:
    """Clear project-scoped widgets at app start, before any widget in the new project is rendered.

    Bộ chọn dự án ở header cũng được xóa để nó khởi tạo lại theo project MỚI của phiên (đổi project từ nơi khác,
    vd. nút "Xem chi tiết" hay "Đổi dự án" trong AI Workspace, không làm bộ chọn cũ kéo phiên về project trước)."""
    if not st.session_state.pop(PROJECT_SWITCH_CLEANUP_KEY, False):
        return
    for key in list(st.session_state.keys()):
        if isinstance(key, str) and key.startswith(UI_STATE_PREFIX) and key != TOKEN_KEY:
            st.session_state.pop(key, None)


def new_workspace_session() -> None:
    """Tạo phiên AI Workspace mới (nếu backend hỗ trợ) rồi mở trang AI Workspace."""
    create = getattr(get_backend(), 'create_workspace_session', None)
    if callable(create):
        try:
            create(token())
        except BackendError as e:
            handle_error(e)
            return
    go('chat')


def open_workspace_session(session_id: str) -> None:
    select = getattr(get_backend(), 'select_workspace_session', None)
    if callable(select):
        try:
            select(token(), session_id)
        except BackendError as e:
            handle_error(e)
            return
    go('chat')


PLANE_WEB_URL_ENV = 'PLANE_WEB_URL'


def plane_project_url(project_id: str) -> str | None:
    """Link mở project trên Plane (chỉ khi đọc Plane live và biết workspace slug). Không có → None."""
    if not is_live_plane():
        return None
    slug = (os.getenv('PLANE_WORKSPACE_SLUG') or '').strip()
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', slug) or not re.fullmatch(r'[0-9a-fA-F-]{36}', project_id or ''):
        return None
    base = (os.getenv(PLANE_WEB_URL_ENV) or 'https://app.plane.so').rstrip('/')
    if not base.startswith('https://'):
        return None
    return f'{base}/{slug}/projects/{project_id}/issues/'


def require_actor() -> ActorContext:
    actor = current_actor()
    if actor is None:
        st.rerun()
    return actor


# ----------------------------------------------------------------------------- thẻ ProposedAction (design system)

def action_title(av: ActionView) -> str:
    a = av.action
    return getattr(a.payload, 'title', None) or f'{a.operation.value} {getattr(a.payload, "work_item_id", "")}'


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
    who = f' · yêu cầu bởi {ui.esc(av.requester_name)}' if av.requester_name else ''
    ui.html(f'<div class="tm-proposal__meta">{ui.op_badge(a.operation)}{ui.status_badge(a.status)}'
            f'{ui.badge(a.source_feature.value, "indigo")}<span>{ui.esc(a.action_id)} · rev {a.revision}{who}</span>'
            f'</div><div class="tm-card-title" style="margin:.55rem 0 .7rem">{ui.esc(action_title(av))}</div>')

    assignees = ', '.join(av.assignee_names)
    pairs = [('Priority', ui.priority_badge(getattr(p, 'priority', None))),
             ('Hạn chót', ui.esc(fmt_date(getattr(p, 'due_date', None)))),
             ('Người được giao', ui.esc(assignees) if assignees else ui.badge('Chưa giao', 'gray'))]
    if av.cycle_name or getattr(p, 'cycle_id', None):
        pairs.append(('Cycle', ui.esc(av.cycle_name or getattr(p, 'cycle_id', None))))
    if getattr(p, 'work_item_id', None):
        pairs.append(('Work Item', ui.esc(p.work_item_id)))
    pairs += [('Gán người', ui.badge(a.assignment_resolution.value, 'gray')),
              ('Đọc đủ dữ liệu', ui.badge('có', 'green') if a.read_complete else ui.badge('KHÔNG', 'red')),
              ('Ứng viên trùng', str(len(a.duplicate_candidates)))]
    ui.html(ui.kv(pairs))
    if av.due_date_in_past:
        st.warning('Hạn chót đã ở quá khứ (D27, theo Asia/Ho_Chi_Minh) — cần Owner duyệt (§6.2).')

    desc = getattr(p, 'description', None)
    if desc:
        st.markdown(f'**Mô tả:** {md(desc)}')
    ac = getattr(p, 'acceptance_criteria', None)
    if ac:
        st.markdown('**Tiêu chí chấp nhận:**\n' + '\n'.join(f'- {md_inline(x)}' for x in ac))
    for d in a.duplicate_candidates[:5]:
        st.caption(f'↔ Có thể trùng: {md_code(d.work_item_id)} {md_inline(d.title)} ({md_inline(d.match_basis)})')

    if av.validation is not None:
        v = av.validation
        f07_label = 'F07 production' if is_agent_backend() else 'F07 mock'
        if v.passed:
            ui.html(ui.note(f'<b>{f07_label} (rev {v.revision})</b>: đạt kiểm tra deterministic · '
                            f'{ui.esc(fmt_dt(v.checked_at))}', 'ok', 'shield'))
        else:
            errs = '; '.join(f'<b>{ui.esc(e.policy_rule_id)}</b> {ui.esc(e.safe_message)}' for e in v.errors)
            ui.html(ui.note(f'<b>{f07_label} (rev {v.revision}) chặn</b>: {errs}', 'error', 'alert'))
    if av.note:
        st.warning(md_inline(av.note))

    why = f' (vì {md_inline(", ".join(av.role_reasons))})' if av.role_reasons else ''
    role_txt = f'Cần vai trò tối thiểu: **{av.required_role.value}**{why} — {md_inline(av.permission_note)}'
    st.caption('Quyền duyệt (chỉ để hiển thị; backend kiểm tra lại khi nhận quyết định):')
    (st.success if av.role_ok else st.warning)(role_txt)

    with st.expander('Toàn vẹn đề xuất (revision / payload_hash)', icon=':material/lock:'):
        st.markdown(f'Revision: **{a.revision}** · tạo lúc {fmt_dt(a.created_at)}')
        st.code(a.payload_hash, language=None)
        st.caption('payload_hash = SHA-256(JCS{action_id, project_id, operation, revision, payload}) — '
                   'shared.hashing. Quyết định gửi kèm đúng hash/revision bạn đang xem.')
    if a.evidence_refs:
        with st.expander(f'Bằng chứng ({len(a.evidence_refs)})', icon=':material/attach_file:'):
            for ev in a.evidence_refs:
                st.markdown(f'- {md_code(ev.kind)} · {md_code(ev.source_id)} · {fmt_dt(ev.captured_at)}')
                if ev.excerpt:
                    st.markdown(f'  > {md_inline(ev.excerpt)}')
    with st.expander('JSON ProposedAction', icon=':material/data_object:'):
        st.json(a.model_dump(mode='json'))


F03_EXPANDER_PREFIX = 'Gợi ý người thực hiện (F03)'


def render_recommendation(rv: RecommendationView | None, *, expanded: bool = False) -> None:
    """F03 (§5.5) — CHỈ hiện khi Agent đã gọi F03 cho Work Item chưa giao người. Tối đa 3 ứng viên, nhãn
    fit_level, lý do, bằng chứng (Work Item/skill), workload, gaps, limitations. Không có điểm %, không tự giao."""
    if rv is None:
        return
    rec = rv.recommendation
    with st.expander(f'{F03_EXPANDER_PREFIX} — {len(rec.candidates)} ứng viên', expanded=expanded,
                     icon=':material/group:'):
        if not rv.verified:
            st.error('F07 loại gợi ý F03 này (F07-F03-001): ' + '; '.join(md_inline(e.safe_message)
                                                                        for e in rv.verify_errors))
            return
        ui.html(f'<div class="tm-cell-muted">Yêu cầu kỹ năng: {ui.esc(", ".join(rec.requirements) or "—")} · '
                f'đã xét {len(rec.evaluated_member_ids)}/{len(rec.eligible_member_ids)} thành viên đủ điều kiện · '
                f'data_complete={ui.esc(rec.data_complete)} · {ui.esc(rec.model_version)}</div>')
        ui.html(f03_quality_note(rv) + f03_candidates_html(rv))
        st.caption('F03 chỉ đề xuất, không tự giao việc — muốn giao người, chọn ở mục “Người phụ trách” bên dưới rồi duyệt.')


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


def f03_candidates_html(rv: RecommendationView) -> str:
    """Ứng viên F03 xếp DỌC, mỗi người một hàng đủ rộng (tối đa 3): fit_level, lý do, bằng chứng, workload, lưu ý.
    Chỉ dữ liệu có trong Recommendation; không điểm %, không tự giao."""
    rec = rv.recommendation
    rows = []
    for c in list(rec.candidates)[:F03_MAX]:
        w = c.workload_snapshot
        fit = c.fit_level.value
        ev = ', '.join(ui.esc(x) for x in c.evidence_work_item_ids) or '—'
        sk = ', '.join(ui.esc(x) for x in c.skill_evidence_refs) or '—'
        notes = '; '.join([*c.gaps, *c.limitations])
        extra = f'<div class="tm-cand__ev">Lưu ý: {ui.esc(notes)}</div>' if notes else ''
        rows.append(f'<div class="tm-cand tm-cand--row"><div class="tm-cand__head">'
                    f'<span class="tm-cand__name">#{c.rank} {ui.esc(c.display_name)}</span>'
                    f'{ui.badge(FIT_LABEL[fit], ui.FIT_TONE.get(fit, "gray"))}</div>'
                    f'<div class="tm-cand__why">{ui.esc(c.rationale)}</div>'
                    f'<div class="tm-cand__ev">Bằng chứng Work Item: {ev}</div>'
                    f'<div class="tm-cand__ev">Skill: {sk}</div>'
                    f'<div class="tm-cand__ev">Khối lượng việc: {w.open_count} đang mở · {w.overdue_count} quá hạn · '
                    f'{w.due_soon_count} sắp đến hạn</div>{extra}</div>')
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
    execution_label = 'F08 isolated process' if is_live_plane() else 'Worker MOCK'
    plane_suffix = '' if is_live_plane() else ' (Plane MOCK)'
    ui.html(f'<div style="margin:.4rem 0 .2rem"><div class="tm-proposal__meta" style="margin-bottom:.45rem">'
            f'<b style="color:#171936">Execution ({execution_label})</b>{ui.status_badge(ex.status.value)}'
            f'<span>attempt {ui.esc(ex.attempt_id)} · Plane ID {ui.esc(ex.plane_work_item_id or "—")}{plane_suffix}'
            f'</span></div>{ui.steps(steps)}{rb_txt}</div>')
