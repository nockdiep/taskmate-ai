"""Test doubles cho WI-09 (KHÔNG phải adapter thật; mọi kết quả dựa trên chúng là MOCK, không phải integration PASS).

Dữ liệu trả về được dựng bằng DTO dùng chung của WI-06 (ToolResult, PaginatedResult, MemberSummary, ...),
nên Pydantic bảo đảm khớp contract. assert_plane_read_contract() là kit kiểm tra mà WI-07 có thể chạy lại
trên adapter thật của mình.
"""
from __future__ import annotations

import json
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from agent.ids import new_id
from agent.ports import LLMCall, LLMInvalidOutputError, LLMUnavailableError, LLMUsage
from agent.routing import RouterContext, RouterDecision
from shared.contracts import ToolResult
from shared.models import (
    EventEnvelope,
    ErrorCode,
    FitLevel,
    MemberSummary,
    PaginatedResult,
    PlaneRef,
    ProjectSummary,
    Recommendation,
    RecommendationCandidate,
    RecommendAssigneesInput,
    RetrievalCoverage,
    WorkItemDetail,
    WorkItemSummary,
    WorkloadSnapshot,
)

FIXTURE = Path(__file__).parent / 'fixtures_agent' / 'plane_snapshot_v1.json'
MODEL = 'claude-sonnet-5-5'
BASE_TIME = datetime(2026, 11, 19, 2, 0, tzinfo=timezone.utc)


def load_fixture() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding='utf-8'))


class FakeClock:
    def __init__(self, start: datetime = BASE_TIME):
        self._t = 0.0
        self._start = start
        self._lock = threading.Lock()
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        with self._lock:
            return self._t

    def now(self) -> datetime:
        with self._lock:
            return self._start + timedelta(seconds=self._t)

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._t += seconds

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.advance(seconds)


# ----------------------------------------------------------------------------- Plane READ giả


class FakePlaneRead:
    """Mock READ adapter theo D06: success, empty-complete, incomplete-pagination, forbidden, timeout.

    - errors[method]: danh sách ErrorCode trả lần lượt cho các lời gọi kế tiếp (rồi trở lại bình thường).
    - latency_s[method]: số giây đồng hồ giả tiến lên mỗi lời gọi (đo thời gian Agent).
    - block_s[method]: ngủ THẬT (giây) để kiểm tra timeout phía Agent.
    - page_size: phân trang cho list_members / search_work_items (next_cursor = offset).
    """

    def __init__(self, clock: FakeClock, data: dict[str, Any] | None = None, *, page_size: int = 100):
        self.clock = clock
        self.data = data or load_fixture()
        self.page_size = page_size
        self.errors: dict[str, list[ErrorCode]] = defaultdict(list)
        self.latency_s: dict[str, float] = {}
        self.block_s: dict[str, float] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.raise_on: set[str] = set()

    # -- tiện ích

    def _enter(self, method: str, kwargs: dict[str, Any]) -> ToolResult[Any] | None:
        self.calls.append((method, kwargs))
        if method in self.latency_s:
            self.clock.advance(self.latency_s[method])
        if method in self.block_s:
            time.sleep(self.block_s[method])
        if method in self.raise_on:
            raise RuntimeError('adapter crashed')
        if self.errors.get(method):
            code = self.errors[method].pop(0)
            return ToolResult[Any](tool_name=method, call_id='adapter', status='ERROR', read_complete=False,
                                   error_code=code, observed_at=self.clock.now())
        return None

    def _page(self, method: str, items: list[Any], cursor: str | None, ok_status: str = 'SUCCESS') -> ToolResult[Any]:
        start = int(cursor or 0)
        chunk = items[start:start + self.page_size]
        nxt = start + self.page_size
        complete = nxt >= len(items)
        page = PaginatedResult[Any](items=chunk, next_cursor=None if complete else str(nxt), complete=complete,
                                    fetched_at=self.clock.now(), provenance='MOCK:wi09-mock-v1')
        return ToolResult[Any](tool_name=method, call_id='adapter', status='SUCCESS' if complete else 'INCOMPLETE',
                               data=page, read_complete=complete, provenance='MOCK', observed_at=self.clock.now())

    def _scope(self, method: str, project_id: str) -> ToolResult[Any] | None:
        if project_id not in self.data['members']:
            return ToolResult[Any](tool_name=method, call_id='adapter', status='ERROR', read_complete=False,
                                   error_code=ErrorCode.NOT_FOUND, observed_at=self.clock.now())
        return None

    # -- contract §9.1

    def list_projects(self, *, actor_scope, page_cursor, timeout_s):
        if (r := self._enter('list_projects', {'actor_scope': actor_scope, 'page_cursor': page_cursor})):
            return r
        items = [ProjectSummary(project_id=p['project_id'], name=p['name'], provenance='MOCK', fetched_at=self.clock.now())
                 for p in self.data['projects']]
        return self._page('list_projects', items, page_cursor)

    def list_members(self, *, project_id, page_cursor, timeout_s):
        if (r := self._enter('list_members', {'project_id': project_id, 'page_cursor': page_cursor})) or (r := self._scope('list_members', project_id)):
            return r
        items = [MemberSummary(project_id=project_id, fetched_at=self.clock.now(), **m) for m in self.data['members'][project_id]]
        return self._page('list_members', items, page_cursor)

    def _work_items(self, project_id: str) -> list[dict[str, Any]]:
        return self.data['work_items'].get(project_id, [])

    def _summary(self, project_id: str, w: dict[str, Any], cls=WorkItemSummary, **extra):
        return cls(project_id=project_id, created_at=BASE_TIME - timedelta(days=30), updated_at=BASE_TIME - timedelta(days=1),
                   **{k: w.get(k) for k in ('work_item_id', 'title', 'description', 'state_id', 'priority',
                                            'due_date')},
                   assignee_ids=w.get('assignee_ids', []), **extra)

    def search_work_items(self, *, project_id, query, page_cursor, timeout_s):
        if (r := self._enter('search_work_items', {'project_id': project_id, 'query': query, 'page_cursor': page_cursor})) or (r := self._scope('search_work_items', project_id)):
            return r
        tokens = [t for t in (query or '').casefold().split() if len(t) > 2]
        rows = [w for w in self._work_items(project_id)
                if not tokens or any(t in (w['title'] + ' ' + (w.get('description') or '')).casefold() for t in tokens)]
        return self._page('search_work_items', [self._summary(project_id, w) for w in rows], page_cursor)

    def get_work_item(self, *, project_id, work_item_id, timeout_s):
        if (r := self._enter('get_work_item', {'project_id': project_id, 'work_item_id': work_item_id})) or (r := self._scope('get_work_item', project_id)):
            return r
        for w in self._work_items(project_id):
            if w['work_item_id'] == work_item_id:
                item = self._summary(project_id, w, WorkItemDetail, provenance='MOCK')
                return ToolResult[Any](tool_name='get_work_item', call_id='adapter', status='SUCCESS', data=item,
                                       read_complete=True, provenance='MOCK', observed_at=self.clock.now())
        return ToolResult[Any](tool_name='get_work_item', call_id='adapter', status='ERROR', read_complete=False,
                               error_code=ErrorCode.NOT_FOUND, observed_at=self.clock.now())

    def _refs(self, method: str, key: str, kind: str, project_id: str, page_cursor):
        if (r := self._enter(method, {'project_id': project_id, 'page_cursor': page_cursor})) or (r := self._scope(method, project_id)):
            return r
        items = [PlaneRef(id=x['id'], project_id=project_id, name=x['name'], kind=kind) for x in self.data[key].get(project_id, [])]
        return self._page(method, items, page_cursor)

    def list_cycles(self, *, project_id, page_cursor, timeout_s):
        return self._refs('list_cycles', 'cycles', 'CYCLE', project_id, page_cursor)

    def list_labels(self, *, project_id, page_cursor, timeout_s):
        return self._refs('list_labels', 'labels', 'LABEL', project_id, page_cursor)

    def list_states(self, *, project_id, page_cursor, timeout_s):
        return self._refs('list_states', 'states', 'STATE', project_id, page_cursor)


def assert_plane_read_contract(result: ToolResult[Any]) -> None:
    """Kit kiểm tra hợp đồng READ (Contracts §3, §10; D06) — WI-07 có thể dùng lại cho adapter thật."""
    assert isinstance(result, ToolResult)
    ToolResult[Any].model_validate(result.model_dump())
    if result.status == 'ERROR':
        assert result.data is None and result.error_code is not None and not result.read_complete
    if isinstance(result.data, PaginatedResult):
        assert result.read_complete == result.data.complete
        assert (result.status == 'SUCCESS') == result.data.complete


# ----------------------------------------------------------------------------- F03 giả


class FakeRecommender:
    """Mock F03 (WI-08). Trả Recommendation hợp lệ theo schema; không chứa logic xếp hạng thật."""

    def __init__(self, clock: FakeClock, plane_data: dict[str, Any] | None = None, *, latency_s: float = 0.0,
                 error: ErrorCode | None = None):
        self.clock = clock
        self.data = plane_data or load_fixture()
        self.latency_s = latency_s
        self.error = error
        self.calls: list[RecommendAssigneesInput] = []
        self.timeouts: list[float] = []

    def recommend_assignees(self, request: RecommendAssigneesInput, *, timeout_s: float) -> ToolResult[Recommendation]:
        self.calls.append(request)
        self.timeouts.append(timeout_s)
        self.clock.advance(self.latency_s)
        if self.error:
            return ToolResult[Any](tool_name='recommend_assignees', call_id='adapter', status='ERROR', read_complete=False,
                                   error_code=self.error, observed_at=self.clock.now())
        members = [m for m in self.data['members'][request.project_id] if m['eligible']]
        ids = [m['member_id'] for m in members]
        cands = [RecommendationCandidate(member_id=m['member_id'], display_name=m['display_name'], rank=i + 1,
                                         fit_level=FitLevel.MEDIUM, rationale='MOCK rationale',
                                         workload_snapshot=WorkloadSnapshot(open_count=1, overdue_count=0, due_soon_count=0, as_of=self.clock.now()))
                 for i, m in enumerate(members[:3])]
        rec = Recommendation(recommendation_id=new_id(), project_id=request.project_id, requirements=['MOCK'], candidates=cands,
                             eligible_member_ids=ids, evaluated_member_ids=ids, data_complete=True,
                             retrieval_coverage=RetrievalCoverage(read_complete=True, members_with_evidence=len(ids), members_attempted=len(ids)),
                             model_version=MODEL, prompt_version='mock', embedding_model='mock', evidence_snapshot_at=self.clock.now())
        return ToolResult[Recommendation](tool_name='recommend_assignees', call_id='adapter', status='SUCCESS', data=rec,
                                          read_complete=True, provenance='MOCK', observed_at=self.clock.now())


# ----------------------------------------------------------------------------- LLM giả


def D(kind: str, summary: str = 'test', **kw: Any) -> RouterDecision:
    """Dựng RouterDecision ngắn gọn. tool_args=dict được đổi sang tool_args_json."""
    if 'tool_args' in kw:
        kw['tool_args_json'] = json.dumps(kw.pop('tool_args'), ensure_ascii=False)
    return RouterDecision(kind=kind, decision_summary=summary, **kw)


def T(tool: str, summary: str = 'đọc dữ liệu', **args: Any) -> RouterDecision:
    return D('CALL_READ_TOOL', summary, tool_name=tool, tool_args=args)


Step = RouterDecision | dict | Exception | Callable[[RouterContext], Any]


class ScriptedLLM:
    """LLM giả theo kịch bản. Mỗi phần tử: RouterDecision | dict | Exception (ném ra) | callable(ctx)."""

    def __init__(self, route: list[Step] | None = None, f05: list[Any] | None = None, *, model_version: str = MODEL,
                 reported_model: str | None = None, clock: FakeClock | None = None, think_s: float = 0.0,
                 f05_think_s: float = 0.0, f02: list[Any] | None = None, f01_scope: list[Any] | None = None):
        self.model_version = model_version
        self.reported_model = reported_model or model_version
        self._route = list(route or [])
        self._f05 = list(f05 or [])
        self._f02 = list(f02 or [])
        # F01 scope verifier: mỗi phần tử = F01ScopeVerdict | dict | Exception | callable(payload_dict). Hết kịch bản →
        # phán quyết "đạt" (double không phán đoán ngữ nghĩa); test phủ định cấp phán quyết tường minh.
        self._f01_scope = list(f01_scope or [])
        self.f01_scope_inputs: list[dict[str, Any]] = []
        self.f02_inputs: list[str] = []
        self.contexts: list[RouterContext] = []
        self.f05_inputs: list[str] = []
        self.clock = clock
        self.think_s = think_s
        self.f05_think_s = f05_think_s
        self.timeouts: list[float | None] = []
        self.reference_dates: list[Any] = []

    def extend(self, route: list[Step] | None = None, f05: list[Any] | None = None) -> None:
        """Thêm kịch bản cho lượt tiếp theo (sau resume)."""
        self._route.extend(route or [])
        self._f05.extend(f05 or [])

    def _usage(self) -> LLMUsage:
        return LLMUsage(model=self.reported_model, input_tokens=100, output_tokens=20, latency_ms=int(self.think_s * 1000))

    def route(self, context: RouterContext, *, timeout_s: float | None = None) -> LLMCall:
        self.contexts.append(context)
        self.timeouts.append(timeout_s)
        if self.clock and self.think_s:
            self.clock.advance(self.think_s)
        if not self._route:
            raise AssertionError('ScriptedLLM: hết kịch bản route')
        step = self._route.pop(0)
        if isinstance(step, Exception):
            raise step
        value = step(context) if callable(step) and not isinstance(step, (RouterDecision, dict)) else step
        return LLMCall(value=value, usage=self._usage())

    def extract_f05(self, request_text: str, *, timeout_s: float | None = None, reference_date: Any = None) -> LLMCall:
        self.f05_inputs.append(request_text)
        self.timeouts.append(timeout_s)
        self.reference_dates.append(reference_date)
        if self.clock and self.f05_think_s:
            self.clock.advance(self.f05_think_s)
        if not self._f05:
            raise AssertionError('ScriptedLLM: hết kịch bản f05')
        step = self._f05.pop(0)
        if isinstance(step, Exception):
            raise step
        return LLMCall(value=step, usage=self._usage())

    def verify_f01_scope(self, payload_json: str, *, timeout_s: float | None = None) -> LLMCall:
        import json

        from agent.f01_scope import default_verdict
        payload = json.loads(payload_json)
        self.f01_scope_inputs.append(payload)
        self.timeouts.append(timeout_s)
        if not self._f01_scope:
            return LLMCall(value=default_verdict(payload_json), usage=self._usage())
        step = self._f01_scope.pop(0)
        if isinstance(step, Exception):
            raise step
        value = step(payload) if callable(step) else step
        return LLMCall(value=value, usage=self._usage())

    def extract_f02(self, meeting_text: str, *, timeout_s: float | None = None, reference_date: Any = None) -> LLMCall:
        self.f02_inputs.append(meeting_text)
        self.timeouts.append(timeout_s)
        self.reference_dates.append(reference_date)
        if not self._f02:
            raise AssertionError('ScriptedLLM: hết kịch bản f02')
        step = self._f02.pop(0)
        if isinstance(step, Exception):
            raise step
        return LLMCall(value=step, usage=self._usage())


class PolicyLLM(ScriptedLLM):
    """LLM giả 'phản ứng': mỗi lượt gọi policy(ctx) → RouterDecision dựa trên observation hiện có."""

    def __init__(self, policy: Callable[[RouterContext], RouterDecision], f05: list[Any] | None = None, **kw: Any):
        super().__init__([], f05, **kw)
        self.policy = policy

    def route(self, context: RouterContext, *, timeout_s: float | None = None) -> LLMCall:
        self.contexts.append(context)
        self.timeouts.append(timeout_s)
        if self.clock and self.think_s:
            self.clock.advance(self.think_s)
        return LLMCall(value=self.policy(context), usage=self._usage())


__all__ = ['FakeClock', 'FakePlaneRead', 'FakeRecommender', 'ScriptedLLM', 'PolicyLLM', 'InMemoryTraceSink', 'D', 'T',
           'assert_plane_read_contract', 'load_fixture', 'MODEL', 'LLMUnavailableError', 'LLMInvalidOutputError']


class InMemoryTraceSink:
    """Giả lập WI-11 sink: bỏ qua event trùng event_id (UNIQUE(event_id))."""

    def __init__(self):
        self.events: list[EventEnvelope] = []
        self._ids: set[str] = set()
        self.emit_calls = 0  # đếm cả lần emit trùng (để kiểm tra không flush cho actor sai)

    def emit(self, event: EventEnvelope) -> None:
        self.emit_calls += 1
        if event.event_id in self._ids:
            return
        self._ids.add(event.event_id)
        self.events.append(event)

    def of(self, event_type: str) -> list[EventEnvelope]:
        return [e for e in self.events if e.event_type.value == event_type]
