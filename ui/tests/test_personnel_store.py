from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from f03.llm_client import MemberBundle, RankingRequest, _claude_user_prompt
from f03.plane_source import _load_professional_profiles, _load_skill_profiles, load_skill_profile_models
from f03.skill_import import project_skill_id, stable_skill_id
from shared.models import EvidenceRef, SkillProfile
from ui.services.personnel_store import PersonnelProfileStore, PersonnelStoreError


PROJECT_ID = str(uuid4())
MEMBER_ID = str(uuid4())
NOW = datetime.now(timezone.utc)


def _evidence(project_id: str, excerpt: str) -> EvidenceRef:
    return EvidenceRef(
        kind='OTHER', source_id='manager-note', project_id=project_id,
        excerpt=excerpt, provenance='manager_verified', captured_at=NOW,
    )


def test_personnel_profiles_roundtrip_into_f03_and_are_project_scoped(tmp_path):
    store = PersonnelProfileStore(tmp_path / 'f03_index.sqlite3')
    skill = SkillProfile(
        skill_id=stable_skill_id(MEMBER_ID, 'Python'),
        member_id=MEMBER_ID,
        project_id=PROJECT_ID,
        skill='Python',
        level='ADVANCED',
        evidence=[_evidence(PROJECT_ID, 'Hoàn thành backend API bằng Python.')],
        provenance='verified',
        updated_at=NOW,
    )
    store.save_skill(skill, display_name='Test member', plane_role='member', eligible=True)
    store.save_professional_profile(
        project_id=PROJECT_ID, member_id=MEMBER_ID, professional_role='Backend Engineer',
        provenance='verified', evidence=[_evidence(PROJECT_ID, 'Xác nhận từ quản lý dự án.')],
        updated_by=MEMBER_ID, updated_at=NOW,
    )

    skills, limitation = _load_skill_profiles(tmp_path / 'f03_index.sqlite3', PROJECT_ID, {MEMBER_ID})
    roles, role_limitation = _load_professional_profiles(tmp_path / 'f03_index.sqlite3', PROJECT_ID, {MEMBER_ID})
    assert limitation is None and role_limitation is None
    assert skills[MEMBER_ID][0]['skill'] == 'Python'
    assert skills[MEMBER_ID][0]['provenance'] == 'verified'
    assert roles[MEMBER_ID]['professional_role'] == 'Backend Engineer'
    assert len(load_skill_profile_models(tmp_path / 'f03_index.sqlite3', PROJECT_ID)) == 1

    prompt = _claude_user_prompt(RankingRequest(
        draft_title='Tích hợp API',
        members=[MemberBundle(
            member_id=MEMBER_ID,
            display_name='Test member',
            professional_role=roles[MEMBER_ID]['professional_role'],
            professional_role_provenance=roles[MEMBER_ID]['professional_role_provenance'],
        )],
    ))
    assert 'Backend Engineer' in prompt
    assert 'professional_role_provenance' in prompt

    assert store.list_skills('another-project', MEMBER_ID) == []
    assert store.get_professional_profile('another-project', MEMBER_ID) is None


def test_profile_deletion_removes_skill_from_f03_and_role_can_be_cleared(tmp_path):
    store = PersonnelProfileStore(tmp_path / 'f03_index.sqlite3')
    skill = SkillProfile(
        skill_id=stable_skill_id(MEMBER_ID, 'Python'), member_id=MEMBER_ID,
        project_id=PROJECT_ID, skill='Python', level='INTERMEDIATE',
        evidence=[], provenance='self_reported', updated_at=NOW,
    )
    store.save_skill(skill, display_name='Test member', plane_role='member', eligible=True)
    assert store.list_skills(PROJECT_ID, MEMBER_ID)

    store.delete_skill(PROJECT_ID, MEMBER_ID, skill.skill_id)
    assert store.list_skills(PROJECT_ID, MEMBER_ID) == []
    assert _load_skill_profiles(tmp_path / 'f03_index.sqlite3', PROJECT_ID, {MEMBER_ID}) == (
        {}, 'Kho ho so ky nang khong co ban ghi cho member cua project nay — F03 chi dua tren lich su Work Item.')

    store.save_professional_profile(
        project_id=PROJECT_ID, member_id=MEMBER_ID, professional_role='QA',
        provenance='self_reported', evidence=[], updated_by=MEMBER_ID, updated_at=NOW,
    )
    store.save_professional_profile(
        project_id=PROJECT_ID, member_id=MEMBER_ID, professional_role='',
        provenance='self_reported', evidence=[], updated_by=MEMBER_ID, updated_at=NOW,
    )
    assert store.get_professional_profile(PROJECT_ID, MEMBER_ID) is None


def test_verified_role_requires_evidence(tmp_path):
    store = PersonnelProfileStore(tmp_path / 'f03_index.sqlite3')
    with pytest.raises(PersonnelStoreError, match='cần ít nhất một bằng chứng'):
        store.save_professional_profile(
            project_id=PROJECT_ID, member_id=MEMBER_ID, professional_role='QA',
            provenance='verified', evidence=[], updated_by=MEMBER_ID, updated_at=NOW,
        )


def test_workspace_profiles_inherit_and_project_overrides_stay_scoped(tmp_path, monkeypatch):
    workspace_id = 'personnel-test-workspace'
    project_a, project_b = str(uuid4()), str(uuid4())
    monkeypatch.setenv('PLANE_WORKSPACE_SLUG', workspace_id)
    store = PersonnelProfileStore(tmp_path / 'f03_index.sqlite3')
    shared_evidence = EvidenceRef(
        kind='OTHER', source_id='certificate', project_id=None, excerpt='Chứng chỉ Python',
        provenance='self_reported', captured_at=NOW,
    )
    store.save_professional_profile(
        project_id=project_a, member_id=MEMBER_ID, professional_role='Backend Engineer',
        provenance='self_reported', evidence=[], updated_by=MEMBER_ID, updated_at=NOW, scope='workspace',
    )
    store.save_workspace_skill(
        member_id=MEMBER_ID, skill='Python', level='INTERMEDIATE', evidence=[shared_evidence],
        provenance='verified', updated_at=NOW,
    )

    role_a = store.get_professional_profile(project_a, MEMBER_ID)
    role_b = store.get_professional_profile(project_b, MEMBER_ID)
    inherited_a = store.list_effective_skills(project_a, MEMBER_ID)
    inherited_b = store.list_effective_skills(project_b, MEMBER_ID)
    assert role_a and role_a.scope == role_b.scope == 'workspace'
    assert inherited_a[0].scope == inherited_b[0].scope == 'workspace'
    assert inherited_a[0].profile.project_id == project_a
    assert inherited_b[0].profile.project_id == project_b
    assert inherited_a[0].profile.skill_id != inherited_b[0].profile.skill_id
    assert inherited_b[0].profile.evidence[0].project_id is None

    local_evidence = _evidence(project_a, 'Đã hoàn thành công việc Python trong project A.')
    override = SkillProfile(
        skill_id=project_skill_id(project_a, MEMBER_ID, 'Python'), member_id=MEMBER_ID,
        project_id=project_a, skill='Python', level='ADVANCED', evidence=[local_evidence],
        provenance='verified', updated_at=NOW,
    )
    store.save_project_skill_override(
        override, display_name='Test member', plane_role='member', eligible=True,
        shared_skill_key=inherited_a[0].shared_skill_key,
    )
    store.save_professional_profile(
        project_id=project_a, member_id=MEMBER_ID, professional_role='QA',
        provenance='self_reported', evidence=[], updated_by=MEMBER_ID, updated_at=NOW,
    )

    project_a_skills = store.list_effective_skills(project_a, MEMBER_ID)
    project_b_skills = store.list_effective_skills(project_b, MEMBER_ID)
    f03_a, limitation_a = _load_skill_profiles(
        tmp_path / 'f03_index.sqlite3', project_a, {MEMBER_ID})
    f03_b, limitation_b = _load_skill_profiles(
        tmp_path / 'f03_index.sqlite3', project_b, {MEMBER_ID})
    assert project_a_skills[0].scope == 'project_override'
    assert project_a_skills[0].profile.level.value == 'ADVANCED'
    assert project_b_skills[0].scope == 'workspace'
    assert project_b_skills[0].profile.level.value == 'INTERMEDIATE'
    assert f03_a[MEMBER_ID][0]['level'] == 'ADVANCED' and limitation_a is None
    assert f03_b[MEMBER_ID][0]['level'] == 'INTERMEDIATE' and limitation_b is None
    models_a = load_skill_profile_models(tmp_path / 'f03_index.sqlite3', project_a)
    models_b = load_skill_profile_models(tmp_path / 'f03_index.sqlite3', project_b)
    assert models_a[0].project_id == project_a
    assert models_a[0].evidence[0].project_id == project_a
    assert models_b[0].project_id == project_b
    assert models_b[0].evidence[0].project_id is None
    roles_a, _ = _load_professional_profiles(
        tmp_path / 'f03_index.sqlite3', project_a, {MEMBER_ID})
    roles_b, _ = _load_professional_profiles(
        tmp_path / 'f03_index.sqlite3', project_b, {MEMBER_ID})
    assert roles_a[MEMBER_ID]['professional_role'] == 'QA'
    assert roles_b[MEMBER_ID]['professional_role'] == 'Backend Engineer'

    store.hide_workspace_skill_in_project(project_b, MEMBER_ID, inherited_b[0].shared_skill_key)
    assert store.list_effective_skills(project_b, MEMBER_ID) == []
    hidden = store.list_hidden_workspace_skills(project_b, MEMBER_ID)
    assert [profile.skill for profile in hidden] == ['Python']
    store.delete_project_skill_override(project_b, MEMBER_ID, hidden[0].skill_key)
    assert store.list_effective_skills(project_b, MEMBER_ID)[0].scope == 'workspace'
    store.delete_project_skill_override(project_a, MEMBER_ID, inherited_a[0].shared_skill_key)
    assert store.list_effective_skills(project_a, MEMBER_ID)[0].scope == 'workspace'


def test_workspace_skill_rejects_project_evidence_and_duplicate_renames(tmp_path, monkeypatch):
    monkeypatch.setenv('PLANE_WORKSPACE_SLUG', 'personnel-test-workspace')
    store = PersonnelProfileStore(tmp_path / 'f03_index.sqlite3')
    store.save_workspace_skill(
        member_id=MEMBER_ID, skill='Python', level='INTERMEDIATE', evidence=[],
        provenance='self_reported', updated_at=NOW,
    )
    store.save_workspace_skill(
        member_id=MEMBER_ID, skill='TypeScript', level='INTERMEDIATE', evidence=[],
        provenance='self_reported', updated_at=NOW,
    )
    with pytest.raises(PersonnelStoreError, match='cùng tên'):
        store.save_workspace_skill(
            member_id=MEMBER_ID, skill='python', level='ADVANCED', evidence=[],
            provenance='self_reported', updated_at=NOW, existing_skill_key='typescript',
        )
    with pytest.raises(PersonnelStoreError, match='không thể chứa bằng chứng thuộc một project'):
        store.save_workspace_skill(
            member_id=MEMBER_ID, skill='SQL', level='ADVANCED',
            evidence=[_evidence(PROJECT_ID, 'Work Item evidence')],
            provenance='verified', updated_at=NOW,
        )
