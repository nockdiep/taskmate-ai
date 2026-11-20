# -*- coding: utf-8 -*-
"""F03 — Du lieu + RAG index Chroma (WI-08) + Hybrid ranking (WI-12).

Noi dung cua f03/:
  - seed_f03.py     — seed SQLite + snapshot JSON tu Excel WI-03
  - rag_index.py    — build Chroma index + retrieve_similar_work_evidence
  - fts_fallback.py — SQLite FTS fallback khi Chroma khong kha dung
  - llm_client.py   — MockRanker (duong chinh, deterministic) +
                      ClaudeClient (tuy chon, can LLM_API_KEY)
  - recommend.py    — recommend_assignees: Hybrid F03 (WI-12)

Khong goi Plane API (USE_MOCK_PLANE=true, seed_demo). F03 chi de
xuat — khong ghi Plane, khong tu sua nguoi da duoc chi dinh.
"""

__all__ = ["seed_f03", "rag_index", "fts_fallback", "llm_client",
           "recommend"]
