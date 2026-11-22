# -*- coding: utf-8 -*-
"""
WI-20 — tests/test_f03_wi20.py
===============================
Pytest cho tich hop F03 + Agent (WI-20): `F03RecommenderAdapter`
trong `f03/agent_adapter.py` implement `RecommenderPort`
(`agent/ports.py`, PR #6) bang cach boc `recommend_assignees`
(WI-08 + WI-12) va tra `ToolResult[Recommendation]`.

Chay tu repo root:
    python -m pytest tests/test_f03_wi20.py -q; Write-Host "exit=$LASTEXITCODE"
Kiem tra bang exit code (terminal co the khong hien dong tong ket
"passed"): exit=0 la pass het.

Can file Excel 'Dữ liệu giả lập' (MiniShop) nhu WI-08/WI-12:
    WI08_EXCEL=... python -m pytest tests/test_f03_wi20.py -q
Neu khong tim thay Excel, cac test can seed se SKIP (khong fail).
Test Chroma can chromadb + sentence-transformers (model e5 da cache
tu WI-08); neu chua cai, test do SKIP.

Kiem chung chinh (theo wi20-plan.md):
  1. Adapter tra ToolResult SUCCESS dung hop dong: tool_name,
     call_id=request_id, read_complete=True, data la Recommendation
     hop le (rank 1..N, evidence MS-17 cho MEM-05).
  2. Retrieval + filter project/member (ca duong + am).
  3. Evidence ID khong hop le -> loai + ghi limitation
     (qua _BogusRanker).
  4. Chroma loi -> FTS fallback cung dang ket qua (backend='auto');
     backend='chroma' khi Chroma loi -> KHONG duoc lang le tra
     thanh cong day du nhu the khong co gi xay ra (phai bao loi
     ro rang, hoac data_complete=false kem limitation noi ve Chroma).
  5. Ngan sach 45s: timeout_s=0 -> khong danh gia ai,
     data_complete=false; timeout lon duoc cat ve 45s, khong loi.
  6. Recommendation qua verify_recommendation cua Linh (F07):
     khong vi pham F03-001 (evidence ton tai + giao dung member).
     Test nay SKIP neu validator/ chua co tren nhanh (doi merge
     PR #5), khong fail.
"""

from __future__ import annotations

import inspect
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

# Repo root = thu muc cha cua tests/ (de import f03.* va shared.* khi
# chay pytest tu repo root voi pythonpath=["."]).
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from f03 import rag_index, recommend, seed_f03  # noqa: E402
from f03.agent_adapter import F03RecommenderAdapter  # noqa: E402
from f03.llm_client import RankedCandidate  # noqa: E402
from shared.contracts import ToolResult  # noqa: E402
from shared.models import RecommendAssigneesInput, WorkItemDraft  # noqa: E402

PROJECT_ID = "proj-minishop-dev"
EXCEL_NAME = "Dữ liệu giả lập.xlsx"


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
    """Chay seed 1 lan vao thu muc tam (giong WI-08/WI-12)."""
    workdir = tmp_path_factory.mktemp("wi20_seed")
    db = workdir / "taskmate.sqlite3"
    snapshot = workdir / "work_items_snapshot_v1.json"
    rc = seed_f03.main(["--excel", str(excel_path),
                        "--db", str(db), "--snapshot", str(snapshot)])
    assert rc == 0
    data = json.loads(snapshot.read_text(encoding="utf-8"))
    store = recommend.load_store(snapshot, db, workdir / "chroma")
    return {"db": db, "snapshot": snapshot, "data": data,
            "excel": excel_path, "workdir": workdir, "store": store}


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


def _google_login_input() -> RecommendAssigneesInput:
    return RecommendAssigneesInput(
        action_id="ACT-WI20-001",
        project_id=PROJECT_ID,
        work_item_draft=WorkItemDraft(
            title="Sửa lỗi đăng nhập Google trên Android",
            description="Người dùng Android chọn đăng nhập Google thì "
                        "ứng dụng quay về màn hình đăng nhập, không "
                        "báo lỗi. Cần tái hiện và sửa.",
            required_skills=["Android"],
            priority="high",
        ),
        request_id="REQ-WI20-001",
    )


def _adapter(seeded, **kwargs):
    kwargs.setdefault("llm_mode", "mock")
    kwargs.setdefault("backend", "fts")
    return F03RecommenderAdapter(store=seeded["store"], **kwargs)


# ---------------------------------------------------------------------------
# 1. Hop dong ToolResult + duong chinh qua adapter
# ---------------------------------------------------------------------------

def test_adapter_matches_recommender_port_signature():
    """Adapter khop dung chu ky RecommenderPort: 1 tham so vi tri
    (request) + timeout_s keyword-only; tra ToolResult."""
    sig = inspect.signature(F03RecommenderAdapter.recommend_assignees)
    params = list(sig.parameters.values())
    assert [p.name for p in params] == ["self", "request", "timeout_s"]
    assert params[1].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert params[2].kind is inspect.Parameter.KEYWORD_ONLY
    assert "ToolResult" in str(sig.return_annotation)


def test_adapter_success_google_login(seeded):
    """Draft 'sua loi dang nhap Google' qua adapter -> ToolResult
    SUCCESS, MEM-05 dung dau, bang chung MS-17, data_complete."""
    adapter = _adapter(seeded)
    inp = _google_login_input()
    res = adapter.recommend_assignees(inp, timeout_s=45.0)
    assert isinstance(res, ToolResult)
    assert res.status == "SUCCESS"
    assert res.read_complete is True
    assert res.tool_name == "recommend_assignees"
    assert res.call_id == inp.request_id
    assert res.data is not None
    assert res.observed_at is not None
    rec = res.data
    assert rec.data_complete is True
    assert rec.candidates, "phai co it nhat 1 ung vien"
    top = rec.candidates[0]
    assert top.member_id == "MEM-05"
    assert top.rank == 1
    assert top.fit_level.value == "HIGH"
    assert "MS-17" in top.evidence_work_item_ids
    assert [c.rank for c in rec.candidates] == list(
        range(1, len(rec.candidates) + 1))
    assert len(rec.candidates) <= 3
    assert all(c.member_id in rec.eligible_member_ids
               for c in rec.candidates)


def test_adapter_chroma_integration_google_login(seeded, chroma_index):
    """Cung draft, backend='auto' voi Chroma that qua adapter:
    MEM-05 dung dau voi MS-17, co bang chung RAG."""
    adapter = F03RecommenderAdapter(store=seeded["store"],
                                    llm_mode="mock", backend="auto")
    res = adapter.recommend_assignees(_google_login_input(),
                                      timeout_s=45.0)
    assert res.status == "SUCCESS"
    assert res.data.candidates
    top = res.data.candidates[0]
    assert top.member_id == "MEM-05"
    assert "MS-17" in top.evidence_work_item_ids
    assert res.data.retrieval_coverage.source_counts["rag"] >= 1


# ---------------------------------------------------------------------------
# 2. Filter project/member (duong am)
# ---------------------------------------------------------------------------

def test_adapter_unknown_project_no_crash(seeded):
    """Project khong ton tai -> adapter khong nem exception; neu tra
    SUCCESS thi khong co ung vien (khong bia du lieu)."""
    adapter = _adapter(seeded)
    inp = _google_login_input()
    inp.project_id = "proj-khong-ton-tai"
    res = adapter.recommend_assignees(inp, timeout_s=45.0)
    assert isinstance(res, ToolResult)
    assert res.tool_name == "recommend_assignees"
    if res.status == "SUCCESS":
        assert res.data.candidates == []
    else:
        assert res.status == "ERROR"
        assert res.data is None
        assert res.error_code is not None


def test_adapter_unknown_explicit_assignee(seeded):
    """explicit_assignee khong ton tai -> ghi limitation, van xep
    hang binh thuong (giong WI-12, nhung qua adapter)."""
    adapter = _adapter(seeded)
    inp = _google_login_input()
    inp.explicit_assignee = "MEM-999"
    res = adapter.recommend_assignees(inp, timeout_s=45.0)
    assert res.status == "SUCCESS"
    assert res.data.candidates
    assert any("MEM-999" in l for l in res.data.limitations)


# ---------------------------------------------------------------------------
# 3. Evidence khong hop le -> loai + limitation
# ---------------------------------------------------------------------------

class _BogusRanker:
    """Ranker co tinh tra evidence ID + skill ref khong ton tai."""

    model_version = "bogus-test-v1"

    def rank(self, request, max_candidates=3):
        return [RankedCandidate(
            member_id="MEM-05",
            fit_level="HIGH",
            rationale="Ranker test tra ID bia.",
            skill_evidence_refs=["SK-KHONG-TON-TAI"],
            evidence_work_item_ids=["MS-999", "MS-17"],
            related_experience=[],
            gaps=[],
            limitations=[],
        )]


def test_adapter_invalid_evidence_filtered(seeded):
    """Ranker tra MS-999 / SK-KHONG-TON-TAI -> F03 loc bo, ghi
    limitation; MS-17 that van giu lai (qua adapter)."""
    adapter = _adapter(seeded, llm_client=_BogusRanker())
    res = adapter.recommend_assignees(_google_login_input(),
                                      timeout_s=45.0)
    assert res.status == "SUCCESS"
    top = res.data.candidates[0]
    assert top.member_id == "MEM-05"
    assert "MS-999" not in top.evidence_work_item_ids
    assert "MS-17" in top.evidence_work_item_ids
    assert "SK-KHONG-TON-TAI" not in top.skill_evidence_refs
    assert any("MS-999" in l for l in res.data.limitations)


# ---------------------------------------------------------------------------
# 4. Chroma loi: auto -> FTS fallback; chroma-only -> khong fallback lang
# ---------------------------------------------------------------------------

def _break_chroma(monkeypatch):
    """Gia lap Chroma hong: retrieve_similar_work_evidence nem loi.

    PHAI moc ca 2 cho (sua 21/11 sau khi test fail lan 1):
    - `f03.recommend.retrieve_similar_work_evidence`: recommend.py
      import thang ham nay (`from .rag_index import ...`) nen nhanh
      backend='chroma' trong _retrieve goi tham chieu RIENG cua
      recommend, khong phai attribute cua module rag_index.
      Chi moc rag_index thi nhanh chroma van goi ham that (index
      da duoc build boi test truoc do) -> tra SUCCESS day du.
    - `f03.rag_index.retrieve_similar_work_evidence`: retrieve_with_fallback
      (dinh nghia trong rag_index) goi global cua chinh module do,
      nen nhanh backend='auto' can moc nay de kich hoat FTS fallback.
    Tra False neu khong tim thay diem moc nao (test se SKIP)."""
    patched = False

    def _boom(*args, **kwargs):
        raise RuntimeError("Chroma hong (test WI-20)")

    for mod in (recommend, rag_index):
        if hasattr(mod, "retrieve_similar_work_evidence"):
            monkeypatch.setattr(mod, "retrieve_similar_work_evidence",
                                _boom)
            patched = True
    return patched


def test_adapter_chroma_failure_falls_back_to_fts(seeded, monkeypatch):
    """Chroma loi + backend='auto' -> van SUCCESS nho FTS fallback,
    cung dang ket qua (MEM-05 dung dau)."""
    if not _break_chroma(monkeypatch):
        pytest.skip("rag_index khong co retrieve_similar_work_evidence")
    adapter = F03RecommenderAdapter(store=seeded["store"],
                                    llm_mode="mock", backend="auto")
    res = adapter.recommend_assignees(_google_login_input(),
                                      timeout_s=45.0)
    assert res.status == "SUCCESS"
    assert res.data.candidates, "FTS fallback phai tra ung vien"
    assert res.data.candidates[0].member_id == "MEM-05"


def test_adapter_chroma_only_failure_not_silent(seeded, monkeypatch):
    """Chroma loi + backend='chroma' -> KHONG duoc tra SUCCESS day du
    nhu the khong co gi xay ra. Chap nhan 1 trong 2 dang dung:
    ToolResult ERROR ro rang, hoac SUCCESS voi data_complete=false
    kem limitation noi ve Chroma (fix efff4b7)."""
    if not _break_chroma(monkeypatch):
        pytest.skip("rag_index khong co retrieve_similar_work_evidence")
    adapter = F03RecommenderAdapter(store=seeded["store"],
                                    llm_mode="mock", backend="chroma")
    res = adapter.recommend_assignees(_google_login_input(),
                                      timeout_s=45.0)
    if res.status == "ERROR":
        assert res.data is None
        assert res.error_code is not None
        assert res.read_complete is False
    else:
        assert res.status == "SUCCESS"
        assert res.data.data_complete is False
        assert any("chroma" in l.lower()
                   for l in res.data.limitations)


# ---------------------------------------------------------------------------
# 5. Ngan sach 45s
# ---------------------------------------------------------------------------

def test_adapter_timeout_zero(seeded):
    """timeout_s=0 -> dung ngay, khong danh gia ai, data_complete=false
    kem limitation (khong crash), qua adapter."""
    adapter = _adapter(seeded)
    res = adapter.recommend_assignees(_google_login_input(),
                                      timeout_s=0.0)
    assert res.status == "SUCCESS"
    assert res.data.evaluated_member_ids == []
    assert res.data.candidates == []
    assert res.data.data_complete is False
    assert any("timeout" in l.lower() for l in res.data.limitations)


def test_adapter_large_timeout_clamped(seeded):
    """timeout_s=120 (> 45s) duoc cat ve 45s, khong loi, ket qua
    nhu binh thuong."""
    adapter = _adapter(seeded)
    res = adapter.recommend_assignees(_google_login_input(),
                                      timeout_s=120.0)
    assert res.status == "SUCCESS"
    assert res.data.candidates
    assert res.data.candidates[0].member_id == "MEM-05"


# ---------------------------------------------------------------------------
# 6. F07 verify (Linh): khong vi pham F03-001
# ---------------------------------------------------------------------------

def _violations_of(result):
    """Lay danh sach vi pham tu ket qua verify (list / object / None
    / bool) — vi dang tra ve cua verifier chua co dinh."""
    if result is None:
        return []
    if isinstance(result, bool):
        return [] if result else ["verify_recommendation tra False"]
    if isinstance(result, (list, tuple)):
        return list(result)
    for attr in ("violations", "issues", "errors", "failures"):
        if hasattr(result, attr):
            return list(getattr(result, attr))
    if isinstance(result, dict):
        return list(result.get("violations", result.get("issues", [])))
    return []


def test_f07_verify_recommendation_no_f03_001(seeded):
    """Recommendation qua adapter (FTS, mock) dem cho verifier cua
    Linh kiem tra: khong vi pham F03-001 (evidence ton tai, dung
    project, giao dung member). SKIP neu validator/ chua co tren
    nhanh (doi merge PR #5)."""
    mod = pytest.importorskip("validator.recommendation")
    verify = mod.verify_recommendation
    adapter = _adapter(seeded)
    inp = _google_login_input()
    res = adapter.recommend_assignees(inp, timeout_s=45.0)
    assert res.status == "SUCCESS"
    store = seeded["store"]
    from shared.models import MemberSummary, PaginatedResult, WorkItemDetail
    from validator.context import InMemoryPlaneSnapshot

    observed_at = datetime.fromisoformat(store.snapshot_at.replace('Z', '+00:00'))
    snapshot = InMemoryPlaneSnapshot(
        store.project_id,
        members=PaginatedResult[MemberSummary](
            items=[MemberSummary.model_validate(m) for m in store.members.values()],
            complete=True, fetched_at=observed_at),
        work_items=PaginatedResult[WorkItemDetail](
            items=[WorkItemDetail.model_validate(w) for w in store.work_items.values()],
            complete=True, fetched_at=observed_at),
    )
    result = verify(
        res.data, action_id=inp.action_id, revision=1,
        snapshot=snapshot,
        skill_profiles=[sp for profiles in store.skill_profiles.values() for sp in profiles],
        now=datetime.now(timezone.utc),
    )
    violations = _violations_of(result)
    assert not any("F03-001" in str(v) for v in violations), violations
