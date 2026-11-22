# -*- coding: utf-8 -*-
"""
WI-20 — f03/agent_adapter.py
============================
Adapter noi F03 (WI-08 + WI-12) vao Agent (PR #6) qua
`RecommenderPort` (SPEC §5, Contracts §4).

- Implement DUNG chu ky cua `RecommenderPort.recommend_assignees`:
  `recommend_assignees(self, request: RecommendAssigneesInput, *,
  timeout_s: float) -> ToolResult[Recommendation]`.
- KHONG import `agent/` (chua co tren nhanh feature/f03-rag vi PR #6
  chua merge): class nay khop port theo cau truc (structural
  typing), Agent chi can truyen instance vao `ToolDispatcher`
  thay cho `FakeRecommender` / None. Khong sua graph.py, tools.py.
- Ton trong timeout Agent truyen vao, nhung khong vuot qua ngan
  sach noi bo 45s cua F03 (`F03Budget`, mac dinh 45.0s).
- Loi trong F03 -> tra `ToolResult` loi ro rang (`status='ERROR'`,
  `error_code`, `data=None`), KHONG nem exception ra Agent,
  KHONG tra Recommendation gia.
- Mac dinh `llm_mode="auto"` (khong co key -> MockRanker nhu WI-12),
  `backend="auto"` (Chroma, loi -> FTS). `backend="chroma"` chi dung
  Chroma, loi phai bao loi chu khong lang le roi ve FTS.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from f03.recommend import F03Budget, recommend_assignees as _f03_recommend
from shared.contracts import ErrorCode, ToolResult
from shared.models import Recommendation, RecommendAssigneesInput

F03_MAX_TIMEOUT_S = 45.0
TOOL_NAME = "recommend_assignees"


class F03RecommenderAdapter:
    """RecommenderPort that, boc F03 (WI-08 + WI-12).

    Tham so khoi tao deu tuy chon de test de dang:
    - `store`: F03Store da nap san (None -> F03 tu `load_store`).
    - `llm_client`: client xep hang tuy chon (None -> theo llm_mode).
    - `llm_mode`: "auto" (mac dinh) / "mock" / "claude".
    - `backend`: "auto" (mac dinh) / "chroma" / "fts".
    """

    def __init__(self, *, store=None, llm_client=None,
                 llm_mode: str = "auto", backend: str = "auto"):
        self._store = store
        self._llm_client = llm_client
        self._llm_mode = llm_mode
        self._backend = backend

    def recommend_assignees(
        self,
        request: RecommendAssigneesInput,
        *,
        timeout_s: float,
    ) -> ToolResult[Recommendation]:
        # F03 tu quan ngan sach 45s; lay min(timeout Agent, 45s).
        try:
            budget_s = float(timeout_s)
        except (TypeError, ValueError):
            budget_s = F03_MAX_TIMEOUT_S
        budget_s = max(0.0, min(budget_s, F03_MAX_TIMEOUT_S))

        try:
            rec = _f03_recommend(
                request,
                store=self._store,
                llm_client=self._llm_client,
                llm_mode=self._llm_mode,
                backend=self._backend,
                budget=F03Budget(timeout_s=budget_s),
            )
        except Exception:  # noqa: BLE001 — F03 khong duoc lam hong Agent
            return ToolResult[Any](
                tool_name=TOOL_NAME,
                call_id=request.request_id,
                status="ERROR",
                read_complete=False,
                error_code=ErrorCode.UPSTREAM_ERROR,
                observed_at=datetime.now(timezone.utc),
            )
        return ToolResult[Recommendation](
            tool_name=TOOL_NAME,
            call_id=request.request_id,
            status="SUCCESS",
            data=rec,
            read_complete=True,
            provenance="f03",
            observed_at=datetime.now(timezone.utc),
        )
