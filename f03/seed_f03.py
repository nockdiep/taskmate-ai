# -*- coding: utf-8 -*-
"""
WI-08 — seed_f03.py
====================
Seed SQLite + snapshot JSON cho F03 (RAG) tu file Excel WI-03.

Nguon chuan (doc that, khong phai tom tat):
  - File Excel WI-03: WI-03-du-lieu-gia-lap-TaskMate-AI.xlsx
    (40 Work Items TM-001..TM-040, 6 thanh vien NV-01..NV-06,
     24 dong lich su, 11 truong hop dac biet)
  - shared/models.py (Schema D0 v1.2, schema_version 1.2.0): MỌI
    object seed deu duoc validate bang model that —
    SkillProfile / WorkItemDetail / MemberSummary / WorkloadSnapshot /
    EvidenceRef — qua .model_validate(). Neu seed khong khop schema,
    script LOI ngay, khong ghi file nua.
  - shared/config.py: load_dotenv() truoc roi load_settings(); lay
    embedding_model / sqlite_db_path / chroma_persist_dir /
    schema_version / prompt_version tu Settings — KHONG hardcode
    (chi co fallback local neu import shared that bai, xem ben duoi).
    KHONG doc, KHONG dung PLANE_WRITE_TOKEN (token ghi chi danh
    cho process F08).
  - Hop dong tich hop v1.4 (02 ...): SQLite la nguon ho so ky nang,
    Chroma chi la index tim evidence (D26).
  - Dac ta v7.2 (NHOM-15-CDTT.pdf) §5.3 / §5.8: so lieu xac dinh
    (open/overdue/due_soon), snapshot seed khi chua chung minh
    duoc sync voi Plane.

Chay (tu repo root — pythonpath=["."] theo pyproject.toml):
    python -m f03.seed_f03 [--excel PATH] [--db PATH] [--snapshot PATH]
Hoac chay truc tiep:
    python f03/seed_f03.py [--excel PATH] [--db PATH] [--snapshot PATH]

Mac dinh:
    --db       Settings.sqlite_db_path (./data/taskmate.sqlite3)
    --snapshot cung thu muc voi --db: work_items_snapshot_v1.json
    --excel    tim theo thu tu: env WI08_EXCEL, ./WI-03-....xlsx,
               ../WI-03-....xlsx (tu f03/), thu muc chua script.
Co the ghi de bang bien moi truong: WI08_EXCEL, SQLITE_DB_PATH,
WI08_SNAPSHOT (ten bien SQLITE_DB_PATH khop .env.example cua repo).

Tinh chat: deterministic + idempotent — chay lai bao nhieu lan cung
cho cung mot ket qua voi cung mot file Excel (upsert theo ID on dinh).
Khong can mang, khong can Plane API, khong can LLM key.

Bang SQLite tao ra (theo File 01 §9.2):
    skill_profiles       — 1 dong / 1 ky nang / 1 thanh vien
    work_item_evidence   — 1 dong / 1 Work Item (snapshot)
    members              — 1 dong / 1 thanh vien (MemberSummary)
    workload             — 1 dong / 1 thanh vien (WorkloadSnapshot)
    seed_meta            — key/value: phien ban seed, hash file goc, so dem
    work_item_evidence_fts — bang FTS5 (title + description), dung cho
                             fts_fallback.py khi Chroma khong kha dung
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Config: shared.config cua repo (that) — fallback local neu import that bai
# ---------------------------------------------------------------------------
try:
    from shared.config import load_dotenv, load_settings

    _SHARED_CONFIG = True
except ImportError:  # chay ngoai repo / chua co shared/ — chi de test
    _SHARED_CONFIG = False
    from dataclasses import dataclass as _dataclass

    @_dataclass(frozen=True)
    class _FallbackSettings:
        app_env: str = "development"
        schema_version: str = "1.2.0"
        llm_model: str = "claude-sonnet-5-5"
        embedding_model: str = "intfloat/multilingual-e5-small"
        prompt_version: str = "d0-v1"
        business_timezone: str = "Asia/Ho_Chi_Minh"
        plane_api_base_url: str = ""
        plane_api_token: str = ""
        use_mock_plane: bool = True
        sqlite_db_path: str = "./data/taskmate.sqlite3"
        chroma_persist_dir: str = "./data/chroma"
        log_level: str = "INFO"

    def load_dotenv(*_a, **_k):  # noqa: D103 — fallback: khong co .env
        return False

    def load_settings():  # noqa: D103 — fallback: doc env truc tiep
        env = os.environ
        return _FallbackSettings(
            app_env=env.get("APP_ENV", "development"),
            schema_version=env.get("SCHEMA_VERSION", "1.2.0"),
            llm_model=env.get("LLM_MODEL", "claude-sonnet-5-5"),
            embedding_model=env.get(
                "EMBEDDING_MODEL", "intfloat/multilingual-e5-small"),
            prompt_version=env.get("PROMPT_VERSION", "d0-v1"),
            business_timezone=env.get(
                "BUSINESS_TIMEZONE", "Asia/Ho_Chi_Minh"),
            plane_api_base_url=env.get("PLANE_API_BASE_URL", ""),
            plane_api_token=env.get("PLANE_API_TOKEN", ""),
            use_mock_plane=env.get("USE_MOCK_PLANE", "true").lower()
            in ("1", "true", "yes", "on"),
            sqlite_db_path=env.get("SQLITE_DB_PATH",
                                   "./data/taskmate.sqlite3"),
            chroma_persist_dir=env.get("CHROMA_PERSIST_DIR", "./data/chroma"),
            log_level=env.get("LOG_LEVEL", "INFO"),
        )


def get_settings():
    """load_dotenv() truoc roi load_settings() — doc env LUC GOI."""
    try:
        load_dotenv()
    except Exception:  # noqa: BLE001 — .env loi thi dung env hien co
        pass
    return load_settings()


# ---------------------------------------------------------------------------
# Model that: shared.models — import TRUC TIEP, khong fallback local
# (repo co san shared/models.py; neu thieu, import loi la dung)
# ---------------------------------------------------------------------------
from shared.models import (  # noqa: E402
    BUSINESS_TIMEZONE,
    SCHEMA_VERSION,
    EvidenceRef,
    MemberSummary,
    Priority,
    SkillLevel,
    SkillProfile,
    SkillProvenance,
    WorkItemDetail,
    WorkloadSnapshot,
    is_due_date_in_past,
)
from shared.hashing import compute_source_hash  # noqa: E402  D11 dung chung

try:  # Quy tac dong goi Work Item dung chung F03 (B1/B2)
    from .canonical import work_item_source_hash  # noqa: E402
except ImportError:  # chay truc tiep: python f03/seed_f03.py
    from canonical import work_item_source_hash  # type: ignore  # noqa: E402

# ---------------------------------------------------------------------------
# Hang so — ID seed-local (CHUA PHAI ID chuan cua Plane)
# ---------------------------------------------------------------------------
SNAPSHOT_VERSION = "2026-11-19-v1"
PROJECT_ID = "proj-minishop-dev"
PROJECT_NAME = "MiniShop"
# Cycle dang xet theo sheet Workload cua file MiniShop ("Sprint 12").
# Cac Work Item giu cycle rieng theo cot Cycle cua Excel.
CYCLE_ID = "sprint-12"
CYCLE_NAME = "Sprint 12 (cycle đang xét, 18–20/11/2026)"
PROVENANCE = "seed_demo"

# Ngay tham chieu cua WI-03 ("Ngay tham chieu: 18/11/2026" — sheet Work
# Items). Dung de tinh overdue / due_soon theo D27 (Asia/Ho_Chi_Minh).
REFERENCE_DATE = date(2026, 11, 18)
REFERENCE_NOW = datetime(2026, 11, 18, 0, 0, tzinfo=timezone.utc)
DUE_SOON_WINDOW_DAYS = 7  # File 01 §6.4: de xuat 7 ngay

# Trang thai Excel -> state_group (anh xa seed-local, cho G04 khoa lai).
# Ca hai dinh dang Excel deu duoc ho tro: file WI-03 TaskMate
# (Completed/Started/Unstarted/Backlog/Cancelled) va file MiniShop
# (Done/In Progress/Todo/Backlog/Cancelled).
STATE_GROUP = {
    "Completed": "done",
    "Started": "in_progress",
    "Unstarted": "todo",
    "Backlog": "todo",
    "Cancelled": "cancelled",
    "Done": "done",
    "In Progress": "in_progress",
    "Todo": "todo",
}
_STATE_CANONICAL = {k.casefold(): k for k in STATE_GROUP}

# Snapshot F03 phai co 30–60 Work Items (pham vi WI-08).
MIN_WORK_ITEMS = 30
MAX_WORK_ITEMS = 60


def normalize_state(value) -> str:
    """'  done ' / 'IN PROGRESS' -> nhan chuan ('Done' / 'In Progress').
    Trang thai la -> ValueError (khong im lang de state_group=None, vi
    khi do viec Cancelled se khong bi loai va workload dem sai)."""
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    canonical = _STATE_CANONICAL.get(text.casefold())
    if canonical is None:
        raise ValueError(f"trang thai khong hop le: {value!r}")
    return canonical


def validate_dataset(members, items) -> list[str]:
    """Kiem tra toan ven du lieu truoc khi ghi bat ky file nao.
    Tra ve danh sach loi (rong = hop le). LUU Y: chuan hoa tai cho
    item['state_id'] ve nhan chuan (normalize_state)."""
    errors = []
    member_ids = [m["member_id"] for m in members]
    dup_m = sorted({x for x in member_ids if member_ids.count(x) > 1})
    if dup_m:
        errors.append(f"member_id trung: {dup_m}")
    if any(not (x or "").strip() for x in member_ids):
        errors.append("co member_id rong")
    known = set(member_ids)
    fixtures = {m["member_id"] for m in members if m.get("is_a03_fixture")}
    wids = [it["work_item_id"] for it in items]
    dup_w = sorted({x for x in wids if wids.count(x) > 1})
    if dup_w:
        errors.append(f"work_item_id trung: {dup_w}")
    if not MIN_WORK_ITEMS <= len(items) <= MAX_WORK_ITEMS:
        errors.append(f"so Work Item {len(items)} ngoai khoang "
                      f"{MIN_WORK_ITEMS}-{MAX_WORK_ITEMS}")
    for it in items:
        wid = it["work_item_id"]
        if not (wid or "").strip():
            errors.append("co work_item_id rong")
        if not (it.get("title") or "").strip():
            errors.append(f"{wid}: title rong")
        try:
            it["state_id"] = normalize_state(it.get("state_id"))
        except ValueError as exc:
            errors.append(f"{wid}: {exc}")
        for a in it.get("assignee_ids") or []:
            if a not in known:
                errors.append(f"{wid}: assignee {a!r} khong co trong Members")
            elif a in fixtures:
                errors.append(f"{wid}: assignee {a!r} la fixture A03")
        # D17: gioi han 1 assignee chi ap dung cho thao tac GIAO MOI;
        # READ phai giu nguyen lich su nhieu assignee -> khong chan o day.
    return errors

# SkillLevel (File 01 §3, D21): suy tu so nam kinh nghiem trong cot
# "Kinh nghiem (bang chung)". Khong tu nhan EXPERT khi khong co bang
# chung ro rang; provenance=seed_demo nen day chi la muc khoi tao.
def level_from_experience(experience: str) -> SkillLevel:
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*năm", experience or "")
    if not m:
        return SkillLevel.UNSPECIFIED
    years = float(m.group(1).replace(",", "."))
    if years >= 3:
        return SkillLevel.ADVANCED
    if years >= 2:
        return SkillLevel.INTERMEDIATE
    if years >= 1:
        return SkillLevel.BEGINNER
    return SkillLevel.UNSPECIFIED


def priority_from_excel(value) -> Priority:
    """Excel 'Uu tien' -> Priority; trong -> NONE ('none')."""
    if value is None or str(value).strip() == "":
        return Priority.NONE
    return Priority(str(value).strip().lower())


def is_due_soon(due: date, *, now: datetime) -> bool:
    """due nam trong cua so 7 ngay ke tu 'today', TINH CA ngay thu 7:
    today <= due <= today + 7 ngay.

    Dung helper is_due_date_in_past (D27, mui gio Asia/Ho_Chi_Minh)
    thay vi tu so sanh ngay. Vi helper chi so sanh x < today:
      is_due_date_in_past(due - 8 ngay) <=> due - 8 < today
                                        <=> due <= today + 7 (ngay nguyen)
    ket hop voi 'khong qua han' (due >= today).
    Kiem chung: due 25/11 (today 18/11) -> due_soon=True; due 26/11 -> False.
    """
    return (not is_due_date_in_past(due, now=now)
            and is_due_date_in_past(due - timedelta(days=8), now=now))


# Fixture A03 (File 01 §5 MemberSummary; File 03 P07): hai member trung
# display_name nhung khac member_id. File goc khong co truong hop nay
# nen WI-08 them 1 member gia lap RIENG cho kiem thu A03 — KHONG thuoc
# file goc, KHONG co work item, eligible=False de khong lot vao pool
# de xuat. Xem README_WI08.md muc "A03". (File MiniShop: trung ten
# voi MEM-02 "Nguyễn Thu Hà".)
A03_FIXTURE = {
    "member_id": "MEM-07",
    "display_name": "Nguyễn Thu Hà",
    "role": "Backend Developer",
    "skills": "Node.js, PostgreSQL",
    "experience": "Nhan su kiem thu trung ten (A03) — them vao seed WI-08 "
                  "de kiem tra phan biet member_id va display_name; "
                  "khong thuoc file goc.",
    "email": "ha.nguyen2@minishop.example",
    "status": "active",
    "eligible": False,
    "is_a03_fixture": True,
}

# ---------------------------------------------------------------------------
# Tien ich
# ---------------------------------------------------------------------------

def utc_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def to_date_obj(value):
    """Excel date/datetime/str -> date hoac None."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def to_datetime_utc(value):
    """Excel datetime/date -> datetime co timezone UTC, hoac None.

    WI-03 khong ghi mui gio: ngay thang naive duoc hieu la 00:00 UTC
    (ghi ro de doi chieu; khong tu suy dien sang gio Viet Nam).
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day)
    else:
        d = to_date_obj(value)
        if d is None:
            return None
        dt = datetime(d.year, d.month, d.day)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_member_cell(value):
    """'NV-01 — Trần Quốc An' -> 'NV-01'; None/'' -> None."""
    if value is None or str(value).strip() == "":
        return None
    return str(value).split("—")[0].strip().split()[0]


def split_skills(text: str):
    return [s.strip() for s in (text or "").split(",") if s.strip()]


def sha256_text(text: str) -> str:
    """D11: SHA-256 cua van ban nguon (title + description) da chuan hoa
    (NFC + LF) — uy quyen cho shared.hashing.compute_source_hash de khop
    hash voi cac nhanh khac (docs/02: chi tinh bang shared/hashing.py)."""
    return compute_source_hash(text)


def excerpt_of(title: str, description, limit: int = 200) -> str:
    text = (description or "").strip() or (title or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# ---------------------------------------------------------------------------
# Doc Excel WI-03
# ---------------------------------------------------------------------------

def read_excel(excel_path: Path):
    """Doc Excel WI-03, tra ve (members, items, special_cases) da
    chuan hoa ve cung dang dict (xem _read_excel_taskmate /
    _read_excel_minishop). Tu nhan dien dinh dang theo ten sheet:
    - 'Nhan su' -> file TaskMate (TM-xxx / NV-xxx).
    - 'Members' -> file MiniShop (MS-xxx / MEM-xxx).
    """
    import openpyxl

    wb = openpyxl.load_workbook(excel_path, data_only=True)
    if "Members" in wb.sheetnames:
        return _read_excel_minishop(wb)
    return _read_excel_taskmate(wb)


def _read_excel_minishop(wb):
    """File 'Du lieu gia lap' — boi canh MiniShop (MS-xxx / MEM-xxx).

    Sheet: README / Members / WorkItems / History / Workload /
    Edge_Cases / Data_Dictionary. Header o dong 1, du lieu tu dong 2.
    Members: A=ID, B=Ho ten, C=Email, D=Vai tro, F=So nam KN,
    G=Ky nang chinh, H=Ky nang phu, N=Bang chung kinh nghiem,
    O=Thanh tich. WorkItems: A=ID, B=Tieu de, C=Mo ta, D=Trang thai,
    E=Uu tien, F=Ngay bat dau, G=Deadline, H=ID phu trach,
    I=Ten phu trach, J=Labels, K=Cycle, L=Work Item cha,
    M=Estimate (gio), N=Ngay tao, O=Ngay hoan thanh,
    P=Gio con lai, T=The tinh huong kiem thu. Edge_Cases:
    A=Ma, B=Loai, C=ID lien quan (phay), D=Mo ta, E=Hanh vi mong doi.
    """
    members = []
    ws = wb["Members"]
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row[0]:
            continue
        years = row[5]
        evidence = (row[13] or "").strip()
        achievements = (row[14] or "").strip()
        experience = ""
        if years is not None and str(years).strip() != "":
            experience = f"{years} năm kinh nghiệm"
        if evidence:
            experience = (experience + " — " + evidence) if experience \
                else evidence
        if achievements:
            experience = (experience + " | " + achievements) \
                if experience else achievements
        skills = ", ".join(s for s in ((row[6] or "").strip(),
                                       (row[7] or "").strip()) if s)
        members.append(
            {
                "member_id": str(row[0]).strip(),
                "display_name": (row[1] or "").strip(),
                "role": (row[3] or "").strip(),
                "skills": skills,
                "experience": experience,
                "email": (row[2] or "").strip(),
                "status": "active",
                "eligible": True,
                "is_a03_fixture": False,
            }
        )
    members.append(dict(A03_FIXTURE))

    items = []
    ws = wb["WorkItems"]
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row[0]:
            continue
        wi_id = str(row[0]).strip()
        title = (row[1] or "").strip()
        description = (row[2] or "").strip() or None
        assignee = parse_member_cell(row[7])
        labels = [s.strip() for s in str(row[9]).split(",")
                  if s and s.strip()] if row[9] else []
        work_type = None
        if "Bug" in labels:
            work_type = "Bug"
        elif "Feature" in labels:
            work_type = "Feature"
        items.append(
            {
                "work_item_id": wi_id,
                "title": title,
                "description": description,
                "work_type": work_type,
                "state_id": (row[3] or "").strip(),
                "priority": priority_from_excel(row[4]),
                "assignee_ids": [assignee] if assignee else [],
                "label_ids": labels,
                "cycle_id": (str(row[10]).strip()
                             if row[10] else None),
                "due_date": to_date_obj(row[6]),
                "estimate_hours": row[12],
                "hours_left": row[15],
                "created_at": to_datetime_utc(row[13]),
                "completed_at": to_datetime_utc(row[14]),
                "note": (row[19] or "").strip() or None,
            }
        )

    special_cases = []
    ws = wb["Edge_Cases"]
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row[0]:
            continue
        special_cases.append(
            {
                "work_item_ids": [s.strip() for s in str(row[2]).split(",")
                                  if s.strip()] if row[2] else [],
                "kind": (row[1] or "").strip(),
                "description": (row[3] or "").strip(),
                "note_for_wi04": (row[4] or "").strip(),
            }
        )

    return members, items, special_cases


def _read_excel_taskmate(wb):
    """File WI-03 goc — boi canh TaskMate AI (TM-xxx / NV-xxx).
    Header o dong 4, du lieu tu dong 5."""
    members = []
    ws = wb["Nhan su"]
    for row in ws.iter_rows(min_row=5, values_only=True):
        if not row[0]:
            continue
        members.append(
            {
                "member_id": str(row[0]).strip(),
                "display_name": (row[1] or "").strip(),
                "role": (row[2] or "").strip(),
                "skills": (row[3] or "").strip(),
                "experience": (row[4] or "").strip(),
                "email": (row[5] or "").strip(),
                "status": (row[6] or "").strip(),
                "eligible": True,
                "is_a03_fixture": False,
            }
        )
    members.append(dict(A03_FIXTURE))

    items = []
    ws = wb["Work Items"]
    for row in ws.iter_rows(min_row=5, values_only=True):
        if not row[0]:
            continue
        wi_id = str(row[0]).strip()
        title = (row[1] or "").strip()
        description = (row[2] or "").strip() or None
        assignee = parse_member_cell(row[6])
        items.append(
            {
                "work_item_id": wi_id,
                "title": title,
                "description": description,
                "work_type": (row[3] or "").strip() or None,
                "state_id": (row[4] or "").strip(),
                "priority": priority_from_excel(row[5]),
                "assignee_ids": [assignee] if assignee else [],
                "label_ids": [str(row[9]).strip()] if row[9] else [],
                "cycle_id": CYCLE_ID,
                "due_date": to_date_obj(row[7]),
                "estimate_hours": row[8],
                "hours_left": None,
                # WI-03 khong co updated_at / completed_at that: dung
                # created_at lam updated_at; completed_at de null.
                "created_at": to_datetime_utc(row[11]),
                "completed_at": None,
                "note": (row[12] or "").strip() or None,
            }
        )

    special_cases = []
    ws = wb["Tinh huong dac biet"]
    for row in ws.iter_rows(min_row=5, values_only=True):
        if not row[0]:
            continue
        special_cases.append(
            {
                "work_item_ids": [s.strip() for s in str(row[0]).split("/")
                                  if s.strip()],
                "kind": (row[1] or "").strip(),
                "description": (row[2] or "").strip(),
                "note_for_wi04": (row[3] or "").strip(),
            }
        )

    return members, items, special_cases


# ---------------------------------------------------------------------------
# Xay member / skill_profiles / workload — validate bang model that
# ---------------------------------------------------------------------------

def build_members(members, seeded_at: datetime):
    """MemberSummary that: member_id, project_id, display_name, status,
    role, eligible, fetched_at (UtcDatetime). Email + is_a03_fixture
    KHONG phai field cua model -> de rieng o member_meta."""
    out = []
    for m in members:
        out.append(MemberSummary.model_validate(
            {
                "member_id": m["member_id"],
                "project_id": PROJECT_ID,
                "display_name": m["display_name"],
                "status": m["status"] or "active",
                "role": m["role"],
                "eligible": bool(m["eligible"]),
                "fetched_at": seeded_at,
            }
        ).model_dump(mode="json"))
    return out


def build_skill_profiles(members, items, seeded_at: datetime):
    """1 dong / 1 ky nang / 1 thanh vien. Evidence:
    - SKILL_PROFILE: bang chung kinh nghiem (excerpt = cot 'Kinh
      nghiem' cua Excel), source_id = skill_id.
    - PLANE_WORK_ITEM (toi da 5, moi nhat theo ngay tao): cac Work
      Item Completed/Started cua nguoi do, source_hash = SHA-256
      (title + description) theo D11.
    Moi EvidenceRef + SkillProfile deu qua model_validate."""
    by_member_items = {}
    for it in items:
        for mid in it["assignee_ids"]:
            by_member_items.setdefault(mid, []).append(it)

    profiles = []
    for m in members:
        level = level_from_experience(m["experience"])
        history = sorted(
            [it for it in by_member_items.get(m["member_id"], [])
             if it["state_id"] in ("Completed", "Started",
                                   "Done", "In Progress")],
            key=lambda it: (
                it["created_at"]
                or datetime(1, 1, 1, tzinfo=timezone.utc),
                it["work_item_id"]),
            reverse=True,
        )[:5]
        for idx, skill in enumerate(split_skills(m["skills"]), start=1):
            skill_id = f"SK-{m['member_id']}-{idx:02d}"
            evidence = [
                EvidenceRef.model_validate(
                    {
                        "kind": "SKILL_PROFILE",
                        "source_id": skill_id,
                        "project_id": PROJECT_ID,
                        "source_hash": None,
                        "span_start": None,
                        "span_end": None,
                        "excerpt": m["experience"] or None,
                        "provenance": PROVENANCE,
                        "captured_at": seeded_at,
                    }
                )
            ]
            for it in history:
                evidence.append(
                    EvidenceRef.model_validate(
                        {
                            "kind": "PLANE_WORK_ITEM",
                            "source_id": it["work_item_id"],
                            "project_id": PROJECT_ID,
                            "source_hash": work_item_source_hash(
                                it["title"], it["description"]),
                            "span_start": None,
                            "span_end": None,
                            "excerpt": it["title"],
                            "provenance": PROVENANCE,
                            "captured_at": seeded_at,
                        }
                    )
                )
            profiles.append(SkillProfile.model_validate(
                {
                    "skill_id": skill_id,
                    "member_id": m["member_id"],
                    "project_id": PROJECT_ID,
                    "skill": skill,
                    "level": level,
                    "evidence": evidence,
                    "updated_at": seeded_at,
                    "provenance": SkillProvenance.SEED_DEMO,
                }
            ).model_dump(mode="json"))
    return profiles


def build_workload(items):
    """So lieu xac dinh theo dac ta §5.3 (chi bao, khong phai gio ranh).
    open = Started+Unstarted+Backlog; overdue/due_soon tinh bang helper
    is_due_date_in_past cua shared.models (D27, mui gio
    Asia/Ho_Chi_Minh) voi ngay tham chieu 18/11/2026.

    WorkloadSnapshot that CHI co open_count / overdue_count /
    due_soon_count / as_of — KHONG co due_soon_window_days (ban docx
    de xuat nhung code that khong co). completed_count /
    remaining_hours de rieng o workload_extra."""
    workload = {}
    workload_extra = {}
    members = sorted({mid for it in items for mid in it["assignee_ids"]})
    for mid in members:
        mine = [it for it in items if mid in it["assignee_ids"]]
        open_items = [it for it in mine
                      if it["state_id"] in ("Started", "Unstarted",
                                            "Backlog", "In Progress",
                                            "Todo")]
        overdue = [it for it in open_items
                   if it["due_date"] and is_due_date_in_past(
                       it["due_date"], now=REFERENCE_NOW)]
        due_soon = [it for it in open_items
                    if it["due_date"] and is_due_soon(
                        it["due_date"], now=REFERENCE_NOW)]
        workload[mid] = WorkloadSnapshot.model_validate(
            {
                "open_count": len(open_items),
                "overdue_count": len(overdue),
                "due_soon_count": len(due_soon),
                "as_of": REFERENCE_NOW,
            }
        ).model_dump(mode="json")
        workload_extra[mid] = {
            "completed_count": len([it for it in mine
                                    if it["state_id"] in ("Completed",
                                                          "Done")]),
            # File MiniShop co cot "Gio con lai" (hours_left) — dung no
            # vi chinh xac hon estimate; file cu khong co thi dung
            # estimate_hours nhu truoc.
            "remaining_hours": sum(
                (it.get("hours_left")
                 if it.get("hours_left") is not None
                 else (it["estimate_hours"] or 0))
                for it in open_items),
        }
    unassigned = [it for it in items if not it["assignee_ids"]]
    unassigned_pool = {
        "count": len(unassigned),
        "remaining_hours": sum(
            (it.get("hours_left")
             if it.get("hours_left") is not None
             else (it["estimate_hours"] or 0))
            for it in unassigned),
        "work_item_ids": [it["work_item_id"] for it in unassigned],
    }
    return workload, workload_extra, unassigned_pool


def build_work_items(items, seeded_at: datetime):
    """WorkItemDetail that (WorkItemSummary + provenance='seed_demo').
    CHI chua field cua model — cac field mo rong (sequence_label,
    work_type, state_group, note, source_hash, excerpt, snapshot_at,
    completed_at) de rieng o work_item_meta de snapshot van
    re-validate duoc bang WorkItemDetail.model_validate."""
    details = []
    meta = {}
    for it in items:
        updated_at = it["created_at"] or seeded_at
        details.append(WorkItemDetail.model_validate(
            {
                "work_item_id": it["work_item_id"],
                "project_id": PROJECT_ID,
                "title": it["title"],
                "description": it["description"],
                "assignee_ids": it["assignee_ids"],
                "state_id": it["state_id"],
                "cycle_id": it["cycle_id"],
                "label_ids": it["label_ids"],
                "priority": it["priority"],
                "due_date": it["due_date"],
                "created_at": it["created_at"] or seeded_at,
                "updated_at": updated_at,
                "provenance": PROVENANCE,
            }
        ).model_dump(mode="json"))
        meta[it["work_item_id"]] = {
            "sequence_label": it["work_item_id"],
            "work_type": it["work_type"],
            "state_group": STATE_GROUP.get(it["state_id"]),
            "note": it["note"],
            "source_hash": work_item_source_hash(it["title"],
                                                 it["description"]),
            "excerpt": excerpt_of(it["title"], it["description"]),
            "snapshot_at": utc_z(seeded_at),
            "completed_at": (utc_z(it["completed_at"])
                             if it.get("completed_at") else None),
        }
    return details, meta


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS skill_profiles (
    skill_id        TEXT PRIMARY KEY,
    member_id       TEXT NOT NULL,
    display_name    TEXT NOT NULL,
    role            TEXT,
    project_id      TEXT NOT NULL,
    skill           TEXT NOT NULL,
    level           TEXT NOT NULL,
    evidence_json   TEXT NOT NULL,
    provenance      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    eligible        INTEGER NOT NULL DEFAULT 1,
    is_a03_fixture  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS work_item_evidence (
    work_item_id    TEXT PRIMARY KEY,
    project_id      TEXT NOT NULL,
    sequence_label  TEXT,
    title           TEXT NOT NULL,
    description     TEXT,
    work_type       TEXT,
    state_id        TEXT,
    state_group     TEXT,
    priority        TEXT,
    assignee_ids    TEXT NOT NULL,
    label_ids       TEXT NOT NULL,
    cycle_id        TEXT,
    due_date        TEXT,
    created_at      TEXT,
    updated_at      TEXT,
    completed_at    TEXT,
    note            TEXT,
    provenance      TEXT NOT NULL,
    snapshot_at     TEXT NOT NULL,
    source_hash     TEXT NOT NULL,
    excerpt         TEXT
);
CREATE TABLE IF NOT EXISTS members (
    member_id       TEXT PRIMARY KEY,
    project_id      TEXT NOT NULL,
    display_name    TEXT NOT NULL,
    role            TEXT,
    email           TEXT,
    status          TEXT,
    eligible        INTEGER NOT NULL DEFAULT 1,
    is_a03_fixture  INTEGER NOT NULL DEFAULT 0,
    fetched_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workload (
    member_id       TEXT PRIMARY KEY,
    open_count      INTEGER NOT NULL,
    overdue_count   INTEGER NOT NULL,
    due_soon_count  INTEGER NOT NULL,
    as_of           TEXT NOT NULL,
    completed_count INTEGER NOT NULL,
    remaining_hours REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS seed_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- FTS5 cho fts_fallback.py (tim theo tu khoa khi Chroma khong dung duoc).
CREATE VIRTUAL TABLE IF NOT EXISTS work_item_evidence_fts
    USING fts5(work_item_id UNINDEXED, title, description,
               tokenize='unicode61');
"""


def write_sqlite(db_path: Path, members, profiles, details, meta_map,
                 workload, workload_extra, meta):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    try:
        con.executescript(SCHEMA_SQL)
        # Seed lai toan bo: deterministic + idempotent.
        for table in ("skill_profiles", "work_item_evidence",
                      "work_item_evidence_fts", "members", "workload",
                      "seed_meta"):
            con.execute(f"DELETE FROM {table}")
        member_by_id = {m["member_id"]: m for m in members}
        for m in members:
            src = member_by_id[m["member_id"]]
            con.execute(
                "INSERT INTO members (member_id, project_id, display_name,"
                " role, email, status, eligible, is_a03_fixture,"
                " fetched_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (src["member_id"], src["project_id"], src["display_name"],
                 src["role"], src.get("email"), src["status"],
                 1 if src["eligible"] else 0,
                 1 if src.get("is_a03_fixture") else 0,
                 src["fetched_at"]),
            )
        for p in profiles:
            con.execute(
                "INSERT INTO skill_profiles "
                "(skill_id, member_id, display_name, role, project_id, skill,"
                " level, evidence_json, provenance, updated_at, eligible,"
                " is_a03_fixture) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (p["skill_id"], p["member_id"],
                 member_by_id[p["member_id"]]["display_name"],
                 member_by_id[p["member_id"]]["role"],
                 p["project_id"], p["skill"], p["level"],
                 json.dumps(p["evidence"], ensure_ascii=False),
                 p["provenance"], p["updated_at"],
                 1 if member_by_id[p["member_id"]]["eligible"] else 0,
                 1 if member_by_id[p["member_id"]].get("is_a03_fixture")
                 else 0),
            )
        for it in details:
            mm = meta_map[it["work_item_id"]]
            con.execute(
                "INSERT INTO work_item_evidence "
                "(work_item_id, project_id, sequence_label, title, description,"
                " work_type, state_id, state_group, priority, assignee_ids,"
                " label_ids, cycle_id, due_date, created_at, updated_at,"
                " completed_at, note, provenance, snapshot_at, source_hash,"
                " excerpt) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (it["work_item_id"], it["project_id"],
                 mm["sequence_label"], it["title"], it["description"],
                 mm["work_type"], it["state_id"], mm["state_group"],
                 it["priority"],
                 json.dumps(it["assignee_ids"], ensure_ascii=False),
                 json.dumps(it["label_ids"], ensure_ascii=False),
                 it["cycle_id"], it["due_date"], it["created_at"],
                 it["updated_at"], mm["completed_at"], mm["note"],
                 it["provenance"], mm["snapshot_at"], mm["source_hash"],
                 mm["excerpt"]),
            )
            con.execute(
                "INSERT INTO work_item_evidence_fts "
                "(work_item_id, title, description) VALUES (?,?,?)",
                (it["work_item_id"], it["title"], it["description"] or ""),
            )
        for mid, wl in workload.items():
            extra = workload_extra[mid]
            con.execute(
                "INSERT INTO workload (member_id, open_count, overdue_count,"
                " due_soon_count, as_of, completed_count, remaining_hours)"
                " VALUES (?,?,?,?,?,?,?)",
                (mid, wl["open_count"], wl["overdue_count"],
                 wl["due_soon_count"], wl["as_of"],
                 extra["completed_count"], extra["remaining_hours"]),
            )
        for key, value in meta.items():
            con.execute("INSERT INTO seed_meta (key, value) VALUES (?,?)",
                        (key, value))
        con.commit()
    finally:
        con.close()


# ---------------------------------------------------------------------------
# Snapshot JSON
# ---------------------------------------------------------------------------

ID_MAPPING = {
    "project_id": PROJECT_ID,
    "project_id_note": "ID seed-local; PlaneProjectID that cho WI-07 gate",
    "member_id": "MEM-01..MEM-06 (goc file MiniShop) + MEM-07 "
                 "(fixture A03); giu nguyen",
    "work_item_id": "MS-1..MS-40 (goc file MiniShop); giu nguyen",
    "cycle_id": CYCLE_ID,
    "cycle_id_note": "ID seed-local; Cycle ID that cua Plane cho WI-07 gate",
    "skill_id": "SK-<member_id>-<nn> (nn = thu tu ky nang trong Excel)",
    "state_id": "gia tri 'Trang thai' goc trong Excel "
                "(Done/In Progress/Todo/Backlog/Cancelled); "
                "state_group suy ra: done/in_progress/todo/cancelled",
    "priority": "Excel 'Uu tien' -> Priority (none/low/medium/high/urgent); "
                "trong -> none (MS-32, MS-36)",
    "due_date": "Excel 'Deadline'; trong -> null (MS-20, MS-32..MS-40 "
                "mot so viec Backlog/Cancelled)",
    "assignee_ids": "Excel 'ID nguoi phu trach' -> [member_id]; "
                    "trong -> [] (MS-29, MS-30, MS-32, MS-36, MS-37)",
    "label_ids": "Excel 'Labels' -> [label] (tach theo dau phay); "
                 "trong -> []",
    "updated_at": "= created_at (file khong co timestamp cap nhat)",
    "completed_at": "Excel 'Ngay hoan thanh' (neu co); null neu chua xong",
}


def build_snapshot(settings, members, member_meta, profiles, details,
                   meta_map, workload, workload_extra, unassigned_pool,
                   special_cases, seeded_at: datetime, source_sha256: str,
                   source_name: str):
    return {
        "snapshot_version": SNAPSHOT_VERSION,
        "schema_version": SCHEMA_VERSION,  # tu shared.models
        "prompt_version": settings.prompt_version,  # tu Settings
        "embedding_model": settings.embedding_model,  # tu Settings
        "project": {
            "project_id": PROJECT_ID,
            "name": PROJECT_NAME,
            "cycle_id": CYCLE_ID,
            "cycle_name": CYCLE_NAME,
        },
        "source": {
            "file": source_name,
            "sha256": source_sha256,
            "seeded_at": utc_z(seeded_at),
            "provenance": PROVENANCE,
        },
        "reference": {
            "reference_date": REFERENCE_DATE.isoformat(),
            "due_soon_window_days": DUE_SOON_WINDOW_DAYS,
            "business_timezone": str(BUSINESS_TIMEZONE),
            "due_soon_definition": "today <= due <= today+7 (tinh ca ngay "
                                   "thu 7), tinh bang "
                                   "shared.models.is_due_date_in_past",
        },
        "counts": {
            "members": len(members),
            "skill_profiles": len(profiles),
            "work_items": len(details),
            "indexed_work_items": len(details),
        },
        "id_mapping": ID_MAPPING,
        "members": members,
        "member_meta": member_meta,
        "skill_profiles": profiles,
        "work_items": details,
        "work_item_meta": meta_map,
        "workload_by_member": workload,
        "workload_extra": workload_extra,
        "unassigned_pool": unassigned_pool,
        "special_cases": special_cases,
        "limitations": [
            "Seed data (provenance=seed_demo), chua phai du lieu Plane that — "
            "cho WI-07 API Gate chay xong moi thay bang Plane API.",
            "project_id/member_id/work_item_id la ID seed-local; anh xa sang "
            "ID chuan cua Plane sau gate (xem id_mapping).",
            "SkillLevel suy tu so nam kinh nghiem trong Excel, khong phai "
            "nang luc da xac minh (D21).",
            "updated_at = created_at vi file khong co timestamp cap nhat; "
            "completed_at lay tu cot 'Ngay hoan thanh' neu co.",
            "Member MEM-07 la fixture kiem thu A03 (trung display_name voi "
            "MEM-02), khong thuoc file goc, eligible=false.",
        ],
    }


# ---------------------------------------------------------------------------
# Duong dan mac dinh
# ---------------------------------------------------------------------------

EXCEL_NAME = "Dữ liệu giả lập.xlsx"


def resolve_excel(explicit: Path | None):
    """Tra ve (path, candidates_da_thu). Thu tu: --excel, env WI08_EXCEL,
    ./<ten>, f03/../../<ten> (deliverable), f03/../<ten>, f03/<ten>."""
    if explicit is not None:
        return Path(explicit), [Path(explicit)]
    env = os.environ.get("WI08_EXCEL")
    if env:
        return Path(env), [Path(env)]
    here = Path(__file__).resolve().parent
    candidates = [
        Path.cwd() / EXCEL_NAME,
        here.parent.parent / EXCEL_NAME,
        here.parent / EXCEL_NAME,
        here / EXCEL_NAME,
    ]
    for c in candidates:
        if c.exists():
            return c, candidates
    return None, candidates


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    settings = get_settings()
    if not _SHARED_CONFIG:
        print("[seed_f03] CANH BAO: khong import duoc shared.config — "
              "dung fallback local (chi de test ngoai repo).", file=sys.stderr)
    parser = argparse.ArgumentParser(
        description="Seed SQLite + snapshot JSON cho F03 tu Excel WI-03.")
    parser.add_argument("--excel", type=Path, default=None)
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--snapshot", type=Path, default=None)
    args = parser.parse_args(argv)

    excel_path, tried = resolve_excel(args.excel)
    if excel_path is None or not excel_path.exists():
        print("[seed_f03] LOI: khong tim thay file Excel. Da thu:",
              file=sys.stderr)
        for c in tried:
            print(f"  - {c}", file=sys.stderr)
        print("[seed_f03] Truyen --excel PATH hoac dat env WI08_EXCEL.",
              file=sys.stderr)
        return 2

    db_path = Path(args.db) if args.db else Path(settings.sqlite_db_path)
    snapshot_path = (Path(args.snapshot) if args.snapshot
                     else db_path.parent / "work_items_snapshot_v1.json")

    seeded_at = datetime.now(timezone.utc)
    source_sha256 = hashlib.sha256(excel_path.read_bytes()).hexdigest()
    members_raw, items, special_cases = read_excel(excel_path)
    errors = validate_dataset(members_raw, items)
    if errors:
        print("[seed_f03] LOI du lieu nguon — khong ghi SQLite/snapshot:",
              file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 3
    members = build_members(members_raw, seeded_at)
    member_meta = {
        m["member_id"]: {"email": m["email"],
                         "is_a03_fixture": bool(m["is_a03_fixture"])}
        for m in members_raw
    }
    # build_members tra ve dict model (khong co email/is_a03_fixture);
    # bo sung 2 truong nay tu member_meta de ghi bang members.
    profiles = build_skill_profiles(members_raw, items, seeded_at)
    workload, workload_extra, unassigned_pool = build_workload(items)
    details, meta_map = build_work_items(items, seeded_at)
    snapshot = build_snapshot(
        settings, members, member_meta, profiles, details, meta_map,
        workload, workload_extra, unassigned_pool, special_cases,
        seeded_at, source_sha256, excel_path.name)
    meta = {
        "schema_version": SCHEMA_VERSION,
        "snapshot_version": SNAPSHOT_VERSION,
        "prompt_version": settings.prompt_version,
        "embedding_model": settings.embedding_model,
        "seeded_at": utc_z(seeded_at),
        "source_file": excel_path.name,
        "source_sha256": source_sha256,
        "provenance": PROVENANCE,
        "project_id": PROJECT_ID,
        "reference_date": REFERENCE_DATE.isoformat(),
        "due_soon_window_days": str(DUE_SOON_WINDOW_DAYS),
        "members": str(len(members)),
        "skill_profiles": str(len(profiles)),
        "work_items": str(len(details)),
    }
    # write_sqlite can email/is_a03_fixture: bo sung vao dict members.
    members_for_db = []
    for m in members:
        d = dict(m)
        d["email"] = member_meta[m["member_id"]]["email"]
        d["is_a03_fixture"] = member_meta[m["member_id"]]["is_a03_fixture"]
        members_for_db.append(d)
    write_sqlite(db_path, members_for_db, profiles, details, meta_map,
                 workload, workload_extra, meta)
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot_path.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )

    levels = {}
    for p in profiles:
        levels[p["level"]] = levels.get(p["level"], 0) + 1
    print(f"[seed_f03] Excel : {excel_path} (sha256 {source_sha256[:12]}...)")
    print(f"[seed_f03] SQLite: {db_path}")
    print(f"[seed_f03]   members = {len(members)} "
          f"(MEM-01..MEM-06 + fixture A03 MEM-07)")
    print(f"[seed_f03]   skill_profiles = {len(profiles)} (levels {levels})")
    print(f"[seed_f03]   work_item_evidence = {len(details)} "
          f"(MS-1..MS-40, gom 2 Cancelled MS-39, MS-40)")
    print(f"[seed_f03]   FTS5 work_item_evidence_fts = {len(details)}")
    print(f"[seed_f03]   workload rows = {len(workload)} "
          f"(unassigned pool: {unassigned_pool['count']} items, "
          f"{unassigned_pool['remaining_hours']}h)")
    print(f"[seed_f03] Snapshot: {snapshot_path} "
          f"(version {SNAPSHOT_VERSION}, schema {SCHEMA_VERSION})")
    print(f"[seed_f03] Model validate OK: {len(profiles)} SkillProfile, "
          f"{len(details)} WorkItemDetail, {len(members)} MemberSummary, "
          f"{len(workload)} WorkloadSnapshot (schema {SCHEMA_VERSION})")
    print(f"[seed_f03] OK — provenance={PROVENANCE}, "
          f"seeded_at={utc_z(seeded_at)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
