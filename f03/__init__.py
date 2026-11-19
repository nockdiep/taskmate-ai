# -*- coding: utf-8 -*-
"""F03 — Du lieu + RAG index Chroma (WI-08).

Noi dung dau tien cua f03/ (truoc day chi co .gitkeep):
  - seed_f03.py     — seed SQLite + snapshot JSON tu Excel WI-03
  - rag_index.py    — build Chroma index + retrieve_similar_work_evidence
  - fts_fallback.py — SQLite FTS fallback khi Chroma khong kha dung

Khong co LLM ranking (recommend_assignees) — buoc tiep theo, xem
README_WI08.md. Khong goi Plane API (USE_MOCK_PLANE=true, seed_demo).
"""

__all__ = ["seed_f03", "rag_index", "fts_fallback"]
