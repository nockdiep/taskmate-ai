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


# ---------------------------------------------------------------------------
# Regression — review F03 (stale index, scope, D11, validate, fallback)
# ---------------------------------------------------------------------------

def _write_snapshot(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _without(data: dict, wid: str) -> dict:
    import copy
    d = copy.deepcopy(data)
    d["work_items"] = [i for i in d["work_items"] if i["work_item_id"] != wid]
    d["work_item_meta"].pop(wid, None)
    return d


def test_source_hash_uses_shared_hashing_d11():
    """D11: seed hash phai trung shared.hashing (NFC + LF) — NFD/CRLF
    cua cung mot van ban phai cho cung hash."""
    import unicodedata
    from shared.hashing import compute_source_hash
    nfc = "Sửa lỗi đăng nhập\nmô tả"
    nfd_crlf = unicodedata.normalize("NFD", "Sửa lỗi đăng nhập") + "\r\nmô tả"
    assert seed_f03.sha256_text(nfd_crlf) == compute_source_hash(nfc)
    assert seed_f03.sha256_text(nfd_crlf) == seed_f03.sha256_text(nfc)


def test_seed_snapshot_integrity(seeded):
    """ID duy nhat, assignee thuoc Members (khong phai fixture A03),
    30-60 Work Items, provenance seed_demo o moi tang, hash D11."""
    from shared.hashing import compute_source_hash
    data = seeded["data"]
    items = data["work_items"]
    ids = [i["work_item_id"] for i in items]
    assert len(ids) == len(set(ids))
    assert seed_f03.MIN_WORK_ITEMS <= len(items) <= seed_f03.MAX_WORK_ITEMS
    members = {m["member_id"] for m in data["members"]}
    for it in items:
        assert it["project_id"] == PROJECT_ID
        assert it["provenance"] == "seed_demo"
        assert set(it["assignee_ids"]) <= members - {"MEM-07"}
        assert it["state_id"] in seed_f03.STATE_GROUP
        from f03.canonical import work_item_source_hash
        expected = work_item_source_hash(it["title"], it["description"])
        assert data["work_item_meta"][it["work_item_id"]][
            "source_hash"] == expected
    for p in data["skill_profiles"]:
        assert p["provenance"] == "seed_demo"
        assert all(e["provenance"] == "seed_demo" for e in p["evidence"])


def _item(wid, state="Done", assignees=("MEM-01",), title="T"):
    return {"work_item_id": wid, "title": title, "state_id": state,
            "assignee_ids": list(assignees)}


def _members():
    return [{"member_id": "MEM-01", "is_a03_fixture": False},
            {"member_id": "MEM-07", "is_a03_fixture": True}]


def test_normalize_state():
    assert seed_f03.normalize_state("  done ") == "Done"
    assert seed_f03.normalize_state("IN  PROGRESS") == "In Progress"
    with pytest.raises(ValueError):
        seed_f03.normalize_state("Archived")
    with pytest.raises(ValueError):
        seed_f03.normalize_state(None)


def test_validate_dataset_detects_integrity_errors():
    good = [_item(f"X-{n}") for n in range(30)]
    assert seed_f03.validate_dataset(_members(), good) == []
    # status chu thuong duoc chuan hoa ve nhan chuan
    lower = [_item(f"X-{n}", state="cancelled") for n in range(30)]
    assert seed_f03.validate_dataset(_members(), lower) == []
    assert lower[0]["state_id"] == "Cancelled"

    bad = [_item(f"X-{n}") for n in range(30)]
    bad[1] = _item("X-0")                          # trung ID
    bad[2] = _item("X-2", state="Archived")        # status la
    bad[3] = _item("X-3", assignees=("MEM-99",))   # assignee la
    bad[4] = _item("X-4", assignees=("MEM-07",))   # fixture A03
    bad[5] = _item("X-5", title="  ")              # title rong
    errors = "\n".join(seed_f03.validate_dataset(_members(), bad))
    for needle in ("trung", "Archived", "MEM-99", "fixture", "title rong"):
        assert needle in errors, needle
    too_few = [_item(f"X-{n}") for n in range(29)]
    assert any("ngoai khoang" in e
               for e in seed_f03.validate_dataset(_members(), too_few))
    too_many = [_item(f"X-{n}") for n in range(61)]
    assert any("ngoai khoang" in e
               for e in seed_f03.validate_dataset(_members(), too_many))


def test_seed_refuses_invalid_source_without_writing(tmp_path, monkeypatch):
    """Du lieu nguon loi -> rc != 0, khong ghi SQLite/snapshot."""
    monkeypatch.setattr(
        seed_f03, "read_excel",
        lambda _p: (_members(), [_item("X-1", state="Archived")], []))
    excel = tmp_path / "fake.xlsx"
    excel.write_bytes(b"x")
    db = tmp_path / "t.sqlite3"
    snap = tmp_path / "s.json"
    rc = seed_f03.main(["--excel", str(excel), "--db", str(db),
                        "--snapshot", str(snap)])
    assert rc == 3
    assert not db.exists() and not snap.exists()


def test_query_args_validated_without_fallback(seeded, chroma_index):
    """Tham so sai -> ValueError; KHONG bi gan nham la Chroma loi roi
    fallback sang FTS."""
    for kwargs in ({"query": ""}, {"query": "   "}, {"top_k": 0},
                   {"top_k": 51}, {"member_id": ""}):
        args = {"project_id": PROJECT_ID, "member_id": "MEM-02",
                "query": "VNPay", "top_k": 5, **kwargs}
        with pytest.raises(ValueError):
            rag_index.retrieve_with_fallback(
                args["project_id"], args["member_id"], args["query"],
                top_k=args["top_k"], persist_dir=chroma_index["persist_dir"],
                db_path=seeded["db"])
        with pytest.raises(ValueError):
            fts_fallback.retrieve_similar_work_evidence(
                args["project_id"], args["member_id"], args["query"],
                top_k=args["top_k"], db_path=seeded["db"])


def test_fts_missing_db_is_readonly_error(tmp_path):
    """Duong retrieval khong duoc tao file DB rong khi duong dan sai."""
    missing = tmp_path / "khong-co.sqlite3"
    with pytest.raises(FileNotFoundError):
        fts_fallback.retrieve_similar_work_evidence(
            PROJECT_ID, "MEM-02", "VNPay", db_path=missing)
    assert not missing.exists()


def test_fts_does_not_leak_other_project(seeded, tmp_path):
    """FTS: Work Item cua project khac (cung member, cung tu khoa,
    cung work_item_id) khong lot vao ket qua."""
    import shutil
    db = tmp_path / "two.sqlite3"
    shutil.copy(seeded["db"], db)
    from f03.canonical import work_item_source_hash
    # Row hop le (hash dung quy tac canonical) — de chi kiem ro ri project.
    good_hash = work_item_source_hash("Đăng nhập Google bí mật", "Google")
    con = sqlite3.connect(db)
    try:
        con.execute(
            "INSERT INTO work_item_evidence (work_item_id, project_id, title,"
            " description, state_id, state_group, assignee_ids, label_ids,"
            " provenance, snapshot_at, source_hash) VALUES"
            " ('MS-OTHER','proj-other','Đăng nhập Google bí mật','Google',"
            " 'Todo','todo','[\"MEM-05\"]','[]','seed_demo','x',?)",
            (good_hash,))
        con.execute(
            "INSERT INTO work_item_evidence_fts (work_item_id, title,"
            " description) VALUES ('MS-OTHER','Đăng nhập Google bí mật',"
            " 'Google')")
        con.commit()
    finally:
        con.close()
    mine = fts_fallback.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-05", "đăng nhập Google", top_k=10, db_path=db)
    assert "MS-OTHER" not in mine["evidence_work_item_ids"]
    other = fts_fallback.retrieve_similar_work_evidence(
        "proj-other", "MEM-05", "đăng nhập Google", top_k=10, db_path=db)
    assert other["evidence_work_item_ids"] == ["MS-OTHER"]


def test_fallback_reason_recorded_in_coverage(seeded, tmp_path):
    result = rag_index.retrieve_with_fallback(
        PROJECT_ID, "MEM-05", "đăng nhập Google", top_k=5,
        persist_dir=tmp_path / "chroma-khong-co", db_path=seeded["db"])
    assert result["backend"] == "sqlite_fts"
    assert "Chroma" in result["retrieval_coverage"]["limitations"][0]
    assert not (tmp_path / "chroma-khong-co").exists()


def test_fallback_fails_loudly_when_fts_also_down(tmp_path):
    """Ca Chroma va FTS deu hong -> raise, khong tra ket qua gia."""
    with pytest.raises(FileNotFoundError):
        rag_index.retrieve_with_fallback(
            PROJECT_ID, "MEM-05", "Google", top_k=5,
            persist_dir=tmp_path / "no-chroma",
            db_path=tmp_path / "no.sqlite3")


def test_chroma_resync_deletes_stale_items(seeded, tmp_path):
    """D26: build lai tu snapshot moi (khong --rebuild) phai xoa Work
    Item khong con trong snapshot; idempotent khi chay lai."""
    pytest.importorskip("chromadb")
    pytest.importorskip("sentence_transformers")
    persist = tmp_path / "chroma"
    full = seeded["data"]
    s1 = rag_index.build_index(seeded["snapshot"], persist, rebuild=True)
    again = rag_index.build_index(seeded["snapshot"], persist)
    assert s1["collection_count"] == again["collection_count"] == 40
    snap2 = _write_snapshot(tmp_path / "s2.json", _without(full, "MS-11"))
    s2 = rag_index.build_index(snap2, persist)
    assert s2["collection_count"] == 39
    assert s2["deleted_stale_count"] == 1
    r = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-02", "tích hợp cổng thanh toán VNPay",
        persist_dir=persist, snapshot_path=snap2)
    assert "MS-11" not in r["evidence_work_item_ids"]
    assert "MS-18" in r["evidence_work_item_ids"]
    assert r["completeness"]["complete"] is True


def test_chroma_post_filter_against_snapshot(chroma_index, seeded, tmp_path):
    """Index cu hon snapshot: evidence chi gom ID co trong snapshot va
    completeness bao stale, complete=False."""
    snap2 = _write_snapshot(tmp_path / "s2.json",
                            _without(seeded["data"], "MS-11"))
    r = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-02", "tích hợp cổng thanh toán VNPay",
        persist_dir=chroma_index["persist_dir"], snapshot_path=snap2)
    assert "MS-11" not in r["evidence_work_item_ids"]
    assert r["completeness"]["complete"] is False
    assert r["completeness"]["stale_work_item_ids"] == ["MS-11"]
    snapshot_ids = {i["work_item_id"] for i in seeded["data"]["work_items"]}
    assert set(r["evidence_work_item_ids"]) <= snapshot_ids - {"MS-11"}


def test_chroma_cross_project_same_work_item_id(seeded, tmp_path):
    """Hai project trung work_item_id: build khong loi, khong ghi de,
    truy van moi project chi thay du lieu cua project do."""
    import copy
    pytest.importorskip("chromadb")
    pytest.importorskip("sentence_transformers")
    d = copy.deepcopy(seeded["data"])
    other = copy.deepcopy(next(i for i in d["work_items"]
                               if i["work_item_id"] == "MS-17"))
    other.update(project_id="proj-other",
                 title="Đăng nhập Google dự án khác",
                 description="Bí mật của project khác")
    d["work_items"].append(other)
    snap = _write_snapshot(tmp_path / "two.json", d)
    persist = tmp_path / "chroma"
    stats = rag_index.build_index(snap, persist, rebuild=True)
    assert stats["collection_count"] == 41
    mine = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-05", "đăng nhập Google", top_k=10,
        persist_dir=persist, snapshot_path=snap)
    assert "MS-17" in mine["evidence_work_item_ids"]
    assert all(e["title"] != other["title"]
               and "Bí mật" not in e["excerpt"] for e in mine["evidence"])
    assert mine["completeness"]["complete"] is True
    theirs = rag_index.retrieve_similar_work_evidence(
        "proj-other", "MEM-05", "đăng nhập Google", top_k=10,
        persist_dir=persist, snapshot_path=snap)
    assert theirs["evidence_work_item_ids"] == ["MS-17"]
    assert theirs["evidence"][0]["title"] == "Đăng nhập Google dự án khác"


def test_chroma_embedding_model_mismatch(chroma_index, seeded):
    """Truy van bang model khac model da build -> loi ro rang (khong
    tra vector sai im lang); retrieve_with_fallback ghi ly do."""
    with pytest.raises(rag_index.IndexMismatchError):
        rag_index.retrieve_similar_work_evidence(
            PROJECT_ID, "MEM-02", "VNPay",
            persist_dir=chroma_index["persist_dir"],
            embedding_model="other/model-khong-ton-tai")
    r = rag_index.retrieve_with_fallback(
        PROJECT_ID, "MEM-02", "VNPay",
        persist_dir=chroma_index["persist_dir"], db_path=seeded["db"],
        embedding_model="other/model-khong-ton-tai")
    assert r["backend"] == "sqlite_fts"
    assert "IndexMismatchError" in r["limitations"][0]


def test_embedding_model_cache_keyed_by_name(monkeypatch):
    """Cache model theo ten: yeu cau model B khong duoc tra model A."""
    import types
    created = []

    class Fake:
        def __init__(self, name):
            created.append(name)

    monkeypatch.setitem(sys.modules, "sentence_transformers",
                        types.SimpleNamespace(SentenceTransformer=Fake))
    monkeypatch.setattr(rag_index, "_MODELS", {})
    a = rag_index.get_embedding_model("model/a")
    b = rag_index.get_embedding_model("model/b")
    assert a is not b and created == ["model/a", "model/b"]
    assert rag_index.get_embedding_model("model/a") is a


def test_chroma_persistent_reload_in_new_process(chroma_index):
    """Index luu tren dia va tai lai duoc o tien trinh moi (restart)."""
    import subprocess
    code = (
        "import json,sys; from f03 import rag_index as r; "
        "res=r.retrieve_similar_work_evidence('proj-minishop-dev','MEM-02',"
        "'tích hợp cổng thanh toán VNPay', persist_dir=sys.argv[1], "
        "snapshot_path=sys.argv[2]); "
        "print(json.dumps({'ids':res['evidence_work_item_ids'],"
        "'complete':res['completeness']['complete']}))")
    env = dict(os.environ, HF_HUB_OFFLINE="1", PYTHONIOENCODING="utf-8")
    out = subprocess.run(
        [sys.executable, "-c", code, str(chroma_index["persist_dir"]),
         str(chroma_index["snapshot"])],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", timeout=300, check=True)
    res = json.loads(out.stdout.strip().splitlines()[-1])
    assert {"MS-11", "MS-18"} <= set(res["ids"])
    assert res["complete"] is True


# ---------------------------------------------------------------------------
# Regression — Codex A1–A3 + gap hunt (N1–N7)
# ---------------------------------------------------------------------------

PROJ_B = "proj-b"
VNPAY = "tích hợp cổng thanh toán VNPay"


def _as_project(data: dict, project_id: str, seeded_at: str) -> dict:
    import copy
    d = copy.deepcopy(data)
    for it in d["work_items"]:
        it["project_id"] = project_id
    d["project"]["project_id"] = project_id
    d["source"]["seeded_at"] = seeded_at
    return d


def _edit(data: dict, wid: str, **fields) -> dict:
    import copy
    d = copy.deepcopy(data)
    for it in d["work_items"]:
        if it["work_item_id"] == wid:
            it.update(fields)
    return d


def _chroma_meta(persist: Path) -> tuple:
    col = rag_index.get_client(persist).get_collection(
        rag_index.COLLECTION_NAME)
    return col, dict(col.metadata or {})


@pytest.fixture()
def two_projects(seeded, tmp_path):
    """Index chua project A (seed) + project B (ban sao, cung ID)."""
    pytest.importorskip("chromadb")
    pytest.importorskip("sentence_transformers")
    persist = tmp_path / "chroma"
    snap_a = _write_snapshot(
        tmp_path / "a.json",
        _as_project(seeded["data"], PROJECT_ID, "2026-11-01T00:00:00Z"))
    snap_b = _write_snapshot(
        tmp_path / "b.json",
        _as_project(seeded["data"], PROJ_B, "2026-11-02T00:00:00Z"))
    rag_index.build_index(snap_a, persist)
    stats = rag_index.build_index(snap_b, persist)
    return {"persist": persist, "a": snap_a, "b": snap_b, "stats": stats,
            "tmp": tmp_path, "data": seeded["data"]}


def _query(env, project, snap, member="MEM-02", q=VNPAY, top_k=5):
    return rag_index.retrieve_similar_work_evidence(
        project, member, q, top_k=top_k, persist_dir=env["persist"],
        snapshot_path=snap)


def test_a1_build_b_keeps_a(two_projects):
    env = two_projects
    assert env["stats"]["collection_count"] == 80
    assert env["stats"]["deleted_stale_count"] == 0
    for project, snap in ((PROJECT_ID, env["a"]), (PROJ_B, env["b"])):
        r = _query(env, project, snap)
        assert {"MS-11", "MS-18"} <= set(r["evidence_work_item_ids"])
        assert r["completeness"]["complete"] is True


def test_a1_delete_item_in_a_only(two_projects):
    env = two_projects
    snap_a2 = _write_snapshot(
        env["tmp"] / "a2.json",
        _without(json.loads(env["a"].read_text(encoding="utf-8")), "MS-11"))
    stats = rag_index.build_index(snap_a2, env["persist"])
    assert stats["deleted_stale_count"] == 1
    assert stats["collection_count"] == 79
    a = _query(env, PROJECT_ID, snap_a2)
    assert "MS-11" not in a["evidence_work_item_ids"]
    assert a["completeness"]["complete"] is True
    b = _query(env, PROJ_B, env["b"])
    assert "MS-11" in b["evidence_work_item_ids"]
    assert b["completeness"]["complete"] is True


def test_a1_rebuild_a_keeps_b_and_is_idempotent(two_projects):
    env = two_projects
    r1 = rag_index.build_index(env["a"], env["persist"], rebuild=True)
    assert r1["collection_count"] == 80
    r2 = rag_index.build_index(env["a"], env["persist"])
    assert r2["collection_count"] == 80 and r2["deleted_stale_count"] == 0
    b = _query(env, PROJ_B, env["b"])
    assert {"MS-11", "MS-18"} <= set(b["evidence_work_item_ids"])
    assert b["completeness"]["complete"] is True


def test_a1_reset_collection_only_when_explicit(two_projects):
    env = two_projects
    stats = rag_index.build_index(env["a"], env["persist"],
                                  reset_collection=True)
    assert stats["collection_count"] == 40
    b = _query(env, PROJ_B, env["b"])
    assert b["evidence_work_item_ids"] == []
    assert b["completeness"]["complete"] is False  # B missing -> bao ro


def test_n5_per_project_index_metadata(two_projects):
    """Build B khong ghi de snapshot_at cua A; index_snapshot_at dung project."""
    env = two_projects
    a = _query(env, PROJECT_ID, env["a"])
    b = _query(env, PROJ_B, env["b"])
    assert a["index_snapshot_at"] == "2026-11-01T00:00:00Z"
    assert b["index_snapshot_at"] == "2026-11-02T00:00:00Z"
    _, meta = _chroma_meta(env["persist"])
    assert meta["embedding_model"] == load_settings().embedding_model


def test_n6_ids_with_separator_coexist(seeded, tmp_path):
    """B1 thay the lenh cam '::': 'p::q'+'r' va 'p'+'q::r' cung ton tai."""
    import copy
    pytest.importorskip("chromadb")
    pytest.importorskip("sentence_transformers")
    d = copy.deepcopy(seeded["data"])
    x = copy.deepcopy(d["work_items"][0])
    y = copy.deepcopy(d["work_items"][0])
    x["project_id"], x["work_item_id"] = "p::q", "r"
    y["project_id"], y["work_item_id"] = "p", "q::r"
    d["work_items"] += [x, y]
    stats = rag_index.build_index(_write_snapshot(tmp_path / "s.json", d),
                                  tmp_path / "chroma")
    assert stats["collection_count"] == 42


def test_a2_without_snapshot_is_not_complete(chroma_index):
    r = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-02", VNPAY, persist_dir=chroma_index["persist_dir"])
    assert r["completeness"]["complete"] is False
    assert r["completeness"]["verified_against_snapshot"] is False
    assert r["retrieval_coverage"]["read_complete"] is False
    assert any("snapshot" in x for x in r["limitations"])


@pytest.mark.parametrize("kind", ["missing", "corrupt", "not_dict",
                                  "bad_item", "dup", "wrong_project"])
def test_a2_bad_snapshot_fails_closed(chroma_index, seeded, tmp_path, kind):
    """Snapshot khong dung duoc -> SnapshotIntegrityError, KHONG fallback
    sang FTS (fallback chi danh cho loi Chroma)."""
    path = tmp_path / "s.json"
    if kind == "corrupt":
        path.write_text("{not json", encoding="utf-8")
    elif kind == "not_dict":
        path.write_text("[]", encoding="utf-8")
    elif kind == "bad_item":
        _write_snapshot(path, {"work_items": [{"work_item_id": "X"}]})
    elif kind == "dup":
        d = dict(seeded["data"])
        d["work_items"] = d["work_items"] + d["work_items"][:1]
        _write_snapshot(path, d)
    elif kind == "wrong_project":
        _write_snapshot(path, _as_project(seeded["data"], PROJ_B, "x"))
    with pytest.raises(rag_index.SnapshotIntegrityError):
        rag_index.retrieve_similar_work_evidence(
            PROJECT_ID, "MEM-02", VNPAY,
            persist_dir=chroma_index["persist_dir"], snapshot_path=path)
    with pytest.raises(rag_index.SnapshotIntegrityError):
        rag_index.retrieve_with_fallback(
            PROJECT_ID, "MEM-02", VNPAY, persist_dir=tmp_path / "no-chroma",
            db_path=seeded["db"], snapshot_path=path)


def test_a2_n2_outdated_content_dropped(chroma_index, seeded, tmp_path):
    """N2: ID con trong snapshot nhung noi dung da doi -> khong tra
    excerpt cu; completeness bao outdated; coverage khong complete."""
    snap = _write_snapshot(tmp_path / "s.json", _edit(
        seeded["data"], "MS-18", title="Viết tài liệu nội bộ",
        description="nội dung mới"))
    r = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-02", VNPAY, top_k=10,
        persist_dir=chroma_index["persist_dir"], snapshot_path=snap)
    assert "MS-18" not in r["evidence_work_item_ids"]
    assert r["completeness"]["outdated_work_item_ids"] == ["MS-18"]
    assert r["completeness"]["complete"] is False
    assert r["retrieval_coverage"]["read_complete"] is False


def test_n1_stale_index_coverage_not_complete(chroma_index, seeded, tmp_path):
    snap = _write_snapshot(tmp_path / "s.json",
                           _without(seeded["data"], "MS-11"))
    r = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-02", VNPAY, persist_dir=chroma_index["persist_dir"],
        snapshot_path=snap)
    assert r["completeness"]["complete"] is False
    assert r["retrieval_coverage"]["read_complete"] is False


def test_n3_fts_fallback_verified_against_snapshot(seeded, tmp_path):
    """FTS fallback khong tra ID da bi xoa / noi dung da doi so voi snapshot."""
    d = _edit(_without(seeded["data"], "MS-11"), "MS-18",
              title="Đổi nội dung VNPay", description="khác")
    snap = _write_snapshot(tmp_path / "s.json", d)
    r = rag_index.retrieve_with_fallback(
        PROJECT_ID, "MEM-02", VNPAY, persist_dir=tmp_path / "no-chroma",
        db_path=seeded["db"], snapshot_path=snap)
    assert r["backend"] == "sqlite_fts"
    assert "MS-11" not in r["evidence_work_item_ids"]
    assert "MS-18" not in r["evidence_work_item_ids"]
    c = r["completeness"]
    assert c["verified_against_snapshot"] is True
    assert c["stale_work_item_ids"] == ["MS-11"]
    assert c["outdated_work_item_ids"] == ["MS-18"]
    assert c["complete"] is False
    assert r["retrieval_coverage"]["read_complete"] is False
    ok = rag_index.retrieve_with_fallback(
        PROJECT_ID, "MEM-02", VNPAY, persist_dir=tmp_path / "no-chroma",
        db_path=seeded["db"], snapshot_path=seeded["snapshot"])
    assert ok["completeness"]["complete"] is True
    assert {"MS-11", "MS-18"} <= set(ok["evidence_work_item_ids"])


def test_fts_without_snapshot_not_complete(seeded):
    """Leader WI-08: SQLite FTS khong phai authoritative snapshot ->
    khong co snapshot thi complete=False, verified=False, co limitation;
    ket qua retrieval va loc member KHONG doi."""
    r = fts_fallback.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-02", VNPAY, top_k=5, db_path=seeded["db"])
    c = r["completeness"]
    assert c["complete"] is False
    assert c["verified_against_snapshot"] is False
    assert r["retrieval_coverage"]["read_complete"] is False
    assert any("snapshot" in x for x in r["limitations"])
    assert any("snapshot" in x
               for x in r["retrieval_coverage"]["limitations"])
    assert r["evidence_work_item_ids"][:2] == ["MS-11", "MS-18"]
    by_id = {i["work_item_id"]: i for i in seeded["data"]["work_items"]}
    assert all("MEM-02" in by_id[w]["assignee_ids"]
               for w in r["evidence_work_item_ids"])


def test_fts_with_snapshot_complete_same_results(seeded):
    """Co snapshot hop le -> complete=True, verified=True; evidence giong
    het truong hop khong co snapshot (chi khac y nghia completeness)."""
    snapshot = rag_index.load_snapshot(seeded["snapshot"], PROJECT_ID)
    expected = rag_index.snapshot_expected(snapshot, PROJECT_ID, "MEM-02",
                                           False)
    verified = fts_fallback.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-02", VNPAY, top_k=5, db_path=seeded["db"],
        expected_hashes=expected)
    plain = fts_fallback.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-02", VNPAY, top_k=5, db_path=seeded["db"])
    assert verified["completeness"]["complete"] is True
    assert verified["completeness"]["verified_against_snapshot"] is True
    assert verified["retrieval_coverage"]["read_complete"] is True
    assert verified["evidence_work_item_ids"] == plain[
        "evidence_work_item_ids"]


def test_chroma_fts_complete_semantics_consistent(seeded, chroma_index,
                                                  tmp_path):
    """Chroma va FTS cung y nghia complete: khong snapshot -> False;
    snapshot hop le -> True; verified_against_snapshot khop."""
    for snap, want in ((None, False), (seeded["snapshot"], True)):
        chroma = rag_index.retrieve_similar_work_evidence(
            PROJECT_ID, "MEM-02", VNPAY,
            persist_dir=chroma_index["persist_dir"], snapshot_path=snap)
        fts = rag_index.retrieve_with_fallback(
            PROJECT_ID, "MEM-02", VNPAY, persist_dir=tmp_path / "no-chroma",
            db_path=seeded["db"], snapshot_path=snap)
        assert fts["backend"] == "sqlite_fts"
        for r in (chroma, fts):
            assert r["completeness"]["complete"] is want, (snap, r["backend"])
            assert r["completeness"]["verified_against_snapshot"] is want
            assert r["retrieval_coverage"]["read_complete"] is want


def test_n4_fts_partial_index_not_complete(seeded, tmp_path):
    import shutil
    db = tmp_path / "t.sqlite3"
    shutil.copy(seeded["db"], db)
    con = sqlite3.connect(db)
    try:
        con.execute("DELETE FROM work_item_evidence_fts "
                    "WHERE work_item_id='MS-11'")
        con.commit()
    finally:
        con.close()
    r = fts_fallback.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-02", VNPAY, db_path=db)
    assert r["completeness"]["complete"] is False
    assert r["completeness"]["missing_work_item_ids"] == ["MS-11"]
    assert r["retrieval_coverage"]["read_complete"] is False


@pytest.mark.parametrize("value", ["missing", "", "  ", 123, "other/model"])
def test_a3_bad_model_metadata_rejected(seeded, tmp_path, value):
    """Metadata model thieu/rong/sai kieu/khac -> IndexMismatchError khi
    query; fallback ghi ly do; build tiep cung bi chan (khong tu xoa)."""
    pytest.importorskip("chromadb")
    pytest.importorskip("sentence_transformers")
    persist = tmp_path / "chroma"
    rag_index.build_index(seeded["snapshot"], persist)
    col, meta = _chroma_meta(persist)
    meta.pop("embedding_model")
    if value != "missing":
        meta["embedding_model"] = value
    col.modify(metadata=meta)
    with pytest.raises(rag_index.IndexMismatchError):
        rag_index.retrieve_similar_work_evidence(
            PROJECT_ID, "MEM-02", VNPAY, persist_dir=persist,
            snapshot_path=seeded["snapshot"])
    r = rag_index.retrieve_with_fallback(
        PROJECT_ID, "MEM-02", VNPAY, persist_dir=persist,
        db_path=seeded["db"], snapshot_path=seeded["snapshot"])
    assert r["backend"] == "sqlite_fts"
    assert "IndexMismatchError" in r["retrieval_coverage"]["limitations"][0]
    with pytest.raises(rag_index.IndexMismatchError):
        rag_index.build_index(seeded["snapshot"], persist)
    assert col.count() == 40  # khong xoa du lieu
    # Chi reset ro rang moi sua duoc index
    stats = rag_index.build_index(seeded["snapshot"], persist,
                                  reset_collection=True)
    assert stats["collection_count"] == 40
    ok = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-02", VNPAY, persist_dir=persist,
        snapshot_path=seeded["snapshot"])
    assert ok["backend"] == "chroma" and ok["completeness"]["complete"]


def test_n7_multi_assignee_read_preserved_d17(seeded, tmp_path):
    """D17: READ giu lich su nhieu assignee — assignee thu hai van thay
    Work Item trong Chroma va FTS; seed khong chan multi-assignee."""
    import shutil
    pytest.importorskip("chromadb")
    pytest.importorskip("sentence_transformers")
    d = _edit(seeded["data"], "MS-11", assignee_ids=["MEM-02", "MEM-03"])
    snap = _write_snapshot(tmp_path / "s.json", d)
    persist = tmp_path / "chroma"
    rag_index.build_index(snap, persist)
    for member in ("MEM-02", "MEM-03"):
        r = rag_index.retrieve_similar_work_evidence(
            PROJECT_ID, member, "VNPay sandbox", top_k=10,
            persist_dir=persist, snapshot_path=snap)
        assert "MS-11" in r["evidence_work_item_ids"], member
        assert r["completeness"]["complete"] is True
    db = tmp_path / "t.sqlite3"
    shutil.copy(seeded["db"], db)
    con = sqlite3.connect(db)
    try:
        con.execute("UPDATE work_item_evidence SET assignee_ids="
                    "'[\"MEM-02\", \"MEM-03\"]' WHERE work_item_id='MS-11'")
        con.commit()
    finally:
        con.close()
    f = fts_fallback.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-03", "VNPay sandbox", top_k=10, db_path=db)
    assert "MS-11" in f["evidence_work_item_ids"]
    members = [{"member_id": "MEM-02"}, {"member_id": "MEM-03"}]
    items = [_item(f"X-{n}", assignees=("MEM-02", "MEM-03"))
             for n in range(30)]
    assert seed_f03.validate_dataset(members, items) == []
    # Doi assignee: re-sync xoa co member cu
    d2 = _edit(d, "MS-11", assignee_ids=["MEM-02"])
    snap2 = _write_snapshot(tmp_path / "s2.json", d2)
    rag_index.build_index(snap2, persist)
    r = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-03", "VNPay sandbox", top_k=10,
        persist_dir=persist, snapshot_path=snap2)
    assert "MS-11" not in r["evidence_work_item_ids"]
    assert r["completeness"]["complete"] is True


# ---------------------------------------------------------------------------
# Regression — Codex B1–B3 + gap hunt
# ---------------------------------------------------------------------------

from f03 import canonical  # noqa: E402

ID_PAIRS = [
    ("proj:", "X"), ("proj", ":X"),            # probe Codex B1
    ("p::q", "r"), ("p", "q::r"),
    ("a", "b,c"), ("a,b", "c"),
    ('a"', "b"), ("a", '"b'),
    ("a\\", "b"), ("a", "\\b"),
    ("dự-án", "việc"), ("dự", "-án:việc"),
    ("wi2:", "x"), ("[", "]"), ("😀", "😀"),
]


def test_b1_chroma_id_injective_and_reversible():
    ids = [canonical.chroma_doc_id(p, w) for p, w in ID_PAIRS]
    assert len(set(ids)) == len(ID_PAIRS)
    for (p, w), doc_id in zip(ID_PAIRS, ids):
        assert canonical.parse_chroma_doc_id(doc_id) == (p, w)
    for legacy in ("proj:::X", "proj-minishop-dev::MS-11", "MS-11",
                   "wi2:not-json", 'wi2:["a"]', 'wi2:[ "a","b"]'):
        assert canonical.parse_chroma_doc_id(legacy) is None


def _single(project, wid, title, data):
    import copy
    d = copy.deepcopy(data)
    it = copy.deepcopy(d["work_items"][0])
    it.update(project_id=project, work_item_id=wid, title=title,
              description="mô tả", assignee_ids=["MEM-02"], state_id="Done")
    d["work_items"] = [it]
    d["work_item_meta"] = {}
    d["project"]["project_id"] = project
    return d


def test_b1_codex_probe_build_a_then_b(seeded, tmp_path):
    """'proj:'+'X' va 'proj'+':X' truoc day cung ID 'proj:::X' -> B ghi de A."""
    pytest.importorskip("chromadb")
    pytest.importorskip("sentence_transformers")
    persist = tmp_path / "chroma"
    pairs = [("proj:", "X", "Tích hợp VNPay A"),
             ("proj", ":X", "Tích hợp VNPay B"),
             ("dự-án", "việc", "Tích hợp VNPay C"),
             ("dự", "-án:việc", "Tích hợp VNPay D")]
    snaps = []
    for n, (p, w, t) in enumerate(pairs):
        s = _write_snapshot(tmp_path / f"s{n}.json",
                            _single(p, w, t, seeded["data"]))
        snaps.append(s)
        rag_index.build_index(s, persist)
    col, _ = _chroma_meta(persist)
    assert col.count() == len(pairs)
    for (p, w, t), s in zip(pairs, snaps):
        r = rag_index.retrieve_similar_work_evidence(
            p, "MEM-02", "VNPay", persist_dir=persist, snapshot_path=s)
        assert r["evidence_work_item_ids"] == [w], p
        assert r["evidence"][0]["title"] == t
        assert r["completeness"]["complete"] is True
    # Rebuild 'proj' khong dong toi 'proj:'
    rag_index.build_index(snaps[1], persist, rebuild=True)
    assert col.count() == len(pairs)
    r = rag_index.retrieve_similar_work_evidence(
        "proj:", "MEM-02", "VNPay", persist_dir=persist,
        snapshot_path=snaps[0])
    assert r["evidence_work_item_ids"] == ["X"]


LEGACY_COLLIDING_ID = 'wi2:["new","X"]'


def _multi(project, items, data):
    import copy
    d = copy.deepcopy(data)
    base = d["work_items"][0]
    d["work_items"] = []
    for wid, title in items:
        it = copy.deepcopy(base)
        it.update(project_id=project, work_item_id=wid, title=title,
                  description="mô tả", assignee_ids=["MEM-02"],
                  state_id="Done")
        d["work_items"].append(it)
    d["work_item_meta"] = {}
    d["project"]["project_id"] = project
    return d


@pytest.fixture()
def legacy_collision_index(seeded, tmp_path):
    """Index co project 'seedproj' + document legacy thuoc project
    'legacy' voi work_item_id = Chroma ID moi cua ('new','X')."""
    pytest.importorskip("chromadb")
    pytest.importorskip("sentence_transformers")
    persist = tmp_path / "chroma"
    seed_snap = _write_snapshot(tmp_path / "seedproj.json", _multi(
        "seedproj", [("S1", "Seed VNPay"), ("S2", "Seed thứ hai")],
        seeded["data"]))
    rag_index.build_index(seed_snap, persist)
    col, _ = _chroma_meta(persist)
    emb = col.get(include=["embeddings"])["embeddings"][0]
    assert canonical.chroma_doc_id("new", "X") == LEGACY_COLLIDING_ID
    col.add(ids=[LEGACY_COLLIDING_ID], embeddings=[emb],
            documents=["Legacy doc"],
            metadatas=[{"project_id": "legacy",
                        "work_item_id": LEGACY_COLLIDING_ID,
                        "title": "Legacy doc", "description": "",
                        "m::MEM-02": True}])
    snapshot = col.get(include=["metadatas", "documents"])
    return {"persist": persist, "col": col, "seed_snap": seed_snap,
            "before": snapshot, "tmp": tmp_path}


def _state(col):
    got = col.get(include=["metadatas", "documents"])
    return sorted(zip(got["ids"],
                      [json.dumps(m, sort_keys=True) for m in got["metadatas"]],
                      got["documents"]))


@pytest.mark.parametrize("rebuild", [False, True])
def test_legacy_id_collision_fails_closed(seeded, legacy_collision_index,
                                          rebuild):
    """Probe Codex: build project 'new' item 'X' -> IndexCollisionError;
    document legacy nguyen ven; khong partial write (Y khong duoc ghi,
    rebuild khong xoa gi); khong tu reset collection."""
    env = legacy_collision_index
    before = _state(env["col"])
    snap_new = _write_snapshot(env["tmp"] / "new.json", _multi(
        "new", [("Y", "Không va chạm"), ("X", "Tích hợp VNPay mới")],
        seeded["data"]))
    with pytest.raises(rag_index.IndexCollisionError) as exc:
        rag_index.build_index(snap_new, env["persist"], rebuild=rebuild)
    assert LEGACY_COLLIDING_ID in str(exc.value)
    assert "'legacy'" in str(exc.value)
    assert _state(env["col"]) == before  # khong ghi/xoa document nao
    got = env["col"].get(ids=[LEGACY_COLLIDING_ID], include=["metadatas"])
    assert got["metadatas"][0]["project_id"] == "legacy"
    assert env["col"].get(ids=[canonical.chroma_doc_id("new", "Y")])[
        "ids"] == []
    _, meta = _chroma_meta(env["persist"])
    assert "snapshot_at::new" not in meta  # metadata collection khong doi
    # Collision khong bi nuot thanh fallback: day la loi build, retrieval
    # cua 'new' van bao thieu thay vi tra du lieu cua 'legacy'.
    r = rag_index.retrieve_similar_work_evidence(
        "new", "MEM-02", "VNPay", persist_dir=env["persist"],
        snapshot_path=snap_new)
    assert r["evidence_work_item_ids"] == []
    assert r["completeness"]["complete"] is False


def test_legacy_collision_controls(seeded, legacy_collision_index):
    """Control: project khong collision build/rebuild/stale-delete binh
    thuong va khong dong toi document legacy."""
    env = legacy_collision_index
    legacy_before = env["col"].get(ids=[LEGACY_COLLIDING_ID],
                                   include=["metadatas", "documents"])
    other = _write_snapshot(env["tmp"] / "other.json", _multi(
        "other", [("X", "Other VNPay"), ("Z", "Other Z")], seeded["data"]))
    stats = rag_index.build_index(other, env["persist"])
    assert stats["collection_count"] == 5
    rag_index.build_index(env["seed_snap"], env["persist"], rebuild=True)
    shrunk = _write_snapshot(env["tmp"] / "seed2.json", _multi(
        "seedproj", [("S1", "Seed VNPay")], seeded["data"]))
    stats = rag_index.build_index(shrunk, env["persist"])
    assert stats["deleted_stale_count"] == 1
    assert stats["collection_count"] == 4
    for project, snap, want in (("other", other, "X"),
                                ("seedproj", shrunk, "S1")):
        r = rag_index.retrieve_similar_work_evidence(
            project, "MEM-02", "VNPay", persist_dir=env["persist"],
            snapshot_path=snap)
        assert want in r["evidence_work_item_ids"]
        assert r["completeness"]["complete"] is True
    assert env["col"].get(ids=[LEGACY_COLLIDING_ID],
                          include=["metadatas", "documents"]) == legacy_before


def test_b1_legacy_ids_flagged_then_removed_by_sync(seeded, tmp_path):
    """Index con ID legacy ('p::w', 'w'): query bao index_stale,
    complete=False; build lai (khong reset) xoa ID legacy trong scope."""
    pytest.importorskip("chromadb")
    pytest.importorskip("sentence_transformers")
    persist = tmp_path / "chroma"
    rag_index.build_index(seeded["snapshot"], persist)
    col, _ = _chroma_meta(persist)
    g = col.get(where={"work_item_id": "MS-11"},
                include=["embeddings", "metadatas", "documents"])
    for legacy in (f"{PROJECT_ID}::MS-11", "MS-11"):
        col.add(ids=[legacy], embeddings=[g["embeddings"][0]],
                metadatas=[g["metadatas"][0]], documents=[g["documents"][0]])
    r = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-02", VNPAY, persist_dir=persist,
        snapshot_path=seeded["snapshot"])
    assert r["completeness"]["complete"] is False
    assert r["completeness"]["index_stale_work_item_ids"] == ["MS-11"]
    stats = rag_index.build_index(seeded["snapshot"], persist)
    assert stats["deleted_stale_count"] == 2
    assert stats["collection_count"] == 40
    r = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-02", VNPAY, persist_dir=persist,
        snapshot_path=seeded["snapshot"])
    assert r["completeness"]["complete"] is True


def test_b2_field_boundary_hash():
    import unicodedata
    h = canonical.work_item_source_hash
    # Probe Codex
    assert h("Alpha", "Beta\nGamma") != h("Alpha\nBeta", "Gamma")
    # Ranh gioi + noi dung rong
    assert h("", "x") != h("x", "")
    assert h("a", None) == h("a", "")
    assert h("", None) == h("", "")
    assert h("a\n", "b") != h("a", "\nb")
    # Chuan hoa D11: NFC/NFD, CRLF/LF tung truong
    nfc = "Tích hợp VNPay"
    nfd = unicodedata.normalize("NFD", nfc)
    assert nfc != nfd and h(nfd, "x") == h(nfc, "x")
    assert h("t", "a\r\nb") == h("t", "a\nb") == h("t", "a\rb")
    assert len(h("t", "d")) == 64  # dinh dang Sha256Hex giu nguyen


def test_b2_same_rule_seed_sqlite_chroma_snapshot(seeded, chroma_index):
    """Seed (snapshot meta + SQLite), Chroma metadata va snapshot
    verification dung CUNG quy tac hash."""
    data = seeded["data"]
    rule = {i["work_item_id"]: canonical.work_item_source_hash(
        i["title"], i["description"]) for i in data["work_items"]}
    assert {w: m["source_hash"] for w, m in
            data["work_item_meta"].items()} == rule
    con = sqlite3.connect(seeded["db"])
    try:
        assert dict(con.execute(
            "SELECT work_item_id, source_hash FROM work_item_evidence")) == rule
    finally:
        con.close()
    for p in data["skill_profiles"]:
        for e in p["evidence"]:
            if e["kind"] == "PLANE_WORK_ITEM":
                assert e["source_hash"] == rule[e["source_id"]]
    col, _ = _chroma_meta(chroma_index["persist_dir"])
    got = col.get(include=["metadatas"])
    assert {m["work_item_id"]: m["source_hash"]
            for m in got["metadatas"]} == rule
    snapshot = rag_index.load_snapshot(seeded["snapshot"], PROJECT_ID)
    exp = rag_index.snapshot_expected(snapshot, PROJECT_ID, "MEM-02", True)
    assert all(rule[w] == v for w, v in exp.items())


def test_b2_codex_probe_old_index_new_snapshot(seeded, tmp_path):
    """Index version cu (Alpha | Beta\\nGamma), snapshot version moi
    (Alpha\\nBeta | Gamma): khong tra excerpt cu, bao outdated."""
    pytest.importorskip("chromadb")
    pytest.importorskip("sentence_transformers")
    old = _write_snapshot(tmp_path / "old.json", _edit(
        seeded["data"], "MS-11", title="Alpha", description="Beta\nGamma"))
    new = _write_snapshot(tmp_path / "new.json", _edit(
        seeded["data"], "MS-11", title="Alpha\nBeta", description="Gamma"))
    persist = tmp_path / "chroma"
    rag_index.build_index(old, persist)
    r = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-02", "Alpha Beta Gamma", top_k=10,
        persist_dir=persist, snapshot_path=new)
    assert "MS-11" not in r["evidence_work_item_ids"]
    assert r["completeness"]["outdated_work_item_ids"] == ["MS-11"]
    assert r["completeness"]["complete"] is False
    # Sau sync: tra dung truong moi (title co xuong dong giu nguyen)
    rag_index.build_index(new, persist)
    r = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-02", "Alpha Beta Gamma", top_k=10,
        persist_dir=persist, snapshot_path=new)
    e = next(x for x in r["evidence"] if x["work_item_id"] == "MS-11")
    assert e["title"] == "Alpha\nBeta" and e["excerpt"] == "Gamma"
    assert r["completeness"]["complete"] is True


def _fts_db(seeded, tmp_path, sql: str) -> Path:
    import shutil
    db = tmp_path / "fts.sqlite3"
    shutil.copy(seeded["db"], db)
    con = sqlite3.connect(db)
    try:
        con.executescript(sql)
        con.commit()
    finally:
        con.close()
    return db


def _fts_verified(seeded, db, query=VNPAY, member="MEM-02"):
    snapshot = rag_index.load_snapshot(seeded["snapshot"], PROJECT_ID)
    return fts_fallback.retrieve_similar_work_evidence(
        PROJECT_ID, member, query, top_k=10, db_path=db,
        expected_hashes=rag_index.snapshot_expected(
            snapshot, PROJECT_ID, member, False))


def test_b3_codex_probe_stale_fts_text(seeded, tmp_path):
    """Probe Codex: bang evidence dung (VNPay, hash khop snapshot) nhung
    FTS con text 'Google' -> query VNPay [] va TRUOC DAY complete=True."""
    db = _fts_db(seeded, tmp_path, """
        UPDATE work_item_evidence_fts SET title='Đăng nhập Google',
               description='Google OAuth' WHERE work_item_id IN
               ('MS-11','MS-18');""")
    r = _fts_verified(seeded, db)
    assert "MS-11" not in r["evidence_work_item_ids"]
    c = r["completeness"]
    assert c["verified_against_snapshot"] is True
    assert c["complete"] is False
    assert {"MS-11", "MS-18"} <= set(c["index_stale_work_item_ids"])
    assert r["retrieval_coverage"]["read_complete"] is False
    g = _fts_verified(seeded, db, query="Google")
    assert not {"MS-11", "MS-18"} & set(g["evidence_work_item_ids"])


@pytest.mark.parametrize("case,sql,field", [
    ("stale_title", "UPDATE work_item_evidence_fts SET title='Google' "
                    "WHERE work_item_id='MS-11';", "index_stale"),
    ("stale_desc", "UPDATE work_item_evidence_fts SET description='Google' "
                   "WHERE work_item_id='MS-11';", "index_stale"),
    ("dup_row", "INSERT INTO work_item_evidence_fts(work_item_id,title,"
                "description) VALUES('MS-11','Google','Google');",
     "index_stale"),
    ("missing_row", "DELETE FROM work_item_evidence_fts "
                    "WHERE work_item_id='MS-11';", "missing"),
    ("corrupt_hash_column", "UPDATE work_item_evidence SET title='Khác' "
                            "WHERE work_item_id='MS-11';", "corrupt"),
])
def test_b3_fts_integrity_cases(seeded, tmp_path, case, sql, field):
    db = _fts_db(seeded, tmp_path, sql)
    r = _fts_verified(seeded, db)
    assert "MS-11" not in r["evidence_work_item_ids"], case
    assert r["completeness"]["complete"] is False, case
    assert "MS-11" in r["completeness"][f"{field}_work_item_ids"], case
    assert "MS-18" in r["evidence_work_item_ids"]  # item hop le khong doi


def test_b3_fts_correct_index_unchanged(seeded):
    """Index dung: complete=True, ket qua giong het khong verify."""
    r = _fts_verified(seeded, seeded["db"])
    plain = fts_fallback.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-02", VNPAY, top_k=10, db_path=seeded["db"])
    assert r["completeness"]["complete"] is True
    assert r["completeness"]["index_stale_work_item_ids"] == []
    assert r["completeness"]["corrupt_work_item_ids"] == []
    assert r["evidence_work_item_ids"] == plain["evidence_work_item_ids"]


def test_b3_fts_snapshot_mismatch_still_detected(seeded, tmp_path):
    snap = _write_snapshot(tmp_path / "s.json", _edit(
        seeded["data"], "MS-18", title="Nội dung mới", description="x"))
    r = rag_index.retrieve_with_fallback(
        PROJECT_ID, "MEM-02", VNPAY, persist_dir=tmp_path / "no-chroma",
        db_path=seeded["db"], snapshot_path=snap)
    assert r["backend"] == "sqlite_fts"
    assert r["completeness"]["outdated_work_item_ids"] == ["MS-18"]
    assert "MS-18" not in r["evidence_work_item_ids"]
    assert any("Chroma" in x for x in r["retrieval_coverage"]["limitations"])
    assert any("chua day du" in x for x in r["limitations"])


def test_chroma_stale_document_text_detected(seeded, tmp_path):
    """Document Chroma bi doi trong khi metadata hash van dung -> khong
    tra evidence, bao index_stale (khong tin metadata mot minh)."""
    pytest.importorskip("chromadb")
    pytest.importorskip("sentence_transformers")
    persist = tmp_path / "chroma"
    rag_index.build_index(seeded["snapshot"], persist)
    col, _ = _chroma_meta(persist)
    g = col.get(where={"work_item_id": "MS-11"},
                include=["embeddings", "documents"])
    col.update(ids=g["ids"], embeddings=[g["embeddings"][0]],
               documents=["Đăng nhập Google\nGoogle OAuth"])
    r = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, "MEM-02", VNPAY, top_k=10, persist_dir=persist,
        snapshot_path=seeded["snapshot"])
    assert "MS-11" not in r["evidence_work_item_ids"]
    assert r["completeness"]["index_stale_work_item_ids"] == ["MS-11"]
    assert r["completeness"]["complete"] is False


def test_multi_project_meta_not_shared_by_work_item_id(seeded, tmp_path):
    """work_item_meta chi khoa theo work_item_id: MS-39 Cancelled o A
    khong duoc lam an MS-39 (Todo) cua project B."""
    import copy
    pytest.importorskip("chromadb")
    pytest.importorskip("sentence_transformers")
    d = copy.deepcopy(seeded["data"])
    b = copy.deepcopy(d["work_items"])
    for it in b:
        it["project_id"] = PROJ_B
        if it["work_item_id"] == "MS-39":
            it["state_id"] = "Todo"
    d["work_items"] += b
    snap = _write_snapshot(tmp_path / "s.json", d)
    persist = tmp_path / "chroma"
    rag_index.build_index(snap, persist)
    owner = next(i for i in b if i["work_item_id"] == "MS-39")[
        "assignee_ids"][0]
    rb = rag_index.retrieve_similar_work_evidence(
        PROJ_B, owner, "tích hợp ví MoMo", top_k=10, persist_dir=persist,
        snapshot_path=snap)
    assert "MS-39" in rb["evidence_work_item_ids"]
    assert rb["completeness"]["complete"] is True
    ra = rag_index.retrieve_similar_work_evidence(
        PROJECT_ID, owner, "tích hợp ví MoMo", top_k=10,
        persist_dir=persist, snapshot_path=snap)
    assert "MS-39" not in ra["evidence_work_item_ids"]  # A: Cancelled
    assert ra["completeness"]["complete"] is True
