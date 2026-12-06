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

import dataclasses
import logging
import re
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from time import monotonic, perf_counter
from typing import Any

from f03.plane_source import PLANE_SOURCE_VERSION, load_store_from_plane
from f03.llm_client import RANKER_PROMPT_VERSION, LLMKeyMissingError
from f03.recommend import (F03Budget, F03OutputRejectedError, F03RankerUnavailableError,
                           recommend_assignees as _f03_recommend)
from shared.contracts import ErrorCode, ToolResult
from shared.errors import default_retryable
from shared.models import Recommendation, RecommendAssigneesInput

logger = logging.getLogger(__name__)

F03_MAX_TIMEOUT_S = 45.0
# B1 — moi gia tri duoi day nam TRONG han chot chung cua lan goi F03 (khong cong them thoi gian):
CACHE_MAX_AGE_S = 60.0         # B1: TTL toi da 60s, chi trong cung run + actor
_MAX_CACHE_ENTRIES = 32
READ_RETRY_MIN_S = 5.0         # chi doc lai khi con it nhat chung nay thoi gian chung
REQUEST_SYNC_BUDGET_S = 3.0    # tran dong bo index trong request (phan con lai -> worker nen)
RANKER_RESERVE_S = 26.0        # doc lai Plane / dong bo index phai chua lai it nhat chung nay cho ranker LLM
#                                (= latency ranker lon nhat do duoc o Quick Eval live 2026-11-24: 26.0 s)
TOOL_NAME = "recommend_assignees"
F03_DIAGNOSTIC_VERSION = "f03-diag-v1"
_MAX_KEPT_DIAGNOSTICS = 256

# ---------------------------------------------------------------------------- chan doan an toan (A1)
# CHI cac khoa duoi day duoc luu/truyen (whitelist); gia tri: so/bool/None, chuoi ngan da loc ky tu, list chuoi
# ngan, hoac dict con cung whitelist. Khong bao gio co prompt, response, rationale, thinking, gia tri field do LLM
# sinh, token hay API key (cac stage cua F03 da khong dua chung vao diagnostic; lop nay la hang rao thu hai).
_DIAG_SCALAR_KEYS = frozenset({
    "stage", "reason_code", "field_path", "stop_reason", "output_tokens", "http_status", "text_length",
    "error_type", "attempts", "retried_after", "json_error", "json_error_pos", "candidate_count", "value_type",
    "case_or_space_mismatch", "in_evaluated_member_ids", "reason_type", "ranking_status", "members_eligible",
    "members_evaluated", "members_ranked_input", "members_without_basis", "candidates", "retrieval_complete",
    "data_complete", "ranker", "outcome", "error_code", "latency_ms", "diagnostic_version",
    "ranker_prompt_version", "plane_source_version", "llm_calls", "llm_ms", "cost_complete",
    # Do luong chi phi/thoi gian (khong noi dung): token gom cache, model, effort, chi phi UOC TINH
    "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "model", "effort", "est_cost_usd",
})
_DIAG_LIST_KEYS = frozenset({"content_types", "policy_rule_ids"})
_DIAG_RECORD_LIST_KEYS = {
    "api_calls": frozenset({"model", "effort", "latency_ms", "input_tokens", "output_tokens",
                            "cache_read_input_tokens", "cache_creation_input_tokens", "est_cost_usd"}),
    "f07_errors": frozenset({"policy_rule_id", "error_code", "safe_message", "field", "reason", "source"}),
    "schema_errors": frozenset({"field_path", "error_type", "message"}),
}
_DIAG_DICT_KEYS = {
    "plane_read": frozenset({"members_complete", "members_error", "members_read", "eligible_members",
                             "work_items_complete", "work_items_error", "work_items_read", "skill_store",
                             "source", "read_at", "age_ms", "read_attempts"}),
    "index": frozenset({"status", "fts", "chroma", "upserted", "deleted", "pending", "deletions_deferred",
                        "duration_ms", "reason"}),
}
_SAFE_TEXT = re.compile(r"[^\w .,:;/()\[\]#'=+\-…]", re.UNICODE)


def _clean_value(value: Any, limit: int = 120) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _SAFE_TEXT.sub("", value)[:limit]
    return None


def safe_diagnostic(raw: dict | None) -> dict[str, Any]:
    """Loc chan doan theo whitelist (dung cho log, trace va ContractError.details)."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key, value in raw.items():
        if key in _DIAG_SCALAR_KEYS:
            cleaned = _clean_value(value)
            if cleaned is not None or value is None:
                out[key] = cleaned
        elif key in _DIAG_LIST_KEYS and isinstance(value, (list, tuple)):
            out[key] = [v for v in (_clean_value(x, 60) for x in value[:10]) if isinstance(v, str)]
        elif key in _DIAG_RECORD_LIST_KEYS and isinstance(value, (list, tuple)):
            allowed = _DIAG_RECORD_LIST_KEYS[key]
            out[key] = [{k: _clean_value(v) for k, v in rec.items() if k in allowed}
                        for rec in value[:10] if isinstance(rec, dict)]
        elif key in _DIAG_DICT_KEYS and isinstance(value, dict):
            allowed = _DIAG_DICT_KEYS[key]
            out[key] = {k: _clean_value(v) for k, v in value.items() if k in allowed}
    return out


class F03RecommenderAdapter:
    """RecommenderPort that, boc F03 (WI-08 + WI-12).

    Tham so khoi tao deu tuy chon de test de dang:
    - `store`: F03Store da nap san (None -> F03 tu `load_store`).
    - `llm_client`: client xep hang tuy chon (None -> theo llm_mode).
    - `llm_mode`: "claude" (default, including "auto") / "mock" (offline). "claude"/"auto" = ranker LLM THAT
      theo LLM_PROVIDER (anthropic -> ClaudeClient, gemini -> GeminiClient); ten "claude" giu de tuong thich.
    - `backend`: "auto" (mac dinh) / "chroma" / "fts".
    """

    def __init__(self, *, store=None, llm_client=None,
                 llm_mode: str = "claude", backend: str = "auto",
                 plane=None, skill_db_path=None, now=None, live_index=None):
        """plane: PlaneReadPort (khop cau truc) — neu co va khong truyen
        `store`, moi request dung F03Store tu Plane READ cua DUNG project
        (f03.plane_source, §5.2) thay cho snapshot seed. skill_db_path:
        SQLite co bang skill_profiles (tuy chon). now: callable tra
        datetime co mui gio (test co dinh duoc ngay). live_index:
        f03.index_sync.LiveIndex (B2) — dong bo tang dan + truy xuat hybrid."""
        self._store = store
        self._llm_client = llm_client
        if llm_mode not in ("claude", "auto", "mock"):
            raise ValueError("Unknown F03 ranker mode")
        self._llm_mode = llm_mode
        self._backend = backend
        self._plane = plane
        self._skill_db_path = skill_db_path
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._live_index = live_index
        self._diagnostics: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._diag_lock = threading.Lock()
        self._cache: OrderedDict[tuple[str, str], tuple[Any, float]] = OrderedDict()
        self._cache_lock = threading.Lock()

    # ------------------------------------------------------------------ Plane READ: cache theo run + retry (B1)

    @staticmethod
    def _read_complete(store) -> bool:
        rs = getattr(store, "read_status", None) or {}
        return rs.get("members_complete") is True and rs.get("work_items_complete") is True

    @staticmethod
    def _read_retryable(store) -> bool:
        """Lan doc thieu vi loi doc co the phuc hoi (TIMEOUT / RATE_LIMITED / UPSTREAM_ERROR / PAGINATION_INCOMPLETE,
        theo shared.errors.default_retryable). FORBIDDEN/AUTH/SCOPE... khong retry."""
        rs = getattr(store, "read_status", None) or {}
        for complete_key, error_key in (("members_complete", "members_error"),
                                        ("work_items_complete", "work_items_error")):
            if rs.get(complete_key) is False:
                try:
                    if default_retryable(ErrorCode(rs.get(error_key) or "UPSTREAM_ERROR"), is_write=False):
                        return True
                except ValueError:
                    continue
        return False

    def _plane_store(self, request: RecommendAssigneesInput, deadline: float, budget_s: float,
                     cache_scope: str | None) -> tuple[Any, dict[str, Any]]:
        """F03Store tu Plane READ. Cache CHI trong cung (run + actor) va project, CHI lan doc day du, toi da
        CACHE_MAX_AGE_S; doc thieu khong bao gio duoc cache. Doc thieu do loi co the phuc hoi -> doc lai MOT lan
        neu con du thoi gian chung. Moi lan doc dung deadline chung (khong cap them thoi gian)."""
        key = (cache_scope, request.project_id) if cache_scope else None
        if key is not None:
            with self._cache_lock:
                hit = self._cache.get(key)
            if hit is not None:
                age = monotonic() - hit[1]
                if 0 <= age <= CACHE_MAX_AGE_S:
                    return hit[0], {"source": "cache", "read_at": str(hit[0].snapshot_at),
                                    "age_ms": int(round(age * 1000)), "read_attempts": 0}
                with self._cache_lock:
                    self._cache.pop(key, None)

        def read():
            return load_store_from_plane(self._plane, request.project_id, now=self._now(),
                                         timeout_s=max(0.001, budget_s), skill_db_path=self._skill_db_path,
                                         deadline=deadline, cache_scope=cache_scope)
        store = read()
        attempts = 1
        # Doc lai chi khi van con du cho lan doc lai VA phan du tru cua ranker (khong de retry doc an mat ranker).
        if self._read_retryable(store) and deadline - monotonic() > READ_RETRY_MIN_S + RANKER_RESERVE_S:
            store = read()
            attempts = 2
        if key is not None and self._read_complete(store):
            with self._cache_lock:
                self._cache[key] = (store, monotonic())
                while len(self._cache) > _MAX_CACHE_ENTRIES:
                    self._cache.popitem(last=False)
        return store, {"source": "fresh", "read_at": str(getattr(store, "snapshot_at", "") or ""), "age_ms": 0,
                       "read_attempts": attempts}

    def _sync_index(self, store, deadline: float) -> Any:
        """Dong bo tang dan index Live trong request, KHONG an vao phan thoi gian danh cho ranker (RANKER_RESERVE_S).
        Gan index (du dong bo xong hay chua) vao BAN SAO store de truy xuat — moi ket qua deu doi chieu hash Plane."""
        if self._live_index is None or getattr(store, "source", "") != "plane":
            return store
        from f03.index_sync import SyncResult
        now = monotonic()
        sync_deadline = min(now + REQUEST_SYNC_BUDGET_S, deadline - RANKER_RESERVE_S)
        if sync_deadline > now:
            res = self._live_index.sync(store, deadline=sync_deadline)
        else:
            res = SyncResult("SKIPPED", reason="no_budget_reserved_for_ranker")
        return dataclasses.replace(store, live_index=self._live_index, index_status=res.as_dict())

    # ------------------------------------------------------------------ chan doan (A1)

    def pop_diagnostic(self, request_id: str) -> dict[str, Any] | None:
        """Chan doan an toan cua lan goi co request_id nay (lay MOT lan). Khong thuoc RecommenderPort: Agent goi
        tuy chon (duck typing) de luu vao trace / ContractError.details — khong doi shared contract."""
        with self._diag_lock:
            return self._diagnostics.pop(request_id, None)

    def _record(self, request: RecommendAssigneesInput, started: float, outcome: str, raw: dict | None,
                store=None) -> dict[str, Any]:
        diag = safe_diagnostic({
            **(raw or {}),
            "outcome": outcome,
            "latency_ms": int(round((perf_counter() - started) * 1000)),
            "diagnostic_version": F03_DIAGNOSTIC_VERSION,
            "ranker_prompt_version": RANKER_PROMPT_VERSION,
            "plane_source_version": PLANE_SOURCE_VERSION if (store is not None
                                                             and getattr(store, "source", "") == "plane") else None,
            **({"plane_read": dict(store.read_status)} if store is not None and getattr(store, "read_status", None)
               else {}),
            **({"index": dict(store.index_status)} if store is not None and getattr(store, "index_status", None)
               else {}),
        })
        with self._diag_lock:
            self._diagnostics[request.request_id] = diag
            while len(self._diagnostics) > _MAX_KEPT_DIAGNOSTICS:
                self._diagnostics.popitem(last=False)
        return diag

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
        """RecommenderPort (chu ky giu nguyen): khong co pham vi run -> khong dung cache doc Plane."""
        return self._recommend(request, timeout_s=timeout_s, cache_scope=None)

    def recommend_assignees_scoped(self, request: RecommendAssigneesInput, *, timeout_s: float,
                                   cache_scope: str) -> ToolResult[Recommendation]:
        """Nhu recommend_assignees, kem cache_scope (run + actor) do Agent cap (B1). Phuong thuc tuy chon, KHONG
        thuoc RecommenderPort: Agent chi goi khi adapter co phuong thuc nay."""
        return self._recommend(request, timeout_s=timeout_s, cache_scope=cache_scope or None)

    def recommend_assignees_for_members(self, request: RecommendAssigneesInput, *, timeout_s: float,
                                        cache_scope: str | None, member_ids: frozenset[str]) -> ToolResult[Recommendation]:
        return self._recommend(request, timeout_s=timeout_s, cache_scope=cache_scope, member_ids=member_ids)

    def _recommend(
        self,
        request: RecommendAssigneesInput,
        *,
        timeout_s: float,
        cache_scope: str | None,
        member_ids: frozenset[str] | None = None,
    ) -> ToolResult[Recommendation]:
        """timeout_s: thoi gian F03 con lai do Agent cap (tran F03_MAX_TIMEOUT_S). MOT han chot chung cho doc Plane,
        doc lai, dong bo index, truy xuat va ranker — khong thanh phan nao tu dung lai timeout rieng.
        cache_scope: khoa (run + actor) do Agent cap; None -> khong dung cache."""
        # F03 tu quan ngan sach 45s; lay min(timeout Agent, 45s).
        try:
            budget_s = float(timeout_s)
        except (TypeError, ValueError):
            budget_s = F03_MAX_TIMEOUT_S
        budget_s = max(0.0, min(budget_s, F03_MAX_TIMEOUT_S))

        started = perf_counter()  # do latency (dong ho rieng, khong dung chung voi han chot)
        store = self._store
        run_diag: dict[str, Any] = {}
        try:
            if store is None and self._plane is not None:
                # Doc Plane nam TRONG ngan sach 45s cua F03 (§3.2).
                deadline = monotonic() + budget_s
                store, read_info = self._plane_store(request, deadline, budget_s, cache_scope)
                if dataclasses.is_dataclass(store):
                    # Ban sao rieng cua request (store trong cache khong bi sua): nguon/thoi diem/tuoi du lieu.
                    store = dataclasses.replace(store, read_status={**(store.read_status or {}), **read_info})
                store = self._sync_index(store, deadline)
                budget_s = deadline - monotonic()
                if budget_s <= 0:
                    self._record(request, started, ErrorCode.TIMEOUT.value,
                                 {"stage": "plane_read", "reason_code": "budget_exhausted_after_read"}, store)
                    return self._error(request, ErrorCode.TIMEOUT)
            rec = _f03_recommend(
                request,
                store=store,
                llm_client=self._llm_client,
                llm_mode=self._llm_mode,
                backend=self._backend,
                budget=F03Budget(timeout_s=budget_s),
                diagnostics=run_diag,
                **({'member_ids': member_ids} if member_ids is not None else {}),
            )
        except LLMKeyMissingError:
            self._record(request, started, ErrorCode.LLM_UNAVAILABLE.value,
                         {"stage": "ranker_setup", "reason_code": "llm_key_missing"}, store)
            return self._error(request, ErrorCode.LLM_UNAVAILABLE)
        except F03RankerUnavailableError as exc:
            # SPEC §0.1: LLM loi/timeout -> loi ro rang, KHONG MockRanker thay the (khong co Recommendation gia).
            # Chan doan an toan (loai loi, HTTP status, loai content block) — khong prompt/response/token/key.
            logger.warning("F03 ranker unavailable: request_id=%s code=%s diagnostic=%s",
                           request.request_id, exc.code, exc.diagnostic)
            self._record(request, started, exc.code, exc.diagnostic, store)
            return self._error(request, ErrorCode(exc.code), provenance="f03.ranker")
        except F03OutputRejectedError as exc:
            # SPEC §5.4 buoc 6 / §5.7: output ranker sai schema -> reject, khong sua ngam.
            # Chan doan an toan: stage, reason_code, field_path, policy_rule_ids, stop_reason/output_tokens/text_length
            # (phan biet output bi cat voi sai schema) — khong prompt/response/thinking/gia tri field/token/key.
            logger.warning("F03 output rejected: request_id=%s code=%s diagnostic=%s",
                           request.request_id, ErrorCode.VALIDATION_FAILED.value, exc.diagnostic)
            self._record(request, started, ErrorCode.VALIDATION_FAILED.value, exc.diagnostic, store)
            return self._error(request, ErrorCode.VALIDATION_FAILED)
        except Exception as exc:  # noqa: BLE001 — F03 khong duoc lam hong Agent
            # Chi ten lop loi (khong message: co the chua du lieu).
            logger.warning("F03 unexpected error: request_id=%s error_type=%s", request.request_id,
                           type(exc).__name__)
            self._record(request, started, ErrorCode.UPSTREAM_ERROR.value,
                         {"stage": "unexpected", "error_type": type(exc).__name__}, store)
            return self._error(request, ErrorCode.UPSTREAM_ERROR)
        # read_complete phan anh trung thuc do day du cua F03: data_complete (ho
        # so/lich su/workload + du member) VA retrieval_coverage.read_complete.
        # Thieu -> INCOMPLETE (contract: SUCCESS bat buoc read_complete=True) nhung
        # VAN mang Recommendation, khong error_code: day la "du lieu chua du"
        # (vd. ung vien INSUFFICIENT_DATA), khong phai loi tool. Agent coi
        # recommend_assignees INCOMPLETE la goi y hop le (agent.routing.is_read_failure).
        complete = bool(rec.data_complete and rec.retrieval_coverage.read_complete)
        self._record(request, started, "SUCCESS" if complete else "INCOMPLETE", run_diag, store)
        return ToolResult[Recommendation](
            tool_name=TOOL_NAME,
            call_id=request.request_id,
            status="SUCCESS" if complete else "INCOMPLETE",
            data=rec,
            read_complete=complete,
            provenance="f03",
            observed_at=datetime.now(timezone.utc),
        )
