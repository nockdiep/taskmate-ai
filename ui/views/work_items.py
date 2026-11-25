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
from ui.components import ui_kit as kit
from ui.demo_backend import BackendError, WorkItemsView
from ui.services.text import fold
from ui.views import common, layout
from ui.views import ui_kit as ui
from ui.project_overview import today_clock, upcoming_due

ALL = '__all__'
NONE = '__none__'
OP_KEY = 'tm_wi_op'
ACTIVE_TAB_KEY = 'tm_wi_active_tab'
LIST_TAB = 'Danh sách'
FORMS_TAB = 'Đề xuất thay đổi'
OPS = {'CREATE': 'CREATE', 'UPDATE': 'UPDATE', 'ASSIGN': 'ASSIGN', 'ATTACH_CYCLE': 'ATTACH_CYCLE'}
OP_LABELS = {'CREATE': 'Tạo mới', 'UPDATE': 'Cập nhật', 'ASSIGN': 'Giao người phụ trách',
             'ATTACH_CYCLE': 'Gắn Sprint'}
PRIORITY_LABELS = {'urgent': 'Khẩn cấp', 'high': 'Cao', 'medium': 'Trung bình', 'low': 'Thấp'}
MAX_ROWS = 100
CHECK_LABEL = 'Kiểm tra payload'
# Nhãn nút gửi (luôn khóa): ghi rõ "chưa khả dụng" để không ai hiểu nhầm là đã gửi.
SUBMIT_LABEL = {op: f'Gửi đề xuất: {OP_LABELS[op]} (chưa khả dụng)' for op in OPS}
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
    c1, c2, c3, c4, c5 = st.columns([2.4, 1.3, 1.5, 1.4, 0.9], gap='small')
    q = c1.text_input('Tìm theo mã hoặc tên…', key=common.WORK_ITEM_SEARCH_KEY)
    states = dict(wi.states)
    state = c2.selectbox('Trạng thái', [ALL, *states], key=common.WORK_ITEM_STATE_KEY,
                         format_func=lambda x: 'Mọi trạng thái' if x == ALL else _state_label(states[x]))
    members = {mid: name for mid, name in wi.members.items()}
    assignee = c3.selectbox('Người phụ trách', [ALL, NONE, *members], key=common.WORK_ITEM_ASSIGNEE_KEY,
                            format_func=lambda x: {ALL: 'Mọi người', NONE: 'Chưa giao'}.get(x) or members[x])
    cycles = dict(wi.cycles)
    cycle = c4.selectbox('Sprint', [ALL, NONE, *cycles], key=common.WORK_ITEM_CYCLE_KEY,
                         format_func=lambda x: {ALL: 'Mọi Sprint', NONE: 'Không gắn Sprint'}.get(x) or cycles[x])
    with c5.popover('Bộ lọc khác', icon=':material/filter_list:', use_container_width=True):
        prio = st.selectbox('Mức ưu tiên', [ALL, *[p.value for p in Priority]], key=common.WORK_ITEM_PRIORITY_KEY,
                            format_func=lambda x: 'Mọi mức ưu tiên' if x == ALL else _priority_label(x))
    return q, state, assignee, cycle, prio


def _priority_label(value: object) -> str:
    key = getattr(value, 'value', value)
    return PRIORITY_LABELS.get(str(key), str(key))


def _state_label(value: str) -> str:
    folded = fold(value)
    if 'review' in folded:
        return 'Đang review'
    if any(token in folded for token in ('done', 'complete', 'closed')):
        return 'Hoàn thành'
    if 'not started' in folded or 'backlog' in folded or 'todo' in folded or 'to do' in folded:
        return 'Chưa bắt đầu'
    if any(token in folded for token in ('progress', 'doing', 'started')):
        return 'Đang làm'
    if 'unstarted' in folded:
        return 'Chưa bắt đầu'
    return value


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
            group = w.state_group
            if group is None:
                folded_state = fold(st_name)
                group = ('completed' if closed else 'started' if 'progress' in folded_state or 'doing' in folded_state
                         else 'unstarted')
            status_key = kit.work_item_status(group, st_name, w.due_date, date.today())
            status_label, status_tone = {
                'not_started': ('Chưa bắt đầu', 'neutral'),
                'in_progress': ('Đang làm', 'primary'),
                'in_review': ('Đang review', 'warning'),
                'done': ('Hoàn thành', 'success'),
                'overdue': ('Quá hạn', 'danger'),
            }.get(status_key, ('Chưa xác định', 'neutral'))
            labels = ' '.join(ui.badge(wi.labels.get(lid, lid), 'gray') for lid in w.label_ids[:3])
            who = ', '.join(wi.members.get(m, m) for m in w.assignee_ids)
            due = ui.esc(common.fmt_date(w.due_date))
            if overdue:
                due = f'<span class="tm-overdue-date">{due}</span>'
            src = (ui.badge('Tạo từ đề xuất', 'violet')
                   if w.work_item_id in wi.created_by_action else '<span class="tm-cell-muted">Dữ liệu ban đầu</span>')
            priority = (ui.badge(_priority_label(w.priority), 'gray') if w.priority else '')
            rows.append([
                f'<span class="tm-cell-muted">{ui.esc(w.work_item_id)}</span>',
                f'<div class="tm-cell-title">{ui.esc(w.title)}</div><div class="tm-work-meta">'
                f'{priority} {labels} {src}</div>',
                kit.status_badge(status_label, status_tone),
                ui.esc(who) if who else ui.esc('Chưa giao'),
                '—',
                ui.esc(cycles.get(w.cycle_id, w.cycle_id) if w.cycle_id else '—'),
                due])
        ui.html(f'<div class="tm-status-row" style="margin:.2rem 0 .6rem"><span>Hiển thị <b>{len(rows)}</b> / '
                f'{len(items)} khớp bộ lọc · tổng <b>{len(wi.items)}</b> Work Item</span>'
                f'<span>Nguồn <b>{ui.esc(wi.provenance)}</b></span></div>')
        if not rows:
            kit.empty_state('Không tìm thấy Work Item', 'Thử thay đổi trạng thái, người phụ trách, Sprint hoặc từ khóa.',
                            key='work_items_filtered')
        else:
            with st.container(key='tm_work_items_table'):
                ui.html(ui.table(['Mã', 'Tên', 'Trạng thái', 'Người phụ trách', 'Điểm', 'Sprint', 'Hạn'],
                                 rows, empty_text='Không có Work Item khớp bộ lọc.'))
        if len(items) > MAX_ROWS:
            st.caption(f'Chỉ hiển thị {MAX_ROWS} dòng đầu — thu hẹp bộ lọc để xem thêm.')


def _clear_due_filter() -> None:
    st.session_state[common.UPCOMING_DUE_FILTER_KEY] = False
    st.session_state[common.WORK_ITEM_SEARCH_KEY] = ''
    for key in (common.WORK_ITEM_STATE_KEY, common.WORK_ITEM_ASSIGNEE_KEY,
                common.WORK_ITEM_CYCLE_KEY, common.WORK_ITEM_PRIORITY_KEY):
        st.session_state[key] = ALL


def _show_forms() -> None:
    st.session_state[ACTIVE_TAB_KEY] = FORMS_TAB


# ----------------------------------------------------------------------------- form đề xuất

def _preview(payload) -> None:
    st.caption('Bản xem trước hợp lệ · chưa gửi và chưa ghi dữ liệu.')
    st.json(payload.model_dump(mode='json'))


def _validation_error(e: ValidationError) -> None:
    msgs = '; '.join(f'{".".join(str(x) for x in err["loc"]) or "payload"}: {err["msg"]}' for err in e.errors())
    st.error(f'Payload không hợp lệ theo schema — {common.md_inline(msgs)}')


def _blocked_note(op: str) -> None:
    st.info(f'{OP_LABELS[op]}: chỉ kiểm tra và xem trước, chưa gửi đề xuất hoặc ghi dữ liệu.')
    with st.popover('ⓘ Vì sao chưa gửi?', key=f'tm_wi_dependency_{op}', icon=':material/info:'):
        st.markdown(f'**Trạng thái:** Chưa khả dụng cho gửi từ biểu mẫu.  \n'
                    f'**Điều kiện tích hợp:** {DEPENDENCIES[op]}')
        if op == 'CREATE':
            st.markdown('Trong demo, có thể yêu cầu tạo task ở AI Workspace rồi chỉnh sửa đề xuất tại Phê duyệt.')


def _buttons(op: str) -> bool:
    """Nút kiểm tra (hoạt động) + nút gửi (luôn khóa). Trả về True nếu bấm kiểm tra."""
    b1, b2 = st.columns(2)
    check = b1.form_submit_button(CHECK_LABEL, width='stretch')
    b2.form_submit_button(SUBMIT_LABEL[op], type='primary', width='stretch', disabled=True,
                          help='Tính năng gửi đề xuất từ biểu mẫu chưa khả dụng.')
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
        prio = c1.selectbox('Mức ưu tiên', [NONE, *[p.value for p in Priority]], key='tm_wi_c_prio',
                            format_func=lambda x: '(không đặt)' if x == NONE else _priority_label(x))
        due = c2.date_input('Hạn chót', value=None, format='DD/MM/YYYY', key='tm_wi_c_due')
        assignee = c1.selectbox('Người được giao (tối đa 1 — D17)', [NONE, *members], key='tm_wi_c_assignee',
                                format_func=lambda x: '(chưa giao)' if x == NONE else members[x])
        cycle = c2.selectbox('Sprint', [NONE, *cycles], key='tm_wi_c_cycle',
                             format_func=lambda x: '(không gắn Sprint)' if x == NONE else cycles[x])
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
        with st.popover('ⓘ Quy tắc cập nhật', key='tm_wi_update_rules', icon=':material/info:'):
            st.markdown('Chỉ trường được chọn mới nằm trong bản cập nhật; trường khác được giữ nguyên. Người phụ trách '
                        'và Sprint có thao tác riêng ở biểu mẫu tương ứng.')
        c1, c2 = st.columns([1, 3])
        use_title = c1.checkbox('Sửa tiêu đề', key='tm_wi_u_use_title')
        title = c2.text_input('Tiêu đề mới', key='tm_wi_u_title')
        use_desc = c1.checkbox('Sửa mô tả', key='tm_wi_u_use_desc')
        desc = c2.text_area('Mô tả mới (để trống = xóa)', key='tm_wi_u_desc')
        use_ac = c1.checkbox('Sửa tiêu chí', key='tm_wi_u_use_ac')
        ac = c2.text_area('Tiêu chí chấp nhận (mỗi dòng một tiêu chí; để trống = xóa)', key='tm_wi_u_ac')
        use_prio = c1.checkbox('Sửa mức ưu tiên', key='tm_wi_u_use_prio')
        prio = c2.selectbox('Mức ưu tiên mới', [NONE, *[p.value for p in Priority]], key='tm_wi_u_prio',
                            format_func=lambda x: '(xóa mức ưu tiên)' if x == NONE else _priority_label(x))
        use_due = c1.checkbox('Sửa hạn chót', key='tm_wi_u_use_due')
        due = c2.date_input('Hạn chót mới (để trống = xóa)', value=None, format='DD/MM/YYYY', key='tm_wi_u_due')
        use_labels = c1.checkbox('Sửa nhãn', key='tm_wi_u_use_labels')
        lbls = c2.multiselect('Nhãn (để trống = bỏ hết)', list(label_names), key='tm_wi_u_labels',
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
        with st.popover('ⓘ Về gợi ý người phụ trách', key='tm_wi_assign_info', icon=':material/info:'):
            st.markdown('Gợi ý người chỉ xuất hiện khi Agent kiểm tra Work Item chưa giao trong AI Workspace. '
                        'Biểu mẫu không tự động giao việc.')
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
        st.info('Không có Work Item hoặc Sprint.')
        return
    with st.form('tm_wi_cycle_form', border=False):
        wid = st.selectbox('Work Item *', ids, format_func=lambda x: labels[x], key='tm_wi_y_item')
        cid = st.selectbox('Sprint *', list(cycles), format_func=lambda x: cycles[x], key='tm_wi_y_cycle')
        with st.popover('ⓘ Quyền gắn Sprint', key='tm_wi_cycle_info', icon=':material/info:'):
            st.markdown('Thay đổi Sprint cần người có vai trò được phép duyệt.')
        check = _buttons('ATTACH_CYCLE')
    _blocked_note('ATTACH_CYCLE')
    if check:
        try:
            _preview(AttachCyclePayload(work_item_id=wid, cycle_id=cid))
        except ValidationError as e:
            _validation_error(e)


def _forms_tab(wi: WorkItemsView) -> None:
    with kit.section_card('Đề xuất thay đổi Work Item', 'Kiểm tra biểu mẫu trước khi tích hợp gửi đề xuất.',
                          key='wi_forms'):
        with st.popover('ⓘ Cách xử lý biểu mẫu', icon=':material/info:'):
            st.markdown('Biểu mẫu hiện chỉ kiểm tra và xem trước; chưa tạo đề xuất, chưa ghi Plane. Khi backend hỗ trợ, '
                        'các thay đổi cần qua kiểm tra quyền, phê duyệt, kiểm tra lại và xác nhận sau khi ghi.')
            ui.html(ui.steps([('Biểu mẫu', 'done'), ('Đề xuất', 'skip'), ('Kiểm tra', 'skip'),
                              ('Phê duyệt', 'skip'), ('Kiểm tra lại', 'skip'), ('Thực thi', 'skip'),
                              ('Xác nhận', 'skip')]))
        op = st.segmented_control('Thao tác', list(OPS), format_func=lambda x: OP_LABELS[x],
                                  default='CREATE', key=OP_KEY,
                                  label_visibility='collapsed') or 'CREATE'
        {'CREATE': _create_form, 'UPDATE': _update_form, 'ASSIGN': _assign_form, 'ATTACH_CYCLE': _cycle_form}[op](wi)


def render() -> None:
    actor = common.require_actor()
    plane_label = 'Plane live' if common.is_live_plane() else 'Plane MOCK'
    layout.page_header(
        actor, 'Work Items', f'Công việc trong dự án · {plane_label}.',
        actions=[
            {'label': 'Đề xuất thay đổi', 'key': 'tm_wi_header_propose', 'type': 'primary',
             'on_click': _show_forms, 'icon': 'edit'},
            {'label': 'ⓘ', 'key': 'tm_wi_header_info', 'icon': 'info',
             'popover': 'Danh sách chỉ đọc dữ liệu từ Plane. Các biểu mẫu chỉ kiểm tra payload; gửi đề xuất từ biểu mẫu '
                        'chưa khả dụng vì backend chưa có entrypoint phù hợp. Mọi thay đổi vẫn cần đi qua phê duyệt.'},
        ],
    )
    try:
        wi = common.get_backend().get_work_items_view(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    if not wi.read_complete:
        ui.html(ui.note('<b>Dữ liệu Plane đọc chưa đầy đủ</b> (complete=false) — không kết luận Work Item “không có”.',
                        'warn', 'alert'))
    active_tab = st.segmented_control('Nội dung', [LIST_TAB, FORMS_TAB], key=ACTIVE_TAB_KEY,
                                     default=LIST_TAB, label_visibility='collapsed')
    if active_tab == LIST_TAB:
        _list_tab(wi)
    else:
        _forms_tab(wi)
