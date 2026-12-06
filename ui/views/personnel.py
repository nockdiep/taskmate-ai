"""Project roster and F03 personnel-profile management."""
from __future__ import annotations

import logging
import sqlite3
import uuid
from datetime import datetime, timezone

import streamlit as st
from pydantic import ValidationError

from f03.skill_import import stable_skill_id
from shared.models import EvidenceRef, SkillLevel, SkillProfile, SkillProvenance, WorkItemSummary
from ui.demo_backend import BackendError
from ui.services.personnel_store import (
    PersonnelProfileStore,
    PersonnelStoreError,
    ProfessionalProfile,
    personnel_store_path,
)
from ui.services.text import fold
from ui.views import common, layout
from ui.views import ui_kit as ui

logger = logging.getLogger(__name__)

SEARCH_KEY = 'tm_personnel_search'
STATUS_KEY = 'tm_personnel_status'


@st.cache_resource(show_spinner=False)
def _store(path: str) -> PersonnelProfileStore:
    return PersonnelProfileStore(path)


def _provenance_label(value: str) -> str:
    return 'Đã xác minh' if value == SkillProvenance.VERIFIED.value else 'Tự khai'


def _level_label(value: str) -> str:
    return {
        'BEGINNER': 'Cơ bản', 'INTERMEDIATE': 'Trung bình',
        'ADVANCED': 'Nâng cao', 'EXPERT': 'Chuyên gia',
    }.get(value, value)


def _new_evidence(project_id: str, excerpt: str, provenance: str) -> EvidenceRef:
    return EvidenceRef(
        kind='OTHER',
        source_id=f'PERSONNEL-{uuid.uuid4()}',
        project_id=project_id,
        excerpt=excerpt.strip(),
        provenance=provenance,
        captured_at=datetime.now(timezone.utc),
    )


def _new_work_item_evidence(item: WorkItemSummary) -> EvidenceRef:
    excerpt = item.title
    if item.description:
        excerpt += '\n' + item.description[:600]
    excerpt += f'\nTrạng thái Plane: {item.state_group or "chưa xác định"}'
    return EvidenceRef(
        kind='PLANE_WORK_ITEM',
        source_id=item.work_item_id,
        project_id=item.project_id,
        excerpt=excerpt,
        provenance='plane_read',
        captured_at=datetime.now(timezone.utc),
    )


def _evidence_input(member, items: list[WorkItemSummary], *, key: str) -> tuple[str, WorkItemSummary | None]:
    options = ['OTHER', *[item.work_item_id for item in items]]
    source = st.selectbox(
        'Nguồn bằng chứng bổ sung',
        options,
        format_func=lambda value: 'Ghi chú / chứng chỉ / đánh giá' if value == 'OTHER'
        else next((item.title for item in items if item.work_item_id == value), value),
        key=f'{key}_evidence_source',
    )
    if source == 'OTHER':
        return st.text_area(
            'Mô tả bằng chứng',
            key=f'{key}_evidence_text',
            placeholder='Ví dụ: chứng chỉ, sản phẩm đã làm hoặc xác nhận của quản lý…',
        ), None
    selected = next((item for item in items if item.work_item_id == source), None)
    if selected is None or member.member_id not in selected.assignee_ids:
        raise PersonnelStoreError('Work Item bằng chứng không thuộc thành viên này.')
    st.caption('Work Item được lấy từ Plane và có thành viên này trong danh sách người phụ trách.')
    return '', selected


def _save_role(
    store: PersonnelProfileStore,
    member,
    *,
    editor_id: str,
    role: str,
    provenance: str,
    evidence_text: str,
    existing: ProfessionalProfile | None,
) -> None:
    evidence = list(existing.evidence) if existing else []
    if evidence_text.strip():
        evidence.append(_new_evidence(member.project_id, evidence_text, provenance))
    store.save_professional_profile(
        project_id=member.project_id,
        member_id=member.member_id,
        professional_role=role,
        provenance=provenance,
        evidence=evidence,
        updated_by=editor_id,
        updated_at=datetime.now(timezone.utc),
    )


def _role_editor(store: PersonnelProfileStore, member, *, can_edit: bool, editor_id: str) -> None:
    profile = store.get_professional_profile(member.project_id, member.member_id)
    if not can_edit:
        if profile:
            ui.html(f'<div class="tm-personnel-role">{ui.badge("Vai trò chuyên môn", "blue")} '
                    f'<strong>{ui.esc(profile.professional_role)}</strong> '
                    f'{ui.badge(_provenance_label(profile.provenance), "green" if profile.provenance == "verified" else "orange")}</div>')
            for item in profile.evidence:
                if item.excerpt:
                    st.caption(f'Bằng chứng: {common.md_inline(item.excerpt)}')
        else:
            st.caption('Chưa có vai trò chuyên môn Taskmate.')
        return

    key = ui.safe_key(member.project_id, member.member_id)
    with st.form(key=f'tm_personnel_role_form_{key}', border=False):
        role = st.text_input(
            'Vai trò/chuyên môn',
            value=profile.professional_role if profile else '',
            placeholder='Ví dụ: Backend Engineer, QA, Product Designer',
        )
        provenance = st.selectbox(
            'Trạng thái thông tin',
            [SkillProvenance.SELF_REPORTED.value, SkillProvenance.VERIFIED.value],
            index=1 if profile and profile.provenance == SkillProvenance.VERIFIED.value else 0,
            format_func=_provenance_label,
            key=f'tm_personnel_role_provenance_{key}',
        )
        evidence_text = st.text_area(
            'Bằng chứng hoặc ghi chú xác minh',
            placeholder='Nguồn xác nhận vai trò, chứng chỉ hoặc ghi chú của quản lý…',
            key=f'tm_personnel_role_evidence_{key}',
            help='Bằng chứng cũ được giữ lại; nội dung mới sẽ được bổ sung.',
        )
        save = st.form_submit_button('Lưu vai trò', type='primary', icon=':material/save:')
    if not save:
        if profile:
            for item in profile.evidence:
                if item.excerpt:
                    st.caption(f'Bằng chứng đã lưu: {common.md_inline(item.excerpt)}')
        return
    try:
        _save_role(store, member, editor_id=editor_id, role=role, provenance=provenance,
                   evidence_text=evidence_text, existing=profile)
        st.success('Đã lưu vai trò chuyên môn.')
        st.rerun()
    except PersonnelStoreError as exc:
        st.error(str(exc))


def _skill_editor(
    store: PersonnelProfileStore,
    member,
    profile: SkillProfile,
    *,
    can_edit: bool,
    work_items: list[WorkItemSummary],
) -> None:
    key = ui.safe_key(member.project_id, member.member_id, profile.skill_id)
    with st.expander(f'{profile.skill} · {_level_label(profile.level.value)} · '
                     f'{_provenance_label(profile.provenance.value)}'):
        for evidence in profile.evidence:
            if evidence.excerpt:
                st.caption(f'Bằng chứng ({evidence.kind}): {common.md_inline(evidence.excerpt)}')
        if not can_edit:
            return
        levels = [item.value for item in SkillLevel if item != SkillLevel.UNSPECIFIED]
        level_index = levels.index(profile.level.value) if profile.level.value in levels else 0
        with st.form(key=f'tm_personnel_skill_edit_{key}', border=False):
            skill = st.text_input('Kỹ năng', value=profile.skill, key=f'tm_personnel_skill_name_{key}')
            level = st.selectbox(
                'Mức độ', levels,
                index=level_index,
                format_func=_level_label,
                key=f'tm_personnel_skill_level_{key}',
            )
            provenance = st.selectbox(
                'Nguồn hồ sơ',
                [SkillProvenance.SELF_REPORTED.value, SkillProvenance.VERIFIED.value],
                index=1 if profile.provenance == SkillProvenance.VERIFIED else 0,
                format_func=_provenance_label,
                key=f'tm_personnel_skill_source_{key}',
            )
            evidence_text, evidence_item = _evidence_input(
                member, work_items, key=f'tm_personnel_skill_{key}')
            save = st.form_submit_button('Lưu kỹ năng', type='primary', icon=':material/save:')
        if save:
            evidence = list(profile.evidence)
            if evidence_text.strip():
                evidence.append(_new_evidence(member.project_id, evidence_text, provenance))
            if evidence_item is not None:
                evidence.append(_new_work_item_evidence(evidence_item))
            if provenance == SkillProvenance.VERIFIED.value and not evidence:
                st.error('Kỹ năng đã xác minh cần ít nhất một bằng chứng.')
            else:
                try:
                    updated = SkillProfile(
                        skill_id=profile.skill_id, member_id=member.member_id,
                        project_id=member.project_id, skill=skill, level=level,
                        evidence=evidence, provenance=provenance, updated_at=datetime.now(timezone.utc),
                    )
                    store.save_skill(updated, display_name=member.preferred_name,
                                     plane_role=member.role, eligible=member.eligible)
                    st.success('Đã cập nhật kỹ năng.')
                    st.rerun()
                except (PersonnelStoreError, ValidationError) as exc:
                    st.error(str(exc))

        confirm_key = f'tm_personnel_delete_confirm_{key}'
        if st.session_state.get(confirm_key):
            st.warning('Kỹ năng sẽ bị xóa khỏi hồ sơ đang dùng cho các gợi ý F03.')
            yes, no = st.columns(2)
            with yes:
                if st.button('Xác nhận xóa', key=f'tm_personnel_delete_yes_{key}', type='primary'):
                    try:
                        store.delete_skill(member.project_id, member.member_id, profile.skill_id)
                        st.session_state.pop(confirm_key, None)
                        st.success('Đã xóa kỹ năng.')
                        st.rerun()
                    except PersonnelStoreError as exc:
                        st.error(str(exc))
            with no:
                if st.button('Hủy', key=f'tm_personnel_delete_no_{key}'):
                    st.session_state.pop(confirm_key, None)
                    st.rerun()
        elif st.button('Xóa kỹ năng', key=f'tm_personnel_delete_{key}',
                       icon=':material/delete:', type='secondary'):
            st.session_state[confirm_key] = True
            st.rerun()


def _add_skill(
    store: PersonnelProfileStore,
    member,
    *,
    can_edit: bool,
    work_items: list[WorkItemSummary],
) -> None:
    if not can_edit:
        return
    key = ui.safe_key(member.project_id, member.member_id)
    with st.expander('Thêm kỹ năng', expanded=False):
        with st.form(key=f'tm_personnel_skill_add_{key}', border=False):
            skill = st.text_input('Tên kỹ năng *', placeholder='Ví dụ: Python, Phân tích dữ liệu')
            level = st.selectbox(
                'Mức độ', [item.value for item in SkillLevel if item != SkillLevel.UNSPECIFIED],
                format_func=_level_label,
                key=f'tm_personnel_skill_add_level_{key}',
            )
            provenance = st.selectbox(
                'Nguồn hồ sơ',
                [SkillProvenance.SELF_REPORTED.value, SkillProvenance.VERIFIED.value],
                format_func=_provenance_label,
                key=f'tm_personnel_skill_add_source_{key}',
            )
            evidence_text, evidence_item = _evidence_input(
                member, work_items, key=f'tm_personnel_skill_add_{key}')
            save = st.form_submit_button('Thêm kỹ năng', type='primary', icon=':material/add:')
        if not save:
            return
        if not skill.strip():
            st.error('Hãy nhập tên kỹ năng.')
            return
        evidence = [_new_evidence(member.project_id, evidence_text, provenance)] if evidence_text.strip() else []
        if evidence_item is not None:
            evidence.append(_new_work_item_evidence(evidence_item))
        if provenance == SkillProvenance.VERIFIED.value and not evidence:
            st.error('Kỹ năng đã xác minh cần ít nhất một bằng chứng.')
            return
        try:
            profile = SkillProfile(
                skill_id=stable_skill_id(member.member_id, skill),
                member_id=member.member_id,
                project_id=member.project_id,
                skill=skill.strip(),
                level=level,
                evidence=evidence,
                provenance=provenance,
                updated_at=datetime.now(timezone.utc),
            )
            store.save_skill(profile, display_name=member.preferred_name,
                             plane_role=member.role, eligible=member.eligible)
            st.success('Đã thêm kỹ năng.')
            st.rerun()
        except (PersonnelStoreError, ValidationError) as exc:
            st.error(str(exc))


def _matches(member, query: str, role: ProfessionalProfile | None) -> bool:
    text = ' '.join((member.preferred_name, member.member_id, member.role,
                     role.professional_role if role else ''))
    return not query or fold(query) in fold(text)


def render() -> None:
    actor = common.current_actor()
    all_projects = common.is_all_scope()
    layout.page_header(
        actor, 'Nhân sự',
        'Hồ sơ kỹ năng và bằng chứng hỗ trợ Agent F03 khi gợi ý người phụ trách. '
        'Vai trò và kỹ năng được lưu riêng theo từng project.',
        icon_name='user',
        actions=[{'label': 'Làm mới', 'key': 'tm_personnel_refresh', 'icon': 'refresh',
                  'on_click': lambda: st.session_state.pop(SEARCH_KEY, None)}],
    )
    if not common.is_agent_backend():
        st.info('Quản lý hồ sơ và kết nối F03 khả dụng trong chế độ Agent. Chế độ Demo chỉ dùng dữ liệu mô phỏng.')
        return
    backend = common.get_backend()
    groups = []
    if all_projects:
        member_token = common.member_token()
        if not member_token:
            st.info('Hãy đăng nhập workspace để xem nhân sự trong các project bạn có quyền truy cập.')
            return
        try:
            workspace = backend.get_personnel_workspace_rosters(member_token)
        except BackendError as exc:
            common.handle_error(exc)
            return
        if workspace.directory_error:
            st.warning('Chưa đọc được đầy đủ danh sách project từ Plane; các project chưa xác minh sẽ không được hiển thị.')
        elif not workspace.names_complete:
            st.warning('Danh sách tên project chưa đầy đủ; một số project có thể chưa được liệt kê.')
        if workspace.unverified:
            st.warning(
                f'{len(workspace.unverified)} project chưa xác minh được roster/quyền truy cập; '
                'danh sách nhân sự của các project đó đã được ẩn.'
            )
        for item in workspace.projects:
            groups.append({
                'project_id': item.project.project_id,
                'project_name': item.project.name,
                'taskmate_role': item.project.taskmate_role.value,
                'members': item.members,
                'roster_complete': item.roster_complete,
                'work_items': item.work_items,
                'work_items_complete': item.work_items_complete,
            })
        editor_id = workspace.member.member_id
        if any(not item['work_items_complete'] for item in groups):
            st.warning('Một số project chưa đọc đủ Work Item; không thể liên kết Work Item làm bằng chứng tại đó.')
    else:
        if actor is None:
            return
        try:
            roster = backend.get_personnel_roster(common.token())
        except BackendError as exc:
            common.handle_error(exc)
            return
        if not roster.complete:
            st.warning('Plane chưa trả đủ danh sách thành viên. Hồ sơ chỉ đọc được; hãy làm mới sau khi dữ liệu đầy đủ.')
        try:
            wi_view = backend.get_work_items_view(common.token())
            work_items_complete = wi_view.read_complete
            work_items = wi_view.items if work_items_complete else []
            if not work_items_complete:
                st.warning('Danh sách Work Item chưa đầy đủ; chỉ có thể thêm bằng chứng dạng ghi chú, không thể liên kết Work Item.')
        except BackendError as exc:
            if exc.error.code.value == 'AUTH_FAILED':
                common.handle_error(exc)
                return
            work_items_complete = False
            work_items = []
            st.warning('Chưa đọc được Work Item Plane; có thể quản lý hồ sơ nhưng không thể liên kết Work Item làm bằng chứng.')
        groups.append({
            'project_id': actor.project_id,
            'project_name': actor.project_name,
            'taskmate_role': actor.taskmate_role.value,
            'members': [member for member in roster.items if member.project_id == actor.project_id],
            'roster_complete': roster.complete,
            'work_items': work_items,
            'work_items_complete': work_items_complete,
        })
        editor_id = actor.plane_member_id

    if not groups:
        st.info('Chưa có project nào được xác minh quyền truy cập để hiển thị danh sách nhân sự.')
        return
    try:
        store = _store(str(personnel_store_path()))
        profiles = {}
        members = []
        work_items_by_member = {}
        for group in groups:
            project_id = group['project_id']
            for member in group['members']:
                scope = (project_id, member.member_id)
                members.append((group, member))
                profiles[scope] = (
                    store.get_professional_profile(project_id, member.member_id),
                    store.list_skills(project_id, member.member_id),
                )
                work_items_by_member[scope] = [
                    item for item in group['work_items']
                    if group['work_items_complete']
                    and item.project_id == project_id
                    and member.member_id in item.assignee_ids
                ]
    except (PersonnelStoreError, OSError, sqlite3.Error):
        logger.exception('Could not load personnel profiles')
        st.error('Không thể đọc hồ sơ Nhân sự từ cơ sở dữ liệu Taskmate.')
        return

    total_skills = sum(len(skills) for _, skills in profiles.values())
    verified_skills = sum(
        1 for _, skills in profiles.values()
        for skill in skills if skill.provenance == SkillProvenance.VERIFIED
    )
    unique_members = len({member.member_id for _, member in members})
    with st.container(key='tm_personnel_metrics'):
        columns = st.columns(4)
        columns[0].metric('Nhân viên', unique_members)
        columns[1].metric('Hồ sơ theo project', sum(bool(role or skills) for role, skills in profiles.values()))
        columns[2].metric('Kỹ năng đã xác minh', verified_skills)
        columns[3].metric('Tổng kỹ năng', total_skills)

    if all_projects:
        st.caption('Một thành viên thuộc nhiều project sẽ xuất hiện trong từng nhóm; hồ sơ của mỗi project được quản lý riêng.')
    search_col, status_col = st.columns([2, 1])
    query = search_col.text_input('Tìm thành viên', key=SEARCH_KEY, placeholder='Tên, ID hoặc chuyên môn')
    status_filter = status_col.selectbox(
        'Trạng thái Plane', ['Tất cả', 'Đủ điều kiện giao việc', 'Không đủ điều kiện'],
        key=STATUS_KEY,
    )
    filtered = []
    for group, member in members:
        role, skills = profiles[(group['project_id'], member.member_id)]
        if status_filter == 'Đủ điều kiện giao việc' and not member.eligible:
            continue
        if status_filter == 'Không đủ điều kiện' and member.eligible:
            continue
        if _matches(member, query, role):
            filtered.append((group, member))
    if not filtered:
        st.info('Không tìm thấy thành viên phù hợp với bộ lọc.')
        return
    owner_projects = {
        group['project_id'] for group, _ in filtered
        if group['taskmate_role'] == 'OWNER' and group['roster_complete']
    }
    if not owner_projects:
        st.info('Bạn có thể xem hồ sơ. Chỉ Owner mới được thêm hoặc sửa thông tin nhân sự.')
    elif any(group['taskmate_role'] != 'OWNER' for group, _ in filtered):
        st.info('Bạn chỉ có thể chỉnh sửa hồ sơ trong project mà bạn là Owner.')
    for group in groups:
        group_members = [
            member for candidate_group, member in filtered
            if candidate_group['project_id'] == group['project_id']
        ]
        if not group_members:
            continue
        if all_projects:
            st.subheader(common.md_inline(group['project_name']))
        for member in group_members:
            project_id = group['project_id']
            role, skills = profiles[(project_id, member.member_id)]
            can_edit = bool(group['roster_complete'] and group['taskmate_role'] == 'OWNER')
            verified_count = sum(skill.provenance == SkillProvenance.VERIFIED for skill in skills)
            role_label = role.professional_role.strip() if role and role.professional_role.strip() else 'Chưa có vai trò'
            heading = f'{member.preferred_name} · {role_label} · {len(skills)} kỹ năng'
            if verified_count:
                heading += f' · {verified_count} đã xác minh'
            with st.expander(common.md_inline(heading), key=f'tm_personnel_member_{ui.safe_key(project_id, member.member_id)}'):
                ui.html(
                    f'{ui.badge(member.status, "green" if member.status.lower() == "active" else "gray")} '
                    f'{ui.badge("Đủ điều kiện" if member.eligible else "Không đủ điều kiện", "green" if member.eligible else "orange")} '
                    f'{ui.badge(f"Plane: {member.role}", "blue")}'
                )
                st.caption(f'ID Plane: {common.md_code(member.member_id)}')
                _role_editor(store, member, can_edit=can_edit, editor_id=editor_id)
                st.markdown('**Kỹ năng và bằng chứng**')
                if skills:
                    for profile in skills:
                        _skill_editor(store, member, profile, can_edit=can_edit,
                                      work_items=work_items_by_member[(project_id, member.member_id)])
                else:
                    st.caption('Chưa có kỹ năng được lưu trong Taskmate.')
                _add_skill(store, member, can_edit=can_edit,
                           work_items=work_items_by_member[(project_id, member.member_id)])
