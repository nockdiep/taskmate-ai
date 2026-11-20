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
    (embedding tren title/description). ID Chroma on dinh =
    "<project_id>::<work_item_id>" (tranh ghi de giua project); ID goc
    o metadata work_item_id. Build = mirror snapshot TRONG PHAM VI
    PROJECT cua snapshot: upsert + xoa document khong con trong snapshot
    (D26); project khac khong bi dong toi. Metadata: work_item_id,
    project_id, source_hash (D11), co m::<member_id>=True cho MOI
    assignee (D17 — "unassigned" neu chua giao), member_id (chuoi hien
    thi), status, state_group, priority,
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
        item_source_hash,
        member_keys,
        member_matches,
        retrieve_similar_work_evidence as _fts_retrieve,
        validate_query_args,
    )
    from .canonical import (
        chroma_doc_id,
        parse_chroma_doc_id,
        work_item_source_hash,
    )
except ImportError:  # chay truc tiep: python f03/rag_index.py
    from fts_fallback import (  # type: ignore[no-redef]
        item_source_hash,
        member_keys,
        member_matches,
        retrieve_similar_work_evidence as _fts_retrieve,
        validate_query_args,
    )
    from canonical import (  # type: ignore[no-redef]
        chroma_doc_id,
        parse_chroma_doc_id,
        work_item_source_hash,
    )

COLLECTION_NAME = "taskmate_work_item_evidence"
DEFAULT_PROJECT_ID = "proj-minishop-dev"
DEFAULT_TOP_K = 5
UNASSIGNED = "unassigned"

# Tat telemetry cua Chroma (khong goi mang ra ngoai).
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

# Cache model theo TEN — tranh tra model A khi caller yeu cau model B.
_MODELS: dict = {}


# chroma_doc_id / parse_chroma_doc_id: xem f03/canonical.py (B1 — ma
# hoa JSON khong nhap nhang, khoi phuc duoc).


MEMBER_KEY_PREFIX = "m::"


def member_flag(member_id: str) -> str:
    """Key metadata co gia tri True cho MOI assignee (D17: giu nhieu
    assignee khi READ). Chroma metadata khong chua list nen dung co."""
    return f"{MEMBER_KEY_PREFIX}{member_id}"


class IndexMismatchError(RuntimeError):
    """Index Chroma khong khop voi cau hinh truy van (vd embedding model
    thieu/rong/sai) — khong duoc truy van; fallback FTS theo ADR-001."""


class IndexCollisionError(RuntimeError):
    """ID Chroma dich da thuoc document cua Work Item/project KHAC (vd
    document legacy). Build dung truoc khi ghi; khong xoa/ghi de, khong
    tu reset collection. Xu ly thu cong hoac --reset-collection."""


def _assert_no_id_collision(collection, ids: list, items: list) -> None:
    """Moi ID dich da ton tai phai thuoc DUNG (project_id, work_item_id)
    cua item se ghi. Metadata thieu/khac -> IndexCollisionError cho ca
    batch (bao tat ca collision, chua ghi gi)."""
    if not ids:
        return
    target = {i: (it["project_id"], it["work_item_id"])
              for i, it in zip(ids, items)}
    existing = collection.get(ids=ids, include=["metadatas"])
    collisions = []
    for doc_id, md in zip(existing.get("ids") or [],
                          existing.get("metadatas") or []):
        md = md or {}
        owner = (md.get("project_id"), md.get("work_item_id"))
        if owner != target[doc_id]:
            collisions.append(
                f"{doc_id}: dang thuoc project_id={owner[0]!r}, "
                f"work_item_id={owner[1]!r}; muon ghi "
                f"project_id={target[doc_id][0]!r}, "
                f"work_item_id={target[doc_id][1]!r}")
    if collisions:
        raise IndexCollisionError(
            "Chroma ID collision — da dung build, KHONG ghi/xoa document "
            "nao: " + "; ".join(sorted(collisions)))


class SnapshotIntegrityError(RuntimeError):
    """Snapshot authoritative khong doc/xac minh duoc hoac khong bao phu
    project duoc hoi. Fail-closed: KHONG fallback, vi khong co nguon
    chuan de xac minh evidence."""


def load_snapshot(snapshot_path, project_id: str | None = None) -> dict:
    """Doc + kiem tra cau truc snapshot. Loi -> SnapshotIntegrityError.
    project_id: neu co, snapshot phai bao phu project do."""
    path = Path(snapshot_path)
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SnapshotIntegrityError(
            f"khong doc duoc snapshot {path}: {type(exc).__name__}") from exc
    items = snapshot.get("work_items") if isinstance(snapshot, dict) else None
    if not isinstance(items, list):
        raise SnapshotIntegrityError(f"snapshot {path} thieu work_items[]")
    seen = set()
    for it in items:
        if not isinstance(it, dict) or not all(
                isinstance(it.get(k), str) and it[k].strip()
                for k in ("project_id", "work_item_id", "title")):
            raise SnapshotIntegrityError(
                f"snapshot item thieu project_id/work_item_id/title: "
                f"{str(it)[:120]}")
        if not isinstance(it.get("assignee_ids", []), list):
            raise SnapshotIntegrityError(
                f"assignee_ids khong phai list: {it['work_item_id']}")
        key = (it["project_id"], it["work_item_id"])
        if key in seen:
            raise SnapshotIntegrityError(
                f"snapshot trung work_item_id trong project: {key}")
        seen.add(key)
    if project_id is not None and project_id not in snapshot_projects(snapshot):
        raise SnapshotIntegrityError(
            f"snapshot {path.name} khong bao phu project '{project_id}' "
            f"(co: {sorted(snapshot_projects(snapshot))})")
    return snapshot


def snapshot_projects(snapshot: dict) -> set[str]:
    """Project ma snapshot la nguon chuan: project cua cac item +
    snapshot.project.project_id (de snapshot rong van xac dinh scope)."""
    projects = {it["project_id"] for it in snapshot.get("work_items", [])}
    declared = (snapshot.get("project") or {}).get("project_id")
    if isinstance(declared, str) and declared.strip():
        projects.add(declared)
    return projects


def snapshot_expected(snapshot: dict, project_id: str, member_id: str,
                      include_cancelled: bool) -> dict:
    """{work_item_id: source_hash} ma member PHAI thay theo snapshot."""
    return {
        it["work_item_id"]: item_source_hash(it)
        for it in snapshot["work_items"]
        if it["project_id"] == project_id
        and member_matches(it.get("assignee_ids"), member_id)
        and (include_cancelled
             or not _is_cancelled(it, _item_meta(snapshot, it)))
    }


def _item_meta(snapshot: dict, item: dict) -> dict:
    """work_item_meta cua snapshot chi khoa theo work_item_id (khong co
    project) -> chi tin khi snapshot co DUNG 1 project; snapshot nhieu
    project co the trung ID nen bo qua meta (suy tu state_id)."""
    if len(snapshot_projects(snapshot)) != 1:
        return {}
    return (snapshot.get("work_item_meta") or {}).get(
        item["work_item_id"], {}) or {}


def _index_model_or_raise(meta: dict, expected_model: str | None = None):
    """A3: metadata embedding_model thieu/rong/khong phai chuoi -> index
    chua xac minh, khong duoc truy van/ghi tiep."""
    model = (meta or {}).get("embedding_model")
    if not isinstance(model, str) or not model.strip():
        raise IndexMismatchError(
            f"index thieu metadata embedding_model hop le ({model!r}) — "
            "khong xac minh duoc tuong thich; build lai voi "
            "--reset-collection.")
    if expected_model is not None and model != expected_model:
        raise IndexMismatchError(
            f"index build bang embedding model '{model}' nhung yeu cau "
            f"'{expected_model}' — build lai voi --reset-collection.")
    return model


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
    name = model_name or get_settings().embedding_model
    if name not in _MODELS:
        from sentence_transformers import SentenceTransformer

        _MODELS[name] = SentenceTransformer(name)
    return _MODELS[name]


def embed_texts(model, texts, is_query: bool):
    prefix = "query: " if is_query else "passage: "
    vectors = model.encode(
        [prefix + (t or "") for t in texts],
        normalize_embeddings=True,
        show_progress_bar=False,
    )
    return [v.tolist() for v in vectors]


def document_text(item: dict) -> str:
    """Van ban dua vao embedding (KHONG dung de hash/khoi phuc truong —
    ranh gioi truong nam o metadata title/description, xem B2)."""
    title = (item.get("title") or "").strip()
    desc = (item.get("description") or "").strip()
    return f"{title}\n{desc}" if desc else title


def _doc_integrity_hash(doc_id, doc, md: dict):
    """Hash noi dung da kiem neu document Chroma NHAT QUAN, nguoc lai None:
    - ID dung dinh dang canonical va khop (project_id, work_item_id);
    - title/description co trong metadata, hash tinh lai == source_hash;
    - document text == document_text(title, description).
    ID legacy ('p::w' / 'w') hoac document bi sua le -> None."""
    title, desc = md.get("title"), md.get("description")
    if not isinstance(title, str) or not isinstance(desc, str):
        return None
    if parse_chroma_doc_id(doc_id) != (md.get("project_id"),
                                       md.get("work_item_id")):
        return None
    h = work_item_source_hash(title, desc)
    if h != md.get("source_hash"):
        return None
    if doc != document_text({"title": title, "description": desc}):
        return None
    return h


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


def _project_meta_key(name: str, project_id: str) -> str:
    return f"{name}::{project_id}"


def build_index(snapshot_path: Path, persist_dir: Path,
                embedding_model: str | None = None,
                rebuild: bool = False,
                reset_collection: bool = False) -> dict:
    """Sync index theo PHAM VI PROJECT cua snapshot (A1, D26).

    - Scope = cac project co trong snapshot (item + snapshot.project).
      Chi upsert/delete document thuoc scope; project khac giu nguyen.
    - rebuild=True: xoa toan bo document CUA SCOPE roi index lai.
    - reset_collection=True: xoa CA collection (moi project) — chi khi
      duoc yeu cau ro rang (vd doi embedding model).
    - Collection da co du lieu ma metadata model thieu/rong/khac model
      yeu cau -> IndexMismatchError (khong tu xoa du lieu project khac).
    """
    settings = get_settings()
    embedding_model = embedding_model or settings.embedding_model
    snapshot = load_snapshot(snapshot_path)
    items = snapshot["work_items"]
    scope = snapshot_projects(snapshot)
    if not scope:
        raise SnapshotIntegrityError(
            "snapshot khong xac dinh project nao — tu choi sync "
            "(tranh xoa nham).")

    persist_dir = Path(persist_dir)
    persist_dir.mkdir(parents=True, exist_ok=True)
    client = get_client(persist_dir)
    if reset_collection:
        try:
            client.delete_collection(COLLECTION_NAME)
        except Exception:  # noqa: BLE001 — chua co collection
            pass
    collection = client.get_or_create_collection(
        COLLECTION_NAME,
        metadata={
            "schema_version": SCHEMA_VERSION,
            "embedding_model": embedding_model,
            "prompt_version": settings.prompt_version,
            "description": "TaskMate AI F03 work-item evidence index",
        },
    )
    existing_meta = dict(collection.metadata or {})
    if collection.count() > 0:
        _index_model_or_raise(existing_meta, embedding_model)
    # Chi tai model SAU khi xac minh index tuong thich.
    model = get_embedding_model(embedding_model)

    ids = [chroma_doc_id(it["project_id"], it["work_item_id"])
           for it in items]
    # Collision guard — kiem TOAN BO batch TRUOC moi delete/upsert (khong
    # partial write): ID dich da bi document khac chiem (vd legacy co
    # project_id='legacy', work_item_id='wi2:["new","X"]') -> fail-closed.
    _assert_no_id_collision(collection, ids, items)

    where_scope = {"project_id": {"$in": sorted(scope)}}
    if rebuild:
        old = collection.get(where=where_scope, include=[]).get("ids") or []
        if old:
            collection.delete(ids=old)

    docs = [document_text(it) for it in items]
    embeddings = embed_texts(model, docs, is_query=False) if docs else []
    metadatas = []
    for it in items:
        mm = _item_meta(snapshot, it)
        members = member_keys(it.get("assignee_ids"))
        md = {
            "work_item_id": it["work_item_id"],
            "project_id": it["project_id"],
            "member_id": ",".join(members),  # hien thi; loc bang co m::
            # Luu nguyen truong (B2/N11): khoi phuc title/description
            # chinh xac va kiem lai document + hash khi doc.
            "title": it.get("title") or "",
            "description": it.get("description") or "",
            "source_hash": item_source_hash(it),
            "status": it.get("state_id") or "",
            "state_group": _state_group(it, mm),
            "priority": it.get("priority") or "",
            "label": (it.get("label_ids") or [""])[0],
            "work_type": mm.get("work_type") or "",
            "cycle_id": it.get("cycle_id") or "",
            "due_date": it.get("due_date") or "",
            "updated_at": it.get("updated_at") or "",
            "sequence_label": mm.get("sequence_label") or "",
        }
        md.update({member_flag(m): True for m in members})
        metadatas.append(md)
    if ids:
        # N8: Chroma upsert GOP metadata (key cu khong bi xoa) -> co
        # m::<member> cua assignee cu se con. Xoa truoc document co tap
        # member thay doi de metadata duoc ghi moi hoan toan.
        existing = collection.get(ids=ids, include=["metadatas"])
        new_flags = {i: {k for k in md if k.startswith(MEMBER_KEY_PREFIX)}
                     for i, md in zip(ids, metadatas)}
        changed = [
            i for i, md in zip(existing.get("ids") or [],
                                existing.get("metadatas") or [])
            if {k for k in (md or {}) if k.startswith(MEMBER_KEY_PREFIX)}
            != new_flags[i]
        ]
        if changed:
            collection.delete(ids=changed)
        collection.upsert(ids=ids, documents=docs, embeddings=embeddings,
                          metadatas=metadatas)
    # D26: delete idempotent — CHI trong scope cua snapshot nay.
    current = set(ids)
    stale = [x for x in
             (collection.get(where=where_scope, include=[]).get("ids") or [])
             if x not in current]
    if stale:
        collection.delete(ids=stale)

    # N5: modify() THAY toan bo metadata -> merge; snapshot_at/version
    # luu theo tung project de build project B khong ghi de project A.
    seeded_at = (snapshot.get("source") or {}).get("seeded_at", "") or ""
    version = snapshot.get("snapshot_version", "") or ""
    per_project_counts = {p: 0 for p in scope}
    for it in items:
        per_project_counts[it["project_id"]] += 1
    merged = {k: v for k, v in existing_meta.items()
              if k not in ("snapshot_at", "snapshot_version",
                           "index_version", "indexed_count")}
    merged.update({
        "schema_version": SCHEMA_VERSION,
        "embedding_model": embedding_model,
        "prompt_version": settings.prompt_version,
    })
    for p in scope:
        merged[_project_meta_key("snapshot_at", p)] = seeded_at
        merged[_project_meta_key("snapshot_version", p)] = version
        merged[_project_meta_key("indexed_count", p)] = per_project_counts[p]
        merged[_project_meta_key("provenance", p)] = str(
            (snapshot.get("source") or {}).get("provenance", "") or "")
    collection.modify(metadata=merged)
    return {
        "collection": COLLECTION_NAME,
        "persist_dir": str(persist_dir),
        "embedding_model": embedding_model,
        "project_ids": sorted(scope),
        "indexed_count": len(ids),
        "deleted_stale_count": len(stale),
        "collection_count": collection.count(),
        "index_version": version,
        "snapshot_at": seeded_at,
    }


# ---------------------------------------------------------------------------
# Retrieval
# ---------------------------------------------------------------------------

def _where(project_id: str, member_id: str, include_cancelled: bool):
    clauses = [
        {"project_id": {"$eq": project_id}},
        {member_flag(member_id): {"$eq": True}},
    ]
    if not include_cancelled:
        # state_group la nhom chuan hoa (cancelled) — on dinh hon
        # state_id goc (Cancelled).
        clauses.append({"state_group": {"$ne": "cancelled"}})
    return {"$and": clauses}


def _state_group(item: dict, item_meta: dict) -> str:
    """state_group DUNG CHUNG cho build (metadata Chroma) va verify:
    uu tien meta cua dung item, neu khong co thi suy tu state_id."""
    group = (item_meta or {}).get("state_group")
    if group:
        return group
    if str(item.get("state_id") or "").strip().casefold() == "cancelled":
        return "cancelled"
    return ""


def _is_cancelled(item: dict, item_meta: dict) -> bool:
    """item_meta: meta CUA DUNG item nay (xem _item_meta)."""
    return _state_group(item, item_meta) == "cancelled"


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
    loai ung vien.

    Xac minh (A2): co snapshot_path -> chi tra evidence co trong
    snapshot, dung project/member, cung noi dung (source_hash);
    snapshot loi/khong bao phu project -> SnapshotIntegrityError.
    Khong co snapshot_path -> complete=False + limitation (KHONG bao
    complete khi chua doi chieu nguon chuan). Caller khong the tu
    khai bao complete."""
    validate_query_args(project_id, member_id, query, top_k)
    snapshot = (load_snapshot(snapshot_path, project_id)
                if snapshot_path is not None else None)
    paths = default_paths()
    persist_dir = Path(persist_dir) if persist_dir else paths["persist_dir"]
    embedding_model = embedding_model or paths["embedding_model"]
    if not Path(persist_dir).is_dir():
        # Khong de PersistentClient tao thu muc rong o duong dan sai.
        raise FileNotFoundError(f"Chroma persist dir khong ton tai: {persist_dir}")
    client = get_client(persist_dir)
    collection = client.get_collection(COLLECTION_NAME)
    meta = collection.metadata or {}
    _index_model_or_raise(meta, embedding_model)  # A3
    model = get_embedding_model(embedding_model)
    where = _where(project_id, member_id, include_cancelled)

    q_emb = embed_texts(model, [query], is_query=True)
    res = collection.query(
        query_embeddings=q_emb,
        n_results=top_k,
        where=where,
        include=["documents", "metadatas", "distances"],
    )
    res_ids = (res.get("ids") or [[]])[0]
    docs = (res.get("documents") or [[]])[0]
    metas = (res.get("metadatas") or [[]])[0]
    dists = (res.get("distances") or [[]])[0]

    # Hop dong §8: filter TRUOC (where) va SAU retrieval — kiem lai
    # metadata, toan ven document (ID/text/hash tinh lai) va (neu co
    # snapshot) chi giu ID co trong snapshot voi cung noi dung.
    expected = (snapshot_expected(snapshot, project_id, member_id,
                                  include_cancelled)
                if snapshot is not None else None)

    evidence = []
    dropped = []
    for doc_id, doc, md, dist in zip(res_ids, docs, metas, dists):
        md = md or {}
        wid = md.get("work_item_id")
        content_hash = _doc_integrity_hash(doc_id, doc, md)
        if (not wid or md.get("project_id") != project_id
                or md.get(member_flag(member_id)) is not True
                or content_hash is None
                or (expected is not None
                    and expected.get(wid) != content_hash)):
            dropped.append(wid)
            continue
        title = md["title"]
        desc = md["description"]
        evidence.append(
            {
                "work_item_id": wid,
                "title": title,
                "excerpt": (desc or title)[:200],
                "distance": dist,
                "status": md.get("status", ""),
                "source_hash": content_hash,
            }
        )

    limitations = []
    index_snapshot_at = meta.get(_project_meta_key("snapshot_at", project_id))
    if expected is None:
        completeness = {
            "complete": False,
            "verified_against_snapshot": False,
            "reason": "chua doi chieu snapshot authoritative "
                      "(snapshot_path=None) — evidence chua xac minh",
        }
        limitations.append(
            "Evidence chua duoc xac minh voi snapshot (khong truyen "
            "snapshot_path) — co the stale; khong coi la day du.")
    else:
        all_res = collection.get(where=where,
                                 include=["metadatas", "documents"])
        have = {}
        index_bad = set()
        for doc_id, doc, m in zip(all_res.get("ids") or [],
                                  all_res.get("documents") or [],
                                  all_res.get("metadatas") or []):
            m = m or {}
            wid = m.get("work_item_id")
            if not wid:
                continue
            h = _doc_integrity_hash(doc_id, doc, m)
            if h is None or wid in have:
                # document hong/legacy hoac 2 document cho cung 1 item
                index_bad.add(wid)
            have.setdefault(wid, h)
        good = {w: h for w, h in have.items() if w not in index_bad}
        missing = sorted(set(expected) - set(have))
        stale = sorted(set(have) - set(expected))
        outdated = sorted(w for w in set(good) & set(expected)
                          if good[w] != expected[w])
        idx_stale = sorted(index_bad)
        reasons = []
        if missing:
            reasons.append(f"missing: {missing}")
        if stale:
            reasons.append(f"stale (khong co trong snapshot): {stale}")
        if outdated:
            reasons.append(f"outdated (noi dung khac snapshot): {outdated}")
        if idx_stale:
            reasons.append(f"index_stale (document/ID/hash khong nhat "
                           f"quan hoac trung): {idx_stale}")
        completeness = {
            "complete": not (missing or stale or outdated or idx_stale),
            "verified_against_snapshot": True,
            "indexed_member_items": len(good),
            "snapshot_member_items": len(expected),
            "missing_work_item_ids": missing,
            "stale_work_item_ids": stale,
            "outdated_work_item_ids": outdated,
            "index_stale_work_item_ids": idx_stale,
            "corrupt_work_item_ids": [],
            "reason": "; ".join(reasons) or "all member items indexed",
        }
        snap_at = (snapshot.get("source") or {}).get("seeded_at")
        if snap_at and index_snapshot_at != snap_at:
            limitations.append(
                f"Index project build tu snapshot '{index_snapshot_at}', "
                f"snapshot doi chieu la '{snap_at}' — da kiem tung "
                "document bang source_hash.")
        if not completeness["complete"]:
            limitations.append(
                f"Index Chroma chua day du: {completeness['reason']}")
    if dropped:
        limitations.append(
            f"Da loai {len(dropped)} ket qua Chroma khong khop snapshot/scope "
            f"(index co the stale): {sorted(x for x in dropped if x)}")
    if not evidence:
        limitations.append(
            "RAG khong tra ket qua cho member nay — dung fallback cau "
            "truc (label/tu khoa) theo dac ta §5.4 buoc 3; khong loai "
            "ung vien vi thieu evidence.")
    coverage = RetrievalCoverage.model_validate(
        {
            "read_complete": completeness["complete"],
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
        "index_snapshot_at": index_snapshot_at,
        "index_version": meta.get(
            _project_meta_key("snapshot_version", project_id)),
        "embedding_model": meta["embedding_model"],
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
    dang ket qua de buoc xep hang phia sau khong phai doi code.
    Tham so khong hop le (ValueError) va snapshot loi
    (SnapshotIntegrityError) KHONG kich hoat fallback — fail-closed,
    vi do khong phai loi Chroma. Fallback FTS cung duoc doi chieu voi
    snapshot (neu co) de khong tra evidence da bi xoa/doi noi dung."""
    validate_query_args(project_id, member_id, query, top_k)
    snapshot = (load_snapshot(snapshot_path, project_id)
                if snapshot_path is not None else None)
    try:
        return retrieve_similar_work_evidence(
            project_id, member_id, query, top_k=top_k,
            persist_dir=persist_dir, embedding_model=embedding_model,
            snapshot_path=snapshot_path, include_cancelled=include_cancelled)
    except SnapshotIntegrityError:
        raise
    except Exception as exc:  # noqa: BLE001 — fallback co chu dich
        paths = default_paths()
        result = _fts_retrieve(
            project_id, member_id, query, top_k=top_k,
            db_path=Path(db_path) if db_path else paths["db"],
            include_cancelled=include_cancelled,
            expected_hashes=(snapshot_expected(
                snapshot, project_id, member_id, include_cancelled)
                if snapshot is not None else None))
        reason = (f"Chroma khong kha dung ({type(exc).__name__}: {exc}); "
                  "da dung SQLite FTS fallback (ADR-001).")
        result["limitations"] = [reason] + result.get("limitations", [])
        coverage = result.get("retrieval_coverage") or {}
        coverage["limitations"] = [reason] + list(
            coverage.get("limitations") or [])
        result["retrieval_coverage"] = RetrievalCoverage.model_validate(
            coverage).model_dump(mode="json")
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
    p_build.add_argument("--rebuild", action="store_true",
                         help="Index lai toan bo document cua cac project "
                              "trong snapshot (project khac giu nguyen).")
    p_build.add_argument("--reset-collection", action="store_true",
                         help="XOA CA collection (moi project) truoc khi "
                              "build — vd khi doi embedding model.")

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
                            args.embedding_model, rebuild=args.rebuild,
                            reset_collection=args.reset_collection)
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
