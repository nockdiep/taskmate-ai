# -*- coding: utf-8 -*-
"""
F03 — Live index (giai doan B2): dong bo TANG DAN Work Item doc tu Plane READ sang SQLite FTS + Chroma, va truy xuat
lai (hybrid semantic + FTS) voi kiem chung theo du lieu Plane HIEN TAI.

Tai su dung: f03.seed_f03.SCHEMA_SQL (bang work_item_evidence + FTS5 + skill_profiles), f03.fts_fallback (truy van FTS
co doi chieu expected_hashes), f03.rag_index (ID/metadata Chroma, kiem toan ven document, model e5), f03.canonical.

Nguyen tac
- Nguon duy nhat la Plane READ (store.source == 'plane'); khong bao gio index du lieu seed (provenance 'plane_read').
- Xoa evidence CHI khi lan doc Work Item cua project DAY DU; doc thieu -> hoan xoa (deletions_deferred), khong doan.
- Khong dung snapshot cu de ghi de du lieu moi: lan dong bo co thoi diem doc cu hon lan da ap dung -> bo qua pha FTS.
- Pha Chroma LUON lay noi dung tu bang FTS da commit (khong tu store co the cu) -> dong bo nen va dong bo trong request
  khong ghi de lan nhau. Moi lan dong bo cua mot project duoc tuan tu hoa bang khoa trong process + giao dich SQLite
  BEGIN IMMEDIATE (tuan tu hoa ca giua cac process, vd CLI).
- Model embedding KHONG bao gio duoc tai trong request: chua san sang -> pha Chroma DEFERRED, mot worker nen DUY NHAT
  tai model roi dong bo. Retrieval khi do chi dung FTS + du lieu Plane, kem limitation.
- Trang thai COMPLETE chi khi FTS + Chroma (neu bat) da cap nhat het va khong con xoa bi hoan; con lai -> PARTIAL.
- Truy xuat: moi ket qua (semantic hay FTS) phai dung project, dung member (co thanh vien), va source_hash khop Work Item
  Plane hien tai cua member -> khong dung evidence cu, sai assignee hay ngoai pham vi.
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from f03 import rag_index
from f03.canonical import chroma_doc_id, work_item_source_hash
from f03.fts_fallback import member_keys, retrieve_similar_work_evidence as _fts_retrieve
from f03.rag_index import COLLECTION_NAME, _doc_integrity_hash, _index_model_or_raise, document_text, member_flag
from f03.seed_f03 import SCHEMA_SQL
from shared.models import SCHEMA_VERSION

INDEX_DB_NAME = "f03_index.sqlite3"
CHROMA_DIR_NAME = "chroma"
LIVE_PROVENANCE = "plane_read"
DELETED = "__deleted__"
CHROMA_BATCH = 16
BACKGROUND_SYNC_BUDGET_S = 120.0
# Diem tuong dong cosine cua e5-small bi nen (do thuc te 2026-11-24: lien quan ~0.81-0.86, khong lien quan ~0.81) ->
# KHONG dung nguong de ket luan "lien quan". San 0.70 chi loai ket qua vo nghia; ranker (LLM) danh gia muc lien quan.
SEMANTIC_MIN_SIMILARITY = 0.70
logger = logging.getLogger(__name__)

INDEX_SCHEMA = SCHEMA_SQL + """
CREATE TABLE IF NOT EXISTS index_items (
    project_id     TEXT NOT NULL,
    work_item_id   TEXT NOT NULL,
    fingerprint    TEXT NOT NULL,
    fts_synced     INTEGER NOT NULL,
    chroma_synced  INTEGER NOT NULL,
    synced_at      TEXT NOT NULL,
    PRIMARY KEY (project_id, work_item_id)
);
CREATE TABLE IF NOT EXISTS index_projects (
    project_id      TEXT PRIMARY KEY,
    applied_read_at TEXT NOT NULL,
    last_sync_at    TEXT NOT NULL,
    status          TEXT NOT NULL,
    detail          TEXT NOT NULL
);
"""

_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()
_CLIENTS: dict[str, Any] = {}
_CLIENTS_GUARD = threading.Lock()


def _now_z() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _project_lock(db_path: Path, project_id: str) -> threading.Lock:
    key = (str(Path(db_path).resolve()), project_id)
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def _client(persist_dir: Path):
    key = str(Path(persist_dir).resolve())
    with _CLIENTS_GUARD:
        if key not in _CLIENTS:
            Path(persist_dir).mkdir(parents=True, exist_ok=True)
            _CLIENTS[key] = rag_index.get_client(Path(persist_dir))
        return _CLIENTS[key]


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------- embedding


class E5Embedder:
    """Model embedding cua F03 (Settings.embedding_model, mac dinh intfloat/multilingual-e5-small) qua rag_index.
    ready() khong tai model; chi load() (worker nen) moi tai."""

    max_distance_floor = SEMANTIC_MIN_SIMILARITY

    def __init__(self, model_name: str | None = None):
        self.name = model_name or rag_index.get_settings().embedding_model

    def ready(self) -> bool:
        return self.name in rag_index._MODELS

    def load(self) -> None:
        # UI warm-up chi duoc dung model da co trong cache; khong probe/tai Internet.
        if self.name not in rag_index._MODELS:
            from sentence_transformers import SentenceTransformer
            rag_index._MODELS[self.name] = SentenceTransformer(self.name, local_files_only=True)

    def embed(self, texts: list[str], *, is_query: bool) -> list[list[float]]:
        return rag_index.embed_texts(rag_index._MODELS[self.name], texts, is_query=is_query)


# ---------------------------------------------------------------------------- ket qua


@dataclass
class SyncResult:
    status: str                  # COMPLETE | PARTIAL | SKIPPED | SKIPPED_BUSY | FAILED
    fts: str = "NOT_RUN"         # OK | SKIPPED_STALE_SNAPSHOT | FAILED | NOT_RUN
    chroma: str = "NOT_RUN"      # OK | PARTIAL | DEFERRED | DISABLED | FAILED | NOT_RUN
    upserted: int = 0
    deleted: int = 0
    pending: int = 0
    deletions_deferred: bool = False
    duration_ms: int = 0
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def item_fingerprint(item: dict, state_group: str | None) -> str:
    doc = {"h": work_item_source_hash(item.get("title"), item.get("description")),
           "a": sorted(set(a for a in item.get("assignee_ids") or [] if a)), "g": state_group or "",
           "p": item.get("priority") or "", "d": item.get("due_date") or "", "u": item.get("updated_at") or "",
           "l": list(item.get("label_ids") or []), "c": item.get("cycle_id") or ""}
    return hashlib.sha256(json.dumps(doc, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _excerpt(title: str, desc: str | None) -> str:
    return (desc or title or "")[:200]


# ---------------------------------------------------------------------------- live index


class LiveIndex:
    """Index F03 cho mot thu muc du lieu (SQLite + Chroma). Dung chung giua cac request cua mot process."""

    def __init__(self, index_dir: str | Path, *, embedder: Any | None = None, semantic: bool = True):
        self.index_dir = Path(index_dir)
        self.db_path = self.index_dir / INDEX_DB_NAME
        self.chroma_dir = self.index_dir / CHROMA_DIR_NAME
        self.semantic = semantic
        self.embedder = (embedder or E5Embedder()) if semantic else None
        self._bg_lock = threading.Lock()
        self._pending_projects: set[str] = set()
        self._worker: threading.Thread | None = None
        self.last_background_error: str | None = None
        self._model_state = "DISABLED" if not semantic else ("READY" if self.embedder.ready() else "NOT_STARTED")
        self._init_db()

    # -- csdl

    def _connect(self, timeout: float = 5.0) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=max(0.05, timeout), isolation_level=None,
                               check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        self.index_dir.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(INDEX_SCHEMA)
            conn.execute("INSERT OR IGNORE INTO seed_meta (key, value) VALUES ('schema_version', ?)",
                         (SCHEMA_VERSION,))
            conn.execute("INSERT OR IGNORE INTO seed_meta (key, value) VALUES ('provenance', ?)", (LIVE_PROVENANCE,))
        finally:
            conn.close()

    # -- trang thai

    def project_status(self, project_id: str) -> dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM index_projects WHERE project_id=?", (project_id,)).fetchone()
            counts = conn.execute(
                "SELECT COUNT(*) AS n, SUM(chroma_synced=0) AS chroma_pending FROM index_items "
                "WHERE project_id=? AND fingerprint<>?", (project_id, DELETED)).fetchone()
        finally:
            conn.close()
        return {**(dict(row) if row else {}), "indexed": counts["n"] or 0,
                "chroma_pending": counts["chroma_pending"] or 0,
                "model_readiness": self.model_readiness(),
                "background_error": self.last_background_error}

    def model_readiness(self) -> str:
        """Trang thai model rieng biet voi do day du cua index."""
        if not self.semantic or self.embedder is None:
            return "DISABLED"
        if self.embedder.ready():
            return "READY"
        with self._bg_lock:
            return self._model_state

    def warm_up(self) -> bool:
        """Tai model o nen, single-flight, khong can project/request F03 de kich hoat."""
        if not self.semantic or self.embedder is None:
            return False
        with self._bg_lock:
            if self.embedder.ready():
                self._model_state = "READY"
                return False
            if self._worker is not None and self._worker.is_alive():
                return False
            self._model_state = "LOADING"
            self._worker = threading.Thread(target=self._background, name="f03-index-sync", daemon=True)
            self._worker.start()
            return True

    # -- dong bo

    def sync(self, store: Any, *, deadline: float, allow_model_load: bool = False) -> SyncResult:
        """Dong bo tang dan tu store (Plane READ). deadline: time.monotonic() — khong vuot qua. Khong nem loi."""
        t0 = time.perf_counter()

        def done(res: SyncResult) -> SyncResult:
            res.duration_ms = int(round((time.perf_counter() - t0) * 1000))
            return res

        if getattr(store, "source", "") != "plane" or getattr(store, "snapshot_path", None) is not None:
            return done(SyncResult("SKIPPED", reason="not_plane_source"))   # khong bao gio index seed/snapshot
        project_id = store.project_id
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return done(SyncResult("SKIPPED", reason="no_budget"))
        lock = _project_lock(self.db_path, project_id)
        if not lock.acquire(timeout=remaining):
            return done(SyncResult("SKIPPED_BUSY", reason="project_sync_in_progress"))
        try:
            return done(self._sync_locked(store, project_id, deadline, allow_model_load))
        except Exception as exc:  # noqa: BLE001 — index loi khong duoc lam hong F03
            return done(SyncResult("FAILED", reason=type(exc).__name__))
        finally:
            lock.release()

    def _sync_locked(self, store: Any, project_id: str, deadline: float, allow_model_load: bool) -> SyncResult:
        conn = self._connect(timeout=max(0.05, deadline - time.monotonic()))
        try:
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError:
                return SyncResult("SKIPPED_BUSY", reason="sqlite_locked")
            res = SyncResult("PARTIAL")
            try:
                applied_read_at = self._fts_phase(conn, store, project_id, res)
                try:
                    self._chroma_phase(conn, project_id, deadline, res, allow_model_load)
                except Exception as exc:  # noqa: BLE001 — Chroma loi KHONG duoc hoan tac FTS da cap nhat
                    res.chroma = "FAILED"
                    res.reason = f"chroma:{type(exc).__name__}"
                pending = conn.execute(
                    "SELECT COUNT(*) FROM index_items WHERE project_id=? AND chroma_synced=0",
                    (project_id,)).fetchone()[0] if res.chroma != "DISABLED" else 0
                res.pending = int(pending)
                fts_ok = res.fts == "OK"
                chroma_ok = res.chroma in ("OK", "DISABLED")
                res.status = "COMPLETE" if (fts_ok and chroma_ok and not res.pending
                                            and not res.deletions_deferred) else "PARTIAL"
                conn.execute(
                    "INSERT INTO index_projects (project_id, applied_read_at, last_sync_at, status, detail) "
                    "VALUES (?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET "
                    "applied_read_at=excluded.applied_read_at, last_sync_at=excluded.last_sync_at, "
                    "status=excluded.status, detail=excluded.detail",
                    (project_id, applied_read_at, _now_z(), res.status,
                     json.dumps(res.as_dict(), ensure_ascii=False)))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        if res.chroma in ("DEFERRED", "PARTIAL") and self.semantic:
            self.schedule_background(project_id)
        return res

    def _fts_phase(self, conn: sqlite3.Connection, store: Any, project_id: str, res: SyncResult) -> str:
        """Ap dung lan doc Plane vao FTS. Tra applied_read_at MOI (thoi diem doc lon nhat da ap dung, so sanh bang
        datetime — khong so chuoi vi do chinh xac giay/micro giay khac nhau)."""
        row = conn.execute("SELECT applied_read_at FROM index_projects WHERE project_id=?", (project_id,)).fetchone()
        applied_raw = row["applied_read_at"] if row else ""
        applied, incoming = _parse_ts(applied_raw), _parse_ts(res_read_at(store))
        if applied is not None and incoming is not None and incoming < applied:
            res.fts = "SKIPPED_STALE_SNAPSHOT"    # snapshot cu hon lan da ap dung -> khong ghi de
            return applied_raw
        if incoming is None:
            res.fts = "FAILED"                    # khong biet thoi diem doc -> khong the bao dam thu tu
            res.reason = "missing_read_time"
            return applied_raw or ""
        from f03.recommend import item_state_group  # tranh import vong

        current: dict[str, tuple[str, dict, str | None]] = {}
        for it in store.work_items.values():
            if it.get("project_id") != project_id:
                continue
            group = item_state_group(store, it)
            current[it["work_item_id"]] = (item_fingerprint(it, group), it, group)
        known = {r["work_item_id"]: r["fingerprint"] for r in conn.execute(
            "SELECT work_item_id, fingerprint FROM index_items WHERE project_id=?", (project_id,))}
        read_complete = (getattr(store, "read_status", {}) or {}).get("work_items_complete") is True
        now = _now_z()
        snapshot_at = res_read_at(store) or now
        for wid, (fp, it, group) in current.items():
            if known.get(wid) == fp:
                continue
            title, desc = it.get("title") or "", it.get("description") or None
            source_hash = work_item_source_hash(title, desc)
            conn.execute("DELETE FROM work_item_evidence WHERE work_item_id=?", (wid,))
            conn.execute("DELETE FROM work_item_evidence_fts WHERE work_item_id=?", (wid,))
            conn.execute(
                "INSERT INTO work_item_evidence (work_item_id, project_id, sequence_label, title, description, "
                "work_type, state_id, state_group, priority, assignee_ids, label_ids, cycle_id, due_date, "
                "created_at, updated_at, completed_at, note, provenance, snapshot_at, source_hash, excerpt) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (wid, project_id, None, title, desc, None, it.get("state_id"), group, it.get("priority"),
                 json.dumps(list(it.get("assignee_ids") or []), ensure_ascii=False),
                 json.dumps(list(it.get("label_ids") or []), ensure_ascii=False), it.get("cycle_id"),
                 it.get("due_date"), it.get("created_at"), it.get("updated_at"), None, None, LIVE_PROVENANCE,
                 snapshot_at, source_hash, _excerpt(title, desc)))
            conn.execute("INSERT INTO work_item_evidence_fts (work_item_id, title, description) VALUES (?,?,?)",
                         (wid, title, desc or ""))
            conn.execute(
                "INSERT INTO index_items (project_id, work_item_id, fingerprint, fts_synced, chroma_synced, synced_at) "
                "VALUES (?,?,?,1,0,?) ON CONFLICT(project_id, work_item_id) DO UPDATE SET "
                "fingerprint=excluded.fingerprint, fts_synced=1, chroma_synced=0, synced_at=excluded.synced_at",
                (project_id, wid, fp, now))
            res.upserted += 1
        gone = [wid for wid, fp in known.items() if wid not in current and fp != DELETED]
        if gone and not read_complete:
            res.deletions_deferred = True     # doc thieu: khong chung minh duoc da xoa
        elif gone:
            for wid in gone:
                conn.execute("DELETE FROM work_item_evidence WHERE work_item_id=? AND project_id=?",
                             (wid, project_id))
                conn.execute("DELETE FROM work_item_evidence_fts WHERE work_item_id=?", (wid,))
                conn.execute("UPDATE index_items SET fingerprint=?, chroma_synced=0, synced_at=? "
                             "WHERE project_id=? AND work_item_id=?", (DELETED, now, project_id, wid))
                res.deleted += 1
        res.fts = "OK"
        return res_read_at(store)

    def _chroma_phase(self, conn: sqlite3.Connection, project_id: str, deadline: float, res: SyncResult,
                      allow_model_load: bool) -> None:
        if not self.semantic or self.embedder is None:
            res.chroma = "DISABLED"
            if self.semantic is False:   # khong co Chroma: muc DELETED chi con trong index_items -> don di
                conn.execute("DELETE FROM index_items WHERE project_id=? AND fingerprint=?", (project_id, DELETED))
                conn.execute("UPDATE index_items SET chroma_synced=1 WHERE project_id=?", (project_id,))
            return
        if not self.embedder.ready():
            if not allow_model_load:
                res.chroma = "DEFERRED"       # khong tai model trong request
                return
            self.embedder.load()
        rows = conn.execute(
            "SELECT i.work_item_id, i.fingerprint, e.title, e.description, e.assignee_ids, e.state_id, "
            "e.state_group, e.priority, e.label_ids, e.cycle_id, e.due_date, e.updated_at, e.source_hash "
            "FROM index_items i LEFT JOIN work_item_evidence e ON e.work_item_id=i.work_item_id "
            "WHERE i.project_id=? AND i.chroma_synced=0 ORDER BY i.work_item_id", (project_id,)).fetchall()
        if not rows:
            res.chroma = "OK"
            return
        coll = self._collection()
        deletes = [r["work_item_id"] for r in rows if r["fingerprint"] == DELETED or r["title"] is None]
        upserts = [r for r in rows if r["fingerprint"] != DELETED and r["title"] is not None]
        if deletes:
            coll.delete(ids=[chroma_doc_id(project_id, w) for w in deletes])
            conn.executemany("DELETE FROM index_items WHERE project_id=? AND work_item_id=?",
                             [(project_id, w) for w in deletes])
        done = 0
        for start in range(0, len(upserts), CHROMA_BATCH):
            if time.monotonic() >= deadline:
                break
            batch = upserts[start:start + CHROMA_BATCH]
            ids = [chroma_doc_id(project_id, r["work_item_id"]) for r in batch]
            docs = [document_text({"title": r["title"], "description": r["description"] or ""}) for r in batch]
            metas = [self._metadata(project_id, r) for r in batch]
            vectors = self.embedder.embed(docs, is_query=False)
            coll.delete(ids=ids)              # ghi moi hoan toan metadata (co thanh vien cu khong con sot)
            coll.upsert(ids=ids, documents=docs, embeddings=vectors, metadatas=metas)
            conn.executemany("UPDATE index_items SET chroma_synced=1 WHERE project_id=? AND work_item_id=?",
                             [(project_id, r["work_item_id"]) for r in batch])
            done += len(batch)
        res.chroma = "OK" if done == len(upserts) else "PARTIAL"

    def _collection(self):
        client = _client(self.chroma_dir)
        coll = client.get_or_create_collection(COLLECTION_NAME, metadata={
            "schema_version": SCHEMA_VERSION, "embedding_model": self.embedder.name,
            "description": "TaskMate AI F03 live work-item evidence index (Plane READ)",
            "provenance": LIVE_PROVENANCE})
        if coll.count() > 0:
            _index_model_or_raise(coll.metadata or {}, self.embedder.name)
        return coll

    @staticmethod
    def _metadata(project_id: str, r: sqlite3.Row) -> dict[str, Any]:
        assignees = json.loads(r["assignee_ids"] or "[]")
        labels = json.loads(r["label_ids"] or "[]")
        members = member_keys(assignees)
        desc = r["description"] or ""
        md = {
            "work_item_id": r["work_item_id"], "project_id": project_id, "member_id": ",".join(members),
            "title": r["title"], "description": desc,
            "source_hash": work_item_source_hash(r["title"], r["description"]),
            "status": r["state_id"] or "", "state_group": r["state_group"] or "", "priority": r["priority"] or "",
            "label": labels[0] if labels else "", "work_type": "", "cycle_id": r["cycle_id"] or "",
            "due_date": r["due_date"] or "", "updated_at": r["updated_at"] or "", "sequence_label": "",
            "provenance": LIVE_PROVENANCE,
        }
        md.update({member_flag(m): True for m in members})
        return md

    # -- worker nen (DUY NHAT moi LiveIndex)

    def schedule_background(self, project_id: str) -> bool:
        """Them project vao hang doi dong bo Chroma nen; khoi dong worker neu chua chay. Tra True neu worker moi."""
        if not self.semantic:
            return False
        with self._bg_lock:
            self._pending_projects.add(project_id)
            if self._worker is not None and self._worker.is_alive():
                return False
            self._model_state = "LOADING" if not self.embedder.ready() else "READY"
            self._worker = threading.Thread(target=self._background, name="f03-index-sync", daemon=True)
            self._worker.start()
            return True

    def _background(self) -> None:
        try:
            if not self.embedder.ready():
                self.embedder.load()          # tai model (cham) — chi o day, khong trong request
            with self._bg_lock:
                self._model_state = "READY"
            self.last_background_error = None
        except Exception as exc:  # noqa: BLE001
            self.last_background_error = f"model_load:{type(exc).__name__}"
            with self._bg_lock:
                self._model_state = "ERROR"
                self._pending_projects.clear()
            logger.warning("F03 semantic background initialization failed: %s", type(exc).__name__)
            return
        while True:
            with self._bg_lock:
                if not self._pending_projects:
                    return
                project_id = self._pending_projects.pop()
            res = self.sync_chroma_only(project_id, deadline=time.monotonic() + BACKGROUND_SYNC_BUDGET_S)
            if res.status == "FAILED":
                self.last_background_error = f"sync:{res.reason}"
                logger.warning("F03 semantic background sync failed: %s", res.reason)

    def wait_background(self, timeout: float = 30.0) -> bool:
        worker = self._worker
        if worker is None:
            return True
        worker.join(timeout)
        return not worker.is_alive()

    def sync_chroma_only(self, project_id: str, *, deadline: float, allow_model_load: bool = True) -> SyncResult:
        """Chi pha Chroma (noi dung lay tu bang FTS da commit) — dung cho worker nen va CLI."""
        lock = _project_lock(self.db_path, project_id)
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not lock.acquire(timeout=remaining):
            return SyncResult("SKIPPED_BUSY", reason="project_sync_in_progress")
        try:
            conn = self._connect(timeout=max(0.05, deadline - time.monotonic()))
            try:
                try:
                    conn.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError:
                    return SyncResult("SKIPPED_BUSY", reason="sqlite_locked")
                res = SyncResult("PARTIAL", fts="NOT_RUN")
                try:
                    self._chroma_phase(conn, project_id, deadline, res, allow_model_load)
                    res.pending = int(conn.execute(
                        "SELECT COUNT(*) FROM index_items WHERE project_id=? AND chroma_synced=0",
                        (project_id,)).fetchone()[0])
                    res.status = "COMPLETE" if res.chroma == "OK" and not res.pending else "PARTIAL"
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            finally:
                conn.close()
            return res
        except Exception as exc:  # noqa: BLE001
            return SyncResult("FAILED", reason=type(exc).__name__)
        finally:
            lock.release()

    # -- truy xuat (hybrid)

    def retrieve(self, project_id: str, member_id: str, query: str, *, expected_hashes: dict[str, str],
                 top_k: int) -> dict[str, Any]:
        """FTS (tu khoa) + semantic (Chroma, neu model + index san sang); hop nhat, bo trung, toi da top_k.
        Moi ket qua phai khop project/member va source_hash cua Work Item Plane HIEN TAI (expected_hashes)."""
        limitations: list[str] = []
        evidence: list[dict[str, Any]] = []
        seen: set[str] = set()
        counts = {"rag": 0, "fts": 0}

        fts_complete = False
        fts_reason = ""
        try:
            fts = _fts_retrieve(project_id, member_id, query, top_k=top_k, db_path=self.db_path,
                                expected_hashes=expected_hashes)
            fts_complete = (fts.get("completeness") or {}).get("complete") is True
            fts_reason = (fts.get("completeness") or {}).get("reason") or ""
            for e in fts.get("evidence") or []:
                if e["work_item_id"] in seen:
                    continue
                seen.add(e["work_item_id"])
                evidence.append({"work_item_id": e["work_item_id"], "title": e.get("title", ""),
                                 "excerpt": e.get("excerpt", ""), "source": "fts", "similarity": None})
                counts["fts"] += 1
        except Exception as exc:  # noqa: BLE001
            fts_reason = f"FTS loi ({type(exc).__name__})"
            limitations.append(f"Index FTS khong dung duoc ({type(exc).__name__}) — dung du lieu Plane truc tiep.")

        semantic_ready = bool(self.semantic and self.embedder is not None and self.embedder.ready())
        if not self.semantic:
            limitations.append("Truy xuat ngu nghia (Chroma) dang tat — chi dung tu khoa (FTS).")
        elif not semantic_ready:
            limitations.append("Index ngu nghia chua san sang (model embedding dang tai/chua dong bo) — dung tu khoa "
                               "(FTS) va du lieu Plane truc tiep.")
        else:
            try:
                for e in self._semantic(project_id, member_id, query, expected_hashes, top_k):
                    if e["work_item_id"] in seen:
                        continue
                    seen.add(e["work_item_id"])
                    evidence.append(e)
                    counts["rag"] += 1
            except Exception as exc:  # noqa: BLE001
                limitations.append(f"Truy xuat ngu nghia loi ({type(exc).__name__}) — dung tu khoa (FTS).")
        if semantic_ready and counts["rag"] == 0:
            limitations.append("Truy xuat ngu nghia khong tra ket qua da xac minh cho thanh vien nay.")
        complete = fts_complete
        reason = fts_reason or ("FTS khop Work Item Plane hien tai" if complete else "index chua dong bo")
        return {
            "backend": "hybrid" if semantic_ready else "sqlite_fts",
            "evidence": evidence[:top_k],
            "completeness": {"complete": complete, "reason": reason},
            "limitations": limitations,
            "source_counts": counts,
        }

    def _semantic(self, project_id: str, member_id: str, query: str, expected: dict[str, str],
                  top_k: int) -> list[dict[str, Any]]:
        if not expected:
            return []
        coll = self._collection()
        vec = self.embedder.embed([query], is_query=True)
        res = coll.query(query_embeddings=vec, n_results=max(1, min(top_k, len(expected))),
                         where=rag_index._where(project_id, member_id, False),
                         include=["documents", "metadatas", "distances"])
        out = []
        for doc_id, doc, md, dist in zip((res.get("ids") or [[]])[0], (res.get("documents") or [[]])[0],
                                         (res.get("metadatas") or [[]])[0], (res.get("distances") or [[]])[0]):
            md = md or {}
            wid = md.get("work_item_id")
            content_hash = _doc_integrity_hash(doc_id, doc, md)
            if (not wid or md.get("project_id") != project_id or md.get(member_flag(member_id)) is not True
                    or content_hash is None or expected.get(wid) != content_hash):
                continue                       # cu / sai assignee / ngoai pham vi / hong -> bo
            similarity = max(0.0, 1.0 - float(dist) / 2.0)   # l2^2 tren vector chuan hoa = 2 - 2cos
            if similarity < SEMANTIC_MIN_SIMILARITY:
                continue
            out.append({"work_item_id": wid, "title": md.get("title", ""),
                        "excerpt": _excerpt(md.get("title", ""), md.get("description")), "source": "semantic",
                        "similarity": round(similarity, 3)})
        return out


def res_read_at(store: Any) -> str:
    """Thoi diem doc Plane cua store (snapshot_at, ISO Z)."""
    return str(getattr(store, "snapshot_at", "") or "")


def default_index_dir() -> Path:
    import os
    return Path(os.getenv("TASKMATE_F03_INDEX_DIR")
                or str(Path(os.getenv("TASKMATE_UI_DATA_DIR") or "data/ui_agent") / "f03"))


def main(argv: list[str] | None = None) -> int:
    """CLI van hanh: dong bo index cua MOT project tu Plane READ (chi doc), cho phep tai model (khong phai request).
        python -m f03.index_sync --project-id <UUID> [--index-dir DIR] [--no-semantic] [--status]"""
    import argparse
    import sys

    from shared.config import load_dotenv
    load_dotenv()
    parser = argparse.ArgumentParser(description="Dong bo index F03 tu Plane READ (khong ghi Plane).")
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--index-dir", type=Path, default=None)
    parser.add_argument("--no-semantic", action="store_true")
    parser.add_argument("--status", action="store_true", help="chi in trang thai index, khong dong bo")
    args = parser.parse_args(argv)
    index = LiveIndex(args.index_dir or default_index_dir(), semantic=not args.no_semantic)
    if args.status:
        print(json.dumps(index.project_status(args.project_id), ensure_ascii=False, indent=2))
        return 0
    from f03.plane_source import load_store_from_plane
    from plane.mcp_read_adapter import PlaneMCPReadAdapter
    with PlaneMCPReadAdapter.connect(allowed_project_ids=[args.project_id]) as plane:
        deadline = time.monotonic() + BACKGROUND_SYNC_BUDGET_S
        store = load_store_from_plane(plane, args.project_id, now=datetime.now(timezone.utc), timeout_s=30.0,
                                      skill_db_path=index.db_path, deadline=deadline)
        res = index.sync(store, deadline=deadline, allow_model_load=True)
    print(json.dumps({"read_status": store.read_status, "sync": res.as_dict(),
                      "index": index.project_status(args.project_id)}, ensure_ascii=False, indent=2))
    return 0 if res.status == "COMPLETE" else 3


__all__ = ["LiveIndex", "SyncResult", "E5Embedder", "item_fingerprint", "INDEX_DB_NAME", "LIVE_PROVENANCE",
           "SEMANTIC_MIN_SIMILARITY", "default_index_dir"]


if __name__ == "__main__":  # pragma: no cover
    import sys as _sys
    raise SystemExit(main(_sys.argv[1:]))
