# -*- coding: utf-8 -*-
"""
WI-12 — recommend.py
====================
Hybrid F03: structured data + RAG + LLM (dac ta v7.2 §5.4, hop dong
v1.4 §8) — tool tong hop `recommend_assignees`.

Quy trinh (§5.4):
  1. Phan tich Work Item moi -> requirements.
  2. Lay TOAN BO eligible members (khong chi nhung nguoi vector
     search tra ve).
  3. Voi tung nguoi: doc ho so ky nang, lich su Work Item, workload;
     tinh du kien deterministic; RAG truy hoi item tuong tu (filter
     project_id + member_id, top_k=5). Neu RAG khong tra ket qua,
     fallback truy van cau truc (label/tu khoa).
  4. Ranker so sanh ung vien -> toi da 3 nguoi theo thu tu, fit_level,
     bang chung va diem bat dinh. Claude can LLM_API_KEY; mock dung cho test offline.
  5. Verifier (F07, deterministic, §5.7) kiem tra ket qua: rank
     lien tiep 1..N, member thuoc eligible, evidence ID ton tai +
     dung project + co quan he assignment voi member do, skill ref
     ton tai + thuoc dung member, evaluated == eligible hoac
     data_complete=false kem limitation. Loi -> tu choi toan bo recommendation.
  6. Tra Recommendation (model that cua shared.models) — F03 CHI DE
     XUAT: khong ghi Plane, khong tu sua nguoi da duoc chi dinh.

Ngan sach F03 (dac ta §3.2): toi da 25 eligible members, timeout 45s,
ngan sach doc = 2 x so member + 2 (1 read cau truc + 1 read retrieval
cho moi member, + 2 du phong). Vuot gioi han -> data_complete=false
kem limitation; KHONG am tham cat bot ung vien.

Du lieu: snapshot JSON + SQLite cua WI-08 (seed_demo, MiniShop,
proj-minishop-dev). KHONG doc PLANE_WRITE_TOKEN, khong goi Plane.

Chay (tu repo root):
    python -m f03.recommend --title "..." --description "..."
        [--required-skills "Android,đăng nhập Google"]
        [--priority high] [--due-date 2026-11-25]
        [--project-id proj-minishop-dev] [--llm mock|claude|auto]
        [--backend auto|chroma|fts]
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import threading
import time
from concurrent.futures import Future, wait
from functools import partial
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

# De chay duoc ca dang `python f03/recommend.py`: them thu muc cha
# cua thu muc f03/ vao sys.path truoc khi import shared.*.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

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
        import os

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
    """load_dotenv() truoc roi load_settings() — doc env LUC GOI.
    Khong phu thuoc vao gia tri tra ve cua load_dotenv() (ban that
    tra ve list, ban tai dung tra ve bool)."""
    try:
        load_dotenv()
    except Exception:  # noqa: BLE001 — .env loi thi dung env hien co
        pass
    return load_settings()


# ---------------------------------------------------------------------------
# Model that: shared.models — import TRUC TIEP, khong fallback local
# ---------------------------------------------------------------------------
try:
    from shared.models import (
        SCHEMA_VERSION,
        MemberSummary,
        PaginatedResult,
        Priority,
        Recommendation,
        RecommendationCandidate,
        RecommendAssigneesInput,
        RetrievalCoverage,
        WorkItemDraft,
        WorkItemSummary,
    )
except ImportError as exc:
    raise ImportError(
        "shared.models khong tim thay — copy thu muc f03/ vao repo "
        "TaskMate AI (cung cap voi shared/) va chay tu repo root."
    ) from exc

try:
    from .llm_client import (
        CLAUDE_TIMEOUT_S,
        LLMClient,
        LLMError,
        LLMOutputError,
        LLMTimeoutError,
        ClaudeClient,
        MemberBundle,
        MemberEvidence,
        MockRanker,
        RankingRequest,
        TaskUnderstanding,
        make_ranker,
        tokenize,
        validate_ranked_candidates,
    )
    from .rag_index import (load_snapshot, retrieve_similar_work_evidence,
                            retrieve_with_fallback, snapshot_expected)
    from .fts_fallback import (
        retrieve_similar_work_evidence as _fts_retrieve,
    )
except ImportError:  # chay truc tiep: python f03/recommend.py
    from llm_client import (  # type: ignore[no-redef]
        CLAUDE_TIMEOUT_S,
        LLMClient,
        LLMError,
        LLMOutputError,
        LLMTimeoutError,
        ClaudeClient,
        MemberBundle,
        MemberEvidence,
        MockRanker,
        RankingRequest,
        TaskUnderstanding,
        make_ranker,
        tokenize,
        validate_ranked_candidates,
    )
    from rag_index import (  # type: ignore[no-redef]
        load_snapshot, retrieve_similar_work_evidence, retrieve_with_fallback, snapshot_expected)
    from fts_fallback import (  # type: ignore[no-redef]
        retrieve_similar_work_evidence as _fts_retrieve,
    )

from validator.context import InMemoryPlaneSnapshot
from validator.recommendation import verify_recommendation

DEFAULT_PROJECT_ID = "proj-minishop-dev"
DEFAULT_TOP_K = 5
UNASSIGNED = "unassigned"

# Ngan sach F03 (dac ta §3.2).
F03_MAX_ELIGIBLE = 25
F03_TIMEOUT_S = 45.0
# 1 read cau truc + 1 read retrieval cho moi member, + 2 du phong.
F03_MAX_READS_EXTRA = 2
# P2-4: du tru trong ngan sach 45s cho buoc xep hang du phong cuc bo
# (MockRanker, khong I/O) — retrieval dung som hon deadline mot khoang nay,
# LLM chi duoc cap phan con lai TRU khoang nay.
RANK_RESERVE_S = 1.0
RANK_RESERVE_RATIO = 0.1
# Python cannot forcibly cancel an arbitrary blocking ranker.  Bound the
# number of abandoned daemon workers so repeated timeouts cannot create an
# unbounded number of live threads.  A slot is released only when the worker
# really exits (including a late result which the caller has already ignored).
MAX_INFLIGHT_RANK_THREADS = 4


_RANK_THREAD_SLOTS = threading.BoundedSemaphore(MAX_INFLIGHT_RANK_THREADS)


# Stalled retrievals must not consume the slots reserved for ranking.
_RETRIEVAL_THREAD_SLOTS = threading.BoundedSemaphore(4)


class _WorkerBusy(Exception):
    pass


class _WorkerDeadline(Exception):
    pass


def _call_until(call, deadline, slots, name):
    """Wait only until the absolute deadline. The worker owns its slot until it exits."""
    if time.monotonic() >= deadline:
        raise _WorkerDeadline
    if not slots.acquire(blocking=False):
        raise _WorkerBusy
    result = Future()

    def target():
        try:
            if time.monotonic() >= deadline:
                raise _WorkerDeadline
            result.set_result(call())
        except BaseException as exc:
            result.set_exception(exc)
        finally:
            slots.release()

    try:
        threading.Thread(target=target, name=name, daemon=True).start()
    except BaseException:
        slots.release()
        raise
    wait([result], timeout=max(0, deadline - time.monotonic()))
    if not result.done() or time.monotonic() >= deadline:
        raise _WorkerDeadline
    return result.result()


class RankWorkerCapacityError(LLMTimeoutError):
    """Khong tao them worker vi cac ranker blocking truoc van con song."""


class F03RankerUnavailableError(RuntimeError):
    """Ranker LLM da cau hinh loi/timeout/het slot (SPEC §0.1, §0, §5.1): F03 KHONG tu doi sang MockRanker tinh diem
    trong so — tra loi ro rang de adapter bao ToolResult ERROR. `code`: 'TIMEOUT' | 'LLM_UNAVAILABLE' (gia tri
    shared.models.ErrorCode). Thong diep co dinh, khong lap lai noi dung loi upstream."""

    def __init__(self, code: str, message: str, *, diagnostic: dict | None = None):
        super().__init__(message)
        self.code = code
        # Chan doan AN TOAN (loai loi + LLMError.diagnostic: HTTP status / loai content block), khong co noi dung.
        self.diagnostic: dict = dict(diagnostic or {})


class F03OutputRejectedError(ValueError):
    """Output ranker khong dung duoc thanh Recommendation hop le (member khong thuoc project, fit_level sai enum,
    trung lap, qua 3 ung vien, thieu rationale...). SPEC §5.4 buoc 6 / §5.7: loi -> REJECT, khong sua ngam.

    `diagnostic` (AN TOAN, chi de chan doan — KHONG doi chinh sach reject): stage, reason_code, field_path,
    policy_rule_ids/f07_errors, metadata response (stop_reason, output_tokens, text_length, content_types).
    Khong chua prompt, response, rationale, thinking, gia tri field do LLM sinh, token hay key."""

    def __init__(self, message: str, *, diagnostic: dict | None = None):
        super().__init__(message)
        self.diagnostic: dict = dict(diagnostic or {})


# Toi da so loi chi tiet (Pydantic/F07) dua vao chan doan — du de biet field nao sai, khong phinh log.
_MAX_DIAG_ERRORS = 10


def _response_diag(client) -> dict:
    """Metadata response gan nhat cua ranker (ClaudeClient.last_response_meta) — ranker khac khong co thi bo qua."""
    meta = getattr(client, "last_response_meta", None)
    return {**(meta or {}), **_usage_diag(client)} if isinstance(meta, dict) else _usage_diag(client)


def _usage_diag(client) -> dict:
    """Do luong lan goi ranker gan nhat (model, effort, token gom cache, chi phi uoc tinh) — chi cho chan doan
    thanh cong, khong tron vao chan doan loi."""
    usage = getattr(client, "last_usage", None)
    return dict(usage) if isinstance(usage, dict) else {}


def _pydantic_diag(exc: ValidationError, prefix: str) -> list[dict]:
    """Loi Pydantic -> [{field_path, error_type, message}]. Chi loc + type + msg co dinh cua validator; KHONG lay
    'input' (gia tri do LLM sinh)."""
    out = []
    for e in exc.errors(include_url=False, include_context=False, include_input=False)[:_MAX_DIAG_ERRORS]:
        loc = ".".join(str(p) for p in e.get("loc", ()))
        out.append({"field_path": f"{prefix}.{loc}" if loc else prefix, "error_type": e.get("type"),
                    "message": str(e.get("msg", ""))[:120]})
    return out


def _f07_diag(errors) -> list[dict]:
    """Loi F07 verify_recommendation -> chi policy_rule_id, error_code va details co dinh do server dat
    (field/reason/source), khong lay noi dung ung vien."""
    out = []
    for e in list(errors)[:_MAX_DIAG_ERRORS]:
        details = e.details or {}
        # safe_message: thong diep CO DINH cua validator.policy.MESSAGES (khong chua du lieu ung vien).
        out.append({"policy_rule_id": e.policy_rule_id, "error_code": e.code.value,
                    "safe_message": e.safe_message[:120],
                    **{k: details[k] for k in ("field", "reason", "source")
                       if isinstance(details.get(k), str)}})
    return out


def _rank_within(client, request: RankingRequest, timeout_s: float) -> list:
    """Goi ranker (LLM) trong timeout_s giay va kiem tra kieu ket qua (P2-3).

    - ClaudeClient (va GeminiClient, lop con) nhan timeout_s de transport
      HTTP tu cat (khong vuot ngan sach con lai).
    - Ranker/adapter KHONG ton trong timeout: cho toi da timeout_s roi bo
      ket qua den muon (thread daemon; Python khong dung cuong buc thread).
    Loi/timeout/sai kieu -> LLMError (LLMTimeoutError khi het gio)."""
    kwargs = {"max_candidates": 3}
    if isinstance(client, ClaudeClient):
        kwargs["timeout_s"] = timeout_s
    try:
        value = _call_until(partial(client.rank, request, **kwargs), time.monotonic() + timeout_s,
                            _RANK_THREAD_SLOTS, "f03-ranker")
    except _WorkerBusy as exc:
        raise RankWorkerCapacityError("ranker worker limit reached after earlier blocking calls") from exc
    except _WorkerDeadline as exc:
        raise LLMTimeoutError(f"ranker vuot {timeout_s:.2f}s con lai") from exc
    except LLMError:
        raise
    except BaseException as exc:
        raise LLMError(type(exc).__name__) from exc
    return validate_ranked_candidates(value)


# ---------------------------------------------------------------------------
# Ngan sach + store du lieu WI-08
# ---------------------------------------------------------------------------

@dataclass
class F03Budget:
    """Ngan sach F03 (dac ta §3.2). Test co the truyen budget nho hon
    de kiem tra duong limitation."""
    max_eligible: int = F03_MAX_ELIGIBLE
    timeout_s: float = F03_TIMEOUT_S
    max_reads_extra: int = F03_MAX_READS_EXTRA

    def max_reads(self, n_members: int) -> int:
        return 2 * n_members + self.max_reads_extra


@dataclass
class F03Store:
    """Du lieu WI-08 da load: snapshot JSON (members, skill_profiles,
    work_items, workload) + duong dan DB/Chroma cho retrieval."""
    project_id: str
    members: dict  # member_id -> MemberSummary (dict JSON)
    member_meta: dict
    skill_profiles: dict  # member_id -> [SkillProfile dict]
    work_items: dict  # work_item_id -> WorkItemDetail dict
    work_item_meta: dict
    workload_by_member: dict  # member_id -> WorkloadSnapshot dict
    workload_extra: dict  # member_id -> {completed_count, remaining_hours}
    unassigned_pool: dict
    snapshot_at: str  # ISO 8601 Z
    snapshot_version: str
    db_path: Path
    persist_dir: Path
    snapshot_path: Path | None
    # Nguon du lieu: 'snapshot' (seed WI-08, mac dinh) hoac 'plane' (PlaneReadPort — f03.plane_source).
    source: str = "snapshot"
    # Doc Plane thieu (membership/Work Item/state_group/ho so) -> data_complete=false + limitation (§5.5, §5.7).
    data_complete: bool = True
    limitations: list = field(default_factory=list)
    # For Plane reads retain the original pages, including completeness and conflicting records.
    verification_snapshot: InMemoryPlaneSnapshot | None = None
    # Trang thai doc nguon co cau truc (chan doan an toan, chi ma/so dem): members_complete, members_error,
    # work_items_complete, work_items_error, members_read, work_items_read, skill_store. Rong = nguon snapshot.
    read_status: dict = field(default_factory=dict)
    # B2: index Live (f03.index_sync.LiveIndex) da dong bo tu CHINH lan doc Plane nay + ket qua dong bo (chan doan).
    # None -> nhanh Live cu (FTS tai db_path neu co, khong thi fallback cau truc tren du lieu Plane).
    live_index: Any = None
    index_status: dict = field(default_factory=dict)

    def evidence_snapshot(self) -> InMemoryPlaneSnapshot:
        if self.verification_snapshot is not None:
            return self.verification_snapshot
        # Seed snapshots store WorkItemDetail, whose additional provenance field is not part of WorkItemSummary.
        items = [{k: v for k, v in row.items() if k in WorkItemSummary.model_fields}
                 for row in self.work_items.values()]
        return InMemoryPlaneSnapshot(
            self.project_id,
            members=PaginatedResult[MemberSummary](items=list(self.members.values()), complete=self.data_complete,
                                                   fetched_at=self.snapshot_at),
            work_items=PaginatedResult[WorkItemSummary](items=items, complete=self.data_complete,
                                                       fetched_at=self.snapshot_at))


def default_paths():
    settings = get_settings()
    db = Path(settings.sqlite_db_path)
    return {
        "snapshot": db.parent / "work_items_snapshot_v1.json",
        "persist_dir": Path(settings.chroma_persist_dir),
        "db": db,
    }


def load_store(snapshot_path: Path | None = None,
               db_path: Path | None = None,
               persist_dir: Path | None = None) -> F03Store:
    """Doc snapshot JSON cua WI-08. Snapshot la nguon su that cho
    WI-12 (SQLite chi dung cho FTS retrieval)."""
    paths = default_paths()
    snapshot_path = Path(snapshot_path) if snapshot_path \
        else paths["snapshot"]
    db_path = Path(db_path) if db_path else paths["db"]
    persist_dir = Path(persist_dir) if persist_dir \
        else paths["persist_dir"]
    data = json.loads(snapshot_path.read_text(encoding="utf-8"))
    if data.get("schema_version") not in (None, SCHEMA_VERSION):
        raise ValueError(
            f"Snapshot schema_version {data.get('schema_version')} khac "
            f"shared.models SCHEMA_VERSION {SCHEMA_VERSION} — "
            "chay lai seed_f03.py.")
    profiles: dict[str, list] = {}
    for p in data.get("skill_profiles", []):
        profiles.setdefault(p["member_id"], []).append(p)
    items = {it["work_item_id"]: it
             for it in data.get("work_items", [])}
    return F03Store(
        project_id=data["project"]["project_id"],
        members={m["member_id"]: m for m in data.get("members", [])},
        member_meta=data.get("member_meta", {}),
        skill_profiles=profiles,
        work_items=items,
        work_item_meta=data.get("work_item_meta", {}),
        workload_by_member=data.get("workload_by_member", {}),
        workload_extra=data.get("workload_extra", {}),
        unassigned_pool=data.get("unassigned_pool", {}),
        snapshot_at=data["source"]["seeded_at"],
        snapshot_version=data.get("snapshot_version", ""),
        db_path=db_path,
        persist_dir=persist_dir,
        snapshot_path=snapshot_path,
    )


# ---------------------------------------------------------------------------
# Buoc 1 — phan tich draft -> requirements (deterministic)
# ---------------------------------------------------------------------------

def analyse_requirements(draft: WorkItemDraft, task: TaskUnderstanding | None = None) -> list[str]:
    """Rut requirements theo SPEC v7.2 §5.4 buoc 1, khong goi them LLM.

    Du kien explicit giu nguyen. Mo rong semantic chi duoc ghi la INFERENCE de retrieval/ranker doi chieu,
    khong bien thanh ky nang bat buoc hay fact trong output §5.5.
    """
    reqs = [f"Nhiệm vụ: {draft.title}"]
    if draft.description:
        reqs.append(f"Mô tả: {draft.description}")
    for skill in draft.required_skills or []:
        if skill and skill.strip():
            reqs.append(f"Kỹ năng cần: {skill.strip()}")
    if draft.priority is not None:
        reqs.append(f"Ưu tiên: {draft.priority.value}")
    if draft.due_date is not None:
        reqs.append(f"Hạn: {draft.due_date.isoformat()}")
    if draft.acceptance_criteria:
        reqs.append(
            "Tiêu chí chấp nhận: " + "; ".join(draft.acceptance_criteria))
    if task is not None:
        nature = [x for x in task.work_nature if x != "UNKNOWN"]
        if nature:
            reqs.append("Bản chất công việc (INFERENCE, không phải yêu cầu bắt buộc): " + ", ".join(nature))
        if task.inferred_concepts:
            reqs.append("Khái niệm/kỹ năng có thể chuyển giao (INFERENCE để đối chiếu evidence): "
                        + ", ".join(task.inferred_concepts))
        if task.complexity == "UNKNOWN":
            reqs.append("Độ phức tạp: UNKNOWN (người dùng chưa cung cấp đủ căn cứ)")
    return reqs


_TASK_CONCEPTS: tuple[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...] = (
    (("đăng nhập", "xác thực", "authentication", "login", "jwt", "oauth", "phân quyền", "authorization"),
     ("authentication", "authorization", "identity", "access control", "JWT", "OAuth"),
     ("Rủi ro suy luận: bảo mật danh tính và kiểm soát truy cập cần được kiểm chứng bằng evidence.",)),
    (("thanh toán", "payment", "checkout"),
     ("payment", "checkout", "transaction", "order processing"),
     ("Rủi ro suy luận: tính đúng đắn giao dịch và xử lý lỗi thanh toán.",)),
    (("cơ sở dữ liệu", "database", "sql", "migration", "migrate"),
     ("database", "SQL", "data migration", "data integrity"),
     ("Rủi ro suy luận: toàn vẹn dữ liệu và khả năng rollback.",)),
    (("frontend", "giao diện", "ui", "react", "vue"),
     ("frontend", "user interface", "React", "accessibility"), ()),
    (("kiểm thử", "testing", "test", "qa", "quality assurance"),
     ("testing", "quality assurance", "integration testing", "automation"), ()),
    (("triển khai", "deploy", "deployment", "devops", "ci/cd"),
     ("deployment", "DevOps", "CI/CD", "observability"),
     ("Rủi ro suy luận: gián đoạn dịch vụ và khả năng phục hồi khi triển khai.",)),
)


def understand_task(draft: WorkItemDraft) -> TaskUnderstanding:
    """Phan tich deterministic, than trong, de retrieval va ranker dung chung.

    required_skills/constraints la FACT tu draft. Concept/risk mo rong chi la INFERENCE phuc vu retrieval;
    ranker duoc nhac khong bien chung thanh yeu cau bat buoc. Khong tu gan complexity/seniority.
    """
    raw = " ".join(x for x in (draft.title, draft.description or "") if x).casefold()
    ascii_tokens = set(re.findall(r"[a-z0-9+#./-]+", raw))

    def has_trigger(term: str) -> bool:
        folded = term.casefold()
        # Tranh substring sai: "ui" trong "build", "test" trong "contest", "qa" trong token dai.
        return folded in ascii_tokens if folded.isascii() and " " not in folded else folded in raw
    inferred: list[str] = []
    risks: list[str] = []
    nature: list[str] = []
    for triggers, concepts, inferred_risks in _TASK_CONCEPTS:
        if any(has_trigger(term) for term in triggers):
            inferred.extend(concepts)
            risks.extend(inferred_risks)
            nature.append(concepts[0])
    explicit = list(dict.fromkeys(s.strip() for s in (draft.required_skills or []) if s and s.strip()))
    inferred = list(dict.fromkeys(x for x in inferred if x.casefold() not in {s.casefold() for s in explicit}))
    unknowns: list[str] = []
    if not explicit:
        unknowns.append("Kỹ năng bắt buộc chưa được người dùng chỉ định rõ.")
    if draft.due_date is None:
        unknowns.append("Deadline chưa được cung cấp.")
    if not draft.acceptance_criteria:
        unknowns.append("Tiêu chí chấp nhận chưa được cung cấp.")
    constraints = {
        "priority_explicit": draft.priority.value if draft.priority else None,
        "due_date_explicit": draft.due_date.isoformat() if draft.due_date else None,
        "acceptance_criteria_explicit": list(draft.acceptance_criteria or []),
    }
    query_parts = [draft.title, draft.description or "", *explicit, *inferred]
    return TaskUnderstanding(
        business_goal=draft.title,
        work_nature=list(dict.fromkeys(nature)) or ["UNKNOWN"],
        explicit_required_skills=explicit,
        inferred_concepts=inferred,
        supporting_skills=[],
        constraints=constraints,
        complexity="UNKNOWN",
        technical_risks=risks,
        business_risks=[],
        unknowns=unknowns,
        retrieval_query=" ".join(x for x in query_parts if x).strip(),
    )


# ---------------------------------------------------------------------------
# Buoc 2 — eligible members (deterministic)
# ---------------------------------------------------------------------------

def eligible_members(store: F03Store, project_id: str,
                     explicit_assignee: str | None = None
                     ) -> tuple[list[dict], list[str]]:
    """Loc eligible: thuoc project, MemberSummary.eligible=True, khong
    phai fixture kiem thu (A03 MEM-07). Tra (danh sach, limitations).

    explicit_assignee: neu co — neu tim thay + eligible thi chac chan
    nam trong pool; neu khong tim thay / khong eligible thi ghi
    limitation (khong doan danh tinh, dac ta §5.6) nhung van xep hang
    cac member khac.
    """
    limitations: list[str] = []
    eligible = []
    for mid in sorted(store.members):
        m = store.members[mid]
        if m.get("project_id") != project_id:
            continue
        if not m.get("eligible", False) or str(m.get("status", "")).strip().lower() != "active":
            continue
        if store.member_meta.get(mid, {}).get("is_a03_fixture"):
            continue  # fixture kiem thu A03 — khong vao pool de xuat
        eligible.append(m)
    if explicit_assignee:
        if explicit_assignee not in {m["member_id"] for m in eligible}:
            if explicit_assignee in store.members:
                limitations.append(
                    f"explicit_assignee {explicit_assignee} khong du "
                    "dieu kien nhan viec — khong dua vao pool; van "
                    "xep hang cac member eligible khac.")
            else:
                limitations.append(
                    f"explicit_assignee {explicit_assignee} khong tim "
                    "thay trong project — khong doan danh tinh.")
    return eligible, limitations


# ---------------------------------------------------------------------------
# Buoc 3 — du kien tung member + retrieval + fallback cau truc
# ---------------------------------------------------------------------------

HISTORY_DESCRIPTION_CHARS = 240

# state_group -> trang thai hoan thanh dua cho ranker. CHI anh xa nhom trang thai do nguon cung cap (Plane: backlog/
# unstarted/started/completed/cancelled; seed WI-08: todo/in_progress/done/cancelled); KHONG suy ra tu ten/ID state
# hay tu due_date. Thieu/la -> UNKNOWN (ranker khong duoc khang dinh da hoan thanh).
_COMPLETION_BY_GROUP = {
    "completed": "COMPLETED", "done": "COMPLETED",
    "started": "IN_PROGRESS", "in_progress": "IN_PROGRESS",
    "backlog": "NOT_STARTED", "unstarted": "NOT_STARTED", "todo": "NOT_STARTED",
    "cancelled": "CANCELLED",
}


def item_state_group(store: F03Store, item: dict) -> str | None:
    """state_group cua Work Item: uu tien work_item_meta (seed WI-08 / Plane store), roi truong cua chinh item."""
    group = (store.work_item_meta.get(item["work_item_id"], {}) or {}).get("state_group") or item.get("state_group")
    return str(group).strip().lower() if group else None


def completion_status(state_group: str | None) -> str:
    return _COMPLETION_BY_GROUP.get(state_group or "", "UNKNOWN")


def ranking_data_status(store: F03Store, retrieval_complete: bool) -> dict:
    """Muc day du cua du lieu dua cho ranker (do backend xac dinh, khong suy dien):
    - work_history: COMPLETE (doc du Work Item) | INCOMPLETE (doc thieu, van co mot phan) | UNAVAILABLE (khong doc
      duoc gi). Nguon Plane dung read_status; nguon snapshot/fixture khong co read_status thi dung data_complete.
    - skill_profiles: AVAILABLE | NONE; retrieval: COMPLETE | INCOMPLETE.
    - limitations: cac gioi han doc du lieu that (rut gon) de ranker phan anh trong rationale."""
    rs = store.read_status or {}
    if "work_items_complete" in rs:
        if rs.get("work_items_complete") is True:
            history = "COMPLETE"
        else:
            history = "INCOMPLETE" if store.work_items else "UNAVAILABLE"
    else:
        history = "COMPLETE" if store.data_complete else "INCOMPLETE"
    limits = [str(x)[:200] for x in dict.fromkeys(store.limitations or [])][:6]
    return {
        "work_history": history,
        "skill_profiles": "AVAILABLE" if any(store.skill_profiles.values()) else "NONE",
        "retrieval": "COMPLETE" if retrieval_complete else "INCOMPLETE",
        "data_complete": bool(store.data_complete),
        "limitations": limits,
    }


def _excerpt(text: str | None, limit: int = HISTORY_DESCRIPTION_CHARS) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[:limit].rstrip() + "…"


HISTORY_COMPLETED_RESERVE = 3


def _history_row(store: F03Store, it: dict) -> dict:
    group = item_state_group(store, it)
    return {
        "work_item_id": it["work_item_id"],
        "title": it.get("title", ""),
        "description_excerpt": _excerpt(it.get("description")),
        "state_group": group or "",
        "completion": completion_status(group),
        "updated_at": it.get("updated_at") or "",
        "due_date": it.get("due_date") or "",
        "priority": it.get("priority") or "",
    }


def _member_history(store: F03Store, member_id: str,
                    limit: int = 10, completed_reserve: int = HISTORY_COMPLETED_RESERVE) -> list[dict]:
    """Lich su Work Item cua member (khong tinh Cancelled), moi nhat
    truoc. Dung lam 'history' cho ranker + fallback cau truc.

    Moi muc mang du lieu Plane da doc (khong suy dien): work_item_id, title, doan trich description, state_group +
    completion (anh xa tu state_group, UNKNOWN khi thieu), updated_at, due_date, priority. Duoc giao mot Work Item
    KHONG chung minh da hoan thanh hay co nang luc — completion chi COMPLETED khi state_group la completed/done."""
    items = [
        it for it in store.work_items.values()
        if member_id in (it.get("assignee_ids") or [])
        and item_state_group(store, it) != "cancelled"
    ]
    items.sort(key=lambda it: (it.get("updated_at") or "",
                               it["work_item_id"]), reverse=True)
    window = items[:limit]
    # Counterfactual 2026-11-24: viec moi day Work Item DA HOAN THANH (bang chung manh nhat) ra khoi cua so gan nhat.
    # Giu them TOI DA `completed_reserve` Work Item COMPLETED gan nhat nam ngoai cua so (tran token co dinh), khong dua
    # toan bo lich su vao prompt.
    reserved = [it for it in items[limit:]
                if completion_status(item_state_group(store, it)) == "COMPLETED"][:completed_reserve]
    return [_history_row(store, it) for it in (*window, *reserved)]


def _annotate_evidence_state(store: F03Store, member_id: str, ev: MemberEvidence) -> None:
    """Gan trang thai cho evidence TU Work Item Plane cua store (nguon da doc), KHONG tu ket qua retrieval: evidence nam
    ngoai cua so history van mang dung COMPLETED / IN_PROGRESS / NOT_STARTED. Item khong co trong store hoac khong con
    giao cho member -> UNKNOWN (khong suy dien)."""
    item = store.work_items.get(ev.work_item_id)
    if item is None or member_id not in (item.get("assignee_ids") or []):
        ev.completion, ev.state_group = "UNKNOWN", None
        return
    group = item_state_group(store, item)
    ev.state_group = group
    ev.completion = completion_status(group)
    ev.updated_at = item.get("updated_at") or None


def structured_fallback_evidence(store: F03Store, member_id: str,
                                 query_text: str, top_k: int = 5
                                 ) -> list[MemberEvidence]:
    """Fallback cau truc (dac ta §5.4 buoc 3): RAG khong tra ket qua
    -> khop label/tu khoa tren lich su cua chinh member do. Chi tra
    item cua member nay, khong bao gio bia ID."""
    tokens = tokenize(query_text)
    if not tokens:
        return []
    history = _member_history(store, member_id, limit=50)
    scored: list[tuple[int, str, dict]] = []
    for h in history:
        it = store.work_items[h["work_item_id"]]
        hay = " ".join([
            it.get("title") or "",
            it.get("description") or "",
            " ".join(it.get("label_ids") or []),
        ]).lower()
        overlap = sum(1 for t in tokens if t in hay)
        if overlap:
            scored.append((overlap, h["work_item_id"], h))
    scored.sort(key=lambda t: (-t[0], t[1]))
    out: list[MemberEvidence] = []
    for _, _, h in scored[:top_k]:
        it = store.work_items[h["work_item_id"]]
        out.append(MemberEvidence(
            work_item_id=h["work_item_id"],
            title=h["title"],
            excerpt=(it.get("description") or h["title"])[:200],
            source="structured_fallback",
        ))
    return out


def _retrieve(store: F03Store, project_id: str, member_id: str,
              query_text: str, top_k: int, backend: str,
              snapshot: dict | None = None) -> dict:
    """Goi retrieval WI-08 (Chroma mac dinh, FTS khi backend='fts'
    hoac khi Chroma loi — retrieve_with_fallback).

    P2-1: backend='fts' PHAI doi chieu snapshot authoritative
    (expected_hashes) nhu nhanh fallback cua retrieve_with_fallback —
    khong chap nhan noi dung SQLite/FTS khac snapshot."""
    if store.snapshot_path is None:
        # Live Plane is authoritative. Query the existing read-only FTS/RAG store, but accept evidence only when
        # its ID, assignee and content hash still match the current Plane rows. Missing/stale retrieval never
        # removes a roster member; build_member_bundle will use verified structured Plane history as fallback.
        from .fts_fallback import item_source_hash
        expected = {
            wid: item_source_hash(item)
            for wid, item in store.work_items.items()
            if member_id in (item.get("assignee_ids") or [])
            and item_state_group(store, item) != "cancelled"
        }
        if store.live_index is not None:
            # B2: hybrid FTS + semantic tren index dong bo tu CHINH lan doc Plane nay; moi ket qua doi chieu
            # project/member/source_hash voi Work Item hien tai. Index loi -> limitation, van dung du lieu Plane.
            try:
                return store.live_index.retrieve(project_id, member_id, query_text, expected_hashes=expected,
                                                 top_k=top_k)
            except Exception as exc:  # noqa: BLE001
                return {"evidence": [], "backend": "live_index_error",
                        "completeness": {"complete": False, "reason": f"index loi ({type(exc).__name__})"},
                        "limitations": [f"Index Live loi ({type(exc).__name__}) — dung fallback cau truc tren Work "
                                        "Item doc tu Plane."]}
        try:
            return _fts_retrieve(project_id, member_id, query_text, top_k=top_k,
                                 db_path=store.db_path, expected_hashes=expected)
        except (FileNotFoundError, OSError, ValueError, sqlite3.Error):
            return {"evidence": [], "backend": "sqlite_fts",
                    "completeness": {"complete": False,
                                     "reason": "RAG retrieval store unavailable or not synchronized with Plane"},
                    "limitations": ["RAG retrieval khong kha dung hoac chua dong bo voi Plane (§5.8); "
                                    "dung fallback cau truc tren Work Item da doc tu Plane."]}
    if backend == "fts":
        if snapshot is None:
            snapshot = load_snapshot(store.snapshot_path, project_id)
        return _fts_retrieve(
            project_id, member_id, query_text, top_k=top_k,
            db_path=store.db_path,
            expected_hashes=snapshot_expected(
                snapshot, project_id, member_id, False))
    if backend == "chroma":
        return retrieve_similar_work_evidence(
            project_id, member_id, query_text, top_k=top_k,
            persist_dir=store.persist_dir, snapshot_path=store.snapshot_path)
    if backend != "auto":
        raise ValueError(f"Unknown F03 retrieval backend: {backend}")
    return retrieve_with_fallback(
        project_id, member_id, query_text, top_k=top_k,
        persist_dir=store.persist_dir, db_path=store.db_path,
        snapshot_path=store.snapshot_path)


def build_member_bundle(store: F03Store, project_id: str, member: dict,
                        query_text: str, top_k: int, backend: str,
                        snapshot: dict | None = None
                        ) -> tuple[MemberBundle, dict, list[str]]:
    """Doc 1 member: skill profile + history + workload (1 read cau
    truc) + retrieval (1 read). Tra (bundle, counts, limitations).

    counts['retrieval_complete'] (P2-2): retrieval cua member nay CHI
    day du khi backend bao completeness.complete=True (da doi chieu
    snapshot, khong missing/stale/outdated/index hong)."""
    mid = member["member_id"]
    profiles = store.skill_profiles.get(mid, [])
    history = _member_history(store, mid)
    wl = store.workload_by_member.get(mid, {})
    extra = store.workload_extra.get(mid, {})
    limitations: list[str] = []

    result = _retrieve(store, project_id, mid, query_text, top_k, backend,
                       snapshot=snapshot)
    completeness = result.get("completeness") or {}
    retrieval_complete = completeness.get("complete") is True
    # Giu limitation cua backend (fallback Chroma->FTS, evidence bi loai,
    # index chua day du) — truoc day bi bo mat o day (P2-2).
    limitations.extend(str(l) for l in result.get("limitations") or [])
    if not retrieval_complete:
        limitations.append(
            f"Retrieval cho {mid} chua day du: "
            f"{completeness.get('reason') or 'backend khong bao complete'}"
            " — retrieval_coverage.read_complete=false.")
    evidence: list[MemberEvidence] = []
    for e in result.get("evidence", []):
        evidence.append(MemberEvidence(
            work_item_id=e["work_item_id"],
            title=e.get("title", ""),
            excerpt=e.get("excerpt", ""),
            # Live index: "semantic" (Chroma) / "fts" (tu khoa); nguon cu khong ghi -> "rag" nhu truoc.
            source=e.get("source") or "rag",
            similarity=e.get("similarity"),
        ))
    structured_used = False
    if not evidence:
        fb = structured_fallback_evidence(
            store, mid, query_text, top_k=top_k)
        evidence = fb
        structured_used = True
        limitations.append(
            f"RAG/FTS khong tra ket qua cho {mid} — dung fallback "
            "cau truc (label/tu khoa) theo dac ta §5.4 buoc 3.")
    for ev in evidence:
        _annotate_evidence_state(store, mid, ev)

    skill_profiles = []
    for p in profiles:
        skill_profiles.append({
            "skill_id": p["skill_id"],
            "skill": p["skill"],
            "level": p["level"],
            "provenance": p["provenance"],
            "evidence_excerpts": [
                (ev.get("excerpt") or "")[:120]
                for ev in p.get("evidence", [])[:2]
            ],
        })

    bundle = MemberBundle(
        member_id=mid,
        display_name=member.get("display_name", ""),
        role=member.get("role", ""),
        skill_profiles=skill_profiles,
        history=history,
        workload={
            "open_count": wl.get("open_count", 0),
            "overdue_count": wl.get("overdue_count", 0),
            "due_soon_count": wl.get("due_soon_count", 0),
            "as_of": wl.get("as_of"),
            # B4: chi cac truong nguon THUC SU cung cap (Plane: state_group/priority/due_date); khong bia gio/effort.
            **{k: extra[k] for k in ("in_progress_count", "not_started_count", "unknown_state_count",
                                     "open_priority_counts", "nearest_open_due_date") if k in extra},
        },
        # Nguon khong cung cap gio con lai (Plane) -> None, KHONG 0.0 (0 gio = "het viec" la khang dinh sai).
        remaining_hours=(float(extra["remaining_hours"]) if extra.get("remaining_hours") is not None else None),
        completed_count=int(extra.get("completed_count", 0) or 0),
        evidence=evidence,
        retrieval_backend=result.get("backend", backend),
        structured_fallback_used=structured_used,
    )
    counts = {
        "rag": (sum(1 for e in evidence if e.source in ("rag", "semantic")) if not structured_used else 0),
        "fts": (sum(1 for e in evidence if e.source == "fts") if not structured_used else 0),
        "structured_fallback": len(evidence) if structured_used else 0,
        "retrieval_complete": retrieval_complete,
    }
    return bundle, counts, limitations


# ---------------------------------------------------------------------------
# Buoc 5 — chan doan output ranker (KHONG sua). Verifier F07 that su: validator.recommendation
# ---------------------------------------------------------------------------

def ranked_output_notes(store: F03Store, project_id: str,
                        ranked: list, evaluated_ids: list[str]) -> list[str]:
    """Chan doan output ranker theo §5.7 — CHI ghi limitation, KHONG sua/loai gi (SPEC §5.4 buoc 6:
    "loi -> reject, khong sua ngam"). Viec REJECT do F07 (validator.recommendation.verify_recommendation) lam o
    duong Agent truoc khi Recommendation duoc vao Review; output khong dung duoc thanh Recommendation hop le
    (fit_level sai enum, trung lap...) bi reject khi dung model (F03OutputRejectedError).

    Truoc day ham nay (verify_ranked) bo evidence bia, ha fit_level, doi fit_level sai thanh LOW roi van dua ung
    vien vao Review — trai §5.4/§5.7/A23. HIGH/MEDIUM khong co ref xac minh: §5.7 giao viec danh gia "ly do co
    khop bang chung" cho Evals, khong chan runtime -> chi ghi chu, khong ha muc, khong reject."""
    notes: list[str] = []
    for cand in ranked:
        mid = getattr(cand, "member_id", None)
        if mid not in evaluated_ids:
            notes.append(f"Ung vien {mid}: khong thuoc danh sach member da danh gia (F07 se tu choi).")
        verified_any = False
        for wid in getattr(cand, "evidence_work_item_ids", []) or []:
            it = store.work_items.get(wid)
            if it is None or it.get("project_id") != project_id or mid not in (it.get("assignee_ids") or []):
                notes.append(f"Ung vien {mid}: evidence {wid} khong xac minh duoc (F07 se tu choi).")
            else:
                verified_any = True
        member_skill_ids = {p["skill_id"] for p in store.skill_profiles.get(mid, [])}
        for sid in getattr(cand, "skill_evidence_refs", []) or []:
            if sid not in member_skill_ids:
                notes.append(f"Ung vien {mid}: skill ref {sid} khong thuoc member nay (F07 se tu choi).")
            else:
                verified_any = True
        fit = str(getattr(cand, "fit_level", "")).upper()
        if fit in ("HIGH", "MEDIUM") and not verified_any:
            notes.append(f"Ung vien {mid}: fit_level {fit} khong kem ref da xac minh — can danh gia lai (Evals §5.7).")
    return notes


# ---------------------------------------------------------------------------
# recommend_assignees — tool tong hop F03
# ---------------------------------------------------------------------------

def recommend_assignees(
    inp: RecommendAssigneesInput,
    *,
    store: F03Store | None = None,
    snapshot_path: Path | None = None,
    db_path: Path | None = None,
    persist_dir: Path | None = None,
    llm_client: LLMClient | None = None,
    llm_mode: str = "auto",
    backend: str = "auto",
    budget: F03Budget | None = None,
    top_k: int = DEFAULT_TOP_K,
    fallback_to_mock: bool = False,
    diagnostics: dict | None = None,
    member_ids: frozenset[str] | None = None,
) -> Recommendation:
    """Tool tong hop F03 (dac ta §5.4). Chi de xuat — khong ghi Plane.

    diagnostics (tuy chon, tham so ra): neu truyen dict, F03 ghi chan doan AN TOAN cua lan chay thanh cong
    (ranking_status, so member xep hang / khong co can cu, metadata response ranker, trang thai doc nguon). Lan chay
    loi mang chan doan trong exception (F03OutputRejectedError / F03RankerUnavailableError) nhu truoc.

    Khong xep hang gia (A4): member khong co ho so ky nang lan lich su Work Item da doc khong duoc dua cho ranker;
    khong ai co can cu -> khong goi ranker, candidates=[] + limitation co ma F03_NO_RANKING; ranker danh gia moi
    ung vien INSUFFICIENT_DATA -> candidates=[] (khong trinh bay thu hang vo nghia). Nguoi duyet van chon assignee
    hop le o F06 nhu hien tai.

    - Ranker LLM loi/timeout -> F03RankerUnavailableError (SPEC §0.1); KHONG tu dung MockRanker (diem trong so,
      trai §0/§5.1). fallback_to_mock=True chi danh cho offline/test (bat tuong minh); adapter Agent khong bat.
    - Output ranker khong hop le -> F03OutputRejectedError; ref sai project/member duoc giu nguyen de F07
      verify_recommendation REJECT (SPEC §5.4 buoc 6, §5.7, A23) — khong sua ngam.

    - 'claude' / 'auto' require the configured LLM. 'mock' explicitly selects offline ranking.
    - backend='auto': Chroma, loi -> FTS. 'fts': chi dung FTS (nhanh,
      khong can model — dung cho test). 'chroma': chi Chroma.
    """
    settings = get_settings()
    budget = budget or F03Budget()
    started = time.monotonic()
    store = store or load_store(snapshot_path, db_path, persist_dir)
    draft = inp.work_item_draft
    project_id = inp.project_id
    if store.project_id != project_id:
        raise ValueError(
            f"project_id {project_id!r} khac snapshot "
            f"({store.project_id!r}) — chay seed cho dung project.")

    task_understanding = understand_task(draft)
    requirements = analyse_requirements(draft, task_understanding)
    eligible, limitations = eligible_members(
        store, project_id, inp.explicit_assignee)
    eligible_ids = [m["member_id"] for m in eligible]
    if member_ids is not None and (not member_ids or not member_ids.issubset(eligible_ids)):
        raise F03OutputRejectedError("Phạm vi so sánh chứa thành viên chưa xác minh đủ điều kiện.",
                                     diagnostic={"stage": "roster_validation", "reason_code": "invalid_candidate_scope"})

    # --- Chon ranker (khong block khi thieu key) ---
    client: LLMClient
    mock_used = False
    if llm_client is not None:
        from copy import copy
        client = copy(llm_client) if isinstance(llm_client, ClaudeClient) else llm_client
        if client is not llm_client:
            client.last_usage = {}
            client.last_response_meta = {}
        mock_used = isinstance(client, MockRanker)
    elif llm_mode == "mock":
        client = MockRanker()
        mock_used = True
    elif llm_mode in ("auto", "claude"):
        client = make_ranker(model=settings.llm_model, prompt_version=settings.prompt_version)
    else:
        raise ValueError("Unknown F03 ranker mode")
    if mock_used:
        limitations.append(
            "Xep hang offline bang MockRanker deterministic.")
    if store.source == "snapshot":
        limitations.append(
            "Du lieu seed_demo (MiniShop, chua phai Plane that) — "
            "doi WI-07 Gate PASS moi co ID Plane that.")
    limitations.extend(store.limitations)  # gioi han khi doc Plane (thieu membership/trang/state_group/ho so)
    idx = store.index_status or {}
    if store.live_index is not None and idx.get("status") != "COMPLETE":
        # Khong bao dong bo thanh cong khi moi cap nhat mot phan; truy xuat van doi chieu hash voi Plane hien tai.
        limitations.append(
            f"Index Live chua dong bo day du ({idx.get('status') or 'UNKNOWN'}: fts={idx.get('fts')}, "
            f"chroma={idx.get('chroma')}, con cho={idx.get('pending', 0)}"
            + (", hoan xoa vi doc Plane chua du" if idx.get("deletions_deferred") else "")
            + (f", ly do={idx.get('reason')}" if idx.get("reason") else "") + ").")

    # --- Buoc 3: doc tung member trong ngan sach ---
    # C1: Task Understanding phai dan retrieval, khong chi duoc tao sau khi da lay evidence.
    # inferred_concepts chi mo rong query; ranker van nhan ro day la inference, khong phai required skill.
    query_text = task_understanding.retrieval_query
    bundles: list[MemberBundle] = []
    evaluated: list[str] = []
    reads_used = 0
    max_reads = budget.max_reads(len(eligible_ids))
    rag_total = 0
    fts_total = 0
    fb_total = 0
    members_with_evidence = 0
    budget_hit = False
    timeout_hit = False
    ranking_timeout_hit = False
    ranking_capacity_hit = False

    retrieval_lims: list[str] = []
    retrieval_complete_all = True
    # P2-4: MOT deadline cho ca F03 (retrieval + ranking + fallback), khong
    # cap lai timeout rieng cho tung pha. Giu mot phan du tru nho de luon
    # con thoi gian cho MockRanker (cuc bo, khong I/O) khi LLM loi/timeout.
    deadline = started + budget.timeout_s
    reserve_s = min(RANK_RESERVE_S, RANK_RESERVE_RATIO * budget.timeout_s)
    # P2-1: forced-FTS doi chieu snapshot authoritative (doc 1 lan/run;
    # snapshot loi -> SnapshotIntegrityError, fail-closed nhu nhanh auto).
    fts_snapshot = None
    retrieval_deadline = deadline - reserve_s

    def retrieve_member(member):
        nonlocal fts_snapshot
        if backend == "fts" and fts_snapshot is None and store.snapshot_path is not None:
            fts_snapshot = load_snapshot(store.snapshot_path, project_id)
        return build_member_bundle(store, project_id, member, query_text, top_k, backend,
                                   snapshot=fts_snapshot)

    members_to_eval = eligible
    if len(eligible_ids) > budget.max_eligible:
        lim = (f"Eligible members ({len(eligible_ids)}) vuot gioi han "
               f"F03 ({budget.max_eligible}) — chi danh gia "
               f"{budget.max_eligible} nguoi dau tien (theo member_id); "
               "data_complete=false.")
        limitations.append(lim)
        retrieval_lims.append(lim)
        members_to_eval = eligible[:budget.max_eligible]
        budget_hit = True

    for member in members_to_eval:
        if reads_used + 2 > max_reads:
            lim = (f"Het ngan sach doc F03 ({reads_used}/{max_reads}) — "
                   "dung lai, data_complete=false.")
            limitations.append(lim)
            retrieval_lims.append(lim)
            budget_hit = True
            break
        try:
            bundle, counts, bundle_lim = _call_until(
                partial(retrieve_member, member), retrieval_deadline, _RETRIEVAL_THREAD_SLOTS, "f03-retrieval")
        except (_WorkerBusy, _WorkerDeadline) as exc:
            reason = "worker capacity" if isinstance(exc, _WorkerBusy) else "timeout"
            lim = f"F03 retrieval {reason} ({member['member_id']}) — data_complete=false."
            limitations.append(lim)
            retrieval_lims.append(lim)
            timeout_hit = True
            break
        reads_used += 2  # 1 read cau truc + 1 read retrieval
        bundles.append(bundle)
        evaluated.append(member["member_id"])
        rag_total += counts["rag"]
        fts_total += counts.get("fts", 0)
        fb_total += counts["structured_fallback"]
        retrieval_complete_all = (retrieval_complete_all
                                  and counts["retrieval_complete"])
        if bundle.evidence:
            members_with_evidence += 1
        limitations.extend(bundle_lim)
        retrieval_lims.extend(bundle_lim)

    # --- Buoc 3b (A4): can cu toi thieu de xep hang — ho so ky nang HOAC lich su Work Item da doc ---
    # Coverage describes retrieval for the project. Ranking answers the user's narrower comparison.
    pool = bundles if member_ids is None else [b for b in bundles if b.member_id in member_ids]
    ranked_bundles = [b for b in pool if b.skill_profiles or b.history]
    no_basis = [b.member_id for b in pool if not (b.skill_profiles or b.history)]
    ranking_status = "RANKED"
    if not eligible_ids:
        ranking_status = "NO_ELIGIBLE_MEMBERS"
    elif bundles and not ranked_bundles and not timeout_hit:
        if store.read_status.get("work_items_complete") is False and not store.work_items:
            ranking_status = "NO_RANKING_WORK_ITEMS_UNREADABLE"
            why = (f"khong doc duoc Work Item cua project tu Plane "
                   f"({store.read_status.get('work_items_error') or 'INCOMPLETE'}) nen khong co lich su lam can cu")
        elif not store.data_complete:
            ranking_status = "NO_RANKING_DATA_INCOMPLETE"
            why = "du lieu doc chua day du va khong thanh vien nao co ho so ky nang hay lich su Work Item"
        else:
            ranking_status = "NO_RANKING_NO_EVIDENCE"
            why = "da doc du nhung khong thanh vien nao co ho so ky nang hay lich su Work Item"
        limitations.append(f"F03_NO_RANKING:{ranking_status} — {why}; khong goi ranker, khong xep hang "
                           "(nguoi duyet tu chon assignee hop le).")
    elif no_basis:
        limitations.append(f"{len(no_basis)} thanh vien khong co ho so ky nang hay lich su Work Item da doc "
                           f"({', '.join(no_basis)}) — khong dua vao xep hang; van co the duoc chon thu cong.")
    ranked_ids = {b.member_id for b in ranked_bundles}

    # --- Buoc 4: ranker so sanh (trong ngan sach con lai) ---
    ranked: list = []
    if ranked_bundles and not timeout_hit:
        ranking_req = RankingRequest(
            requirements=requirements,
            draft_title=draft.title,
            draft_description=draft.description,
            required_skills=list(draft.required_skills or []),
            priority=draft.priority.value if draft.priority else None,
            due_date=draft.due_date.isoformat() if draft.due_date
            else None,
            members=ranked_bundles,
            task_understanding=task_understanding,
            data_status=ranking_data_status(store, retrieval_complete_all),
        )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            limitations.append(
                "Het ngan sach F03 truoc khi xep hang — khong goi ranker, "
                "khong co ung vien (timeout).")
            ranking_timeout_hit = True
        else:
            # Moi ranker, ke ca MockRanker, deu di qua cung boundary. Ranker
            # chinh khong duoc an vao reserve cua fallback; fallback chi dung
            # phan thoi gian that su con lai cua CUNG deadline.
            primary_budget = (remaining if mock_used else
                              min(CLAUDE_TIMEOUT_S, remaining - reserve_s))
            try:
                if primary_budget <= 0:
                    raise LLMTimeoutError("khong con ngan sach cho ranker")
                try:
                    ranked = _rank_within(client, ranking_req, primary_budget)
                finally:
                    if llm_client is not None and client is not llm_client:
                        llm_client.last_response_meta = dict(client.last_response_meta)
                        llm_client.last_usage = dict(client.last_usage)
            except LLMOutputError as exc:
                # Stage json_extraction / candidate_count / candidate_schema do ranker ghi; them metadata response.
                raise F03OutputRejectedError("Malformed ranked candidates", diagnostic={
                    "stage": "ranker_output", "reason_code": "malformed_output",
                    **_response_diag(client), **exc.diagnostic}) from None
            except Exception as exc:  # noqa: BLE001 — ranker khong duoc lam hong F03
                primary_was_mock = mock_used
                if isinstance(exc, RankWorkerCapacityError):
                    ranking_capacity_hit = True
                    reason = "het slot worker ranker (capacity)"
                elif isinstance(exc, LLMTimeoutError):
                    ranking_timeout_hit = True
                    reason = "het ngan sach F03 con lai (timeout)"
                else:
                    reason = f"loi {type(exc).__name__}"
                if not primary_was_mock and not fallback_to_mock:
                    # SPEC §0.1: loi/timeout LLM -> dung voi loi ro rang, KHONG doi ngam sang ranker khac; §0/§5.1:
                    # khong dung diem trong so lam co che quyet dinh. Thong diep co dinh (khong lap loi upstream).
                    code = ("TIMEOUT" if isinstance(exc, LLMTimeoutError)
                            and not isinstance(exc, RankWorkerCapacityError) else "LLM_UNAVAILABLE")
                    raise F03RankerUnavailableError(
                        code, f"Ranker LLM {reason}; F03 khong tu chuyen sang MockRanker (SPEC §0.1).",
                        diagnostic={**_usage_diag(client), "error_type": type(exc).__name__,
                                    **(exc.diagnostic if isinstance(getattr(exc, "diagnostic", None), dict)
                                       else {})}) from None
                # Chi khi fallback_to_mock=True (offline/test, bat tuong minh): giu hanh vi cu.
                # Khong lap lai noi dung loi upstream (co the chua body
                # HTTP) vao Recommendation.limitations — chi ghi loai loi.
                limitations.append(
                    f"Ranker LLM {reason} — da dung MockRanker "
                    "deterministic thay the.")
                client = MockRanker()
                mock_used = True
                fallback_remaining = deadline - time.monotonic()
                # Mock timeout -> khong goi lai cung fallback Mock mot lan
                # nua. Custom/LLM timeout hoac capacity van co the dung
                # fallback neu con deadline, nhung trang thai incomplete da
                # ghi o tren va KHONG duoc fallback thanh cong xoa bo.
                if primary_was_mock and isinstance(exc, LLMTimeoutError):
                    limitations.append(
                        "MockRanker vuot ngan sach ranking — khong retry "
                        "cung ranker.")
                elif fallback_remaining <= 0:
                    ranking_timeout_hit = True
                    limitations.append(
                        "Het deadline F03 trong ranking — bo ket qua den "
                        "muon va khong goi fallback.")
                else:
                    try:
                        ranked = _rank_within(
                            client, ranking_req, fallback_remaining)
                    except LLMTimeoutError:
                        ranking_timeout_hit = True
                        limitations.append(
                            "Het deadline F03 trong fallback ranking — "
                            "bo ket qua den muon.")

    # Kiem tra deadline sau ranking/fallback, khong chi truoc moi phase.
    # Late worker result is never read by _rank_within after its wait expires.
    deadline_exhausted = time.monotonic() >= deadline
    if ranking_timeout_hit or deadline_exhausted:
        timeout_hit = True
    if ranking_capacity_hit:
        budget_hit = True
    if deadline_exhausted:
        ranked = []

    # --- Buoc 5: chan doan (KHONG sua). Reject do F07 verify_recommendation o duong Agent (SPEC §5.4 buoc 6). ---
    limitations.extend(ranked_output_notes(store, project_id, ranked, evaluated))
    if len(ranked) > 3:
        raise F03OutputRejectedError("Ranker tra qua 3 ung vien (SPEC §5.5: rank 1..3) — reject, khong cat bot.",
                                     diagnostic={**_response_diag(client), "stage": "candidate_count",
                                                 "reason_code": "too_many_candidates",
                                                 "candidate_count": len(ranked)})
    # C4/C5 deterministic reflection khong can critic LLM. Candidate trung tiep tuc de Recommendation schema/F07
    # bat tai boundary cu, tranh tao hai nguon diagnostic cho cung mot vi pham.
    llm_note = ([] if mock_used else [
        "Rationale/related experience do LLM tạo, không phải sự thật "
        "đã được verifier xác minh; chỉ member/evidence refs được "
        "kiểm tra deterministic."])

    candidates: list[RecommendationCandidate] = []
    for idx, cand in enumerate(ranked):
        member = store.members.get(cand.member_id)
        if member is None:
            # Khong ghi gia tri member_id (co the do LLM bia) — chi vi tri va co "co trong danh sach da danh gia".
            raise F03OutputRejectedError("Ranker neu member khong thuoc project — reject (SPEC §5.7).", diagnostic={
                **_response_diag(client), "stage": "roster_validation",
                "reason_code": "member_not_in_project_roster", "field_path": f"candidates[{idx}].member_id",
                "in_evaluated_member_ids": cand.member_id in evaluated})
        if cand.member_id not in ranked_ids:
            # Member thuoc project nhung KHONG nam trong du lieu gui ranker (khong co can cu) -> ranker tu them
            # ung vien ngoai input: reject, khong sua ngam (SPEC §5.7).
            raise F03OutputRejectedError("Ranker neu member khong co trong du lieu xep hang — reject (SPEC §5.7).",
                                         diagnostic={**_response_diag(client), "stage": "roster_validation",
                                                     "reason_code": "member_not_in_ranking_input",
                                                     "field_path": f"candidates[{idx}].member_id"})
        wl = store.workload_by_member.get(cand.member_id, {})
        as_of_raw = wl.get("as_of") or store.snapshot_at
        as_of = datetime.fromisoformat(
            str(as_of_raw).replace("Z", "+00:00"))
        if as_of.tzinfo is None:
            as_of = as_of.replace(tzinfo=timezone.utc)
        try:
            # Giu NGUYEN gia tri ranker tra (evidence/skill refs/fit_level): sai thi reject, khong sua ngam.
            candidates.append(RecommendationCandidate.model_validate({
                "member_id": cand.member_id,
                "display_name": _candidate_name(member, store, limitations),
                "rank": idx + 1,
                "fit_level": cand.fit_level,
                "rationale": cand.rationale,
                "skill_evidence_refs": cand.skill_evidence_refs,
                "evidence_work_item_ids": cand.evidence_work_item_ids,
                "related_experience": cand.related_experience,
                "gaps": cand.gaps,
                "limitations": list(cand.limitations or []),
                "workload_snapshot": {
                    "open_count": int(wl.get("open_count", 0) or 0),
                    "overdue_count": int(wl.get("overdue_count", 0) or 0),
                    "due_soon_count": int(wl.get("due_soon_count", 0) or 0),
                    "as_of": as_of,
                },
            }))
        except ValidationError as exc:
            errors = _pydantic_diag(exc, f"candidates[{idx}]")
            raise F03OutputRejectedError(
                "Output ranker sai schema (fit_level/rationale/trung lap ref) — reject (SPEC §5.7).", diagnostic={
                    **_response_diag(client), "stage": "recommendation_candidate_schema",
                    "reason_code": errors[0]["error_type"] if errors else "validation_error",
                    "field_path": errors[0]["field_path"] if errors else f"candidates[{idx}]",
                    "schema_errors": errors}) from None

    # A4: moi ung vien deu INSUFFICIENT_DATA -> thu hang khong co y nghia; khong trinh bay danh sach xep hang.
    # Day la chinh sach hien thi tuong minh (khong doi danh gia cua ranker): ly do giu trong limitation.
    if candidates and all(c.fit_level.value == "INSUFFICIENT_DATA" for c in candidates):
        ranking_status = "NO_RANKING_INSUFFICIENT_EVIDENCE"
        limitations.append(f"F03_NO_RANKING:{ranking_status} — ranker danh gia ca {len(candidates)} ung vien "
                           "INSUFFICIENT_DATA (khong du bang chung) nen khong trinh bay thu hang; nguoi duyet "
                           "tu chon assignee hop le.")
        candidates = []
    elif ranking_status == "RANKED" and not candidates:
        ranking_status = "NOT_RANKED_TIMEOUT_OR_BUDGET" if (timeout_hit or budget_hit) else "RANKER_RETURNED_EMPTY"

    # --- Coverage + Recommendation ---
    all_evaluated = (not budget_hit and not timeout_hit
                     and set(evaluated) == set(eligible_ids)
                     and bool(evaluated))
    # P2-2: read_complete CHI true khi moi member du kien deu duoc truy
    # hoi VA moi backend bao complete (da doi chieu snapshot).
    # Schema §5.5: data_complete (ho so/lich su/workload + du member) va
    # retrieval_coverage.read_complete la HAI chi bao rieng — khong suy
    # cai nay tu cai kia; retrieval thieu duoc ghi o coverage + limitation.
    retrieval_read_complete = all_evaluated and retrieval_complete_all
    data_complete = retrieval_read_complete and store.data_complete
    limitations = list(dict.fromkeys(limitations + llm_note))
    coverage = RetrievalCoverage.model_validate({
        "read_complete": retrieval_read_complete,
        "members_with_evidence": members_with_evidence,
        "members_attempted": len(evaluated),
        "source_counts": {"rag": rag_total,
                          **({"fts": fts_total} if fts_total else {}),
                          "structured_fallback": fb_total},
        "limitations": list(dict.fromkeys(retrieval_lims)),
    })
    if not data_complete and not limitations:
        limitations.append("Du lieu chua day du (xem coverage).")

    evidence_at = datetime.fromisoformat(
        str(store.snapshot_at).replace("Z", "+00:00"))
    if evidence_at.tzinfo is None:
        evidence_at = evidence_at.replace(tzinfo=timezone.utc)

    try:
        recommendation = _build_recommendation(inp, project_id, requirements, candidates, eligible_ids, evaluated,
                                               data_complete, coverage, limitations, client, settings, evidence_at)
    except ValidationError as exc:
        errors = _pydantic_diag(exc, "recommendation")
        raise F03OutputRejectedError("Recommendation sai schema (trung ung vien/rank) — reject (SPEC §5.7).",
                                     diagnostic={**_response_diag(client), "stage": "recommendation_schema",
                                                 "reason_code": errors[0]["error_type"] if errors
                                                 else "validation_error",
                                                 "field_path": errors[0]["field_path"] if errors else "recommendation",
                                                 "schema_errors": errors}) from None
    result = verify_recommendation(
        recommendation, action_id=inp.action_id, revision=1, snapshot=store.evidence_snapshot(),
        skill_profiles=[p for profiles in store.skill_profiles.values() for p in profiles],
        now=datetime.now(timezone.utc))
    if not result.passed:
        rules = sorted({e.policy_rule_id for e in result.errors if e.policy_rule_id})
        f07_errors = _f07_diag(result.errors)
        raise F03OutputRejectedError("F07 rejected recommendation: " + ", ".join(rules), diagnostic={
            **_response_diag(client), "stage": "f07_verification",
            "reason_code": ((f07_errors[0].get("reason") or f07_errors[0]["error_code"]) if f07_errors
                            else "f07_rejected"),
            "field_path": f07_errors[0].get("field") if f07_errors else None,
            "policy_rule_ids": rules, "f07_errors": f07_errors})
    if diagnostics is not None:
        diagnostics.update({
            **({"llm_calls": 0} if mock_used or not ranked_bundles else _response_diag(client)),
            "stage": "completed", "ranking_status": ranking_status,
            "members_eligible": len(eligible_ids), "members_evaluated": len(evaluated),
            "members_ranked_input": len(ranked_bundles), "members_without_basis": len(no_basis),
            "candidates": len(candidates), "retrieval_complete": retrieval_read_complete,
            "data_complete": data_complete, "ranker": "mock" if mock_used else "llm",
        })
    return recommendation


def _candidate_name(member: dict, store: F03Store, limitations: list[str]) -> str:
    """Ten hien thi ung vien: Full name Plane (first_name + last_name, map o MemberSummary.full_name) truoc;
    chi fallback display_name (username) khi Plane khong co Full name — nguon Plane thi ghi limitation ro rang.
    Chi anh huong nhan hien thi: member_id giu nguyen cho payload phan cong."""
    full_name = (member.get("full_name") or "").strip()
    if full_name:
        return full_name
    if store.source == "plane":
        limitations.append(
            f"Plane không cung cấp Full name (first_name/last_name) cho thành viên {member.get('member_id')} — "
            "đang hiển thị display_name (username) thay thế.")
    return member.get("display_name", "")


def _build_recommendation(inp, project_id, requirements, candidates, eligible_ids, evaluated, data_complete,
                          coverage, limitations, client, settings, evidence_at) -> Recommendation:
    return Recommendation.model_validate({
        "recommendation_id": f"REC-{inp.request_id}",
        "project_id": project_id,
        "work_item_ref": None,  # draft chua tao Work Item that (§5.5)
        "requirements": requirements,
        "candidates": [c.model_dump(mode="json") for c in candidates],
        "eligible_member_ids": eligible_ids,
        "evaluated_member_ids": evaluated,
        "data_complete": data_complete,
        "retrieval_coverage": coverage.model_dump(mode="json"),
        "limitations": limitations,
        "model_version": client.model_version,
        "prompt_version": getattr(client, "prompt_version", settings.prompt_version),
        "embedding_model": settings.embedding_model,
        "evidence_snapshot_at": evidence_at,
    })


# ---------------------------------------------------------------------------
# CLI demo
# ---------------------------------------------------------------------------

def _human_readable(rec: Recommendation) -> str:
    lines = [
        f"Recommendation {rec.recommendation_id} "
        f"(project {rec.project_id}, model {rec.model_version})",
        f"data_complete={rec.data_complete} | eligible="
        f"{len(rec.eligible_member_ids)} | evaluated="
        f"{len(rec.evaluated_member_ids)}",
        "Requirements:",
    ]
    for r in rec.requirements:
        lines.append(f"  - {r}")
    lines.append("Top candidates:")
    if not rec.candidates:
        lines.append("  (khong co ung vien)")
    for c in rec.candidates:
        wl = c.workload_snapshot
        lines.append(
            f"  #{c.rank} {c.display_name} ({c.member_id}) — "
            f"{c.fit_level}")
        lines.append(f"      {c.rationale}")
        if c.evidence_work_item_ids:
            lines.append(
                "      evidence: " + ", ".join(c.evidence_work_item_ids))
        if c.gaps:
            lines.append("      gaps: " + "; ".join(c.gaps))
        lines.append(
            f"      workload: mo {wl.open_count}, qua han "
            f"{wl.overdue_count}, sap han {wl.due_soon_count}")
    if rec.limitations:
        lines.append("Limitations:")
        for l in rec.limitations:
            lines.append(f"  - {l}")
    return "\n".join(lines)


def main(argv=None) -> int:
    paths = default_paths()
    if not _SHARED_CONFIG:
        print("[recommend] CANH BAO: khong import duoc shared.config — "
              "dung fallback local (chi de test ngoai repo).",
              file=sys.stderr)
    parser = argparse.ArgumentParser(
        description="F03 recommend_assignees — Hybrid F03 (WI-12).")
    parser.add_argument("--title", required=True)
    parser.add_argument("--description", default=None)
    parser.add_argument("--required-skills", default="",
                        help="Ky nang can, phan tach bang dau phay.")
    parser.add_argument("--priority",
                        choices=["none", "low", "medium", "high",
                                 "urgent"], default=None)
    parser.add_argument("--due-date", default=None,
                        help="YYYY-MM-DD.")
    parser.add_argument("--project-id", default=DEFAULT_PROJECT_ID)
    parser.add_argument("--action-id", default="ACT-DEMO-001")
    parser.add_argument("--request-id", default="REQ-DEMO-001")
    parser.add_argument("--explicit-assignee", default=None)
    parser.add_argument("--llm", choices=["auto", "mock", "claude"],
                        default="auto")
    parser.add_argument("--backend",
                        choices=["auto", "chroma", "fts"], default="auto")
    parser.add_argument("--snapshot", type=Path,
                        default=paths["snapshot"])
    parser.add_argument("--db", type=Path, default=paths["db"])
    parser.add_argument("--persist-dir", type=Path,
                        default=paths["persist_dir"])
    parser.add_argument("--json-out", type=Path, default=None,
                        help="Ghi Recommendation JSON ra file.")
    args = parser.parse_args(argv)

    from datetime import date as _date

    draft = WorkItemDraft(
        title=args.title,
        description=args.description,
        required_skills=[s.strip() for s in
                         args.required_skills.split(",") if s.strip()],
        priority=Priority(args.priority) if args.priority else None,
        due_date=_date.fromisoformat(args.due_date)
        if args.due_date else None,
    )
    inp = RecommendAssigneesInput(
        action_id=args.action_id,
        project_id=args.project_id,
        work_item_draft=draft,
        explicit_assignee=args.explicit_assignee,
        request_id=args.request_id,
    )
    rec = recommend_assignees(
        inp, snapshot_path=args.snapshot, db_path=args.db,
        persist_dir=args.persist_dir, llm_mode=args.llm,
        backend=args.backend)
    print(_human_readable(rec))
    print("\n--- JSON ---")
    print(json.dumps(rec.model_dump(mode="json"), ensure_ascii=False,
                     indent=2))
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps(rec.model_dump(mode="json"), ensure_ascii=False,
                       indent=2), encoding="utf-8")
        print(f"\n[recommend] Da ghi JSON: {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
