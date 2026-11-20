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
     bang chung va diem bat dinh. Mac dinh dung MockRanker
     (deterministic, khong key); co LLM_API_KEY thi dung Claude.
  5. Verifier (F07, deterministic, §5.7) kiem tra ket qua: rank
     lien tiep 1..N, member thuoc eligible, evidence ID ton tai +
     dung project + co quan he assignment voi member do, skill ref
     ton tai + thuoc dung member, evaluated == eligible hoac
     data_complete=false kem limitation. Loi -> loai phan sai + ghi
     limitation (khong sua ngam).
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
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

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
        Priority,
        Recommendation,
        RecommendationCandidate,
        RecommendAssigneesInput,
        RetrievalCoverage,
        WorkItemDraft,
    )
except ImportError as exc:
    raise ImportError(
        "shared.models khong tim thay — copy thu muc f03/ vao repo "
        "TaskMate AI (cung cap voi shared/) va chay tu repo root."
    ) from exc

try:
    from .llm_client import (
        LLMClient,
        LLMError,
        LLMKeyMissingError,
        ClaudeClient,
        MemberBundle,
        MemberEvidence,
        MockRanker,
        RankingRequest,
        make_ranker,
        resolve_api_key,
        tokenize,
    )
    from .rag_index import retrieve_with_fallback
    from .fts_fallback import (
        retrieve_similar_work_evidence as _fts_retrieve,
    )
except ImportError:  # chay truc tiep: python f03/recommend.py
    from llm_client import (  # type: ignore[no-redef]
        LLMClient,
        LLMError,
        LLMKeyMissingError,
        ClaudeClient,
        MemberBundle,
        MemberEvidence,
        MockRanker,
        RankingRequest,
        make_ranker,
        resolve_api_key,
        tokenize,
    )
    from rag_index import retrieve_with_fallback  # type: ignore[no-redef]
    from fts_fallback import (  # type: ignore[no-redef]
        retrieve_similar_work_evidence as _fts_retrieve,
    )

DEFAULT_PROJECT_ID = "proj-minishop-dev"
DEFAULT_TOP_K = 5
UNASSIGNED = "unassigned"

# Ngan sach F03 (dac ta §3.2).
F03_MAX_ELIGIBLE = 25
F03_TIMEOUT_S = 45.0
# 1 read cau truc + 1 read retrieval cho moi member, + 2 du phong.
F03_MAX_READS_EXTRA = 2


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
    snapshot_path: Path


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

def analyse_requirements(draft: WorkItemDraft) -> list[str]:
    """Rut requirements tu draft (dac ta §5.4 buoc 1): nhiem vu, ky
    nang cot loi, do uu tien, han. Deterministic — khong goi LLM."""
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
    return reqs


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
        if not m.get("eligible", False):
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

def _member_history(store: F03Store, member_id: str,
                    limit: int = 10) -> list[dict]:
    """Lich su Work Item cua member (khong tinh Cancelled), moi nhat
    truoc. Dung lam 'history' cho ranker + fallback cau truc."""
    items = [
        it for it in store.work_items.values()
        if member_id in (it.get("assignee_ids") or [])
        and (store.work_item_meta.get(it["work_item_id"], {})
             .get("state_group") != "cancelled")
    ]
    items.sort(key=lambda it: (it.get("updated_at") or "",
                               it["work_item_id"]), reverse=True)
    return [
        {
            "work_item_id": it["work_item_id"],
            "title": it.get("title", ""),
            "state_id": it.get("state_id", ""),
            "due_date": it.get("due_date") or "",
            "priority": it.get("priority") or "",
        }
        for it in items[:limit]
    ]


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
              query_text: str, top_k: int, backend: str) -> dict:
    """Goi retrieval WI-08 (Chroma mac dinh, FTS khi backend='fts'
    hoac khi Chroma loi — retrieve_with_fallback)."""
    if backend == "fts":
        return _fts_retrieve(project_id, member_id, query_text,
                             top_k=top_k, db_path=store.db_path)
    return retrieve_with_fallback(
        project_id, member_id, query_text, top_k=top_k,
        persist_dir=store.persist_dir, db_path=store.db_path,
        snapshot_path=store.snapshot_path)


def build_member_bundle(store: F03Store, project_id: str, member: dict,
                        query_text: str, top_k: int, backend: str
                        ) -> tuple[MemberBundle, dict, list[str]]:
    """Doc 1 member: skill profile + history + workload (1 read cau
    truc) + retrieval (1 read). Tra (bundle, counts, limitations)."""
    mid = member["member_id"]
    profiles = store.skill_profiles.get(mid, [])
    history = _member_history(store, mid)
    wl = store.workload_by_member.get(mid, {})
    extra = store.workload_extra.get(mid, {})
    limitations: list[str] = []

    result = _retrieve(store, project_id, mid, query_text, top_k,
                       backend)
    evidence: list[MemberEvidence] = []
    for e in result.get("evidence", []):
        evidence.append(MemberEvidence(
            work_item_id=e["work_item_id"],
            title=e.get("title", ""),
            excerpt=e.get("excerpt", ""),
            source="rag",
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

    skill_profiles = []
    for p in profiles:
        skill_profiles.append({
            "skill_id": p["skill_id"],
            "skill": p["skill"],
            "level": p["level"],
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
        },
        remaining_hours=float(extra.get("remaining_hours", 0) or 0),
        completed_count=int(extra.get("completed_count", 0) or 0),
        evidence=evidence,
        retrieval_backend=result.get("backend", backend),
        structured_fallback_used=structured_used,
    )
    counts = {
        "rag": len(evidence) if not structured_used else 0,
        "structured_fallback": len(evidence) if structured_used else 0,
    }
    return bundle, counts, limitations


# ---------------------------------------------------------------------------
# Buoc 5 (F07) — verifier deterministic
# ---------------------------------------------------------------------------

def verify_ranked(store: F03Store, project_id: str,
                  ranked: list, eligible_ids: list[str]
                  ) -> tuple[list, list[str]]:
    """Kiem tra ket qua ranker theo dac ta §5.7 (F07, code):
    - member_id thuoc eligible;
    - moi evidence_work_item_id ton tai, dung project, co quan he
      assignment voi member do, khong trung lap;
    - moi skill_evidence_ref ton tai va thuoc dung member;
    - fit_level dung enum.
    Phan sai bi LOAI + ghi limitation (khong sua ngam, khong fail
    ca Recommendation vi 1 ung vien loi).
    """
    limitations: list[str] = []
    valid: list = []
    seen_members: set[str] = set()
    for cand in ranked:
        mid = getattr(cand, "member_id", None)
        if mid not in eligible_ids:
            limitations.append(
                f"Loai ung vien {mid}: khong thuoc eligible pool.")
            continue
        if mid in seen_members:
            limitations.append(f"Loai ung vien {mid}: trung lap.")
            continue
        seen_members.add(mid)

        fit = str(getattr(cand, "fit_level", "")).upper()
        if fit not in ("HIGH", "MEDIUM", "LOW", "INSUFFICIENT_DATA"):
            limitations.append(
                f"Ung vien {mid}: fit_level '{fit}' khong hop le — "
                "doi thanh LOW.")
            fit = "LOW"

        # Evidence: ton tai + dung project + giao cho dung member.
        good_evidence: list[str] = []
        for wid in dict.fromkeys(getattr(
                cand, "evidence_work_item_ids", []) or []):
            it = store.work_items.get(wid)
            if it is None:
                limitations.append(
                    f"Ung vien {mid}: evidence {wid} khong co trong "
                    "snapshot — da loai (khong tu tao evidence ID).")
                continue
            if it.get("project_id") != project_id:
                limitations.append(
                    f"Ung vien {mid}: evidence {wid} sai project — "
                    "da loai.")
                continue
            if mid not in (it.get("assignee_ids") or []):
                limitations.append(
                    f"Ung vien {mid}: evidence {wid} khong giao cho "
                    "member nay — da loai (§5.7).")
                continue
            good_evidence.append(wid)

        # Skill refs: ton tai + thuoc dung member.
        member_skill_ids = {p["skill_id"] for p in
                            store.skill_profiles.get(mid, [])}
        good_skills: list[str] = []
        for sid in dict.fromkeys(getattr(
                cand, "skill_evidence_refs", []) or []):
            if sid not in member_skill_ids:
                limitations.append(
                    f"Ung vien {mid}: skill ref {sid} khong thuoc "
                    "member nay — da loai.")
                continue
            good_skills.append(sid)

        cand.fit_level = fit
        cand.evidence_work_item_ids = good_evidence
        cand.skill_evidence_refs = good_skills
        if not (cand.rationale or "").strip():
            cand.rationale = "Chưa có lý do chi tiết."
        valid.append(cand)
    return valid, limitations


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
) -> Recommendation:
    """Tool tong hop F03 (dac ta §5.4). Chi de xuat — khong ghi Plane.

    - llm_mode='auto' (mac dinh): co LLM_API_KEY -> Claude, khong co
      -> MockRanker. 'mock' luon dung mock; 'claude' bat buoc Claude
      (thieu key -> LLMKeyMissingError ro rang).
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

    requirements = analyse_requirements(draft)
    eligible, limitations = eligible_members(
        store, project_id, inp.explicit_assignee)
    eligible_ids = [m["member_id"] for m in eligible]

    # --- Chon ranker (khong block khi thieu key) ---
    client: LLMClient
    mock_used = False
    if llm_client is not None:
        client = llm_client
        mock_used = isinstance(client, MockRanker)
    elif llm_mode == "mock":
        client = MockRanker()
        mock_used = True
    elif llm_mode == "claude":
        key = resolve_api_key()
        if not key:
            raise LLMKeyMissingError(
                "llm_mode='claude' nhung thieu LLM_API_KEY.")
        client = ClaudeClient(api_key=key, model=settings.llm_model,
                              prompt_version=settings.prompt_version)
    else:  # auto
        client = make_ranker()
        mock_used = isinstance(client, MockRanker)
    if mock_used:
        limitations.append(
            "Xep hang bang MockRanker deterministic (chua co "
            "LLM_API_KEY; Ngoc lam viec voi Muse, khong dung Claude "
            "app) — thu hang theo quy tac khop ky nang + bang chung "
            "+ tai viec, khong phai danh gia ngu nghia cua LLM. "
            "Bo LLM_API_KEY vao .env de bat duong Claude that.")
    limitations.append(
        "Du lieu seed_demo (MiniShop, chua phai Plane that) — "
        "doi WI-07 Gate PASS moi co ID Plane that.")

    # --- Buoc 3: doc tung member trong ngan sach ---
    query_text = " ".join([
        draft.title or "",
        draft.description or "",
        " ".join(draft.required_skills or []),
    ]).strip()
    bundles: list[MemberBundle] = []
    evaluated: list[str] = []
    reads_used = 0
    max_reads = budget.max_reads(len(eligible_ids))
    rag_total = 0
    fb_total = 0
    members_with_evidence = 0
    budget_hit = False
    timeout_hit = False

    members_to_eval = eligible
    if len(eligible_ids) > budget.max_eligible:
        limitations.append(
            f"Eligible members ({len(eligible_ids)}) vuot gioi han "
            f"F03 ({budget.max_eligible}) — chi danh gia "
            f"{budget.max_eligible} nguoi dau tien (theo member_id); "
            "data_complete=false.")
        members_to_eval = eligible[:budget.max_eligible]
        budget_hit = True

    for member in members_to_eval:
        # Dung ">=" (khong phai ">"): voi timeout_s=0 thi elapsed >= 0 luon
        # dung, nen dung ngay ca khi dong ho tho (vd. Windows, buoc ~15ms)
        # tra ve cung mot gia tri cho nhieu lan doc lien tiep. Dung ">"
        # se danh gia lan 1-3 member truoc khi dong ho kip nhay — test
        # test_timeout_limitation fail tren laptop Ngoc (Windows) du pass
        # tren Linux (dong ho phan giai cao). Sua 2026-11-20.
        if time.monotonic() - started >= budget.timeout_s:
            limitations.append(
                f"Het timeout F03 ({budget.timeout_s:g}s) khi dang "
                "danh gia — dung lai, data_complete=false.")
            timeout_hit = True
            break
        if reads_used + 2 > max_reads:
            limitations.append(
                f"Het ngan sach doc F03 ({reads_used}/{max_reads}) — "
                "dung lai, data_complete=false.")
            budget_hit = True
            break
        bundle, counts, bundle_lim = build_member_bundle(
            store, project_id, member, query_text, top_k, backend)
        reads_used += 2  # 1 read cau truc + 1 read retrieval
        bundles.append(bundle)
        evaluated.append(member["member_id"])
        rag_total += counts["rag"]
        fb_total += counts["structured_fallback"]
        if bundle.evidence:
            members_with_evidence += 1
        limitations.extend(bundle_lim)

    # --- Buoc 4: ranker so sanh ---
    ranked: list = []
    if bundles:
        ranking_req = RankingRequest(
            requirements=requirements,
            draft_title=draft.title,
            draft_description=draft.description,
            required_skills=list(draft.required_skills or []),
            priority=draft.priority.value if draft.priority else None,
            due_date=draft.due_date.isoformat() if draft.due_date
            else None,
            members=bundles,
        )
        try:
            ranked = client.rank(ranking_req, max_candidates=3)
        except LLMError as exc:
            # LLM loi -> roi ve mock (khong fail ca recommendation).
            limitations.append(
                f"LLM loi ({type(exc).__name__}: {exc}) — da dung "
                "MockRanker thay the.")
            client = MockRanker()
            mock_used = True
            ranked = client.rank(ranking_req, max_candidates=3)
        except Exception as exc:  # noqa: BLE001 — ranker khong duoc lam hong F03
            limitations.append(
                f"Ranker loi ({type(exc).__name__}: {exc}) — da dung "
                "MockRanker thay the.")
            client = MockRanker()
            mock_used = True
            ranked = client.rank(ranking_req, max_candidates=3)

    # --- Buoc 5: F07 verify ---
    valid, verify_lim = verify_ranked(store, project_id, ranked,
                                      eligible_ids)
    limitations.extend(verify_lim)

    candidates: list[RecommendationCandidate] = []
    for idx, cand in enumerate(valid[:3]):
        wl = store.workload_by_member.get(cand.member_id, {})
        as_of_raw = wl.get("as_of") or store.snapshot_at
        as_of = datetime.fromisoformat(
            str(as_of_raw).replace("Z", "+00:00"))
        if as_of.tzinfo is None:
            as_of = as_of.replace(tzinfo=timezone.utc)
        member = store.members[cand.member_id]
        candidates.append(RecommendationCandidate.model_validate({
            "member_id": cand.member_id,
            "display_name": member.get("display_name", ""),
            "rank": idx + 1,
            "fit_level": cand.fit_level,
            "rationale": cand.rationale,
            "skill_evidence_refs": cand.skill_evidence_refs,
            "evidence_work_item_ids": cand.evidence_work_item_ids,
            "related_experience": cand.related_experience,
            "gaps": cand.gaps,
            "limitations": cand.limitations,
            "workload_snapshot": {
                "open_count": int(wl.get("open_count", 0) or 0),
                "overdue_count": int(wl.get("overdue_count", 0) or 0),
                "due_soon_count": int(wl.get("due_soon_count", 0) or 0),
                "as_of": as_of,
            },
        }))

    # --- Coverage + Recommendation ---
    data_complete = (
        not budget_hit and not timeout_hit
        and set(evaluated) == set(eligible_ids)
        and bool(evaluated)
    )
    coverage = RetrievalCoverage.model_validate({
        "read_complete": data_complete,
        "members_with_evidence": members_with_evidence,
        "members_attempted": len(evaluated),
        "source_counts": {"rag": rag_total,
                          "structured_fallback": fb_total},
        "limitations": [l for l in limitations
                        if "RAG" in l or "fallback" in l.lower()
                        or "Chroma" in l],
    })
    if not data_complete and not limitations:
        limitations.append("Du lieu chua day du (xem coverage).")

    evidence_at = datetime.fromisoformat(
        str(store.snapshot_at).replace("Z", "+00:00"))
    if evidence_at.tzinfo is None:
        evidence_at = evidence_at.replace(tzinfo=timezone.utc)

    recommendation = Recommendation.model_validate({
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
        "prompt_version": settings.prompt_version,
        "embedding_model": settings.embedding_model,
        "evidence_snapshot_at": evidence_at,
    })
    return recommendation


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
