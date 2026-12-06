# -*- coding: utf-8 -*-
"""
F03 — Import ho so ky nang THAT (JSON) vao SQLite skill_profiles (giai doan B3).

Chay (tu repo root, chi doc Plane — khong bao gio ghi Plane):
    python -m f03.skill_import --list-members --project-id <UUID>          # xem member_id that cua project
    python -m f03.skill_import --json ho_so.json --dry-run                   # kiem tra, KHONG ghi
    python -m f03.skill_import --json ho_so.json                             # ghi (upsert theo skill_id)
    python -m f03.skill_import --json ho_so.json --replace-project --confirm-project <UUID>
Tuy chon: --db <sqlite> (mac dinh cung SQLite F03; TASKMATE_F03_SKILL_DB ghi de duong dan mac dinh).

Quy tac
- Schema file: xem docs/templates/f03_skill_profiles.template.json. Moi ban ghi validate bang shared.models.SkillProfile.
- project_id va member_id phai la UUID that; member phai thuoc project (list_members DAY DU). Doc thieu -> dung.
- Evidence PLANE_WORK_ITEM phai la Work Item THAT cua project VA duoc giao cho CHINH member do (search_work_items
  DAY DU). Evidence khac (SKILL_PROFILE/OTHER) phai co excerpt va provenance (nguon) ro rang.
- provenance cua ky nang: chi 'self_reported' hoac 'verified'; 'seed_demo' bi tu choi.
- Tat ca-hoac-khong: chi can MOT ban ghi loi -> khong ghi gi (ho so dang co giu nguyen). --dry-run khong bao gio ghi.
- Import lai khong tao trung: khoa la skill_id (tu sinh on dinh tu member_id + ten ky nang neu bo trong).
- --replace-project: xoa ho so cu CUA PROJECT do va ghi moi trong MOT giao dich; bat buoc --confirm-project trung
  voi project_id trong file.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from f03.plane_source import read_all_pages
from shared.models import EvidenceRef, SkillProfile, SkillProvenance

TEMPLATE_SCHEMA = "taskmate.f03.skill_profiles/v1"
ALLOWED_PROVENANCE = frozenset({SkillProvenance.SELF_REPORTED.value, SkillProvenance.VERIFIED.value})
_READ_TIMEOUT_S = 20.0


@dataclass
class ImportReport:
    ok: bool
    dry_run: bool
    project_id: str | None = None
    accepted: int = 0
    written: int = 0
    replaced_deleted: int = 0
    errors: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        head = (f"{'DRY-RUN ' if self.dry_run else ''}{'OK' if self.ok else 'LOI'}: project={self.project_id} "
                f"hop_le={self.accepted} da_ghi={self.written} da_xoa_khi_thay_the={self.replaced_deleted}")
        return [head, *(f"  - {e}" for e in self.errors)]


def _is_uuid(value: Any) -> bool:
    try:
        return str(uuid.UUID(str(value))) == str(value).lower()
    except (ValueError, AttributeError, TypeError):
        return False


def _norm_skill(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def normalize_skill_name(text: str) -> str:
    return _norm_skill(text)


def stable_skill_id(member_id: str, skill: str) -> str:
    digest = hashlib.sha256(f"{member_id}|{_norm_skill(skill)}".encode("utf-8")).hexdigest()[:16]
    return f"SK-{digest}"


def project_skill_id(project_id: str, member_id: str, skill: str) -> str:
    return stable_skill_id(f"{project_id}|{member_id}", skill)


def _read_project(plane, project_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[str]]:
    """(members{id: MemberSummary}, work_items{id: WorkItemSummary}, loi). Doc thieu -> None + loi (khong doan)."""
    errors = []
    members, m_complete, m_err, _ = read_all_pages(lambda c: plane.list_members(
        project_id=project_id, page_cursor=c, timeout_s=_READ_TIMEOUT_S))
    items, w_complete, w_err, _ = read_all_pages(lambda c: plane.search_work_items(
        project_id=project_id, query=None, page_cursor=c, timeout_s=_READ_TIMEOUT_S))
    if not m_complete:
        errors.append(f"Khong doc du danh sach thanh vien project tu Plane ({m_err}) — khong the kiem tra member.")
    if not w_complete:
        errors.append(f"Khong doc du Work Item cua project tu Plane ({w_err}) — khong the kiem tra evidence.")
    if errors:
        return None, None, errors
    return ({m.member_id: m for m in members if m.project_id == project_id},
            {w.work_item_id: w for w in items if w.project_id == project_id}, [])


def validate_document(doc: Any, plane, *, now: datetime | None = None
                      ) -> tuple[str | None, list[dict[str, Any]], list[str]]:
    """Kiem tra toan bo file. Tra (project_id, profiles hop le da chuan hoa, loi). Co loi -> KHONG duoc ghi."""
    now = now or datetime.now(timezone.utc)
    errors: list[str] = []
    if not isinstance(doc, dict):
        return None, [], ["File phai la JSON object theo template."]
    if doc.get("schema") != TEMPLATE_SCHEMA:
        errors.append(f"schema phai la '{TEMPLATE_SCHEMA}'.")
    project_id = doc.get("project_id")
    if not _is_uuid(project_id):
        return None, [], errors + ["project_id phai la UUID that cua project Plane (chu thuong)."]
    raw = doc.get("profiles")
    if not isinstance(raw, list) or not raw:
        return project_id, [], errors + ["profiles phai la danh sach khong rong."]
    members, items, read_errors = _read_project(plane, project_id)
    if read_errors:
        return project_id, [], errors + read_errors

    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_pairs: set[tuple[str, str]] = set()
    for i, rec in enumerate(raw):
        where = f"profiles[{i}]"
        if not isinstance(rec, dict):
            errors.append(f"{where}: phai la object.")
            continue
        member_id, skill = rec.get("member_id"), rec.get("skill")
        if not _is_uuid(member_id):
            errors.append(f"{where}.member_id: phai la UUID that cua thanh vien Plane.")
            continue
        if member_id not in members:
            errors.append(f"{where}.member_id: khong thuoc project {project_id}.")
            continue
        if not isinstance(skill, str) or not skill.strip():
            errors.append(f"{where}.skill: bat buoc.")
            continue
        prov = str(rec.get("provenance") or "").strip().lower()
        if prov not in ALLOWED_PROVENANCE:
            errors.append(f"{where}.provenance: chi nhan {sorted(ALLOWED_PROVENANCE)} (seed_demo bi tu choi).")
            continue
        skill_id = (rec.get("skill_id") or "").strip() or stable_skill_id(member_id, skill)
        pair = (member_id, _norm_skill(skill))
        if skill_id in seen_ids or pair in seen_pairs:
            errors.append(f"{where}: trung skill_id hoac trung (member_id, skill) trong file.")
            continue
        seen_ids.add(skill_id)
        seen_pairs.add(pair)
        evidence = []
        ev_error = False
        for j, ev in enumerate(rec.get("evidence") or []):
            ew = f"{where}.evidence[{j}]"
            if not isinstance(ev, dict):
                errors.append(f"{ew}: phai la object.")
                ev_error = True
                continue
            kind = ev.get("kind")
            if kind == "PLANE_WORK_ITEM":
                wid = ev.get("source_id")
                it = items.get(wid)
                if it is None:
                    errors.append(f"{ew}: Work Item {wid!r} khong ton tai trong project.")
                    ev_error = True
                    continue
                if member_id not in (it.assignee_ids or []):
                    errors.append(f"{ew}: Work Item {wid} khong duoc giao cho thanh vien nay.")
                    ev_error = True
                    continue
            elif kind in ("SKILL_PROFILE", "OTHER"):
                if not str(ev.get("excerpt") or "").strip():
                    errors.append(f"{ew}: {kind} can excerpt mo ta bang chung.")
                    ev_error = True
                    continue
            else:
                errors.append(f"{ew}.kind: chi nhan PLANE_WORK_ITEM / SKILL_PROFILE / OTHER.")
                ev_error = True
                continue
            try:
                evidence.append(EvidenceRef.model_validate({**ev, "project_id": project_id}).model_dump(mode="json"))
            except ValidationError as exc:
                errors.append(f"{ew}: sai schema ({exc.error_count()} loi: "
                              + "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['type']}" for e in
                                          exc.errors(include_input=False, include_url=False)[:3]) + ").")
                ev_error = True
        if ev_error:
            continue
        try:
            sp = SkillProfile.model_validate({
                "skill_id": skill_id, "member_id": member_id, "project_id": project_id, "skill": skill.strip(),
                "level": rec.get("level"), "evidence": evidence,
                "updated_at": rec.get("updated_at") or now, "provenance": prov})
        except ValidationError as exc:
            errors.append(f"{where}: sai schema SkillProfile ("
                          + "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['type']}" for e in
                                      exc.errors(include_input=False, include_url=False)[:3]) + ").")
            continue
        m = members[member_id]
        out.append({**sp.model_dump(mode="json"), "display_name": m.display_name, "role": m.role,
                    "eligible": bool(m.eligible)})
    return project_id, out, errors


_INSERT = ("INSERT INTO skill_profiles (skill_id, member_id, display_name, role, project_id, skill, level, "
           "evidence_json, provenance, updated_at, eligible, is_a03_fixture) VALUES (?,?,?,?,?,?,?,?,?,?,?,0) "
           "ON CONFLICT(skill_id) DO UPDATE SET member_id=excluded.member_id, display_name=excluded.display_name, "
           "role=excluded.role, project_id=excluded.project_id, skill=excluded.skill, level=excluded.level, "
           "evidence_json=excluded.evidence_json, provenance=excluded.provenance, updated_at=excluded.updated_at, "
           "eligible=excluded.eligible")


def import_skill_profiles(doc: Any, *, db_path: Path, plane, dry_run: bool = False, replace_project: bool = False,
                          confirm_project: str | None = None, now: datetime | None = None) -> ImportReport:
    """Kiem tra roi (neu khong dry-run va khong loi) ghi NGUYEN TU vao SQLite. Khong bao gio ghi Plane."""
    project_id, profiles, errors = validate_document(doc, plane, now=now)
    report = ImportReport(ok=False, dry_run=dry_run, project_id=project_id, accepted=len(profiles))
    if replace_project and confirm_project != project_id:
        errors.append("--replace-project can --confirm-project trung voi project_id trong file.")
    if errors:
        report.errors = errors
        return report
    if dry_run:
        report.ok = True
        return report
    from f03.index_sync import INDEX_SCHEMA
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, isolation_level=None, timeout=30)
    try:
        conn.executescript(INDEX_SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if replace_project:
                report.replaced_deleted = conn.execute("DELETE FROM skill_profiles WHERE project_id=?",
                                                       (project_id,)).rowcount
            for p in profiles:
                conn.execute(_INSERT, (p["skill_id"], p["member_id"], p["display_name"], p["role"], p["project_id"],
                                       p["skill"], p["level"], json.dumps(p["evidence"], ensure_ascii=False),
                                       p["provenance"], p["updated_at"], 1 if p["eligible"] else 0))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")      # khong de lai trang thai nua chung
            raise
    finally:
        conn.close()
    report.ok = True
    report.written = len(profiles)
    return report


def list_members(plane, project_id: str) -> list[str]:
    members, complete, err, _ = read_all_pages(lambda c: plane.list_members(
        project_id=project_id, page_cursor=c, timeout_s=_READ_TIMEOUT_S))
    lines = [f"{m.member_id}\t{m.full_name or ''}\t{m.display_name}\t{m.role}\teligible={m.eligible}"
             for m in members if m.project_id == project_id]
    if not complete:
        lines.append(f"[CANH BAO] danh sach chua day du ({err}).")
    return lines


def default_db_path() -> Path:
    from f03.skill_db import skill_db_path_from_env
    return skill_db_path_from_env()


def _live_plane(project_id: str):
    from plane.mcp_read_adapter import PlaneMCPReadAdapter
    return PlaneMCPReadAdapter.connect(allowed_project_ids=[project_id])


def main(argv: list[str] | None = None) -> int:
    from shared.config import load_dotenv
    load_dotenv()
    parser = argparse.ArgumentParser(description="Import ho so ky nang THAT (JSON) cho F03 — chi doc Plane.")
    parser.add_argument("--json", type=Path)
    parser.add_argument("--project-id")
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--replace-project", action="store_true")
    parser.add_argument("--confirm-project")
    parser.add_argument("--list-members", action="store_true")
    args = parser.parse_args(argv)
    if args.list_members:
        if not _is_uuid(args.project_id):
            parser.error("--list-members can --project-id la UUID")
        with _live_plane(args.project_id) as plane:
            print("\n".join(list_members(plane, args.project_id)))
        return 0
    if args.json is None:
        parser.error("can --json hoac --list-members")
    doc = json.loads(args.json.read_text(encoding="utf-8"))
    project_id = doc.get("project_id") if isinstance(doc, dict) else None
    if not _is_uuid(project_id):
        print("LOI: project_id trong file phai la UUID.", file=sys.stderr)
        return 2
    with _live_plane(project_id) as plane:
        report = import_skill_profiles(doc, db_path=args.db or default_db_path(), plane=plane, dry_run=args.dry_run,
                                       replace_project=args.replace_project, confirm_project=args.confirm_project)
    print("\n".join(report.lines()))
    return 0 if report.ok else 3


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
