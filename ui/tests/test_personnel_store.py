from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from f03.llm_client import MemberBundle, RankingRequest, _claude_user_prompt
from f03.plane_source import _load_professional_profiles, _load_skill_profiles, load_skill_profile_models
from f03.skill_import import stable_skill_id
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
