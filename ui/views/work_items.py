"""Work Items — danh sách Work Item (Plane MOCK, READ-only) + form đề xuất thay đổi theo Schema D0 v1.2.0.

Quy tắc:
- Trang KHÔNG ghi Plane. Danh sách đọc qua `get_work_items_view` (adapter READ).
- Mọi thao tác ghi phải là ProposedAction đi qua F07 → F06 → F07 revalidate → F08 → read-back.
- CẢ BỐN form (CREATE / UPDATE / ASSIGN / ATTACH_CYCLE) hiện chỉ KIỂM TRA payload theo schema và cho XEM TRƯỚC;
  nút gửi bị khóa (BLOCKED — chờ tích hợp), không tạo đề xuất, không ghi gì:
  * Backend demo không có entrypoint CÓ CẤU TRÚC để tạo ProposedAction từ payload (chỉ có `send_chat` dạng văn bản).
    KHÔNG chuyển payload thành câu chat rồi để Agent parse lại — cách đó làm mất description / acceptance_criteria.
  * SourceFeature chỉ có F01/F02/F05 (chưa có nguồn "form"); Executor MOCK chỉ hỗ trợ CREATE_WORK_ITEM.
  Không tự thêm contract. Dependency ghi ở DEPENDENCIES bên dưới và ui/README.md.
- UPDATE không có assignee_ids / cycle_id (D28). ASSIGN tối đa 1 người (D17).
"""
from __future__ import annotations

from datetime import date, datetime, timezone

import streamlit as st
from pydantic import ValidationError

from shared.models import (
    AssignPayload,
    AttachCyclePayload,
    CreateWorkItemPayload,
    Priority,
    UpdateWorkItemPayload,
    is_due_date_in_past,
)
from ui.demo_backend import BackendError, WorkItemsView
from ui.services.text import fold
from ui.views import common, layout
from ui.views import ui_kit as ui
from ui.project_overview import today_clock, upcoming_due

ALL = '__all__'
NONE = '__none__'
OP_KEY = 'tm_wi_op'
OPS = {'CREATE': 'CREATE', 'UPDATE': 'UPDATE', 'ASSIGN': 'ASSIGN', 'ATTACH_CYCLE': 'ATTACH_CYCLE'}
MAX_ROWS = 100
CHECK_LABEL = 'Kiểm tra payload'
# Nhãn nút gửi (luôn khóa): ghi rõ "chưa khả dụng" để không ai hiểu nhầm là đã gửi.
SUBMIT_LABEL = {op: f'Gửi đề xuất {op} (chưa khả dụng)' for op in OPS}
# Dependency cần xử lý ở giai đoạn tích hợp (hiển thị trên UI, đồng bộ với ui/README.md).
DEPENDENCIES = {
    'CREATE': 'Entrypoint backend có cấu trúc nhận CreateWorkItemPayload (giữ description / acceptance_criteria) '
              'rồi đi F07 → F06; contract cần chốt nguồn (SourceFeature) cho đề xuất tạo từ form.',
    'UPDATE': 'Entrypoint tạo ProposedAction UPDATE_WORK_ITEM + Executor hỗ trợ UPDATE (patch, read-back).',
    'ASSIGN': 'Entrypoint tạo ProposedAction ASSIGN + Executor hỗ trợ ASSIGN (read-back assignee).',
    'ATTACH_CYCLE': 'Entrypoint tạo ProposedAction ATTACH_CYCLE + Executor hỗ trợ gắn Cycle độc lập.',
}


# ----------------------------------------------------------------------------- danh sách

def _filters(wi: WorkItemsView) -> tuple[str, str, str, str, str]:
    c1, c2, c3, c4, c5 = st.columns([2.2, 1, 1.2, 1, 1])
    q = c1.text_input('Tìm kiếm', key=common.WORK_ITEM_SEARCH_KEY, placeholder='Tìm theo ID hoặc tiêu đề…',
                      label_visibility='collapsed')
    states = dict(wi.states)
    state = c2.selectbox('Trạng thái', [ALL, *states], key=common.WORK_ITEM_STATE_KEY,
                         format_func=lambda x: 'Mọi trạng thái' if x == ALL else states[x])
    members = {mid: name for mid, name in wi.members.items()}
    assignee = c3.selectbox('Người được giao', [ALL, NONE, *members], key=common.WORK_ITEM_ASSIGNEE_KEY,
                            format_func=lambda x: {ALL: 'Mọi người', NONE: 'Chưa giao'}.get(x) or members[x])
    cycles = dict(wi.cycles)
    cycle = c4.selectbox('Cycle', [ALL, NONE, *cycles], key=common.WORK_ITEM_CYCLE_KEY,
                         format_func=lambda x: {ALL: 'Mọi cycle', NONE: 'Không cycle'}.get(x) or cycles[x])
    prio = c5.selectbox('Priority', [ALL, *[p.value for p in Priority]], key=common.WORK_ITEM_PRIORITY_KEY,
                        format_func=lambda x: 'Mọi priority' if x == ALL else x)
    return q, state, assignee, cycle, prio


def _list_tab(wi: WorkItemsView) -> None:
    now = datetime.now(timezone.utc)
    with ui.card('wi_list'):
        due_only = bool(st.session_state.get(common.UPCOMING_DUE_FILTER_KEY))
        if due_only:
            st.caption('Bộ lọc: Sắp đến hạn (7 ngày tới, quá hạn xếp đầu).')
            st.button('Xóa bộ lọc', key='tm_wi_clear_due_filter', on_click=_clear_due_filter)
        q, state, assignee, cycle, prio = _filters(wi)
        needle = fold(q) if q else ''
        due_ids = ({item.work_item_id for item in upcoming_due(wi, wi.actor.project_id, today_clock())}
                   if due_only else None)
        items = []
        for w in sorted(wi.items, key=lambda w: (w.state_id in wi.done_state_ids, w.work_item_id)):
            if due_ids is not None and w.work_item_id not in due_ids:
                continue
            if needle and needle not in fold(w.title) and needle not in fold(w.work_item_id):
                continue
            if state != ALL and w.state_id != state:
                continue
            if (assignee == NONE and w.assignee_ids) or (assignee not in (ALL, NONE) and assignee not in w.assignee_ids):
                continue
            if (cycle == NONE and w.cycle_id) or (cycle not in (ALL, NONE) and w.cycle_id != cycle):
                continue
            if prio != ALL and (w.priority.value if w.priority else None) != prio:
                continue
            items.append(w)
        states, cycles = dict(wi.states), dict(wi.cycles)
        rows = []
        for w in items[:MAX_ROWS]:
            closed = w.state_id in wi.done_state_ids
            overdue = bool(w.due_date and not closed and is_due_date_in_past(w.due_date, now=now))
            st_name = states.get(w.state_id or '', w.state_id or '—')
            labels = ' '.join(ui.badge(wi.labels.get(lid, lid), 'gray') for lid in w.label_ids[:3])
            who = ', '.join(wi.members.get(m, m) for m in w.assignee_ids)
            due = ui.esc(common.fmt_date(w.due_date))
            if overdue:
                due = f'<span style="color:#C93338;font-weight:600">{due} · quá hạn</span>'
            src = (ui.badge(f'Executor MOCK · {wi.created_by_action[w.work_item_id]}', 'violet')
                   if w.work_item_id in wi.created_by_action else '<span class="tm-cell-muted">Seed</span>')
            rows.append([
                f'<span class="tm-cell-muted">{ui.esc(w.work_item_id)}</span>',
                f'<div class="tm-cell-title">{ui.esc(w.title)}</div><div style="margin-top:.25rem">{labels}</div>',
                ui.badge(st_name, 'green' if closed else ('blue' if 'progress' in fold(st_name) else 'gray'), dot=True),
                ui.priority_badge(w.priority),
                ui.esc(who) if who else ui.badge('Chưa giao', 'orange'),
                ui.esc(cycles.get(w.cycle_id, w.cycle_id) if w.cycle_id else '—'),
                due, src])
        ui.html(f'<div class="tm-status-row" style="margin:.2rem 0 .6rem"><span>Hiển thị <b>{len(rows)}</b> / '
                f'{len(items)} khớp bộ lọc · tổng <b>{len(wi.items)}</b> Work Item</span>'
                f'<span>Nguồn <b>{ui.esc(wi.provenance)}</b></span></div>')
        ui.html(ui.table(['ID', 'Tiêu đề', 'Trạng thái', 'Priority', 'Người được giao', 'Cycle', 'Hạn chót', 'Nguồn'],
                         rows, empty_text='Không có Work Item khớp bộ lọc.'))
        if len(items) > MAX_ROWS:
            st.caption(f'Chỉ hiển thị {MAX_ROWS} dòng đầu — thu hẹp bộ lọc để xem thêm.')


def _clear_due_filter() -> None:
    st.session_state[common.UPCOMING_DUE_FILTER_KEY] = False
    st.session_state[common.WORK_ITEM_SEARCH_KEY] = ''
    for key in (common.WORK_ITEM_STATE_KEY, common.WORK_ITEM_ASSIGNEE_KEY,
                common.WORK_ITEM_CYCLE_KEY, common.WORK_ITEM_PRIORITY_KEY):
        st.session_state[key] = ALL


# ----------------------------------------------------------------------------- form đề xuất

def _preview(payload) -> None:
    st.caption('Chỉ XEM TRƯỚC — chưa gửi, chưa tạo ProposedAction, không ghi gì. Payload hợp lệ theo Schema D0 '
               'v1.2.0 (sẽ là `ProposedAction.payload` khi có entrypoint tích hợp):')
    st.json(payload.model_dump(mode='json'))


def _validation_error(e: ValidationError) -> None:
    msgs = '; '.join(f'{".".join(str(x) for x in err["loc"]) or "payload"}: {err["msg"]}' for err in e.errors())
    st.error(f'Payload không hợp lệ theo schema — {common.md_inline(msgs)}')


def _blocked_note(op: str) -> None:
    """Trạng thái chưa khả dụng — luôn hiển thị cạnh form để không ai hiểu nhầm là đã gửi."""
    extra = ''
    if op == 'CREATE':
        extra = (' Muốn tạo Work Item trong demo: mô tả yêu cầu cho Agent ở <b>AI Workspace</b> (F05), rồi bổ sung '
                 'mô tả / tiêu chí chấp nhận bằng <b>Sửa đề xuất (EDIT)</b> ở Phê duyệt — đường EDIT gửi payload có '
                 'cấu trúc nên giữ nguyên dữ liệu.')
    ui.html(ui.note(f'<b>{ui.esc(op)} từ form chưa khả dụng (BLOCKED — chờ tích hợp).</b> Form chỉ kiểm tra và xem '
                    f'trước payload — không gửi, không tạo đề xuất, không ghi gì.{extra}<br>'
                    f'<b>Dependency:</b> {ui.esc(DEPENDENCIES[op])}', 'warn', 'alert'))


def _buttons(op: str) -> bool:
    """Nút kiểm tra (hoạt động) + nút gửi (luôn khóa). Trả về True nếu bấm kiểm tra."""
    b1, b2 = st.columns(2)
    check = b1.form_submit_button(CHECK_LABEL, width='stretch')
    b2.form_submit_button(SUBMIT_LABEL[op], type='primary', width='stretch', disabled=True,
                          help='Chưa có entrypoint backend có cấu trúc — xem Dependency bên dưới.')
    return check


def _item_options(wi: WorkItemsView) -> tuple[list[str], dict[str, str]]:
    labels = {w.work_item_id: f'{w.work_item_id} — {w.title[:70]}' for w in wi.items}
    return list(labels), labels


def build_create_payload(*, title: str, desc: str, ac: str, prio: str, due: object, assignee: str,
                         cycle: str) -> CreateWorkItemPayload:
    """Giá trị form → CreateWorkItemPayload. Giữ NGUYÊN description và acceptance_criteria (mỗi dòng một tiêu chí)."""
    return CreateWorkItemPayload(
        title=title.strip(), description=desc.strip() or None,
        acceptance_criteria=[x.strip() for x in ac.splitlines() if x.strip()] or None,
        priority=None if prio == NONE else Priority(prio), due_date=due if isinstance(due, date) else None,
        assignee_ids=None if assignee == NONE else [assignee], cycle_id=None if cycle == NONE else cycle)


def _create_form(wi: WorkItemsView) -> None:
    members = dict(wi.assignable_members)
    cycles = dict(wi.cycles)
    with st.form('tm_wi_create_form', border=False):
        title = st.text_input('Tiêu đề *', key='tm_wi_c_title')
        desc = st.text_area('Mô tả', key='tm_wi_c_desc')
        ac = st.text_area('Tiêu chí chấp nhận (mỗi dòng một tiêu chí)', key='tm_wi_c_ac')
        c1, c2 = st.columns(2)
        prio = c1.selectbox('Priority', [NONE, *[p.value for p in Priority]], key='tm_wi_c_prio',
                            format_func=lambda x: '(không đặt)' if x == NONE else x)
        due = c2.date_input('Hạn chót', value=None, format='DD/MM/YYYY', key='tm_wi_c_due')
        assignee = c1.selectbox('Người được giao (tối đa 1 — D17)', [NONE, *members], key='tm_wi_c_assignee',
                                format_func=lambda x: '(chưa giao)' if x == NONE else members[x])
        cycle = c2.selectbox('Cycle', [NONE, *cycles], key='tm_wi_c_cycle',
                             format_func=lambda x: '(không gắn Cycle)' if x == NONE else cycles[x])
        check = _buttons('CREATE')
    _blocked_note('CREATE')
    if not check:
        return
    try:
        _preview(build_create_payload(title=title, desc=desc, ac=ac, prio=prio, due=due, assignee=assignee,
                                      cycle=cycle))
    except ValidationError as e:
        _validation_error(e)


def _update_form(wi: WorkItemsView) -> None:
    ids, labels = _item_options(wi)
    if not ids:
        st.info('Không có Work Item để cập nhật.')
        return
    label_names = dict(wi.labels)
    with st.form('tm_wi_update_form', border=False):
        wid = st.selectbox('Work Item *', ids, format_func=lambda x: labels[x], key='tm_wi_u_item')
        st.caption('Chỉ trường được tick mới nằm trong patch (trường không tick = giữ nguyên). UPDATE không có '
                   'người được giao / Cycle — dùng ASSIGN / ATTACH_CYCLE (D28).')
        c1, c2 = st.columns([1, 3])
        use_title = c1.checkbox('Sửa tiêu đề', key='tm_wi_u_use_title')
        title = c2.text_input('Tiêu đề mới', key='tm_wi_u_title')
        use_desc = c1.checkbox('Sửa mô tả', key='tm_wi_u_use_desc')
        desc = c2.text_area('Mô tả mới (để trống = xóa)', key='tm_wi_u_desc')
        use_ac = c1.checkbox('Sửa tiêu chí', key='tm_wi_u_use_ac')
        ac = c2.text_area('Tiêu chí chấp nhận (mỗi dòng một tiêu chí; để trống = xóa)', key='tm_wi_u_ac')
        use_prio = c1.checkbox('Sửa priority', key='tm_wi_u_use_prio')
        prio = c2.selectbox('Priority mới', [NONE, *[p.value for p in Priority]], key='tm_wi_u_prio',
                            format_func=lambda x: '(xóa priority)' if x == NONE else x)
        use_due = c1.checkbox('Sửa hạn chót', key='tm_wi_u_use_due')
        due = c2.date_input('Hạn chót mới (để trống = xóa)', value=None, format='DD/MM/YYYY', key='tm_wi_u_due')
        use_labels = c1.checkbox('Sửa labels', key='tm_wi_u_use_labels')
        lbls = c2.multiselect('Labels (để trống = bỏ hết)', list(label_names), key='tm_wi_u_labels',
                              format_func=lambda x: label_names[x])
        check = _buttons('UPDATE')
    _blocked_note('UPDATE')
    if not check:
        return
    fields: dict = {}
    if use_title:
        fields['title'] = title.strip()
    if use_desc:
        fields['description'] = desc.strip() or None
    if use_ac:
        fields['acceptance_criteria'] = [x.strip() for x in ac.splitlines() if x.strip()] or None
    if use_prio:
        fields['priority'] = None if prio == NONE else Priority(prio)
    if use_due:
        fields['due_date'] = due if isinstance(due, date) else None
    if use_labels:
        fields['label_ids'] = list(lbls)
    if not fields:
        st.error('Hãy tick ít nhất một trường cần sửa (UPDATE phải có ít nhất một trường patch).')
        return
    try:
        _preview(UpdateWorkItemPayload(work_item_id=wid, **fields))
    except ValidationError as e:
        _validation_error(e)


def _assign_form(wi: WorkItemsView) -> None:
    ids, labels = _item_options(wi)
    members = dict(wi.assignable_members)
    if not ids or not members:
        st.info('Không có Work Item hoặc thành viên đủ điều kiện.')
        return
    with st.form('tm_wi_assign_form', border=False):
        wid = st.selectbox('Work Item *', ids, format_func=lambda x: labels[x], key='tm_wi_a_item')
        mid = st.selectbox('Giao cho (tối đa 1 người — D17) *', list(members), format_func=lambda x: members[x],
                           key='tm_wi_a_member')
        st.caption('Gợi ý người (F03) chỉ xuất hiện khi Agent gọi F03 cho Work Item chưa giao trong AI Workspace. '
                   'Không tự động giao việc.')
        check = _buttons('ASSIGN')
    _blocked_note('ASSIGN')
    if check:
        try:
            _preview(AssignPayload(work_item_id=wid, assignee_ids=[mid]))
        except ValidationError as e:
            _validation_error(e)


def _cycle_form(wi: WorkItemsView) -> None:
    ids, labels = _item_options(wi)
    cycles = dict(wi.cycles)
    if not ids or not cycles:
        st.info('Không có Work Item hoặc Cycle.')
        return
    with st.form('tm_wi_cycle_form', border=False):
        wid = st.selectbox('Work Item *', ids, format_func=lambda x: labels[x], key='tm_wi_y_item')
        cid = st.selectbox('Cycle *', list(cycles), format_func=lambda x: cycles[x], key='tm_wi_y_cycle')
        st.caption('Gắn Cycle cần Owner/role có thẩm quyền duyệt (§6.2).')
        check = _buttons('ATTACH_CYCLE')
    _blocked_note('ATTACH_CYCLE')
    if check:
        try:
            _preview(AttachCyclePayload(work_item_id=wid, cycle_id=cid))
        except ValidationError as e:
            _validation_error(e)


def _forms_tab(wi: WorkItemsView) -> None:
    with ui.card('wi_forms'):
        ui.html(ui.card_head('Đề xuất thay đổi Work Item', 'edit',
                             sub='Form không ghi Plane. Khi tích hợp xong, mọi thay đổi là ProposedAction và phải '
                                 'được phê duyệt theo quy trình dưới đây. Hiện tại: chỉ kiểm tra / xem trước payload.'))
        ui.html(ui.steps([('Form', 'done'), ('ProposedAction', 'skip'), ('F07 validate', 'skip'),
                          ('F06 phê duyệt', 'skip'), ('F07 revalidate', 'skip'), ('F08 Executor', 'skip'),
                          ('Read-back', 'skip')]))
        op = st.segmented_control('Thao tác', list(OPS), default='CREATE', key=OP_KEY,
                                  label_visibility='collapsed') or 'CREATE'
        {'CREATE': _create_form, 'UPDATE': _update_form, 'ASSIGN': _assign_form, 'ATTACH_CYCLE': _cycle_form}[op](wi)


def render() -> None:
    actor = common.require_actor()
    plane_label = 'Plane live' if common.is_live_plane() else 'Plane MOCK'
    layout.page_header(actor, 'Work Items', f'Danh sách Work Item của dự án ({plane_label}, chỉ đọc) và đề xuất thay đổi '
                                             'qua quy trình phê duyệt.')
    try:
        wi = common.get_backend().get_work_items_view(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    if not wi.read_complete:
        ui.html(ui.note('<b>Dữ liệu Plane đọc chưa đầy đủ</b> (complete=false) — không kết luận Work Item “không có”.',
                        'warn', 'alert'))
    t_list, t_forms = st.tabs([f'Danh sách ({len(wi.items)})', 'Đề xuất thay đổi'])
    with t_list:
        _list_tab(wi)
    with t_forms:
        _forms_tab(wi)
