# -*- coding: utf-8 -*-
"""
WI-12 — test_f03_wi12.py (tests/test_f03_wi12.py trong repo)
============================================================
Pytest cho Hybrid F03: recommend_assignees + MockRanker (duong chinh)
+ ClaudeClient (tuy chon, mock HTTP — KHONG goi API that).

Quy uoc repo (pyproject.toml): pythonpath = ["."], testpaths = ["tests"],
addopts = "-q". Chay tu repo root:
    python -m pytest tests/test_f03_wi12.py -v

Can file Excel 'Dữ liệu giả lập' (MiniShop) nhu WI-08:
    WI08_EXCEL=... python -m pytest tests/test_f03_wi12.py -v
Neu khong tim thay Excel, cac test can seed se SKIP (khong fail).
Test Chroma can chromadb + sentence-transformers (model e5 da cache
tu WI-08); neu chua cai, test do SKIP. Cac test con lai dung
backend='fts' (SQLite, nhanh, khong can model).

Kiem chung chinh:
  - MockRanker la mac dinh khi khong co LLM_API_KEY; xep hang
    deterministic, giai thich duoc bang du lieu that.
  - recommend_assignees tra Recommendation hop le theo model that
    (schema 1.2.0): rank lien tiep 1..N, candidate thuoc eligible,
    evidence ID ton tai + giao dung member, khong co score 0-100.
  - Fallback cau truc khi retrieval rong; budget/timeout -> 
    data_complete=false kem limitation (khong am tham cat ung vien).
  - ClaudeClient: parse response that (mock transport), thieu key thi
    loi ro rang; khong bao gio goi API that trong test.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

# Repo root = thu muc cha cua tests/ (de import f03.* va shared.* khi
# chay pytest tu repo root voi pythonpath=["."]).
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from f03 import llm_client, rag_index, recommend, seed_f03  # noqa: E402
from f03.llm_client import (  # noqa: E402
    ClaudeClient,
    LLMKeyMissingError,
    MockRanker,
    RankedCandidate,
    make_ranker,
)
from f03.recommend import F03Budget, recommend_assignees  # noqa: E402
from shared.config import load_dotenv, load_settings  # noqa: E402
from shared.models import (  # noqa: E402
    Recommendation,
    RecommendAssigneesInput,
    WorkItemDraft,
)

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
    """Chay seed 1 lan vao thu muc tam (giong WI-08)."""
    workdir = tmp_path_factory.mktemp("wi12_seed")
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
        action_id="ACT-WI12-001",
        project_id=PROJECT_ID,
        work_item_draft=WorkItemDraft(
            title="Sửa lỗi đăng nhập Google trên Android",
            description="Người dùng Android chọn đăng nhập Google thì "
                        "ứng dụng quay về màn hình đăng nhập, không "
                        "báo lỗi. Cần tái hiện và sửa.",
            required_skills=["Android"],
            priority="high",
        ),
        request_id="REQ-WI12-001",
    )


def _no_score_keys(obj) -> bool:
    """De quy kiem tra: khong co key 'score' nao trong output
    (Q07 — khong xuat score 0-100)."""
    if isinstance(obj, dict):
        return all(k != "score" and _no_score_keys(v)
                   for k, v in obj.items())
    if isinstance(obj, list):
        return all(_no_score_keys(v) for v in obj)
    return True


# ---------------------------------------------------------------------------
# Chon client: mock mac dinh, dotenv khong phu thuoc kieu tra ve
# ---------------------------------------------------------------------------

def test_mock_is_default_without_key(monkeypatch):
    """Khong co LLM_API_KEY -> MockRanker (duong chinh cua WI-12)."""
    monkeypatch.setenv("LLM_API_KEY", "")
    client = make_ranker()
    assert isinstance(client, MockRanker)
    assert client.model_version == "mock-deterministic-v1"
    assert make_ranker(api_key="").model_version \
        == "mock-deterministic-v1"


def test_dotenv_return_type_not_assumed(tmp_path, monkeypatch):
    """load_dotenv(): file that tra ve LIST, ban tai dung tra ve bool
    — code KHONG duoc phu thuoc vao kieu tra ve. Chi can key trong
    .env duoc nap vao env va PLANE_WRITE_TOKEN luon bi bo qua."""
    (tmp_path / ".env").write_text(
        "WI12_TEST_MARKER=loaded-ok\n"
        "PLANE_WRITE_TOKEN=secret-khong-duoc-nap\n",
        encoding="utf-8")
    monkeypatch.delenv("WI12_TEST_MARKER", raising=False)
    monkeypatch.delenv("PLANE_WRITE_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)
    result = load_dotenv()  # khong assert kieu/ gia tri cu the
    assert result is None or isinstance(result, (bool, list))
    assert os.environ.get("WI12_TEST_MARKER") == "loaded-ok"
    assert os.environ.get("PLANE_WRITE_TOKEN") is None


# ---------------------------------------------------------------------------
# Mock ranking end-to-end (backend FTS — nhanh, khong can model)
# ---------------------------------------------------------------------------

def test_mock_ranker_google_login_end_to_end(seeded):
    """Draft 'sua loi dang nhap Google tren Android' -> MEM-05 dung
    dau, bang chung MS-17; Recommendation hop le, data_complete."""
    rec = recommend_assignees(
        _google_login_input(), store=seeded["store"],
        llm_mode="mock", backend="fts")
    assert rec.model_version == "mock-deterministic-v1"
    assert rec.data_complete is True
    assert rec.schema_version == "1.2.0"
    assert rec.candidates, "phai co it nhat 1 ung vien"
    top = rec.candidates[0]
    assert top.member_id == "MEM-05"
    assert top.rank == 1
    assert top.fit_level.value == "HIGH"
    assert "MS-17" in top.evidence_work_item_ids
    assert "Android" in top.rationale
    # Rank lien tiep 1..N, candidate thuoc eligible, evaluated day du.
    assert [c.rank for c in rec.candidates] == list(
        range(1, len(rec.candidates) + 1))
    assert len(rec.candidates) <= 3
    assert set(rec.eligible_member_ids) == {
        "MEM-01", "MEM-02", "MEM-03", "MEM-04", "MEM-05", "MEM-06"}
    assert set(rec.evaluated_member_ids) == set(rec.eligible_member_ids)
    assert all(c.member_id in rec.eligible_member_ids
               for c in rec.candidates)


def test_chroma_integration_google_login(seeded, chroma_index):
    """Cung draft tren, backend auto (Chroma that): MEM-05 dung dau
    voi MS-17 — chung minh tich hop retrieval WI-08."""
    rec = recommend_assignees(
        _google_login_input(), store=seeded["store"],
        llm_mode="mock", backend="auto")
    assert rec.candidates
    top = rec.candidates[0]
    assert top.member_id == "MEM-05"
    assert "MS-17" in top.evidence_work_item_ids
    assert rec.retrieval_coverage.source_counts["rag"] >= 1


def test_eligibility_excludes_a03_fixture(seeded):
    """MEM-07 (fixture A03, trung ten MEM-02, eligible=False) khong
    bao gio vao pool de xuat."""
    rec = recommend_assignees(
        _google_login_input(), store=seeded["store"],
        llm_mode="mock", backend="fts")
    assert "MEM-07" not in rec.eligible_member_ids
    assert "MEM-07" not in rec.evaluated_member_ids
    assert all(c.member_id != "MEM-07" for c in rec.candidates)


def test_workload_snapshot_in_candidates(seeded):
    """WorkloadSnapshot cua ung vien khop snapshot WI-08
    (MEM-05: mo 5, qua han 1, sap han 1)."""
    rec = recommend_assignees(
        _google_login_input(), store=seeded["store"],
        llm_mode="mock", backend="fts")
    top = rec.candidates[0]
    assert top.member_id == "MEM-05"
    wl = top.workload_snapshot
    assert wl.open_count == 5
    assert wl.overdue_count == 1
    assert wl.due_soon_count == 1
    assert wl.as_of is not None


def test_recommendation_has_no_scores(seeded):
    """Output JSON khong chua bat ky key 'score' nao (Q07)."""
    rec = recommend_assignees(
        _google_login_input(), store=seeded["store"],
        llm_mode="mock", backend="fts")
    dumped = rec.model_dump(mode="json")
    assert _no_score_keys(dumped)
    assert dumped["model_version"] == "mock-deterministic-v1"
    assert dumped["prompt_version"] == "d0-v1"
    assert dumped["embedding_model"] == "intfloat/multilingual-e5-small"
    assert dumped["work_item_ref"] is None  # draft chua tao (§5.5)


# ---------------------------------------------------------------------------
# F07 verify: model that tu choi rank sai; evidence la phai loc
# ---------------------------------------------------------------------------

def test_bad_rank_fails_model_validation(seeded):
    """Rank khong lien tiep (1,3) -> Recommendation tu choi."""
    rec = recommend_assignees(
        _google_login_input(), store=seeded["store"],
        llm_mode="mock", backend="fts")
    assert len(rec.candidates) >= 2
    bad = rec.model_dump(mode="json")
    bad["candidates"][1]["rank"] = 3  # 1,3 — khong lien tiep
    with pytest.raises(ValidationError):
        Recommendation.model_validate(bad)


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


def test_unknown_evidence_id_filtered_with_limitation(seeded):
    """Ranker tra MS-999 / SK-KHONG-TON-TAI -> F07 loc bo, ghi
    limitation; MS-17 that van giu lai."""
    rec = recommend_assignees(
        _google_login_input(), store=seeded["store"],
        llm_client=_BogusRanker(), backend="fts")
    top = rec.candidates[0]
    assert top.member_id == "MEM-05"
    assert "MS-999" not in top.evidence_work_item_ids
    assert "MS-17" in top.evidence_work_item_ids
    assert "SK-KHONG-TON-TAI" not in top.skill_evidence_refs
    assert any("MS-999" in l for l in rec.limitations)


# ---------------------------------------------------------------------------
# Fallback khi retrieval rong; budget/timeout
# ---------------------------------------------------------------------------

def test_fallback_when_retrieval_empty(seeded):
    """Draft khong khop gi ca -> RAG tra rong, fallback cau truc
    cung khong tim duoc — van tra ung vien, ghi ro limitation,
    khong loai ai vi thieu evidence (§5.6)."""
    inp = RecommendAssigneesInput(
        action_id="ACT-WI12-002",
        project_id=PROJECT_ID,
        work_item_draft=WorkItemDraft(
            # Chi dung tu vo nghia — khong duoc dung tu tieng Viet
            # that ("khong", "co", ...) vi FTS OR-match se trung
            # mo ta cua nhieu work item.
            title="zxqwjk vbnm hjkl",
            description=None,
            required_skills=["zxqwjk", "vbnm"],
        ),
        request_id="REQ-WI12-002",
    )
    rec = recommend_assignees(inp, store=seeded["store"],
                              llm_mode="mock", backend="fts")
    assert rec.candidates, "van phai co ung vien de F06 chon"
    assert rec.retrieval_coverage.source_counts["rag"] == 0
    assert rec.retrieval_coverage.members_with_evidence == 0
    assert any("RAG" in l for l in rec.limitations)
    assert rec.data_complete is True  # danh gia day du, chi thieu evidence


def test_budget_limitation(seeded):
    """max_eligible=2 -> chi danh gia 2 nguoi, data_complete=false,
    limitation ghi ro, khong am tham cat ung vien."""
    rec = recommend_assignees(
        _google_login_input(), store=seeded["store"],
        llm_mode="mock", backend="fts",
        budget=F03Budget(max_eligible=2))
    assert len(rec.evaluated_member_ids) == 2
    assert rec.data_complete is False
    assert rec.limitations
    assert any("vuot gioi han" in l.lower() or "gioi han" in l.lower()
               for l in rec.limitations)
    assert all(c.member_id in rec.eligible_member_ids
               for c in rec.candidates)


def test_timeout_limitation(seeded):
    """timeout=0s -> dung ngay, khong danh gia ai, data_complete=false
    kem limitation (khong crash)."""
    rec = recommend_assignees(
        _google_login_input(), store=seeded["store"],
        llm_mode="mock", backend="fts",
        budget=F03Budget(timeout_s=0.0))
    assert rec.evaluated_member_ids == []
    assert rec.candidates == []
    assert rec.data_complete is False
    assert any("timeout" in l.lower() for l in rec.limitations)


# ---------------------------------------------------------------------------
# ClaudeClient — mock HTTP, khong goi API that
# ---------------------------------------------------------------------------

def _fake_claude_response(candidates):
    def transport(url, headers, body, timeout):
        assert url == "https://api.anthropic.com/v1/messages"
        payload = json.loads(body.decode("utf-8"))
        assert payload["model"] == "claude-sonnet-5-5"
        assert payload["temperature"] == 0.1
        assert headers["x-api-key"] == "sk-test-fake"
        assert headers["anthropic-version"] == "2023-06-01"
        return {
            "content": [{
                "type": "text",
                "text": "```json\n"
                        + json.dumps(candidates, ensure_ascii=False)
                        + "\n```",
            }],
            "model": "claude-sonnet-5-5",
        }
    return transport


def test_claude_client_mocked_http():
    """ClaudeClient parse dung response Anthropic (ke ca ```json
    fence), tra thu tu nhu LLM xep; khong goi mang that."""
    transport = _fake_claude_response([
        {"member_id": "MEM-05", "fit_level": "HIGH",
         "rationale": "Có kinh nghiệm Android, từng sửa MS-17.",
         "skill_evidence_refs": ["SK-MEM-05-02"],
         "evidence_work_item_ids": ["MS-17"],
         "related_experience": ["Sửa lỗi đăng nhập Google"],
         "gaps": [], "limitations": []},
        {"member_id": "MEM-02", "fit_level": "MEDIUM",
         "rationale": "Backend mạnh nhưng chưa làm mobile.",
         "skill_evidence_refs": ["SK-MEM-02-01"],
         "evidence_work_item_ids": ["MS-11"],
         "related_experience": [], "gaps": ["Chưa có bằng chứng mobile"],
         "limitations": []},
    ])
    client = ClaudeClient(api_key="sk-test-fake",
                          model="claude-sonnet-5-5",
                          transport=transport)
    assert client.model_version == "claude-sonnet-5-5"
    ranked = client.rank(llm_client.RankingRequest(
        requirements=["Nhiệm vụ: test"],
        draft_title="test",
        members=[]))
    assert [c.member_id for c in ranked] == ["MEM-05", "MEM-02"]
    assert ranked[0].fit_level == "HIGH"
    assert ranked[0].evidence_work_item_ids == ["MS-17"]


def test_claude_client_missing_key_fails_cleanly(monkeypatch):
    """Thieu LLM_API_KEY -> loi ro rang, khong goi API; duong
    llm_mode='claude' cung raise tuong tu."""
    monkeypatch.setenv("LLM_API_KEY", "")
    with pytest.raises(LLMKeyMissingError):
        ClaudeClient(api_key="", model="claude-sonnet-5-5")
    # make_ranker chi tra Claude khi co key — truyen key gia thi tra
    # ClaudeClient (chi khoi tao, khong goi API).
    client = make_ranker(api_key="sk-test-fake")
    assert isinstance(client, ClaudeClient)


def test_recommend_claude_mode_missing_key(seeded, monkeypatch):
    """recommend_assignees(llm_mode='claude') khi khong co key ->
    LLMKeyMissingError ro rang (khong roi am tham ve mock)."""
    monkeypatch.setenv("LLM_API_KEY", "")
    with pytest.raises(LLMKeyMissingError):
        recommend_assignees(
            _google_login_input(), store=seeded["store"],
            llm_mode="claude", backend="fts")


# ---------------------------------------------------------------------------
# explicit_assignee + CLI demo
# ---------------------------------------------------------------------------

def test_explicit_assignee(seeded):
    """explicit_assignee hop le thi nam trong pool; khong tim thay
    thi ghi limitation nhung van xep hang binh thuong."""
    inp = _google_login_input()
    inp.explicit_assignee = "MEM-05"
    rec = recommend_assignees(inp, store=seeded["store"],
                              llm_mode="mock", backend="fts")
    assert "MEM-05" in rec.eligible_member_ids
    assert rec.data_complete is True

    inp2 = _google_login_input()
    inp2.explicit_assignee = "MEM-999"
    rec2 = recommend_assignees(inp2, store=seeded["store"],
                               llm_mode="mock", backend="fts")
    assert rec2.candidates
    assert any("MEM-999" in l for l in rec2.limitations)


def test_cli_demo(seeded, capsys, tmp_path):
    """CLI `python -m f03.recommend` chay het, in top-3 doc duoc +
    JSON hop le; ghi duoc --json-out."""
    out = tmp_path / "rec.json"
    rc = recommend.main([
        "--title", "Sửa lỗi đăng nhập Google trên Android",
        "--description", "Người dùng Android chọn đăng nhập Google "
                         "thì ứng dụng quay về màn hình đăng nhập.",
        "--required-skills", "Android",
        "--priority", "high",
        "--snapshot", str(seeded["snapshot"]),
        "--db", str(seeded["db"]),
        "--persist-dir", str(seeded["workdir"] / "chroma"),
        "--llm", "mock",
        "--backend", "fts",
        "--json-out", str(out),
    ])
    assert rc == 0
    captured = capsys.readouterr().out
    assert "MEM-05" in captured
    assert "MS-17" in captured
    assert "data_complete=True" in captured
    saved = json.loads(out.read_text(encoding="utf-8"))
    Recommendation.model_validate(saved)
    assert saved["candidates"][0]["member_id"] == "MEM-05"
