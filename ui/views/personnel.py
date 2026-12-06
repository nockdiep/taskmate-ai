"""Trang nhân sự và hồ sơ kỹ năng."""
from __future__ import annotations

import sqlite3

import streamlit as st
from ui.views import common, layout
from ui.demo_backend import BackendError
from ui.services.text import fold


def edit_member_profile(backend, token, m, profiles):
    mid = m.member_id

    def add_skills():
        names = st.text_area(
            "Danh sách kỹ năng",
            placeholder="Python\nSQL\nGit",
            help="Mỗi kỹ năng một dòng.",
        )

        skills = list(dict.fromkeys(
            s.strip() for s in names.splitlines()
            if s.strip()
        ))

        if skills:
            st.caption(f"{len(skills)} kỹ năng")

        if st.button("Lưu tất cả", type="primary"):
            if not skills:
                st.warning("Vui lòng nhập kỹ năng.")
                return

            existing = {
                p.skill.casefold() for p in profiles
            }

            saved = 0
            errors = []

            for skill in skills:
                if skill.casefold() in existing:
                    errors.append(f"{skill}: đã tồn tại.")
                    continue

                try:
                    backend.change_personnel_skill(
                        token,
                        m.project_id,
                        mid,
                        skill=skill,
                        level="UNSPECIFIED",
                        note="",
                    )
                    existing.add(skill.casefold())
                    saved += 1

                except (BackendError, ValueError) as exc:
                    errors.append(f"{skill}: {exc}")

            if errors:
                st.info(f"Đã lưu {saved} kỹ năng.")
                for error in errors:
                    st.warning(error)
            else:
                st.rerun()

    def manage_skills():
        if not profiles:
            st.info("Chưa có kỹ năng.")
            return

        options = {p.skill_id: p for p in profiles}

        sid = st.selectbox(
            "Chọn kỹ năng",
            options=list(options),
            format_func=lambda sid: options[sid].skill,
        )

        p = options[sid]

        for e in p.evidence:
            if e.project_id in (None, m.project_id):
                st.write(e.excerpt or e.source_id)

        note = st.text_area("Bổ sung kinh nghiệm / chứng chỉ")
        confirm = st.checkbox("Xác nhận xóa kỹ năng")

        c1, c2 = st.columns(2)

        save = c1.button("Lưu bổ sung", type="primary")
        delete = c2.button("Xóa kỹ năng", disabled=not confirm)

        if save or delete:
            try:
                backend.change_personnel_skill(
                    token,
                    m.project_id,
                    mid,
                    skill_id=p.skill_id,
                    skill=p.skill,
                    level=p.level.value,
                    note=note,
                    delete=delete,
                )
                st.rerun()

            except (BackendError, ValueError) as exc:
                st.error(str(exc))

    st.text(m.preferred_name)
    action = st.radio("Thao tác", ["Thêm kỹ năng", "Sửa / xóa kỹ năng"], horizontal=True)
    if action == "Thêm kỹ năng":
        add_skills()
    else:
        manage_skills()


def render() -> None:
    backend = common.get_backend()
    token = common.member_token()
    project_token = common.token()
    all_scope = common.is_all_scope()
    actor = None if all_scope else common.require_project()
    layout.page_header(actor, "Nhân sự", common.ALL_SCOPE_LABEL if all_scope else actor.project_name,
                       icon_name="groups")

    try:
        if common.is_workspace_mode():
            members, profiles_by_member, editable_projects, incomplete = backend.personnel_view(
                token, project_id=None if all_scope else actor.project_id,
            )
            if incomplete:
                st.warning("Một số dự án chưa tải đủ nhân sự.")
        else:
            members = backend.list_project_members(common.token())
            profiles_by_member = {}
            editable_projects = set()
    except BackendError as exc:
        common.handle_error(exc)
        return
    except (sqlite3.Error, ValueError):
        st.error("Không đọc được hồ sơ kỹ năng từ SQLite.")
        return

    render_directory(backend, token, project_token, members, profiles_by_member, editable_projects)


@st.fragment
def render_directory(backend, token, project_token, members, profiles_by_member, editable_projects) -> None:
    # Filter the current page's results. A new page run always reloads and checks access.
    if token != common.member_token() or project_token != common.token():
        st.rerun()
    if (token and common.current_member() is None) or (project_token and common.current_actor() is None):
        st.rerun()

    query = fold(
        st.text_input(
            "Tìm nhân sự",
            placeholder="Nhập tên thành viên...",
            key="tm_personnel_search",
        )
    )

    filtered = [
        m for m in sorted(
            members,
            key=lambda m: fold(m.preferred_name),
        )
        if query in fold(m.preferred_name)
        or query in fold(m.display_name or "")
    ]

    if not filtered:
        st.info("Không tìm thấy nhân sự phù hợp.")
        return

    st.caption(f"{len(filtered)} thành viên")

    @st.dialog("Chỉnh sửa hồ sơ")
    def edit(member, profiles):
        edit_member_profile(backend, token, member, profiles)

    for m in filtered:
        profiles = profiles_by_member.get(m.member_id, [])
        with st.container(border=True):
            details = st
            if m.project_id in editable_projects:
                details, actions = st.columns([5, 2], vertical_alignment="center")
                if actions.button("Chỉnh sửa hồ sơ", icon=":material/edit:",
                                  key=f"tm_personnel_edit_{m.project_id}_{m.member_id}"):
                    try:
                        backend.require_personnel_editor(token, m.project_id, m.member_id)
                    except BackendError as exc:
                        common.handle_error(exc)
                    else:
                        edit(m, profiles)
            details.markdown(f"**{common.md_inline(m.preferred_name)}**")
            if profiles:
                details.markdown(" · ".join(common.md_inline(p.skill) for p in profiles))
            else:
                details.caption("Chưa có kỹ năng.")
