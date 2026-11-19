# -*- coding: utf-8 -*-
"""
WI-08 — test_f03_wi08.py (tests/test_f03_wi08.py trong repo)
============================================================
Pytest cho F03 seed + Chroma RAG + FTS fallback.

Quy uoc repo (pyproject.toml): pythonpath = ["."], testpaths = ["tests"],
addopts = "-q". Chay tu repo root:
    python -m pytest tests/test_f03_wi08.py -v

Can file Excel 'Dữ liệu giả lập' (MiniShop, khong co trong repo —
Ngoc giu file goc):
    WI08_EXCEL=... python -m pytest tests/test_f03_wi08.py -v
Neu khong tim thay Excel, cac test can seed se SKIP (khong fail).
Test Chroma can chromadb + sentence-transformers; neu chua cai,
cac test do SKIP (pytest.importorskip). Test FTS chi can sqlite3
(co san) + openpyxl (de doc Excel).

Kiem chung chinh:
  - seed: dung so lieu Excel MiniShop (28 skill_profiles, 40 work items,
    14 truong hop dac biet), moi object validate bang model that
    cua shared.models (schema 1.2.0), workload khop sheet 'Workload'
    cua file, idempotent, fixture A03 (trung display_name).
  - config: load_settings() doc env LUC GOI; load_dotenv() khong
    ghi de env da co va luon bo qua PLANE_WRITE_TOKEN.
  - retrieval: 3 truy van Chroma tra evidence_work_item_ids hop le,
    loc dung member, loai Cancelled; FTS fallback tra ket qua khi
    Chroma khong kha dung, cung dang tra ve.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import date
from pathlib import Path

import pytest

# Repo root = thu muc cha cua tests/ (de import f03.* va shared.* khi
# chay pytest tu repo root voi pythonpath=["."]).
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from f03 import fts_fallback, rag_index, seed_f03  # noqa: E402
from shared.config import load_dotenv, load_settings  # noqa: E402
from shared.models import (  # noqa: E402
    SCHEMA_VERSION,
    DuplicateCandidate,
    MemberSummary,
    Recommendation,
    SkillProfile,
    WorkItemDetail,
    WorkItemDraft,
    WorkloadSnapshot,
)

PROJECT_ID = "proj-minishop-dev"
EXCEL_NAME = "Dữ liệu giả lập.xlsx"

# So lieu goc doc lap: sheet 'Workload' cua file MiniShop (tong viec /
# da xong / dang mo / gio con lai — gio con lai lay tu cot 'Gio con
# lai' cua sheet WorkItems, tinh cho MOI viec dang mo; rieng cot
# 'Gio con lai can lam (cycle dang xet)' cua sheet Workload chi tinh
# Sprint 12 nen KHAC so nay — xem README_WI08.md).
SHEET_WORKLOAD = {
    # member: (total, completed, open, remaining_hours)
    "MEM-01": (1, 0, 1, 3),
    "MEM-02": (8, 4, 4, 50),
    "MEM-03": (6, 2, 4, 16),
    "MEM-04": (7, 2, 5, 43),
    "MEM-05": (7, 2, 5, 55),
    "MEM-06": (4, 2, 2, 6),
}
UNASSIGNED_POOL = (5, 38)  # (count, remaining_hours)


def _find_excel() -> Path | None:
    env = os.environ.get("WI08_EXCEL")
    if env and Path(env).exists():
        return Path(env)
    for cand in (Path.cwd() / EXCEL_NAME, REPO_ROOT / EXCEL_NAME,
                 REPO_ROOT.parent / EXCEL_NAME):
        if cand.exists():
            return cand
    return None


@pytest.fixture(scope="session")
def excel_path():
    path = _find_excel()
    if path is None:
        pytest.skip(
            f"Khong tim thay {EXCEL_NAME} — dat env WI08_EXCEL "
            "toi file Excel 'Du lieu gia lap' (MiniShop) roi chay lai.")
    return path


@pytest.fixture(scope="session")
def seeded(tmp_path_factory, excel_path):
    """Chay seed 1 lan vao thu muc tam; tra ve db/snapshot/snapshot dict."""
    workdir = tmp_path_factory.mktemp("wi08_seed")
    db = workdir / "taskmate.sqlite3"
    snapshot = workdir / "work_items_snapshot_v1.json"
    rc = seed_f03.main(["--excel", str(excel_path),
                        "--db", str(db), "--snapshot", str(snapshot)])
    assert rc == 0
    data = json.loads(snapshot.read_text(encoding="utf-8"))
    return {"db": db, "snapshot": snapshot, "data": data,
            "excel": excel_path, "workdir": workdir}


@pytest.fixture(scope="module")
def chroma_index(seeded):
    """Build Chroma index 1 lan cho ca module (model e5 tai 1 lan)."""
    pytest.importorskip("chromadb")
    pytest.importorskip("sentence_transformers")
    persist = Path(seeded["workdir"]) / "chroma"
    stats = rag_index.build_index(seeded["snapshot"], persist,
                                  rebuild=True)
    assert stats["indexed_count"] == 40
    assert stats["collection_count"] == 40
    return {"persist_dir": persist, "snapshot": seeded["snapshot"]}


# ---------------------------------------------------------------------------
# shared.config
# ---------------------------------------------------------------------------

def test_config_reads_env_at_call_time(monkeypatch):
    """load_settings() doc env LUC GOI, khong phai luc import."""
    monkeypatch.setenv("SQLITE_DB_PATH", "./data/a.sqlite3")
    monkeypatch.setenv("CHROMA_PERSIST_DIR", "./data/chroma_a")
    monkeypatch.setenv("EMBEDDING_MODEL", "intfloat/multilingual-e5-small")
    s1 = load_settings()
    assert s1.sqlite_db_path == "./data/a.sqlite3"
    assert s1.chroma_persist_dir == "./data/chroma_a"
    monkeypatch.setenv("SQLITE_DB_PATH", "./data/b.sqlite3")
    s2 = load_settings()
    assert s2.sqlite_db_path == "./data/b.sqlite3"
    assert s1.sqlite_db_path == "./data/a.sqlite3"  # khong bi anh huong


def test_config_dotenv_does_not_override_and_ignores_write_token(
        tmp_path, monkeypatch):
    """load_dotenv(): khong ghi de env da co; LUON bo qua PLANE_WRITE_TOKEN.
    API that tra ve DANH SACH cac key vua nap (khong phai True/False):
    trong setup nay SQLITE_DB_PATH da co trong env nen bi bo qua,
    PLANE_WRITE_TOKEN luon bi bo; key moi WI08_TEST_MARKER phai duoc
    nap — de chung minh file .env that su duoc doc."""
    monkeypatch.setenv("SQLITE_DB_PATH", "./data/from-env.sqlite3")
    (tmp_path / ".env").write_text(
        "SQLITE_DB_PATH=./data/from-dotenv.sqlite3\n"
        "PLANE_WRITE_TOKEN=secret-khong-duoc-nap\n"
        "WI08_TEST_MARKER=loaded-ok\n",
        encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    loaded = load_dotenv()
    assert "WI08_TEST_MARKER" in loaded
    assert os.environ.get("WI08_TEST_MARKER") == "loaded-ok"
    settings = load_settings()
    assert settings.sqlite_db_path == "./data/from-env.sqlite3"
    assert not hasattr(settings, "PLANE_WRITE_TOKEN")
    assert "secret-khong-duoc-nap" not in repr(settings)


# ---------------------------------------------------------------------------
# seed: so dem + validate bang model that
# ---------------------------------------------------------------------------

def test_seed_counts(seeded):
    data = seeded["data"]
    assert data["schema_version"] == "1.2.0" == SCHEMA_VERSION
    assert data["counts"] == {
        "members": 7,  # MEM-01..MEM-06 + fixture A03 MEM-07
        "skill_profiles": 28,
        "work_items": 40,
        "indexed_work_items": 40,
    }
    assert len(data["special_cases"]) == 14
    assert data["source"]["provenance"] == "seed_demo"
    assert data["project"]["project_id"] == PROJECT_ID

    con = sqlite3.connect(seeded["db"])
    try:
        assert con.execute(
            "SELECT COUNT(*) FROM skill_profiles").fetchone()[0] == 28
        assert con.execute(
            "SELECT COUNT(*) FROM work_item_evidence").fetchone()[0] == 40
        assert con.execute(
            "SELECT COUNT(*) FROM work_item_evidence_fts").fetchone()[0] == 40
        assert con.execute(
            "SELECT COUNT(*) FROM members").fetchone()[0] == 7
        assert con.execute(
            "SELECT COUNT(*) FROM workload").fetchone()[0] == 6
    finally:
        con.close()


def test_seed_objects_validate_against_real_models(seeded):
    """Moi object seed phai validate duoc bang model that (schema 1.2.0).
    Dac biet: datetime phai co timezone (UtcDatetime), khong field thua
    (StrictModel extra='forbid')."""
    data = seeded["data"]
    for p in data["skill_profiles"]:
        obj = SkillProfile.model_validate(p)
        assert obj.provenance.value == "seed_demo"
        assert obj.updated_at.tzinfo is not None
    for it in data["work_items"]:
        obj = WorkItemDetail.model_validate(it)
        assert obj.provenance == "seed_demo"
        assert obj.created_at.tzinfo is not None
        assert obj.updated_at.tzinfo is not None
        # JSON xuat datetime dang ISO 8601 UTC, hau to Z
        assert it["created_at"].endswith("Z")
        assert it["updated_at"].endswith("Z")
    for m in data["members"]:
        MemberSummary.model_validate(m)
    for wl in data["workload_by_member"].values():
        WorkloadSnapshot.model_validate(wl)
    # Tat ca work item deu co title + state hop le
    states = {it["state_id"] for it in data["work_items"]}
    assert states == {"Done", "In Progress", "Todo", "Backlog",
                      "Cancelled"}


def test_seed_workload_matches_wi03_sheet(seeded):
    """Workload khop sheet 'Workload' cua file MiniShop (so lieu doc lap)."""
    data = seeded["data"]
    for mid, (total, completed, open_count, hours) in \
            SHEET_WORKLOAD.items():
        wl = data["workload_by_member"][mid]
        extra = data["workload_extra"][mid]
        assert wl["open_count"] == open_count, mid
        assert extra["completed_count"] == completed, mid
        assert extra["remaining_hours"] == hours, mid
        mine = [it for it in data["work_items"]
                if mid in it["assignee_ids"]
                and it["state_id"] != "Cancelled"]
        # Sheet 'Workload' ghi ro: "Viec Cancelled khong tinh vao tai"
        # nen tong so viec cua sheet KHONG gom MS-39 (Cancelled, MEM-02)
        # va MS-40 (Cancelled, MEM-04).
        assert len(mine) == total, mid
    assert [it["work_item_id"] for it in data["work_items"]
            if it["state_id"] == "Cancelled"] == ["MS-39", "MS-40"]
    assert data["unassigned_pool"]["count"] == UNASSIGNED_POOL[0]
    assert data["unassigned_pool"]["remaining_hours"] == UNASSIGNED_POOL[1]


def test_seed_overdue_and_due_soon(seeded):
    """Overdue = due < 18/11/2026 va con mo (MS-13/16/19/21/28 theo
    file MiniShop, khop OVD-01 + cot 'Qua han?'). Due_soon = due trong
    7 ngay ke tu 18/11, TINH CA ngay thu 7 (25/11): MS-18/22/23/31
    due 20/11 phai la due_soon cua nguoi phu trach."""
    data = seeded["data"]
    ref = date(2026, 11, 18)
    overdue_ids = set()
    for it in data["work_items"]:
        if it["state_id"] in ("In Progress", "Todo", "Backlog") \
                and it["due_date"] \
                and date.fromisoformat(it["due_date"]) < ref:
            overdue_ids.add(it["work_item_id"])
    assert overdue_ids == {"MS-13", "MS-16", "MS-19", "MS-21", "MS-28"}
    # MS-18/22/23/31 due 20/11 (= ref + 2) phai la due_soon
    boundary = {"MS-18", "MS-22", "MS-23", "MS-31"}
    for wid in boundary:
        it = next(x for x in data["work_items"]
                  if x["work_item_id"] == wid)
        assert it["due_date"] == "2026-11-20"
        assert it["assignee_ids"], wid
        mid = it["assignee_ids"][0]
        wl = data["workload_by_member"][mid]
        assert wl["due_soon_count"] >= 1, (wid, mid)
    # MS-30 chua giao, due 20/11 -> khong nam trong workload member
    it30 = next(x for x in data["work_items"]
                if x["work_item_id"] == "MS-30")
    assert it30["due_date"] == "2026-11-20"
    assert it30["assignee_ids"] == []
    # MS-24 due 03/12 (qua cua so 7 ngay) -> khong phai due_soon:
    # MEM-04 chi co 2 due_soon (MS-14, MS-22), khong gom MS-24.
    it24 = next(x for x in data["work_items"]
                if x["work_item_id"] == "MS-24")
    assert it24["due_date"] == "2026-12-03"
    assert data["workload_by_member"]["MEM-04"]["due_soon_count"] == 2


def _strip_volatile(obj):
    if isinstance(obj, dict):
        return {k: _strip_volatile(v) for k, v in obj.items()
                if k not in ("seeded_at", "snapshot_at", "updated_at",
                             "captured_at", "fetched_at")}
    if isinstance(obj, list):
        return [_strip_volatile(v) for v in obj]
    return obj


def test_seed_idempotent(seeded):
    """Chay seed 2 lan: noi dung (tru timestamp) giong het nhau."""
    data1 = seeded["data"]
    db2 = Path(seeded["workdir"]) / "taskmate2.sqlite3"
    snap2 = Path(seeded["workdir"]) / "work_items_snapshot_v2.json"
    rc = seed_f03.main(["--excel", str(seeded["excel"]),
                        "--db", str(db2), "--snapshot", str(snap2)])
    assert rc == 0
    data2 = json.loads(snap2.read_text(encoding="utf-8"))
    assert _strip_volatile(data1) == _strip_volatile(data2)
    con = sqlite3.connect(db2)
    try:
        assert con.execute(
            "SELECT COUNT(*) FROM skill_profiles").fetchone()[0] == 28
        assert con.execute(
            "SELECT COUNT(*) FROM work_item_evidence").fetchone()[0] == 40
    finally:
        con.close()


def test_a03_duplicate_display_name(seeded):
    """A03: MEM-02 va MEM-07 trung display_name, khac member_id.
    MEM-07 la fixture kiem thu: eligible=False, khong co work item."""
    data = seeded["data"]
    mem02 = next(m for m in data["members"] if m["member_id"] == "MEM-02")
    mem07 = next(m for m in data["members"] if m["member_id"] == "MEM-07")
    assert mem02["display_name"] == mem07["display_name"] == "Nguyễn Thu Hà"
    assert mem02["member_id"] != mem07["member_id"]
    assert mem07["eligible"] is False
    assert mem02["eligible"] is True
    assert data["member_meta"]["MEM-07"]["is_a03_fixture"] is True
    assert not [it for it in data["work_items"]
                if "MEM-07" in it["assignee_ids"]]
    mem07_profiles = [p for p in data["skill_profiles"]
                      if p["member_id"] == "MEM-07"]
    assert len(mem07_profiles) == 2
    assert all(p["level"] == "UNSPECIFIED" for p in mem07_profiles)
    # SkillLevel phan bo: 26 ADVANCED (6 thanh vien deu >= 3 nam kinh
    # nghiem nen level_from_experience tra ADVANCED), 2 UNSPECIFIED
    # (MEM-07 — experience cua fixture khong ghi so nam).
    levels = {}
    for p in data["skill_profiles"]:
        levels[p["level"]] = levels.get(p["level"], 0) + 1
    assert levels == {"ADVANCED": 26, "UNSPECIFIED": 2}


# ---------------------------------------------------------------------------
# Model that: nhung diem khac ban docx tom tat
# ---------------------------------------------------------------------------

def test_real_models_field_names():
    """WorkloadSnapshot that KHONG co due_soon_window_days;
    DuplicateCandidate dung match_basis (khong phai similarity_basis);
    WorkItemDraft.required_skills mac dinh []; SkillProfile tu choi
    datetime naive (UtcDatetime)."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        WorkloadSnapshot.model_validate(
            {"open_count": 1, "overdue_count": 0, "due_soon_count": 0,
             "as_of": "2026-11-18T00:00:00Z", "due_soon_window_days": 7})
    dc = DuplicateCandidate.model_validate(
        {"work_item_id": "MS-17", "title": "README",
         "match_basis": "same title",
         "observed_at": "2026-11-18T00:00:00Z"})
    assert dc.match_basis == "same title"
    with pytest.raises(ValidationError):
        DuplicateCandidate.model_validate(
            {"work_item_id": "MS-17", "title": "README",
             "similarity_basis": "same title",
             "observed_at": "2026-11-18T00:00:00Z"})
    assert WorkItemDraft(title="Lam gi do").required_skills == []
    with pytest.raises(ValidationError):
        SkillProfile.model_validate(
            {"skill_id": "SK-X-01", "member_id": "MEM-02",
             "project_id": PROJECT_ID, "skill": "Python",
             "level": "ADVANCED", "evidence": [],
             "updated_at": "2026-11-18T00:00:00",  # naive — bi reject
             "provenance": "seed_demo"})
    # Recommendation validator: data_complete=false bat buoc limitations
    assert Recommendation.model_fields["data_complete"] is not None


# ---------------------------------------------------------------------------
# Chroma retrieval — 3 truy van
# ---------------------------------------------------------------------------

QUERIES = [
    # (member_id, query, expected_ids_in_top5)
    # MS-17: bug dang nhap Google (MEM-05) — cap DUP-01 voi MS-31
    # (nhung MS-31 cua MEM-03 nen khong cung top 5 khi loc MEM-05).
    ("MEM-05", "sửa lỗi đăng nhập Google trên Android",
     {"MS-17"}),
    # MS-11 (VNPay sandbox) + MS-18 (VNPay production): cap SIM-02,
    # ca hai deu cua MEM-02.
    ("MEM-02", "tích hợp cổng thanh toán VNPay", {"MS-11", "MS-18"}),
    ("unassigned", "hỗ trợ đa ngôn ngữ Việt Anh", {"MS-37"}),
]


def test_chroma_retrieval_3_queries(chroma_index, seeded):
    data = seeded["data"]
    by_id = {it["work_item_id"]: it for it in data["work_items"]}
    for member_id, query, expected in QUERIES:
        result = rag_index.retrieve_similar_work_evidence(
            PROJECT_ID, member_id, query, top_k=5,
            persist_dir=chroma_index["persist_dir"],
            snapshot_path=chroma_index["snapshot"])
        assert result["backend"] == "chroma"
        ids = result["evidence_work_item_ids"]
        assert ids, (member_id, query)
        assert expected <= set(ids), (member_id, query, ids)
        assert "MS-39" not in ids and "MS-40" not in ids  # Cancelled
        for wid in ids:
            it = by_id[wid]
            owner = it["assignee_ids"][0] if it["assignee_ids"] \
                else "unassigned"
            assert owner == member_id, (wid, owner, member_id)
        cov = result["retrieval_coverage"]
        assert cov["members_with_evidence"] <= cov["members_attempted"]
        assert cov["source_counts"]["rag"] == len(ids)
        assert result["completeness"]["complete"] is True


def test_chroma_member_filter(chroma_index):
    """Query ve viec cua MEM-02 nhung hoi MEM-04: ket qua (neu co)
    chi duoc la viec cua MEM-04."""
    result = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-04", "tích hợp cổng thanh toán VNPay", top_k=5,
        persist_dir=chroma_index["persist_dir"])
    for e in result["evidence"]:
        assert e["work_item_id"] not in ("MS-11", "MS-18")  # cua MEM-02


def test_chroma_excludes_cancelled(chroma_index, seeded):
    """MS-39 (Cancelled, vi MoMo): mac dinh khong tra ve;
    include_cancelled=True thi tra ve khi hoi dung member cua no."""
    data = seeded["data"]
    ms39 = next(it for it in data["work_items"]
                if it["work_item_id"] == "MS-39")
    member = ms39["assignee_ids"][0] if ms39["assignee_ids"] \
        else "unassigned"
    off = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, member, "tích hợp ví MoMo", top_k=5,
        persist_dir=chroma_index["persist_dir"])
    assert "MS-39" not in off["evidence_work_item_ids"]
    on = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, member, "tích hợp ví MoMo", top_k=5,
        persist_dir=chroma_index["persist_dir"], include_cancelled=True)
    assert "MS-39" in on["evidence_work_item_ids"]


# ---------------------------------------------------------------------------
# FTS fallback
# ---------------------------------------------------------------------------

def test_fts_fallback_3_queries(seeded):
    cases = [
        ("MEM-05", "sửa lỗi đăng nhập Google trên Android",
         {"MS-17"}, "MS-17"),
        ("MEM-02", "tích hợp cổng thanh toán VNPay",
         {"MS-11", "MS-18"}, "MS-11"),
        ("unassigned", "hỗ trợ đa ngôn ngữ Việt Anh", {"MS-37"},
         "MS-37"),
    ]
    for member_id, query, expected, first in cases:
        result = fts_fallback.retrieve_similar_work_evidence(
            PROJECT_ID, member_id, query, top_k=5, db_path=seeded["db"])
        assert result["backend"] == "sqlite_fts"
        ids = result["evidence_work_item_ids"]
        assert expected <= set(ids), (member_id, query, ids)
        if first is not None:
            assert ids[0] == first, (member_id, query, ids)
        assert "MS-39" not in ids and "MS-40" not in ids
        assert result["retrieval_coverage"]["source_counts"][
            "structured_fallback"] == len(ids)


def test_fts_and_chroma_same_shape(seeded, chroma_index):
    """FTS va Chroma tra ve cung bo key — buoc xep hang phia sau
    khong phai doi code khi doi backend."""
    fts = fts_fallback.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-05", "đăng nhập Google", top_k=5,
        db_path=seeded["db"])
    chroma = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-05", "đăng nhập Google", top_k=5,
        persist_dir=chroma_index["persist_dir"])
    assert set(fts.keys()) == set(chroma.keys())


def test_fallback_when_chroma_down(seeded, tmp_path):
    """Chroma khong co collection -> retrieve_with_fallback roi ve FTS,
    ghi ro limitation, van tra dung dang."""
    result = rag_index.retrieve_with_fallback(
        PROJECT_ID, "MEM-05", "sửa lỗi đăng nhập Google trên Android",
        top_k=5, persist_dir=tmp_path / "chroma-trong",
        db_path=seeded["db"])
    assert result["backend"] == "sqlite_fts"
    assert "Chroma" in result["limitations"][0]
    assert "MS-17" in result["evidence_work_item_ids"]
    assert result["retrieval_coverage"]["source_counts"][
        "structured_fallback"] >= 1
