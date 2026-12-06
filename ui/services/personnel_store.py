"""Use the existing v3 skill_profiles table; no second profile store."""
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from f03.skill_import import stable_skill_id, _INSERT
from shared.models import SkillProfile


def list_skills(path, member_id):
    return list_skills_for_members(path, [member_id]).get(member_id, [])


def list_skills_for_members(path, member_ids):
    """Read profiles by member, including skills recorded in another project."""
    ids = sorted(set(member_ids))
    profiles = defaultdict(list)
    if not ids or not path.is_file():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        for offset in range(0, len(ids), 500):
            batch = ids[offset:offset + 500]
            placeholders = ','.join('?' for _ in batch)
            rows = conn.execute(
                'SELECT skill_id, member_id, project_id, skill, level, evidence_json, provenance, updated_at '
                f'FROM skill_profiles WHERE member_id IN ({placeholders}) AND provenance != ? ORDER BY skill',
                (*batch, 'seed_demo'),
            )
            for sid, mid, pid, skill, level, evidence, provenance, updated_at in rows:
                profiles[mid].append(SkillProfile.model_validate(dict(
                    skill_id=sid, member_id=mid, project_id=pid, skill=skill, level=level,
                    evidence=json.loads(evidence), provenance=provenance, updated_at=updated_at,
                )))
    return dict(profiles)


def save_skill(path, member, skill, level, note, skill_id=None):
    now = datetime.now(timezone.utc)
    if not path.is_file():
        raise ValueError("Không tìm thấy SQLite kỹ năng.")
    with closing(sqlite3.connect(path, timeout=20)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        existing = list_skills(path, member.member_id)
        old = next((p for p in existing if p.skill_id == skill_id), None)
        if skill_id and old is None:
            raise ValueError('Kỹ năng không tồn tại.')
        sid = stable_skill_id(member.member_id, skill)
        if any(stable_skill_id(member.member_id,p.skill)==sid and p.skill_id != skill_id for p in existing):
            raise ValueError('Kỹ năng đã tồn tại.')
        if old and old.skill != skill:
            raise ValueError('Không đổi tên kỹ năng; hãy thêm kỹ năng mới.')
        collision = conn.execute('SELECT member_id FROM skill_profiles WHERE skill_id=?', (old.skill_id if old else sid,)).fetchone()
        if collision and collision[0] != member.member_id:
            raise ValueError('Mã kỹ năng bị trùng.')
        pid = old.project_id if old else member.project_id
        evidence = [e.model_dump(mode='json') for e in old.evidence] if old else []
        if note.strip():
            evidence.append(dict(kind='OTHER',source_id=old.skill_id if old else sid,project_id=member.project_id,excerpt=note.strip(),provenance='Người quản lý nhập; chưa xác minh',captured_at=now.isoformat()))
        p = SkillProfile.model_validate(dict(skill_id=old.skill_id if old else sid,member_id=member.member_id,project_id=pid,skill=skill.strip(),level=level,evidence=evidence,provenance='self_reported',updated_at=now))
        d=p.model_dump(mode='json')
        conn.execute(_INSERT,(d['skill_id'],d['member_id'],member.preferred_name,member.role,d['project_id'],d['skill'],d['level'],json.dumps(d['evidence'],ensure_ascii=False),d['provenance'],d['updated_at'],int(member.eligible)))


def delete_skill(path, member_id, skill_id):
    with closing(sqlite3.connect(path, timeout=20)) as conn, conn:
        conn.execute('DELETE FROM skill_profiles WHERE member_id=? AND skill_id=? AND provenance != ?', (member_id,skill_id,'seed_demo'))
