"""SQLite persistence for project-scoped personnel profiles consumed by F03."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Generator

from f03.skill_db import skill_db_path_from_env
from pydantic import ValidationError

from shared.models import EvidenceRef, SkillProfile


class PersonnelStoreError(ValueError):
    """A profile is invalid, missing, or cannot be saved safely."""


@dataclass(frozen=True)
class ProfessionalProfile:
    project_id: str
    member_id: str
    professional_role: str
    provenance: str
    evidence: list[EvidenceRef]
    updated_by: str
    updated_at: datetime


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

    def get_professional_profile(self, project_id: str, member_id: str) -> ProfessionalProfile | None:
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
            )
        except (sqlite3.Error, json.JSONDecodeError, ValueError) as exc:
            raise PersonnelStoreError("Không thể đọc vai trò chuyên môn từ SQLite.") from exc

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
    ) -> None:
        role = professional_role.strip()
        if not role:
            self.delete_professional_profile(project_id, member_id)
            return
        if provenance not in {"self_reported", "verified"}:
            raise PersonnelStoreError("Nguồn vai trò chuyên môn không hợp lệ.")
        try:
            validated_evidence = [EvidenceRef.model_validate(item) for item in evidence]
        except ValidationError as exc:
            raise PersonnelStoreError("Bằng chứng vai trò chuyên môn không hợp lệ.") from exc
        if provenance == "verified" and not validated_evidence:
            raise PersonnelStoreError("Vai trò đã xác minh cần ít nhất một bằng chứng.")
        evidence_json = json.dumps(
            [item.model_dump(mode="json") for item in validated_evidence], ensure_ascii=False)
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

    def save_skill(
        self,
        profile: SkillProfile,
        *,
        display_name: str,
        plane_role: str,
        eligible: bool,
    ) -> None:
        try:
            validated = SkillProfile.model_validate(profile)
        except ValidationError as exc:
            raise PersonnelStoreError("Thông tin kỹ năng không hợp lệ.") from exc
        evidence_json = json.dumps(
            [item.model_dump(mode="json") for item in validated.evidence],
            ensure_ascii=False,
        )
        try:
            with self._session() as conn:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT member_id, project_id FROM skill_profiles WHERE skill_id=?",
                    (validated.skill_id,),
                ).fetchone()
                if existing and (
                    existing["member_id"] != validated.member_id
                    or existing["project_id"] != validated.project_id
                ):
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
                        validated.skill_id, validated.member_id, display_name, plane_role,
                        validated.project_id, validated.skill, validated.level.value, evidence_json,
                        validated.provenance.value, validated.updated_at.isoformat(), int(eligible),
                    ),
                )
        except sqlite3.Error as exc:
            raise PersonnelStoreError("Không thể lưu kỹ năng vào SQLite.") from exc

    def delete_skill(self, project_id: str, member_id: str, skill_id: str) -> None:
        try:
            with self._session() as conn:
                cursor = conn.execute(
                    "DELETE FROM skill_profiles WHERE project_id=? AND member_id=? AND skill_id=?",
                    (project_id, member_id, skill_id),
                )
                if cursor.rowcount != 1:
                    raise PersonnelStoreError("Không tìm thấy kỹ năng cần xóa.")
        except sqlite3.Error as exc:
            raise PersonnelStoreError("Không thể xóa kỹ năng khỏi SQLite.") from exc
