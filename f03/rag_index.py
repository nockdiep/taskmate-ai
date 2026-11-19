# -*- coding: utf-8 -*-
"""
WI-08 — rag_index.py
====================
Chroma evidence index cho F03 (RAG) — dac ta v7.2 §5.8, hop dong
v1.4 §8, Schema D0 v1.2.

    "Chroma local persistent collection ... Index moi Work Item bang ID
     on dinh + project_id + assignee_ids + title + description + labels
     + status + updated_at; embedding tren title/description da loc bi
     mat; metadata tro ve Plane. ... Query luon filter project_id va
     member_id; ket qua chi la evidence, khong quyet dinh pool ung vien."

Quy uoc:
  - Collection: "taskmate_work_item_evidence" (persistent, local).
  - 1 document / 1 Work Item: document = "title\\n description"
    (embedding tren title/description). ID on dinh = work_item_id
    (TM-001..TM-040). Metadata: project_id, member_id (nguoi phu
    trach; "unassigned" neu chua giao), status, state_group, priority,
    label, work_type, cycle_id, due_date, updated_at, sequence_label.
  - Embedding: intfloat/multilingual-e5-small (D01, lay tu
    Settings.embedding_model), chay bang sentence-transformers, co
    prefix chuan cua E5 — document: "passage: ...", query: "query: ..."
    — va chuan hoa L2 de dung cosine similarity. Khong dung embedding
    function mac dinh cua Chroma (all-MiniLM) vi schema chi dinh
    e5-small.
  - retrieve_similar_work_evidence(project_id, member_id, query,
    top_k=5) — dung chu ky hop dong §8: tra evidence IDs + excerpts
    + index_snapshot_at + completeness + retrieval_coverage
    (shared.models.RetrievalCoverage); LUON filter project_id va
    member_id. Mac dinh loai Cancelled (include_cancelled=False);
    TM-040 (Cancelled) khong phai bang chung cho viec moi.
  - Neu Chroma loi/khong co model: dung retrieve_with_fallback()
    de roi ve fts_fallback.py (SQLite FTS) va ghi ro limitation
    (ADR-001). RAG thieu khong loai ung vien (dac ta §5.6).

Cau hinh: lay embedding_model / chroma_persist_dir / sqlite_db_path /
schema_version / prompt_version tu shared.config (load_dotenv() roi
load_settings()). KHONG doc PLANE_WRITE_TOKEN.

Chay (tu repo root):
    python -m f03.rag_index build [--snapshot PATH] [--persist-dir DIR]
                                  [--embedding-model NAME] [--rebuild]
    python -m f03.rag_index query --query "..." [--project-id ID]
                                  [--member-id ID] [--top-k 5]
                                  [--backend chroma|fts|auto]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# De chay duoc ca dang `python f03/rag_index.py` (repo root chua chac
# co tren sys.path): them thu muc cha cua thu muc f03/ vao sys.path
# truoc khi import shared.*. Khi chay bang `python -m f03.rag_index`
# thi dong nay vo hai.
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
# ---------------------------------------------------------------------------
try:
    from shared.models import SCHEMA_VERSION, RetrievalCoverage
except ImportError as exc:
    raise ImportError(
        "shared.models khong tim thay — copy thu muc f03/ vao repo "
        "TaskMate AI (cung cap voi shared/) va chay tu repo root."
    ) from exc

try:
    from .fts_fallback import (
        retrieve_similar_work_evidence as _fts_retrieve,
    )
except ImportError:  # chay truc tiep: python f03/rag_index.py
    from fts_fallback import (  # type: ignore[no-redef]
        retrieve_similar_work_evidence as _fts_retrieve,
    )

COLLECTION_NAME = "taskmate_work_item_evidence"
DEFAULT_PROJECT_ID = "proj-minishop-dev"
DEFAULT_TOP_K = 5
UNASSIGNED = "unassigned"

# Tat telemetry cua Chroma (khong goi mang ra ngoai).
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

_MODEL = None


def default_paths():
    settings = get_settings()
    db = Path(settings.sqlite_db_path)
    return {
        "snapshot": db.parent / "work_items_snapshot_v1.json",
        "persist_dir": Path(settings.chroma_persist_dir),
        "db": db,
        "embedding_model": settings.embedding_model,
    }


# ---------------------------------------------------------------------------
# Embedding (E5 — co prefix query:/passage:)
# ---------------------------------------------------------------------------

def get_embedding_model(model_name: str | None = None):
    """Load lazy + cache trong tien trinh. Lan dau tai model e5-small
    (~118 MB) ve HF cache — can mang 1 lan, cac lan sau dung offline.
    model_name mac dinh lay tu Settings.embedding_model."""
    global _MODEL
    name = model_name or get_settings().embedding_model
    if _MODEL is None:
        from sentence_transformers import SentenceTransformer

        _MODEL = SentenceTransformer(name)
    return _MODEL


def embed_texts(model, texts, is_query: bool):
    prefix = "query: " if is_query else "passage: "
    vectors = model.encode(
        [prefix + (t or "") for t in texts],
        normalize_embeddings=True,
        show_progress_bar=False,
    )
    return [v.tolist() for v in vectors]


def document_text(item: dict) -> str:
    title = (item.get("title") or "").strip()
    desc = (item.get("description") or "").strip()
    return f"{title}\n{desc}" if desc else title


# ---------------------------------------------------------------------------
# Build index
# ---------------------------------------------------------------------------

def get_client(persist_dir: Path):
    import chromadb
    from chromadb.config import Settings

    return chromadb.PersistentClient(
        path=str(persist_dir),
        settings=Settings(anonymized_telemetry=False),
    )


def build_index(snapshot_path: Path, persist_dir: Path,
                embedding_model: str | None = None,
                rebuild: bool = False) -> dict:
    settings = get_settings()
    embedding_model = embedding_model or settings.embedding_model
    snapshot = json.loads(Path(snapshot_path).read_text(encoding="utf-8"))
    items = snapshot["work_items"]
    meta_map = snapshot.get("work_item_meta", {})
    model = get_embedding_model(embedding_model)

    persist_dir = Path(persist_dir)
    persist_dir.mkdir(parents=True, exist_ok=True)
    client = get_client(persist_dir)
    if rebuild:
        try:
            client.delete_collection(COLLECTION_NAME)
        except Exception:
            pass
    collection = client.get_or_create_collection(
        COLLECTION_NAME,
        metadata={
            "schema_version": SCHEMA_VERSION,
            "embedding_model": embedding_model,
            "prompt_version": settings.prompt_version,
            "description": "TaskMate AI F03 work-item evidence index "
                           "(seed_demo)",
        },
    )

    ids = [it["work_item_id"] for it in items]
    docs = [document_text(it) for it in items]
    embeddings = embed_texts(model, docs, is_query=False)
    metadatas = []
    for it in items:
        assignees = it.get("assignee_ids") or []
        mm = meta_map.get(it["work_item_id"], {})
        metadatas.append(
            {
                "project_id": it["project_id"],
                "member_id": assignees[0] if assignees else UNASSIGNED,
                "status": it.get("state_id") or "",
                "state_group": mm.get("state_group") or "",
                "priority": it.get("priority") or "",
                "label": (it.get("label_ids") or [""])[0],
                "work_type": mm.get("work_type") or "",
                "cycle_id": it.get("cycle_id") or "",
                "due_date": it.get("due_date") or "",
                "updated_at": it.get("updated_at") or "",
                "sequence_label": mm.get("sequence_label") or "",
            }
        )
    collection.upsert(ids=ids, documents=docs, embeddings=embeddings,
                      metadatas=metadatas)
    collection.modify(metadata={
        "schema_version": SCHEMA_VERSION,
        "embedding_model": embedding_model,
        "prompt_version": settings.prompt_version,
        "index_version": snapshot.get("snapshot_version", ""),
        "snapshot_at": snapshot.get("source", {}).get("seeded_at", ""),
        "snapshot_version": snapshot.get("snapshot_version", ""),
        "indexed_count": len(ids),
        "source": "seed_demo",
    })
    return {
        "collection": COLLECTION_NAME,
        "persist_dir": str(persist_dir),
        "embedding_model": embedding_model,
        "indexed_count": len(ids),
        "collection_count": collection.count(),
        "index_version": snapshot.get("snapshot_version", ""),
        "snapshot_at": snapshot.get("source", {}).get("seeded_at", ""),
    }


# ---------------------------------------------------------------------------
# Retrieval
# ---------------------------------------------------------------------------

def _where(project_id: str, member_id: str, include_cancelled: bool):
    clauses = [
        {"project_id": {"$eq": project_id}},
        {"member_id": {"$eq": member_id}},
    ]
    if not include_cancelled:
        # state_group la nhom chuan hoa (cancelled) — on dinh hon
        # state_id goc (Cancelled).
        clauses.append({"state_group": {"$ne": "cancelled"}})
    return {"$and": clauses}


def _is_cancelled(item: dict, meta_map: dict) -> bool:
    mm = meta_map.get(item["work_item_id"], {})
    if mm.get("state_group"):
        return mm["state_group"] == "cancelled"
    return item.get("state_id") == "Cancelled"


def retrieve_similar_work_evidence(
    project_id: str,
    member_id: str,
    query: str,
    top_k: int = DEFAULT_TOP_K,
    persist_dir: Path | None = None,
    embedding_model: str | None = None,
    snapshot_path: Path | None = None,
    include_cancelled: bool = False,
) -> dict:
    """Hop dong §8: tra evidence IDs + excerpts + index_snapshot_at +
    completeness + retrieval_coverage. Chi dung lam evidence — khong
    loai ung vien."""
    paths = default_paths()
    persist_dir = Path(persist_dir) if persist_dir else paths["persist_dir"]
    embedding_model = embedding_model or paths["embedding_model"]
    model = get_embedding_model(embedding_model)
    client = get_client(persist_dir)
    collection = client.get_collection(COLLECTION_NAME)
    meta = collection.metadata or {}

    q_emb = embed_texts(model, [query], is_query=True)
    res = collection.query(
        query_embeddings=q_emb,
        n_results=top_k,
        where=_where(project_id, member_id, include_cancelled),
        include=["documents", "metadatas", "distances"],
    )
    ids = (res.get("ids") or [[]])[0]
    docs = (res.get("documents") or [[]])[0]
    metas = (res.get("metadatas") or [[]])[0]
    dists = (res.get("distances") or [[]])[0]

    evidence = []
    for wid, doc, md, dist in zip(ids, docs, metas, dists):
        title, _, desc = (doc or "").partition("\n")
        evidence.append(
            {
                "work_item_id": wid,
                "title": title,
                "excerpt": (desc or title)[:200],
                "distance": dist,
                "status": (md or {}).get("status", ""),
            }
        )

    completeness = {"complete": True, "reason": "no snapshot to compare"}
    if snapshot_path is not None:
        snapshot = json.loads(Path(snapshot_path).read_text(
            encoding="utf-8"))
        meta_map = snapshot.get("work_item_meta", {})
        expected = {
            it["work_item_id"] for it in snapshot["work_items"]
            if project_id == it["project_id"]
            and ((member_id == UNASSIGNED and not it["assignee_ids"])
                 or member_id in it["assignee_ids"])
            and (include_cancelled or not _is_cancelled(it, meta_map))
        }
        all_res = collection.get(
            where=_where(project_id, member_id, include_cancelled),
            include=["metadatas"],
        )
        have = set(all_res.get("ids") or [])
        missing = sorted(expected - have)
        completeness = {
            "complete": not missing,
            "indexed_member_items": len(have),
            "snapshot_member_items": len(expected),
            "missing_work_item_ids": missing,
            "reason": ("all member items indexed"
                       if not missing else f"missing: {missing}"),
        }

    limitations = []
    if not evidence:
        limitations.append(
            "RAG khong tra ket qua cho member nay — dung fallback cau "
            "truc (label/tu khoa) theo dac ta §5.4 buoc 3; khong loai "
            "ung vien vi thieu evidence.")
    coverage = RetrievalCoverage.model_validate(
        {
            "read_complete": True,
            "members_with_evidence": 1 if evidence else 0,
            "members_attempted": 1,
            "source_counts": {"rag": len(evidence)},
            "limitations": limitations,
        }
    ).model_dump(mode="json")
    return {
        "backend": "chroma",
        "evidence_work_item_ids": [e["work_item_id"] for e in evidence],
        "evidence": evidence,
        "index_snapshot_at": meta.get("snapshot_at"),
        "index_version": meta.get("index_version"),
        "embedding_model": meta.get("embedding_model", embedding_model),
        "completeness": completeness,
        "retrieval_coverage": coverage,
        "counts": {
            "members_attempted": 1,
            "members_with_evidence": 1 if evidence else 0,
            "source_counts": {"rag": len(evidence)},
        },
        "limitations": limitations,
    }


def retrieve_with_fallback(
    project_id: str,
    member_id: str,
    query: str,
    top_k: int = DEFAULT_TOP_K,
    persist_dir: Path | None = None,
    db_path: Path | None = None,
    embedding_model: str | None = None,
    snapshot_path: Path | None = None,
    include_cancelled: bool = False,
) -> dict:
    """Thu Chroma truoc; loi -> SQLite FTS (ADR-001). Luon tra ve cung
    dang ket qua de buoc xep hang phia sau khong phai doi code."""
    try:
        return retrieve_similar_work_evidence(
            project_id, member_id, query, top_k=top_k,
            persist_dir=persist_dir, embedding_model=embedding_model,
            snapshot_path=snapshot_path, include_cancelled=include_cancelled)
    except Exception as exc:  # noqa: BLE001 — fallback co chu dich
        paths = default_paths()
        result = _fts_retrieve(
            project_id, member_id, query, top_k=top_k,
            db_path=Path(db_path) if db_path else paths["db"],
            include_cancelled=include_cancelled)
        result["limitations"] = (
            [f"Chroma khong kha dung ({type(exc).__name__}: {exc}); "
             "da dung SQLite FTS fallback (ADR-001)."]
            + result.get("limitations", [])
        )
        return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    paths = default_paths()
    if not _SHARED_CONFIG:
        print("[rag_index] CANH BAO: khong import duoc shared.config — "
              "dung fallback local (chi de test ngoai repo).", file=sys.stderr)
    parser = argparse.ArgumentParser(description="F03 Chroma RAG index.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build", help="Build/rebuild Chroma index.")
    p_build.add_argument("--snapshot", type=Path, default=paths["snapshot"])
    p_build.add_argument("--persist-dir", type=Path,
                         default=paths["persist_dir"])
    p_build.add_argument("--embedding-model", default=None)
    p_build.add_argument("--rebuild", action="store_true")

    p_query = sub.add_parser("query", help="Retrieve similar work evidence.")
    p_query.add_argument("--query", required=True)
    p_query.add_argument("--project-id", default=DEFAULT_PROJECT_ID)
    p_query.add_argument("--member-id", required=True)
    p_query.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    p_query.add_argument("--persist-dir", type=Path,
                         default=paths["persist_dir"])
    p_query.add_argument("--db", type=Path, default=paths["db"])
    p_query.add_argument("--snapshot", type=Path, default=paths["snapshot"])
    p_query.add_argument("--embedding-model", default=None)
    p_query.add_argument("--backend", choices=["chroma", "fts", "auto"],
                         default="auto")
    p_query.add_argument("--include-cancelled", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "build":
        stats = build_index(args.snapshot, args.persist_dir,
                            args.embedding_model, rebuild=args.rebuild)
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0

    if args.backend == "fts":
        result = _fts_retrieve(args.project_id, args.member_id, args.query,
                               top_k=args.top_k, db_path=args.db,
                               include_cancelled=args.include_cancelled)
    elif args.backend == "chroma":
        result = retrieve_similar_work_evidence(
            args.project_id, args.member_id, args.query, top_k=args.top_k,
            persist_dir=args.persist_dir, embedding_model=args.embedding_model,
            snapshot_path=args.snapshot,
            include_cancelled=args.include_cancelled)
    else:
        result = retrieve_with_fallback(
            args.project_id, args.member_id, args.query, top_k=args.top_k,
            persist_dir=args.persist_dir, db_path=args.db,
            embedding_model=args.embedding_model, snapshot_path=args.snapshot,
            include_cancelled=args.include_cancelled)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
