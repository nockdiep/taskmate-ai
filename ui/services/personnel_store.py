"""SQLite persistence for workspace defaults and project-scoped personnel overrides consumed by F03."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Generator

from f03.skill_db import skill_db_path_from_env, workspace_scope_from_env
from f03.skill_import import normalize_skill_name, project_skill_id
from pydantic import ValidationError

from shared.models import EvidenceRef, SkillLevel, SkillProfile


class PersonnelStoreError(ValueError):
    """A profile is invalid, missing, or cannot be saved safely."""


@dataclass(frozen=True)
class ProfessionalProfile:
    project_id: str | None
    member_id: str
    professional_role: str
    provenance: str
    evidence: list[EvidenceRef]
    updated_by: str
    updated_at: datetime
    scope: str = "project"


@dataclass(frozen=True)
class WorkspaceSkillProfile:
    workspace_id: str
    member_id: str
    skill_key: str
    skill: str
    level: SkillLevel
    evidence: list[EvidenceRef]
    provenance: str
    updated_at: datetime


@dataclass(frozen=True)
class ScopedSkillProfile:
    profile: SkillProfile
    scope: str
    shared_skill_key: str | None = None


def personnel_store_path() -> Path:
    return skill_db_path_from_env()


class PersonnelProfileStore:
    def __init__(self, path: str | Path):
        self._path = Path(path)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._path, timeout=20)
        conn.row_factory = sqlite3.Row
        return conn

    def _initialize(self) -> None:
        with self._session() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS skill_profiles (
                    skill_id TEXT PRIMARY KEY,
                    member_id TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    role TEXT,
                    project_id TEXT NOT NULL,
                    skill TEXT NOT NULL,
                    level TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    provenance TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    eligible INTEGER NOT NULL DEFAULT 1,
                    is_a03_fixture INTEGER NOT NULL DEFAULT 0
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS member_professional_profiles (
                    project_id TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    professional_role TEXT NOT NULL,
                    provenance TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    updated_by TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (project_id, member_id)
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS workspace_member_professional_profiles (
                    workspace_id TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    professional_role TEXT NOT NULL,
                    provenance TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    updated_by TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (workspace_id, member_id)
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS workspace_skill_profiles (
                    workspace_id TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    skill_key TEXT NOT NULL,
                    skill TEXT NOT NULL,
                    level TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    provenance TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (workspace_id, member_id, skill_key)
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS project_skill_overrides (
                    workspace_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    skill_key TEXT NOT NULL,
                    action TEXT NOT NULL CHECK(action IN ('override', 'hidden')),
                    skill_id TEXT,
                    PRIMARY KEY (workspace_id, project_id, member_id, skill_key)
                )"""
            )

    @contextmanager
    def _session(self) -> Generator[sqlite3.Connection, None, None]:
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def list_skills(self, project_id: str, member_id: str) -> list[SkillProfile]:
        try:
            with self._session() as conn:
                rows = conn.execute(
                    """SELECT skill_id, member_id, project_id, skill, level, evidence_json,
                              provenance, updated_at
                       FROM skill_profiles
                       WHERE project_id=? AND member_id=? AND is_a03_fixture=0
                         AND provenance IN ('self_reported', 'verified')
                       ORDER BY skill COLLATE NOCASE""",
                    (project_id, member_id),
                ).fetchall()
            return [
                SkillProfile.model_validate({
                    "skill_id": row["skill_id"],
                    "member_id": row["member_id"],
                    "project_id": row["project_id"],
                    "skill": row["skill"],
                    "level": row["level"],
                    "evidence": json.loads(row["evidence_json"] or "[]"),
                    "provenance": row["provenance"],
                    "updated_at": row["updated_at"],
                })
                for row in rows
            ]
        except (sqlite3.Error, json.JSONDecodeError, ValueError) as exc:
            raise PersonnelStoreError("Không thể đọc hồ sơ kỹ năng từ SQLite.") from exc

    def list_workspace_skills(
        self, member_id: str, *, workspace_id: str | None = None,
    ) -> list[WorkspaceSkillProfile]:
        scope_id = workspace_id or workspace_scope_from_env()
        try:
            with self._session() as conn:
                rows = conn.execute(
                    """SELECT workspace_id, member_id, skill_key, skill, level, evidence_json,
                              provenance, updated_at
                       FROM workspace_skill_profiles
                       WHERE workspace_id=? AND member_id=? ORDER BY skill COLLATE NOCASE""",
                    (scope_id, member_id),
                ).fetchall()
            return [
                WorkspaceSkillProfile(
                    workspace_id=row["workspace_id"], member_id=row["member_id"],
                    skill_key=row["skill_key"], skill=row["skill"], level=SkillLevel(row["level"]),
                    evidence=[EvidenceRef.model_validate(item)
                              for item in json.loads(row["evidence_json"] or "[]")],
                    provenance=row["provenance"], updated_at=datetime.fromisoformat(row["updated_at"]),
                )
                for row in rows
            ]
        except (sqlite3.Error, json.JSONDecodeError, ValueError) as exc:
            raise PersonnelStoreError("Không thể đọc kỹ năng dùng chung từ SQLite.") from exc

    def get_workspace_skill(
        self, member_id: str, skill_key: str, *, workspace_id: str | None = None,
    ) -> WorkspaceSkillProfile | None:
        key = normalize_skill_name(skill_key)
        return next((profile for profile in self.list_workspace_skills(member_id, workspace_id=workspace_id)
                     if profile.skill_key == key or normalize_skill_name(profile.skill) == key), None)

    def list_hidden_workspace_skills(
        self, project_id: str, member_id: str, *, workspace_id: str | None = None,
    ) -> list[WorkspaceSkillProfile]:
        scope_id = workspace_id or workspace_scope_from_env()
        try:
            with self._session() as conn:
                rows = conn.execute(
                    """SELECT skill_key FROM project_skill_overrides
                       WHERE workspace_id=? AND project_id=? AND member_id=? AND action='hidden'""",
                    (scope_id, project_id, member_id),
                ).fetchall()
            hidden_keys = {row["skill_key"] for row in rows}
            return [profile for profile in self.list_workspace_skills(member_id, workspace_id=scope_id)
                    if profile.skill_key in hidden_keys]
        except sqlite3.Error as exc:
            raise PersonnelStoreError("Không thể đọc kỹ năng dùng chung ẩn trong project.") from exc

    def list_effective_skills(
        self, project_id: str, member_id: str, *, workspace_id: str | None = None,
    ) -> list[ScopedSkillProfile]:
        scope_id = workspace_id or workspace_scope_from_env()
        shared = self.list_workspace_skills(member_id, workspace_id=scope_id)
        project_profiles = self.list_skills(project_id, member_id)
        local_by_id = {profile.skill_id: profile for profile in project_profiles}
        local_by_key: dict[str, SkillProfile] = {}
        for profile in project_profiles:
            local_by_key.setdefault(normalize_skill_name(profile.skill), profile)
        try:
            with self._session() as conn:
                rows = conn.execute(
                    """SELECT skill_key, action, skill_id FROM project_skill_overrides
                       WHERE workspace_id=? AND project_id=? AND member_id=?""",
                    (scope_id, project_id, member_id),
                ).fetchall()
            overrides = {row["skill_key"]: (row["action"], row["skill_id"]) for row in rows}
        except sqlite3.Error as exc:
            raise PersonnelStoreError("Không thể đọc ghi đè kỹ năng theo project từ SQLite.") from exc

        used_ids: set[str] = set()
        hidden_keys: set[str] = set()
        shared_keys = {profile.skill_key for profile in shared}
        effective: list[ScopedSkillProfile] = []
        for base in shared:
            override = overrides.get(base.skill_key)
            if override and override[0] == "hidden":
                hidden_keys.add(base.skill_key)
                continue
            if override and override[0] == "override":
                local = local_by_id.get(override[1] or "")
                if local is not None:
                    used_ids.add(local.skill_id)
                    effective.append(ScopedSkillProfile(local, "project_override", base.skill_key))
                continue
            local = local_by_key.get(base.skill_key)
            if local is not None:
                used_ids.add(local.skill_id)
                effective.append(ScopedSkillProfile(local, "project_override", base.skill_key))
                continue
            try:
                profile = SkillProfile(
                    skill_id=project_skill_id(project_id, member_id, base.skill),
                    member_id=member_id, project_id=project_id, skill=base.skill, level=base.level,
                    evidence=base.evidence, provenance=base.provenance, updated_at=base.updated_at,
                )
            except ValidationError as exc:
                raise PersonnelStoreError("Kỹ năng dùng chung không hợp lệ khi áp dụng cho project.") from exc
            effective.append(ScopedSkillProfile(profile, "workspace", base.skill_key))

        for profile in project_profiles:
            key = normalize_skill_name(profile.skill)
            if profile.skill_id in used_ids or key in hidden_keys:
                continue
            if key in shared_keys and overrides.get(key, (None, None))[0] == "override":
                continue
            effective.append(ScopedSkillProfile(profile, "project"))
        return sorted(effective, key=lambda item: item.profile.skill.casefold())

    def get_project_professional_profile(self, project_id: str, member_id: str) -> ProfessionalProfile | None:
        try:
            with self._session() as conn:
                row = conn.execute(
                    """SELECT project_id, member_id, professional_role, provenance, evidence_json,
                              updated_by, updated_at
                       FROM member_professional_profiles WHERE project_id=? AND member_id=?""",
                    (project_id, member_id),
                ).fetchone()
            if row is None:
                return None
            evidence = [EvidenceRef.model_validate(item) for item in json.loads(row["evidence_json"] or "[]")]
            return ProfessionalProfile(
                project_id=row["project_id"], member_id=row["member_id"],
                professional_role=row["professional_role"], provenance=row["provenance"],
                evidence=evidence, updated_by=row["updated_by"],
                updated_at=datetime.fromisoformat(row["updated_at"]),
                scope="project",
            )
        except (sqlite3.Error, json.JSONDecodeError, ValueError) as exc:
            raise PersonnelStoreError("Không thể đọc vai trò chuyên môn từ SQLite.") from exc

    def get_workspace_professional_profile(
        self, member_id: str, *, workspace_id: str | None = None,
    ) -> ProfessionalProfile | None:
        scope_id = workspace_id or workspace_scope_from_env()
        try:
            with self._session() as conn:
                row = conn.execute(
                    """SELECT member_id, professional_role, provenance, evidence_json, updated_by, updated_at
                       FROM workspace_member_professional_profiles WHERE workspace_id=? AND member_id=?""",
                    (scope_id, member_id),
                ).fetchone()
            if row is None:
                return None
            evidence = [EvidenceRef.model_validate(item) for item in json.loads(row["evidence_json"] or "[]")]
            return ProfessionalProfile(
                project_id=None, member_id=row["member_id"],
                professional_role=row["professional_role"], provenance=row["provenance"],
                evidence=evidence, updated_by=row["updated_by"],
                updated_at=datetime.fromisoformat(row["updated_at"]), scope="workspace",
            )
        except (sqlite3.Error, json.JSONDecodeError, ValueError) as exc:
            raise PersonnelStoreError("Không thể đọc hồ sơ dùng chung từ SQLite.") from exc

    def get_professional_profile(self, project_id: str, member_id: str) -> ProfessionalProfile | None:
        return (self.get_project_professional_profile(project_id, member_id)
                or self.get_workspace_professional_profile(member_id))

    def save_professional_profile(
        self,
        *,
        project_id: str,
        member_id: str,
        professional_role: str,
        provenance: str,
        evidence: list[EvidenceRef],
        updated_by: str,
        updated_at: datetime,
        scope: str = "project",
        workspace_id: str | None = None,
        clear_project_override: bool = False,
    ) -> None:
        role = professional_role.strip()
        if not role:
            if scope == "workspace":
                self.delete_workspace_professional_profile(member_id, workspace_id=workspace_id)
            elif scope == "project":
                self.delete_professional_profile(project_id, member_id)
            else:
                raise PersonnelStoreError("Phạm vi hồ sơ vai trò không hợp lệ.")
            return
        if scope not in {"project", "workspace"}:
            raise PersonnelStoreError("Phạm vi hồ sơ vai trò không hợp lệ.")
        if provenance not in {"self_reported", "verified"}:
            raise PersonnelStoreError("Nguồn vai trò chuyên môn không hợp lệ.")
        try:
            validated_evidence = [EvidenceRef.model_validate(item) for item in evidence]
        except ValidationError as exc:
            raise PersonnelStoreError("Bằng chứng vai trò chuyên môn không hợp lệ.") from exc
        if scope == "workspace" and any(item.project_id is not None for item in validated_evidence):
            raise PersonnelStoreError("Bằng chứng dùng chung không được gắn với một project cụ thể.")
        if scope == "project" and any(item.project_id not in (None, project_id)
                                      for item in validated_evidence):
            raise PersonnelStoreError("Bằng chứng vai trò không thuộc project này.")
        if provenance == "verified" and not validated_evidence:
            raise PersonnelStoreError("Vai trò đã xác minh cần ít nhất một bằng chứng.")
        evidence_json = json.dumps(
            [item.model_dump(mode="json") for item in validated_evidence], ensure_ascii=False)
        if scope == "workspace":
            scope_id = workspace_id or workspace_scope_from_env()
            try:
                with self._session() as conn:
                    conn.execute(
                        """INSERT INTO workspace_member_professional_profiles
                           (workspace_id, member_id, professional_role, provenance, evidence_json, updated_by, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(workspace_id, member_id) DO UPDATE SET
                           professional_role=excluded.professional_role, provenance=excluded.provenance,
                           evidence_json=excluded.evidence_json, updated_by=excluded.updated_by,
                           updated_at=excluded.updated_at""",
                        (scope_id, member_id, role, provenance, evidence_json, updated_by, updated_at.isoformat()),
                    )
                    if clear_project_override:
                        conn.execute(
                            "DELETE FROM member_professional_profiles WHERE project_id=? AND member_id=?",
                            (project_id, member_id),
                        )
            except sqlite3.Error as exc:
                raise PersonnelStoreError("Không thể lưu hồ sơ dùng chung vào SQLite.") from exc
            return
        try:
            with self._session() as conn:
                conn.execute(
                    """INSERT INTO member_professional_profiles
                       (project_id, member_id, professional_role, provenance, evidence_json, updated_by, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(project_id, member_id) DO UPDATE SET
                       professional_role=excluded.professional_role, provenance=excluded.provenance,
                       evidence_json=excluded.evidence_json, updated_by=excluded.updated_by,
                       updated_at=excluded.updated_at""",
                    (project_id, member_id, role, provenance, evidence_json, updated_by, updated_at.isoformat()),
                )
        except sqlite3.Error as exc:
            raise PersonnelStoreError("Không thể lưu vai trò chuyên môn vào SQLite.") from exc

    def delete_professional_profile(self, project_id: str, member_id: str) -> None:
        try:
            with self._session() as conn:
                conn.execute(
                    "DELETE FROM member_professional_profiles WHERE project_id=? AND member_id=?",
                    (project_id, member_id),
                )
        except sqlite3.Error as exc:
            raise PersonnelStoreError("Không thể xóa vai trò chuyên môn khỏi SQLite.") from exc

    def delete_workspace_professional_profile(self, member_id: str, *, workspace_id: str | None = None) -> None:
        scope_id = workspace_id or workspace_scope_from_env()
        try:
            with self._session() as conn:
                conn.execute(
                    "DELETE FROM workspace_member_professional_profiles WHERE workspace_id=? AND member_id=?",
                    (scope_id, member_id),
                )
        except sqlite3.Error as exc:
            raise PersonnelStoreError("Không thể xóa hồ sơ vai trò dùng chung khỏi SQLite.") from exc

    def save_skill(
        self,
        profile: SkillProfile,
        *,
        display_name: str,
        plane_role: str,
        eligible: bool,
    ) -> None:
        validated = self._validated_skill(profile)
        try:
            with self._session() as conn:
                conn.execute("BEGIN IMMEDIATE")
                self._write_skill(conn, validated, display_name=display_name,
                                  plane_role=plane_role, eligible=eligible)
        except sqlite3.Error as exc:
            raise PersonnelStoreError("Không thể lưu kỹ năng vào SQLite.") from exc

    @staticmethod
    def _validated_skill(profile: SkillProfile) -> SkillProfile:
        try:
            validated = SkillProfile.model_validate(profile)
        except ValidationError as exc:
            raise PersonnelStoreError("Thông tin kỹ năng không hợp lệ.") from exc
        if any(item.project_id not in (None, validated.project_id) for item in validated.evidence):
            raise PersonnelStoreError("Bằng chứng kỹ năng không thuộc project này.")
        return validated

    @staticmethod
    def _write_skill(
        conn: sqlite3.Connection,
        profile: SkillProfile,
        *,
        display_name: str,
        plane_role: str,
        eligible: bool,
    ) -> None:
        evidence_json = json.dumps(
            [item.model_dump(mode="json") for item in profile.evidence], ensure_ascii=False)
        existing = conn.execute(
            "SELECT member_id, project_id FROM skill_profiles WHERE skill_id=?",
            (profile.skill_id,),
        ).fetchone()
        if existing and (existing["member_id"] != profile.member_id
                         or existing["project_id"] != profile.project_id):
            raise PersonnelStoreError("Mã kỹ năng đã được dùng trong hồ sơ khác.")
        conn.execute(
            """INSERT INTO skill_profiles
               (skill_id, member_id, display_name, role, project_id, skill, level, evidence_json,
                provenance, updated_at, eligible, is_a03_fixture)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
               ON CONFLICT(skill_id) DO UPDATE SET
               member_id=excluded.member_id, display_name=excluded.display_name, role=excluded.role,
               project_id=excluded.project_id, skill=excluded.skill, level=excluded.level,
               evidence_json=excluded.evidence_json, provenance=excluded.provenance,
               updated_at=excluded.updated_at, eligible=excluded.eligible, is_a03_fixture=0""",
            (
                profile.skill_id, profile.member_id, display_name, plane_role, profile.project_id,
                profile.skill, profile.level.value, evidence_json, profile.provenance.value,
                profile.updated_at.isoformat(), int(eligible),
            ),
        )

    def save_workspace_skill(
        self,
        *,
        member_id: str,
        skill: str,
        level: SkillLevel,
        evidence: list[EvidenceRef],
        provenance: str,
        updated_at: datetime,
        workspace_id: str | None = None,
        existing_skill_key: str | None = None,
        clear_project_id: str | None = None,
        clear_project_skill_id: str | None = None,
        clear_project_override_key: str | None = None,
    ) -> None:
        normalized = normalize_skill_name(skill.strip())
        if not normalized:
            raise PersonnelStoreError("Tên kỹ năng dùng chung không được để trống.")
        stored_key = normalize_skill_name(existing_skill_key) if existing_skill_key else normalized
        if provenance not in {"self_reported", "verified"}:
            raise PersonnelStoreError("Nguồn kỹ năng không hợp lệ.")
        try:
            parsed_level = SkillLevel(level)
            validated_evidence = [EvidenceRef.model_validate(item) for item in evidence]
        except (ValidationError, ValueError) as exc:
            raise PersonnelStoreError("Thông tin kỹ năng dùng chung không hợp lệ.") from exc
        if any(item.project_id is not None or item.kind == "PLANE_WORK_ITEM" for item in validated_evidence):
            raise PersonnelStoreError("Kỹ năng dùng chung không thể chứa bằng chứng thuộc một project.")
        if provenance == "verified" and not validated_evidence:
            raise PersonnelStoreError("Kỹ năng đã xác minh cần ít nhất một bằng chứng.")
        scope_id = workspace_id or workspace_scope_from_env()
        evidence_json = json.dumps(
            [item.model_dump(mode="json") for item in validated_evidence], ensure_ascii=False)
        try:
            with self._session() as conn:
                conn.execute("BEGIN IMMEDIATE")
                existing_skills = conn.execute(
                    """SELECT skill_key, skill FROM workspace_skill_profiles
                       WHERE workspace_id=? AND member_id=?""",
                    (scope_id, member_id),
                ).fetchall()
                if any(row["skill_key"] != stored_key and
                       (row["skill_key"] == normalized or normalize_skill_name(row["skill"]) == normalized)
                       for row in existing_skills):
                    raise PersonnelStoreError("Thành viên đã có kỹ năng dùng chung cùng tên.")
                conn.execute(
                    """INSERT INTO workspace_skill_profiles
                       (workspace_id, member_id, skill_key, skill, level, evidence_json, provenance, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(workspace_id, member_id, skill_key) DO UPDATE SET
                       skill=excluded.skill, level=excluded.level, evidence_json=excluded.evidence_json,
                       provenance=excluded.provenance, updated_at=excluded.updated_at""",
                    (scope_id, member_id, stored_key, skill.strip(), parsed_level.value,
                     evidence_json, provenance, updated_at.isoformat()),
                )
                if clear_project_id and clear_project_skill_id:
                    conn.execute(
                        "DELETE FROM skill_profiles WHERE project_id=? AND member_id=? AND skill_id=?",
                        (clear_project_id, member_id, clear_project_skill_id),
                    )
                    conn.execute(
                        """DELETE FROM project_skill_overrides
                           WHERE workspace_id=? AND project_id=? AND member_id=? AND skill_id=?""",
                        (scope_id, clear_project_id, member_id, clear_project_skill_id),
                    )
                if clear_project_id and clear_project_override_key:
                    conn.execute(
                        """DELETE FROM project_skill_overrides
                           WHERE workspace_id=? AND project_id=? AND member_id=? AND skill_key=?""",
                        (scope_id, clear_project_id, member_id,
                         normalize_skill_name(clear_project_override_key)),
                    )
        except sqlite3.Error as exc:
            raise PersonnelStoreError("Không thể lưu kỹ năng dùng chung vào SQLite.") from exc

    def save_project_skill_override(
        self,
        profile: SkillProfile,
        *,
        display_name: str,
        plane_role: str,
        eligible: bool,
        shared_skill_key: str,
        workspace_id: str | None = None,
    ) -> None:
        validated = self._validated_skill(profile)
        scope_id = workspace_id or workspace_scope_from_env()
        key = normalize_skill_name(shared_skill_key)
        try:
            with self._session() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute(
                    """SELECT 1 FROM workspace_skill_profiles
                       WHERE workspace_id=? AND member_id=? AND skill_key=?""",
                    (scope_id, validated.member_id, key),
                ).fetchone() is None:
                    raise PersonnelStoreError("Không tìm thấy kỹ năng dùng chung để ghi đè.")
                existing_override = conn.execute(
                    """SELECT skill_id FROM project_skill_overrides
                       WHERE workspace_id=? AND project_id=? AND member_id=? AND skill_key=?""",
                    (scope_id, validated.project_id, validated.member_id, key),
                ).fetchone()
                old_skill_id = existing_override["skill_id"] if existing_override else None
                if old_skill_id and old_skill_id != validated.skill_id:
                    conn.execute(
                        "DELETE FROM skill_profiles WHERE project_id=? AND member_id=? AND skill_id=?",
                        (validated.project_id, validated.member_id, old_skill_id),
                    )
                elif not existing_override:
                    rows = conn.execute(
                        """SELECT skill_id, skill FROM skill_profiles
                           WHERE project_id=? AND member_id=? AND is_a03_fixture=0""",
                        (validated.project_id, validated.member_id),
                    ).fetchall()
                    conn.executemany(
                        "DELETE FROM skill_profiles WHERE project_id=? AND member_id=? AND skill_id=?",
                        [(validated.project_id, validated.member_id, row["skill_id"])
                         for row in rows if normalize_skill_name(row["skill"]) == key
                         and row["skill_id"] != validated.skill_id],
                    )
                self._write_skill(conn, validated, display_name=display_name,
                                  plane_role=plane_role, eligible=eligible)
                conn.execute(
                    """INSERT INTO project_skill_overrides
                       (workspace_id, project_id, member_id, skill_key, action, skill_id)
                       VALUES (?, ?, ?, ?, 'override', ?)
                       ON CONFLICT(workspace_id, project_id, member_id, skill_key) DO UPDATE SET
                       action='override', skill_id=excluded.skill_id""",
                    (scope_id, validated.project_id, validated.member_id, key, validated.skill_id),
                )
        except sqlite3.Error as exc:
            raise PersonnelStoreError("Không thể lưu ghi đè kỹ năng cho project.") from exc

    def delete_skill(self, project_id: str, member_id: str, skill_id: str) -> None:
        try:
            with self._session() as conn:
                cursor = conn.execute(
                    "DELETE FROM skill_profiles WHERE project_id=? AND member_id=? AND skill_id=?",
                    (project_id, member_id, skill_id),
                )
                if cursor.rowcount != 1:
                    raise PersonnelStoreError("Không tìm thấy kỹ năng cần xóa.")
                conn.execute("DELETE FROM project_skill_overrides WHERE project_id=? AND member_id=? AND skill_id=?",
                             (project_id, member_id, skill_id))
        except sqlite3.Error as exc:
            raise PersonnelStoreError("Không thể xóa kỹ năng khỏi SQLite.") from exc

    def delete_workspace_skill(
        self, member_id: str, skill_key: str, *, workspace_id: str | None = None,
    ) -> None:
        scope_id = workspace_id or workspace_scope_from_env()
        key = normalize_skill_name(skill_key)
        try:
            with self._session() as conn:
                cursor = conn.execute(
                    """DELETE FROM workspace_skill_profiles
                       WHERE workspace_id=? AND member_id=? AND skill_key=?""",
                    (scope_id, member_id, key),
                )
                if cursor.rowcount != 1:
                    raise PersonnelStoreError("Không tìm thấy kỹ năng dùng chung cần xóa.")
                conn.execute(
                    """DELETE FROM project_skill_overrides
                       WHERE workspace_id=? AND member_id=? AND skill_key=? AND action='hidden'""",
                    (scope_id, member_id, key),
                )
        except sqlite3.Error as exc:
            raise PersonnelStoreError("Không thể xóa kỹ năng dùng chung khỏi SQLite.") from exc

    def delete_project_skill_override(
        self,
        project_id: str,
        member_id: str,
        shared_skill_key: str,
        *,
        workspace_id: str | None = None,
    ) -> None:
        scope_id = workspace_id or workspace_scope_from_env()
        key = normalize_skill_name(shared_skill_key)
        try:
            with self._session() as conn:
                conn.execute("BEGIN IMMEDIATE")
                override = conn.execute(
                    """SELECT skill_id FROM project_skill_overrides
                       WHERE workspace_id=? AND project_id=? AND member_id=? AND skill_key=?""",
                    (scope_id, project_id, member_id, key),
                ).fetchone()
                if override is not None and override["skill_id"]:
                    conn.execute(
                        "DELETE FROM skill_profiles WHERE project_id=? AND member_id=? AND skill_id=?",
                        (project_id, member_id, override["skill_id"]),
                    )
                elif override is None:
                    rows = conn.execute(
                        """SELECT skill_id, skill FROM skill_profiles
                           WHERE project_id=? AND member_id=? AND is_a03_fixture=0""",
                        (project_id, member_id),
                    ).fetchall()
                    conn.executemany(
                        "DELETE FROM skill_profiles WHERE project_id=? AND member_id=? AND skill_id=?",
                        [(project_id, member_id, row["skill_id"])
                         for row in rows if normalize_skill_name(row["skill"]) == key],
                    )
                conn.execute(
                    """DELETE FROM project_skill_overrides
                       WHERE workspace_id=? AND project_id=? AND member_id=? AND skill_key=?""",
                    (scope_id, project_id, member_id, key),
                )
        except sqlite3.Error as exc:
            raise PersonnelStoreError("Không thể khôi phục kỹ năng dùng chung cho project.") from exc

    def hide_workspace_skill_in_project(
        self,
        project_id: str,
        member_id: str,
        shared_skill_key: str,
        *,
        workspace_id: str | None = None,
    ) -> None:
        scope_id = workspace_id or workspace_scope_from_env()
        key = normalize_skill_name(shared_skill_key)
        try:
            with self._session() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute(
                    """SELECT 1 FROM workspace_skill_profiles
                       WHERE workspace_id=? AND member_id=? AND skill_key=?""",
                    (scope_id, member_id, key),
                ).fetchone() is None:
                    raise PersonnelStoreError("Không tìm thấy kỹ năng dùng chung cần ẩn.")
                existing = conn.execute(
                    """SELECT skill_id FROM project_skill_overrides
                       WHERE workspace_id=? AND project_id=? AND member_id=? AND skill_key=?""",
                    (scope_id, project_id, member_id, key),
                ).fetchone()
                if existing and existing["skill_id"]:
                    conn.execute(
                        "DELETE FROM skill_profiles WHERE project_id=? AND member_id=? AND skill_id=?",
                        (project_id, member_id, existing["skill_id"]),
                    )
                else:
                    rows = conn.execute(
                        """SELECT skill_id, skill FROM skill_profiles
                           WHERE project_id=? AND member_id=? AND is_a03_fixture=0""",
                        (project_id, member_id),
                    ).fetchall()
                    conn.executemany(
                        "DELETE FROM skill_profiles WHERE project_id=? AND member_id=? AND skill_id=?",
                        [(project_id, member_id, row["skill_id"])
                         for row in rows if normalize_skill_name(row["skill"]) == key],
                    )
                conn.execute(
                    """INSERT INTO project_skill_overrides
                       (workspace_id, project_id, member_id, skill_key, action, skill_id)
                       VALUES (?, ?, ?, ?, 'hidden', NULL)
                       ON CONFLICT(workspace_id, project_id, member_id, skill_key) DO UPDATE SET
                       action='hidden', skill_id=NULL""",
                    (scope_id, project_id, member_id, key),
                )
        except sqlite3.Error as exc:
            raise PersonnelStoreError("Không thể ẩn kỹ năng dùng chung trong project.") from exc
