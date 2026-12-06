# -*- coding: utf-8 -*-
"""
WI-08 — canonical.py
====================
Quy tac dong goi du lieu F03 DUNG CHUNG cho seed, Chroma, FTS va
snapshot verification. Moi noi phai goi ham o day, khong tu ghep chuoi.

1. ID Chroma (B1): ma hoa JSON mang [project_id, work_item_id]
   (ensure_ascii) co tien to phien ban. Khong nhap nhang voi bat ky ky
   tu nao trong ID (':' , '::', Unicode...) va khoi phuc duoc.
   Truoc day 'p::'+'w' lam 'proj:'+'X' == 'proj'+':X'.

2. source_hash cua Work Item (B2, D11): SHA-256 (qua
   shared.hashing.compute_source_hash) cua JCS({"title", "description"})
   sau khi chuan hoa NFC + LF tung truong. Ranh gioi truong duoc giu
   trong JSON nen ('Alpha', 'Beta\\nGamma') != ('Alpha\\nBeta', 'Gamma').
   description None va "" la cung noi dung (khong co mo ta).
   Dinh dang ket qua giu nguyen: 64 ky tu hex (Sha256Hex).
"""

from __future__ import annotations

import json

from shared.hashing import canonical_json, compute_source_hash, \
    normalize_source_text

CHROMA_ID_PREFIX = "wi2:"


def chroma_doc_id(project_id: str, work_item_id: str) -> str:
    """ID Chroma khong nhap nhang, khoi phuc duoc (parse_chroma_doc_id)."""
    return CHROMA_ID_PREFIX + json.dumps(
        [project_id, work_item_id], ensure_ascii=True,
        separators=(",", ":"))


def parse_chroma_doc_id(doc_id: str):
    """-> (project_id, work_item_id) hoac None neu khong phai ID hop le
    cua phien ban hien tai (vd ID legacy 'p::w' hoac 'w')."""
    if not isinstance(doc_id, str) or not doc_id.startswith(CHROMA_ID_PREFIX):
        return None
    try:
        value = json.loads(doc_id[len(CHROMA_ID_PREFIX):])
    except json.JSONDecodeError:
        return None
    if (isinstance(value, list) and len(value) == 2
            and all(isinstance(x, str) for x in value)
            and chroma_doc_id(*value) == doc_id):
        return value[0], value[1]
    return None


def canonical_work_item_text(title, description) -> str:
    """Payload chuan (JCS) cua noi dung Work Item dung de hash."""
    return canonical_json({
        "description": normalize_source_text(description or ""),
        "title": normalize_source_text(title or ""),
    }).decode("utf-8")


def work_item_source_hash(title, description) -> str:
    """D11 source_hash cua Work Item — dung o MOI noi trong F03."""
    return compute_source_hash(canonical_work_item_text(title, description))
