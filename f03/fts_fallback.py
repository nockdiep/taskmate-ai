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

try:
    from .canonical import work_item_source_hash
except ImportError:  # chay truc tiep: python f03/fts_fallback.py
    from canonical import work_item_source_hash  # type: ignore[no-redef]

DEFAULT_PROJECT_ID = "proj-minishop-dev"
DEFAULT_TOP_K = 5
UNASSIGNED = "unassigned"


MAX_TOP_K = 50


def default_db_path() -> Path:
    return Path(get_settings().sqlite_db_path)


def member_keys(assignee_ids) -> list[str]:
    """Tat ca member ma Work Item thuoc ve. D17: READ giu nguyen lich
    su NHIEU assignee tu Plane — moi assignee deu thay duoc evidence,
    khong chi assignee dau tien. Chua giao -> ['unassigned']."""
    keys = [a for a in (assignee_ids or []) if a]
    return list(dict.fromkeys(keys)) or [UNASSIGNED]


def member_matches(assignee_ids, member_id: str) -> bool:
    """Quy tac loc member DUNG CHUNG cho Chroma + FTS + completeness."""
    return member_id in member_keys(assignee_ids)


def item_source_hash(item) -> str:
    """D11 hash cua Work Item theo quy tac chung f03.canonical (JCS
    {title, description} — giu ranh gioi truong, B2)."""
    return work_item_source_hash(item.get("title"), item.get("description"))


def validate_query_args(project_id, member_id, query, top_k) -> None:
    """Tu choi tham so khong hop le thay vi tra 'evidence' vo nghia."""
    for name, value in (("project_id", project_id),
                        ("member_id", member_id), ("query", query)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} phai la chuoi khong rong")
    if isinstance(top_k, bool) or not isinstance(top_k, int) \
            or not 1 <= top_k <= MAX_TOP_K:
        raise ValueError(f"top_k phai la so nguyen 1..{MAX_TOP_K}")


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    """Mo SQLite CHI DOC: khong tao file rong khi duong dan sai, khong
    the sua du lieu nguon tu duong retrieval."""
    db_path = Path(db_path)
    if not db_path.is_file():
        raise FileNotFoundError(f"SQLite DB khong ton tai: {db_path}")
    return sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)


def _fts_match_expression(query: str) -> str:
    """'kiem thu guardrail' -> '"kiem" OR "thu" OR "guardrail"'.
    Chi giu tu co chu cai/so (unicode); bo dau ngoac kep trong tu."""
    words = re.findall(r"[\wÀ-ỹ]+", query or "", flags=re.UNICODE)
    words = [w.replace('"', "") for w in words if w.strip()]
    if not words:
        return ""
    return " OR ".join(f'"{w}"' for w in words)


def _like_fallback(con: sqlite3.Connection, query: str):
    """Khi MATCH loi cu phap: tim LIKE tren title/description.
    Khong LIMIT o day — loc project/member xay ra sau, LIMIT som se
    lam mat evidence cua member co thu hang thap tren toan bang."""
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
        f"WHERE {like_sql} ORDER BY work_item_id",
        params,
    ).fetchall()
    return [r[0] for r in rows]


def retrieve_similar_work_evidence(
    project_id: str,
    member_id: str,
    query: str,
    top_k: int = DEFAULT_TOP_K,
    db_path: Path | None = None,
    include_cancelled: bool = False,
    expected_hashes: dict | None = None,
) -> dict:
    """Cung dang tra ve nhu ban Chroma: evidence_work_item_ids,
    evidence (id/title/excerpt/score), index_snapshot_at, completeness,
    retrieval_coverage, counts, limitations. backend='sqlite_fts'.

    expected_hashes: {work_item_id: source_hash} cua member trong
    snapshot JSON da xac minh (do rag_index truyen khi fallback). Neu
    co, chi tra evidence co trong snapshot VA cung noi dung (hash)."""
    validate_query_args(project_id, member_id, query, top_k)
    db_path = Path(db_path) if db_path else default_db_path()
    con = _connect_readonly(db_path)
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
                    "ORDER BY rank, work_item_id",
                    (match_expr,),
                ).fetchall()
                ranked_ids = [r["work_item_id"] for r in rows]
            except sqlite3.OperationalError:
                ranked_ids = _like_fallback(con, query)
        else:
            ranked_ids = _like_fallback(con, query)

        def _in_scope(row):
            return member_matches(json.loads(row["assignee_ids"] or "[]"),
                                  member_id)

        def _is_cancelled(row):
            return (row.get("state_group") or "") == "cancelled"

        # --- Toan ven (B3/N9): KHONG tin cot source_hash hay su ton tai
        # cua dong FTS; tinh lai hash tu text va so noi dung FTS. Chi doc,
        # khong sua du lieu (retrieval read-only).
        row_hash = {wid: work_item_source_hash(row["title"],
                                               row["description"])
                    for wid, row in base.items()}
        corrupt = {wid for wid, row in base.items()
                   if row["source_hash"] != row_hash[wid]}
        fts_rows: dict = {}
        for r in con.execute("SELECT work_item_id, title, description "
                             "FROM work_item_evidence_fts"):
            fts_rows.setdefault(r[0], []).append(
                work_item_source_hash(r[1], r[2]))
        fts_ids = set(fts_rows)
        # Dong FTS trung hoac text khac bang evidence -> index stale.
        index_stale = {wid for wid in base
                       if wid in fts_rows
                       and (len(fts_rows[wid]) != 1
                            or fts_rows[wid][0] != row_hash[wid])}

        def _verified(wid):
            if wid in corrupt or wid in index_stale:
                return False
            if expected_hashes is None:
                return True
            return expected_hashes.get(wid) == row_hash[wid]

        evidence = []
        dropped = []
        for wid in dict.fromkeys(ranked_ids):  # dong FTS trung -> 1 lan
            row = base.get(wid)
            if row is None:
                continue
            if not _in_scope(row):
                continue
            if not include_cancelled and _is_cancelled(row):
                continue
            if not _verified(wid):
                dropped.append(wid)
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
                    "source_hash": row_hash[wid],
                }
            )
            if len(evidence) >= top_k:
                break

        sqlite_member = {
            wid: row_hash[wid] for wid, row in base.items()
            if _in_scope(row)
            and (include_cancelled or not _is_cancelled(row))
        }
        # N4: bang FTS phai phu du moi dong cua work_item_evidence; dong
        # thieu trong FTS se khong bao gio duoc tim thay.
        authoritative = (expected_hashes if expected_hashes is not None
                         else sqlite_member)
        missing = sorted(w for w in authoritative
                         if w not in sqlite_member or w not in fts_ids)
        stale = sorted(w for w in sqlite_member if w not in authoritative)
        outdated = sorted(w for w in sqlite_member
                          if w in authoritative
                          and authoritative[w] != sqlite_member[w])
        idx_stale = sorted(w for w in sqlite_member if w in index_stale)
        corrupt_ids = sorted(w for w in sqlite_member if w in corrupt)
        # Leader (WI-08): SQLite/FTS KHONG phai authoritative snapshot ->
        # khong co snapshot JSON thi khong bao complete (nhat quan Chroma).
        verified = expected_hashes is not None
        reasons = []
        if not verified:
            reasons.append("chua doi chieu snapshot authoritative "
                           "(snapshot_path=None) — evidence chua xac minh")
        if missing:
            reasons.append(f"missing: {missing}")
        if stale:
            reasons.append(f"stale (khong co trong snapshot): {stale}")
        if outdated:
            reasons.append(f"outdated (noi dung khac snapshot): {outdated}")
        if idx_stale:
            reasons.append(f"index_stale (text FTS khac bang evidence / "
                           f"dong trung): {idx_stale}")
        if corrupt_ids:
            reasons.append(f"corrupt (cot source_hash khac noi dung): "
                           f"{corrupt_ids}")
        problems = missing or stale or outdated or idx_stale or corrupt_ids
        completeness = {
            "complete": verified and not problems,
            "verified_against_snapshot": verified,
            "indexed_member_items": len(
                sqlite_member.keys() & (fts_ids - index_stale)),
            "snapshot_member_items": len(authoritative),
            "missing_work_item_ids": missing,
            "stale_work_item_ids": stale,
            "outdated_work_item_ids": outdated,
            "index_stale_work_item_ids": idx_stale,
            "corrupt_work_item_ids": corrupt_ids,
            "reason": "; ".join(reasons) or "FTS khop snapshot JSON",
        }
        limitations = [
            "Dung SQLite FTS (tu khoa/bm25) thay vi embedding ngu nghia — "
            "ket qua kem nhay voi cach dien dat khac nhau; xem ADR-001.",
        ]
        if dropped:
            limitations.append(
                f"Da loai evidence FTS khong khop snapshot: {sorted(dropped)}")
        if not verified:
            limitations.append(
                "Evidence FTS chua duoc xac minh voi snapshot (khong truyen "
                "snapshot_path) — SQLite FTS khong phai snapshot "
                "authoritative; khong coi la day du.")
        if problems:
            limitations.append(
                f"Retrieval FTS chua day du: {completeness['reason']}")
        if not evidence:
            limitations.append(
                "FTS khong tra ket qua cho member nay — khong loai ung vien "
                "vi thieu evidence (dac ta §5.6).")
        coverage = RetrievalCoverage.model_validate(
            {
                "read_complete": completeness["complete"],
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
