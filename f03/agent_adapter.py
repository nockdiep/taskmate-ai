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
- F03 chay xong nhung du lieu chua du (data_complete=false hoac
  retrieval_coverage.read_complete=false) -> `status='INCOMPLETE'`,
  `read_complete=False`, VAN kem Recommendation (khong error_code).
- Ranker LLM loi/timeout -> ERROR LLM_UNAVAILABLE/TIMEOUT (SPEC §0.1; KHONG MockRanker thay the); output ranker
  sai schema -> ERROR VALIDATION_FAILED. Recommendation co ref sai van tra ve nguyen ven de F07
  verify_recommendation o duong Agent REJECT truoc Review (SPEC §5.4 buoc 6, §5.7, A23).
- Mac dinh dung Claude; mock chi dung khi chon tuong minh cho test,
  `backend="auto"` (Chroma, loi -> FTS). `backend="chroma"` chi dung
  Chroma, loi phai bao loi chu khong lang le roi ve FTS.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from time import monotonic
from typing import Any

from f03.plane_source import load_store_from_plane
from f03.llm_client import LLMKeyMissingError
from f03.recommend import (F03Budget, F03OutputRejectedError, F03RankerUnavailableError,
                           recommend_assignees as _f03_recommend)
from shared.contracts import ErrorCode, ToolResult
from shared.models import Recommendation, RecommendAssigneesInput

logger = logging.getLogger(__name__)

F03_MAX_TIMEOUT_S = 45.0
TOOL_NAME = "recommend_assignees"


class F03RecommenderAdapter:
    """RecommenderPort that, boc F03 (WI-08 + WI-12).

    Tham so khoi tao deu tuy chon de test de dang:
    - `store`: F03Store da nap san (None -> F03 tu `load_store`).
    - `llm_client`: client xep hang tuy chon (None -> theo llm_mode).
    - `llm_mode`: "claude" (default, including "auto") / "mock" (offline).
    - `backend`: "auto" (mac dinh) / "chroma" / "fts".
    """

    def __init__(self, *, store=None, llm_client=None,
                 llm_mode: str = "claude", backend: str = "auto",
                 plane=None, skill_db_path=None, now=None):
        """plane: PlaneReadPort (khop cau truc) — neu co va khong truyen
        `store`, moi request dung F03Store tu Plane READ cua DUNG project
        (f03.plane_source, §5.2) thay cho snapshot seed. skill_db_path:
        SQLite co bang skill_profiles (tuy chon). now: callable tra
        datetime co mui gio (test co dinh duoc ngay)."""
        self._store = store
        self._llm_client = llm_client
        if llm_mode not in ("claude", "auto", "mock"):
            raise ValueError("Unknown F03 ranker mode")
        self._llm_mode = llm_mode
        self._backend = backend
        self._plane = plane
        self._skill_db_path = skill_db_path
        self._now = now or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def _error(request: RecommendAssigneesInput, code: ErrorCode, *, provenance: str = "f03") -> ToolResult[Any]:
        return ToolResult[Any](
            tool_name=TOOL_NAME,
            call_id=request.request_id,
            status="ERROR",
            read_complete=False,
            error_code=code,
            provenance=provenance,
            observed_at=datetime.now(timezone.utc),
        )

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
            store = self._store
            if store is None and self._plane is not None:
                # Doc Plane nam TRONG ngan sach 45s cua F03 (§3.2).
                deadline = monotonic() + budget_s
                store = load_store_from_plane(
                    self._plane, request.project_id, now=self._now(),
                    timeout_s=max(0.001, budget_s),
                    skill_db_path=self._skill_db_path)
                budget_s = deadline - monotonic()
                if budget_s <= 0:
                    return self._error(request, ErrorCode.TIMEOUT)
            rec = _f03_recommend(
                request,
                store=store,
                llm_client=self._llm_client,
                llm_mode=self._llm_mode,
                backend=self._backend,
                budget=F03Budget(timeout_s=budget_s),
            )
        except LLMKeyMissingError:
            return self._error(request, ErrorCode.LLM_UNAVAILABLE)
        except F03RankerUnavailableError as exc:
            # SPEC §0.1: LLM loi/timeout -> loi ro rang, KHONG MockRanker thay the (khong co Recommendation gia).
            # Chan doan an toan (loai loi, HTTP status, loai content block) — khong prompt/response/token/key.
            logger.warning("F03 ranker unavailable: request_id=%s code=%s diagnostic=%s",
                           request.request_id, exc.code, exc.diagnostic)
            return self._error(request, ErrorCode(exc.code), provenance="f03.ranker")
        except F03OutputRejectedError as exc:
            # SPEC §5.4 buoc 6 / §5.7: output ranker sai schema -> reject, khong sua ngam.
            # Chan doan an toan: stage, reason_code, field_path, policy_rule_ids, stop_reason/output_tokens/text_length
            # (phan biet output bi cat voi sai schema) — khong prompt/response/thinking/gia tri field/token/key.
            logger.warning("F03 output rejected: request_id=%s code=%s diagnostic=%s",
                           request.request_id, ErrorCode.VALIDATION_FAILED.value, exc.diagnostic)
            return self._error(request, ErrorCode.VALIDATION_FAILED)
        except Exception:  # noqa: BLE001 — F03 khong duoc lam hong Agent
            return self._error(request, ErrorCode.UPSTREAM_ERROR)
        # read_complete phan anh trung thuc do day du cua F03: data_complete (ho
        # so/lich su/workload + du member) VA retrieval_coverage.read_complete.
        # Thieu -> INCOMPLETE (contract: SUCCESS bat buoc read_complete=True) nhung
        # VAN mang Recommendation, khong error_code: day la "du lieu chua du"
        # (vd. ung vien INSUFFICIENT_DATA), khong phai loi tool. Agent coi
        # recommend_assignees INCOMPLETE la goi y hop le (agent.routing.is_read_failure).
        complete = bool(rec.data_complete and rec.retrieval_coverage.read_complete)
        return ToolResult[Recommendation](
            tool_name=TOOL_NAME,
            call_id=request.request_id,
            status="SUCCESS" if complete else "INCOMPLETE",
            data=rec,
            read_complete=complete,
            provenance="f03",
            observed_at=datetime.now(timezone.utc),
        )
