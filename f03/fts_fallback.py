# -*- coding: utf-8 -*-
"""
WI-08 — fts_fallback.py
=======================
SQLite FTS fallback cho retrieve_similar_work_evidence khi Chroma
khong kha dung — hop dong v1.4 §8, dac ta v7.2 §5.8:

    "Chroma local persistent collection (co the thay SQLite FTS neu
     khong kip, ghi ADR)."

Va dac ta §5.4 buoc 3: "Neu RAG khong tra ket qua, fallback truy van
cau truc (label/tu khoa)".

Cung chu ky ham nhu rag_index.retrieve_similar_work_evidence de
buoc xep hang phia sau khong phai doi code (xem ADR-001). Dung bang
FTS5 work_item_evidence_fts do seed_f03.py tao (title + description,
tokenize unicode61 — xu ly duoc tieng Viet co dau). Xep hang bang
bm25 cua FTS5; loc project_id / member_id / trang thai o tang Python
(du lieu seed nho, 40 dong) de dam bao dung ngu nghia loc nhu ban
Chroma (member_id="unassigned" = chua giao; Cancelled loc theo
state_group).

Cau hinh: duong dan SQLite lay tu shared.config
(Settings.sqlite_db_path). KHONG doc PLANE_WRITE_TOKEN.

Chay truc tiep de thu:
    python -m f03.fts_fallback --query "..." --member-id NV-04 [--top-k 5]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

# De chay duoc ca dang `python f03/fts_fallback.py`: them thu muc cha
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

DEFAULT_PROJECT_ID = "proj-minishop-dev"
DEFAULT_TOP_K = 5
UNASSIGNED = "unassigned"


def default_db_path() -> Path:
    return Path(get_settings().sqlite_db_path)


def _fts_match_expression(query: str) -> str:
    """'kiem thu guardrail' -> '"kiem" OR "thu" OR "guardrail"'.
    Chi giu tu co chu cai/so (unicode); bo dau ngoac kep trong tu."""
    words = re.findall(r"[\wÀ-ỹ]+", query or "", flags=re.UNICODE)
    words = [w.replace('"', "") for w in words if w.strip()]
    if not words:
        return ""
    return " OR ".join(f'"{w}"' for w in words)


def _like_fallback(con: sqlite3.Connection, query: str, limit: int):
    """Khi MATCH loi cu phap: tim LIKE tren title/description."""
    words = re.findall(r"[\wÀ-ỹ]+", query or "", flags=re.UNICODE)
    if not words:
        return []
    like_sql = " OR ".join(
        "(title LIKE ? OR description LIKE ?)" for _ in words)
    params = []
    for w in words:
        params += [f"%{w}%", f"%{w}%"]
    rows = con.execute(
        f"SELECT work_item_id FROM work_item_evidence_fts "
        f"WHERE {like_sql} LIMIT ?",
        (*params, limit),
    ).fetchall()
    return [r[0] for r in rows]


def retrieve_similar_work_evidence(
    project_id: str,
    member_id: str,
    query: str,
    top_k: int = DEFAULT_TOP_K,
    db_path: Path | None = None,
    include_cancelled: bool = False,
) -> dict:
    """Cung dang tra ve nhu ban Chroma: evidence_work_item_ids,
    evidence (id/title/excerpt/score), index_snapshot_at, completeness,
    retrieval_coverage, counts, limitations. backend='sqlite_fts'."""
    db_path = Path(db_path) if db_path else default_db_path()
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        meta = {r["key"]: r["value"] for r in
                con.execute("SELECT key, value FROM seed_meta")}
        if meta.get("schema_version") not in (None, SCHEMA_VERSION):
            raise ValueError(
                f"DB schema_version {meta.get('schema_version')} khac "
                f"shared.models SCHEMA_VERSION {SCHEMA_VERSION} — "
                "chay lai seed_f03.py.")
        base = {r["work_item_id"]: dict(r) for r in con.execute(
            "SELECT * FROM work_item_evidence WHERE project_id = ?",
            (project_id,))}

        match_expr = _fts_match_expression(query)
        ranked_ids = []
        if match_expr:
            try:
                rows = con.execute(
                    "SELECT work_item_id, rank FROM work_item_evidence_fts "
                    "WHERE work_item_evidence_fts MATCH ? "
                    "ORDER BY rank LIMIT ?",
                    (match_expr, top_k * 10),
                ).fetchall()
                ranked_ids = [r["work_item_id"] for r in rows]
            except sqlite3.OperationalError:
                ranked_ids = _like_fallback(con, query, top_k * 10)
        else:
            ranked_ids = _like_fallback(con, query, top_k * 10)

        def _member_of(row):
            assignees = json.loads(row["assignee_ids"] or "[]")
            return assignees[0] if assignees else UNASSIGNED

        def _is_cancelled(row):
            return (row.get("state_group") or "") == "cancelled"

        evidence = []
        for wid in ranked_ids:
            row = base.get(wid)
            if row is None:
                continue
            if _member_of(row) != member_id:
                continue
            if not include_cancelled and _is_cancelled(row):
                continue
            title = row["title"] or ""
            desc = row["description"] or ""
            evidence.append(
                {
                    "work_item_id": wid,
                    "title": title,
                    "excerpt": (desc or title)[:200],
                    "score": None,  # bm25 rank khong on dinh giua cac ban
                    "status": row["state_id"],
                }
            )
            if len(evidence) >= top_k:
                break

        expected = {
            wid for wid, row in base.items()
            if ((member_id == UNASSIGNED and not json.loads(
                    row["assignee_ids"] or "[]"))
                or member_id in json.loads(row["assignee_ids"] or "[]"))
            and (include_cancelled or not _is_cancelled(row))
        }
        completeness = {
            "complete": True,
            "indexed_member_items": len(expected),
            "snapshot_member_items": len(expected),
            "missing_work_item_ids": [],
            "reason": "FTS doc tren toan bo snapshot SQLite (khong tach index rieng)",
        }
        limitations = [
            "Dung SQLite FTS (tu khoa/bm25) thay vi embedding ngu nghia — "
            "ket qua kem nhay voi cach dien dat khac nhau; xem ADR-001.",
        ]
        if not evidence:
            limitations.append(
                "FTS khong tra ket qua cho member nay — khong loai ung vien "
                "vi thieu evidence (dac ta §5.6).")
        coverage = RetrievalCoverage.model_validate(
            {
                "read_complete": True,
                "members_with_evidence": 1 if evidence else 0,
                "members_attempted": 1,
                "source_counts": {"structured_fallback": len(evidence)},
                "limitations": limitations,
            }
        ).model_dump(mode="json")
        return {
            "backend": "sqlite_fts",
            "evidence_work_item_ids": [e["work_item_id"] for e in evidence],
            "evidence": evidence,
            "index_snapshot_at": meta.get("seeded_at"),
            "index_version": meta.get("snapshot_version"),
            "embedding_model": None,
            "completeness": completeness,
            "retrieval_coverage": coverage,
            "counts": {
                "members_attempted": 1,
                "members_with_evidence": 1 if evidence else 0,
                "source_counts": {"structured_fallback": len(evidence)},
            },
            "limitations": limitations,
        }
    finally:
        con.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="SQLite FTS fallback retrieval (WI-08).")
    parser.add_argument("--query", required=True)
    parser.add_argument("--project-id", default=DEFAULT_PROJECT_ID)
    parser.add_argument("--member-id", required=True)
    parser.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--include-cancelled", action="store_true")
    args = parser.parse_args(argv)
    if not _SHARED_CONFIG:
        print("[fts_fallback] CANH BAO: khong import duoc shared.config — "
              "dung fallback local (chi de test ngoai repo).", file=sys.stderr)
    result = retrieve_similar_work_evidence(
        args.project_id, args.member_id, args.query, top_k=args.top_k,
        db_path=args.db, include_cancelled=args.include_cancelled)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
