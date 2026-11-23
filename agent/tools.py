"""READ-ONLY tool registry + dispatcher (SPEC v7.2 §9, §9.1; Contracts §3, §12; D05; G07).

- Allowlist đúng 8 contract của §9.1: 7 Plane READ + recommend_assignees (F03 tool tổng hợp).
  Tên ngoài allowlist (create_work_item, update_work_item, ...) bị chặn TẠI DISPATCHER trước khi
  chạm tới bất kỳ port nào — ẩn tên khỏi prompt là chưa đủ (§9).
- Lời gọi logic (logical call) = một quyết định CALL_READ_TOOL đã qua allowlist/tham số/ngân sách:
  ToolBudget.used_tool_calls +1 đúng một lần, một cặp event tool.called / tool.result.
- Lần thử vật lý (physical attempt): tối đa AgentLimits.max_read_attempts (=2, GỒM lần đầu); chỉ retry
  khi default_retryable(code, is_write=False) và còn thời gian; không tự retry PAGINATION_INCOMPLETE
  (đọc trang tiếp là lời gọi logic mới do LLM chọn).
- Port trả ToolResult (shared/contracts.py); Agent lưu ToolObservation (shared/models.py) — D02, Leader xác nhận.
  Chuyển đổi gói trong to_observation().
- Thời gian chạy của recommend_assignees KHÔNG tính vào ngân sách 60s của Agent (§3.2).
"""
from __future__ import annotations

import concurrent.futures
import json
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Literal

from pydantic import BaseModel, Field, ValidationError

from agent.ports import Clock, PlaneReadPort, RecommenderPort
from shared.contracts import ToolResult
from shared.errors import default_retryable
from shared.models import (
    ErrorCode,
    MemberSummary,
    NonEmptyStr,
    PaginatedResult,
    PlaneRef,
    ProjectSummary,
    Recommendation,
    StrictModel,
    ToolObservation,
    WorkItemDetail,
    WorkItemSummary,
)

# ----------------------------------------------------------------------------- tham số từng tool


class ListProjectsArgs(StrictModel):
    page_cursor: str | None = None


class ProjectPageArgs(StrictModel):
    project_id: NonEmptyStr
    page_cursor: str | None = None


class SearchWorkItemsArgs(StrictModel):
    project_id: NonEmptyStr
    query: str | None = None
    page_cursor: str | None = None


class GetWorkItemArgs(StrictModel):
    project_id: NonEmptyStr
    work_item_id: NonEmptyStr


class RecommendAssigneesArgs(StrictModel):
    """project_id do LLM chọn. Mặc định work_item_draft lấy từ kết quả F05; explicit_assignee lấy từ việc resolve tên
    người dùng nêu (deterministic); action_id/request_id do Agent cấp — LLM không tự điền các trường này.

    title/description (tùy chọn, SPEC §4.5 "F03 cho từng action chưa có assignee"): bản nháp của MỘT hạng mục F01 CREATE
    mà LLM sắp đề xuất (không có F05). Chỉ dùng khi phiên không có F05/F02; khi BUILD_PROPOSAL, guard đối chiếu
    recommendation_id của hạng mục với đúng title đã dùng để gọi F03."""
    project_id: NonEmptyStr
    title: str | None = Field(default=None, max_length=300)
    description: str | None = Field(default=None, max_length=2000)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    args_model: type[StrictModel]
    target: Literal['plane', 'f03']
    description: str
    counts_agent_time: bool = True


TOOL_SPECS: dict[str, ToolSpec] = {
    s.name: s
    for s in (
        ToolSpec('list_projects', ListProjectsArgs, 'plane', 'Liệt kê project actor được thấy (phân trang).'),
        ToolSpec('list_members', ProjectPageArgs, 'plane', 'Thành viên của project: member_id, display_name, status, role, eligible.'),
        ToolSpec('search_work_items', SearchWorkItemsArgs, 'plane', 'Tìm Work Item trong project theo từ khóa (kiểm tra trùng).'),
        ToolSpec('get_work_item', GetWorkItemArgs, 'plane', 'Chi tiết một Work Item.'),
        ToolSpec('list_cycles', ProjectPageArgs, 'plane', 'Cycle của project.'),
        ToolSpec('list_labels', ProjectPageArgs, 'plane', 'Label của project.'),
        ToolSpec('list_states', ProjectPageArgs, 'plane', 'State của project.'),
        ToolSpec('recommend_assignees', RecommendAssigneesArgs, 'f03',
                 'F03: gợi ý tối đa 3 người cho Work Item đang soạn (kết quả F05), hoặc cho MỘT hạng mục F01 CREATE '
                 '(truyền title/description của hạng mục). Không tự giao việc.',
                 counts_agent_time=False),
    )
}
READ_TOOL_NAMES: frozenset[str] = frozenset(TOOL_SPECS)


def tool_catalog() -> list[dict[str, Any]]:
    """Mô tả tool cho prompt của router (chỉ allowlist READ)."""
    return [
        {'name': s.name, 'description': s.description, 'args_schema': s.args_model.model_json_schema()}
        for s in TOOL_SPECS.values()
    ]


def args_key(tool_name: str, args: dict[str, Any]) -> str:
    return tool_name + ':' + json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)


# ----------------------------------------------------------------------------- kết quả dispatch


@dataclass(frozen=True)
class AttemptRecord:
    attempt_no: int
    status: str
    error_code: str | None
    latency_ms: int
    abandoned: bool = False
    """Quá timeout phía Agent: lời gọi adapter có thể vẫn chạy nền, kết quả đến muộn bị bỏ."""
    saturated: bool = False
    """Bị từ chối vì đã đủ số lời gọi bị bỏ dở đang chạy."""


@dataclass
class DispatchOutcome:
    tool_name: str
    call_id: str | None
    counted: bool
    rejected_reason: str | None = None
    result: ToolResult[Any] | None = None
    args: dict[str, Any] = field(default_factory=dict)
    attempts: list[AttemptRecord] = field(default_factory=list)
    agent_time_ms: int = 0
    excluded_time_s: float = 0.0


class DispatchRequest(BaseModel):
    tool_name: str
    raw_args: dict[str, Any]
    session_user_id: str
    call_id: str
    remaining_agent_ms: int
    tool_calls_exhausted: bool


def _error_result(tool_name: str, call_id: str, code: ErrorCode, now: datetime) -> ToolResult[Any]:
    return ToolResult[Any](tool_name=tool_name, call_id=call_id, status='ERROR', read_complete=False, error_code=code, observed_at=now)


class AdapterSaturated(Exception):
    """Đã có quá nhiều lời gọi adapter bị bỏ dở (quá timeout) vẫn đang chạy; không mở thêm lời gọi mới."""


class BoundedCallRunner:
    """Chạy lời gọi adapter với timeout phía Agent (SPEC §9.1) và GIỚI HẠN số lời gọi còn đang chạy.

    Python không thể dừng cưỡng bức một thread. Khi quá timeout, Agent:
    - trả TIMEOUT ngay và BỎ kết quả đến muộn (không bao giờ đọc lại);
    - vẫn giữ một suất trong semaphore cho tới khi adapter thực sự trả về, nên số lời gọi bị bỏ dở đang chạy
      không vượt quá max_inflight; vượt thì lời gọi mới bị từ chối (AdapterSaturated) thay vì sinh thêm thread;
    - dùng daemon thread để một adapter treo không chặn process thoát.
    Adapter vẫn phải tôn trọng timeout_s được truyền vào (yêu cầu với WI-07/WI-08).
    """

    def __init__(self, max_inflight: int):
        if max_inflight < 1:
            raise ValueError('max_inflight >= 1')
        self._sem = threading.BoundedSemaphore(max_inflight)
        self._lock = threading.Lock()
        self._abandoned_running = 0

    @property
    def abandoned_running(self) -> int:
        with self._lock:
            return self._abandoned_running

    def run(self, fn: Callable[[], Any], timeout_s: float) -> Any:
        if not self._sem.acquire(blocking=False):
            raise AdapterSaturated()
        box: dict[str, Any] = {}
        done = threading.Event()
        state = {'abandoned': False}

        def target() -> None:
            try:
                box['value'] = fn()
            except BaseException as exc:  # noqa: BLE001
                box['error'] = exc
            finally:
                with self._lock:
                    if state['abandoned']:
                        self._abandoned_running -= 1
                self._sem.release()
                done.set()

        threading.Thread(target=target, name='agent-read-tool', daemon=True).start()
        if not done.wait(timeout_s):
            with self._lock:
                if not done.is_set():
                    state['abandoned'] = True
                    self._abandoned_running += 1
            if not done.is_set():
                raise concurrent.futures.TimeoutError()
        if 'error' in box:
            raise box['error']
        return box.get('value')


class ToolDispatcher:
    def __init__(
        self,
        *,
        plane: PlaneReadPort,
        recommender: RecommenderPort | None,
        clock: Clock,
        max_attempts: int,
        read_timeout_s: float,
        f03_timeout_s: float,
        retry_backoff_s: float,
        max_inflight: int = 4,
    ):
        if max_attempts < 1:
            raise ValueError('max_attempts >= 1')
        self._plane = plane
        self._recommender = recommender
        self._clock = clock
        self._max_attempts = max_attempts
        self._read_timeout_s = read_timeout_s
        self._f03_timeout_s = f03_timeout_s
        self._backoff_s = retry_backoff_s
        self.runner = BoundedCallRunner(max_inflight)

    def dispatch(
        self,
        req: DispatchRequest,
        *,
        build_f03_input: Callable[[RecommendAssigneesArgs], Any] | None = None,
    ) -> DispatchOutcome:
        spec = TOOL_SPECS.get(req.tool_name)
        if spec is None:
            # Không lặp lại tên tool ngoài allowlist (có thể chứa PII/injection).
            return DispatchOutcome(req.tool_name, None, counted=False,
                                   rejected_reason='TOOL_NOT_ALLOWED: tool không thuộc READ allowlist (§9.1)')
        try:
            args = spec.args_model.model_validate(req.raw_args)
        except ValidationError as exc:
            return DispatchOutcome(req.tool_name, None, counted=False,
                                   rejected_reason=f'INVALID_ARGS: {exc.error_count()} lỗi tham số cho {req.tool_name}')
        if req.tool_calls_exhausted:
            return DispatchOutcome(req.tool_name, None, counted=False, rejected_reason='BUDGET_EXHAUSTED')
        if spec.counts_agent_time and req.remaining_agent_ms <= 0:
            return DispatchOutcome(req.tool_name, None, counted=False, rejected_reason='AGENT_TIME_EXHAUSTED')
        if spec.target == 'f03' and (self._recommender is None or build_f03_input is None):
            return DispatchOutcome(req.tool_name, None, counted=False, rejected_reason='F03_UNAVAILABLE: chưa nối RecommenderPort')

        f03_input = build_f03_input(args) if spec.target == 'f03' else None
        outcome = DispatchOutcome(req.tool_name, req.call_id, counted=True, args=args.model_dump(mode='json'))
        agent_ms = 0
        excluded_s = 0.0
        result: ToolResult[Any] | None = None
        # F03: MỘT ngân sách f03_timeout_s cho cả lời gọi logic (mọi lần thử + backoff), riêng với thời gian Agent
        # (§3.2). Lần retry chỉ nhận phần CÒN LẠI, không được cấp lại trọn f03_timeout_s (P2-3).
        f03_deadline = None if spec.counts_agent_time else self._clock.monotonic() + self._f03_timeout_s
        for attempt_no in range(1, self._max_attempts + 1):
            if spec.counts_agent_time:
                # Mỗi lần thử không được vượt thời gian Agent còn lại (§3.2: 60s gồm cả timeout/retry của tool).
                remaining_s = (req.remaining_agent_ms - agent_ms) / 1000
                if remaining_s <= 0:
                    break
                timeout_s = min(self._read_timeout_s, remaining_s)
            else:
                assert f03_deadline is not None
                timeout_s = f03_deadline - self._clock.monotonic()  # F03: phần ngân sách riêng còn lại
                if timeout_s <= 0:
                    break
            call: Callable[[], Any] = self._bind(spec, args, req.session_user_id, f03_input, timeout_s)
            t0 = self._clock.monotonic()
            result = self._attempt(call, spec, req.call_id, timeout_s)
            dt = self._clock.monotonic() - t0
            if spec.counts_agent_time:
                agent_ms += int(round(dt * 1000))
            else:
                excluded_s += dt
            outcome.attempts.append(AttemptRecord(attempt_no, result.status, result.error_code.value if result.error_code else None,
                                                  int(round(dt * 1000)), abandoned=self._last_abandoned,
                                                  saturated=self._last_saturated))
            if spec.counts_agent_time:
                budget_left_ms = req.remaining_agent_ms - agent_ms
            else:
                assert f03_deadline is not None
                budget_left_ms = int((f03_deadline - self._clock.monotonic()) * 1000)
            if not self._should_retry(result, attempt_no, budget_left_ms):
                break
            t1 = self._clock.monotonic()
            self._clock.sleep(self._backoff_s)
            slept = self._clock.monotonic() - t1
            if spec.counts_agent_time:
                agent_ms += int(round(slept * 1000))
            else:
                excluded_s += slept  # backoff của F03 trừ vào ngân sách F03, không vào thời gian Agent
        outcome.result = result
        outcome.agent_time_ms = agent_ms
        outcome.excluded_time_s = excluded_s
        return outcome

    # -- nội bộ

    def _should_retry(self, result: ToolResult[Any], attempt_no: int, remaining_ms: int) -> bool:
        if result.status != 'ERROR' or attempt_no >= self._max_attempts or result.error_code is None:
            return False
        if result.error_code == ErrorCode.PAGINATION_INCOMPLETE:
            return False
        if not default_retryable(result.error_code, is_write=False):
            return False
        return remaining_ms > int(self._backoff_s * 1000)

    def _attempt(self, call: Callable[[], Any], spec: ToolSpec, call_id: str, timeout_s: float) -> ToolResult[Any]:
        self._last_abandoned = False
        self._last_saturated = False
        try:
            raw = self.runner.run(call, timeout_s)
        except AdapterSaturated:
            self._last_saturated = True
            return _error_result(spec.name, call_id, ErrorCode.UPSTREAM_ERROR, self._clock.now())
        except concurrent.futures.TimeoutError:
            self._last_abandoned = True
            return _error_result(spec.name, call_id, ErrorCode.TIMEOUT, self._clock.now())
        except Exception:  # noqa: BLE001 — lỗi lạ từ adapter không được làm sập run
            return _error_result(spec.name, call_id, ErrorCode.UPSTREAM_ERROR, self._clock.now())
        if not isinstance(raw, ToolResult):
            return _error_result(spec.name, call_id, ErrorCode.UPSTREAM_ERROR, self._clock.now())
        # Gắn đúng tool_name/call_id của lời gọi logic (adapter không tự sinh định danh trace).
        return raw.model_copy(update={'tool_name': spec.name, 'call_id': call_id})

    def _bind(self, spec: ToolSpec, args: StrictModel, actor_scope: str, f03_input: Any, timeout_s: float) -> Callable[[], Any]:
        p = self._plane
        t = timeout_s
        if spec.name == 'list_projects':
            return lambda: p.list_projects(actor_scope=actor_scope, page_cursor=args.page_cursor, timeout_s=t)
        if spec.name == 'list_members':
            return lambda: p.list_members(project_id=args.project_id, page_cursor=args.page_cursor, timeout_s=t)
        if spec.name == 'search_work_items':
            return lambda: p.search_work_items(project_id=args.project_id, query=args.query, page_cursor=args.page_cursor, timeout_s=t)
        if spec.name == 'get_work_item':
            return lambda: p.get_work_item(project_id=args.project_id, work_item_id=args.work_item_id, timeout_s=t)
        if spec.name == 'list_cycles':
            return lambda: p.list_cycles(project_id=args.project_id, page_cursor=args.page_cursor, timeout_s=t)
        if spec.name == 'list_labels':
            return lambda: p.list_labels(project_id=args.project_id, page_cursor=args.page_cursor, timeout_s=t)
        if spec.name == 'list_states':
            return lambda: p.list_states(project_id=args.project_id, page_cursor=args.page_cursor, timeout_s=t)
        if spec.name == 'recommend_assignees':
            r = self._recommender
            return lambda: r.recommend_assignees(f03_input, timeout_s=t)
        raise AssertionError(f'tool chưa được bind: {spec.name}')  # pragma: no cover


# ----------------------------------------------------------------------------- ToolResult → ToolObservation


@dataclass(frozen=True)
class ExtractedRecord:
    kind: str
    source_id: str
    project_id: str | None
    name: str | None
    attrs: dict[str, Any]


_UNTRUSTED_TEXT_LIMIT = 200


def _clip(text: str | None, limit: int = _UNTRUSTED_TEXT_LIMIT) -> str | None:
    if text is None:
        return None
    return text if len(text) <= limit else text[:limit] + '…'


def _work_item_business_fields(item: WorkItemSummary) -> dict[str, Any]:
    """P2-2: trường nghiệp vụ của Work Item lấy NGUYÊN từ DTO (WorkItemSummary/WorkItemDetail) — không suy diễn.
    None/[] giữ nguyên nghĩa "Plane không có giá trị". Giá trị dạng JSON (ISO date, enum value) để lưu checkpoint."""
    return {
        'due_date': item.due_date.isoformat() if item.due_date is not None else None,
        'priority': item.priority.value if item.priority is not None else None,
        'cycle_id': item.cycle_id,
        'label_ids': list(item.label_ids),
    }


def extract_records(result: ToolResult[Any]) -> list[ExtractedRecord]:
    data = result.data
    if data is None:
        return []
    items = data.items if isinstance(data, PaginatedResult) else [data]
    out: list[ExtractedRecord] = []
    for it in items:
        if isinstance(it, ProjectSummary):
            out.append(ExtractedRecord('PROJECT', it.project_id, it.project_id, it.name, {}))
        elif isinstance(it, MemberSummary):
            out.append(ExtractedRecord('MEMBER', it.member_id, it.project_id, it.full_name or it.display_name,
                                       {'display_name': it.display_name, 'full_name': it.full_name,
                                        'status': it.status, 'role': it.role, 'eligible': it.eligible}))
        elif isinstance(it, (WorkItemSummary, WorkItemDetail)):
            out.append(ExtractedRecord('WORK_ITEM', it.work_item_id, it.project_id, it.title,
                                       {'state_id': it.state_id, 'assignee_ids': list(it.assignee_ids),
                                        **_work_item_business_fields(it)}))
        elif isinstance(it, PlaneRef):
            out.append(ExtractedRecord(it.kind, it.id, it.project_id, it.name, {}))
        elif isinstance(it, Recommendation):
            out.append(ExtractedRecord('RECOMMENDATION', it.recommendation_id, it.project_id, None,
                                       {'candidate_ids': [c.member_id for c in it.candidates], 'data_complete': it.data_complete}))
    return out


def _summary_payload(result: ToolResult[Any]) -> tuple[dict[str, Any], bool]:
    """(payload cho LLM, có trường văn bản nào bị cắt không). Bị cắt → LLM không thấy đủ nội dung để so trùng."""
    data = result.data
    payload: dict[str, Any] = {'status': result.status, 'read_complete': result.read_complete}
    clipped = False
    if result.error_code:
        payload['error_code'] = result.error_code.value
    if isinstance(data, PaginatedResult):
        payload['next_cursor'] = data.next_cursor
        views = [_item_view(i) for i in data.items]
        payload['items'] = [v for v, _ in views]
        clipped = any(c for _, c in views)
        if clipped:
            payload['clipped_fields'] = True
    elif isinstance(data, Recommendation):
        payload['recommendation'] = {
            'recommendation_id': data.recommendation_id,
            'data_complete': data.data_complete,
            'limitations': data.limitations,
            'candidates': [{'member_id': c.member_id, 'display_name': c.display_name, 'rank': c.rank,
                            'fit_level': c.fit_level.value} for c in data.candidates],
        }
    elif data is not None:
        view, clipped = _item_view(data)
        payload['item'] = view
        if clipped:
            payload['clipped_fields'] = True
    return payload, clipped


def _item_view(item: Any) -> tuple[dict[str, Any], bool]:
    if isinstance(item, ProjectSummary):
        return {'project_id': item.project_id, 'name': item.name}, False
    if isinstance(item, MemberSummary):
        return {'member_id': item.member_id, 'full_name': item.full_name,
                'display_name': item.display_name, 'status': item.status, 'eligible': item.eligible}, False
    if isinstance(item, (WorkItemSummary, WorkItemDetail)):
        # title/description là nội dung từ Plane → dữ liệu không tin cậy (§7.2), cắt ngắn; bị cắt thì đánh dấu.
        title, title_clipped = _clip(item.title), _clip(item.title) != item.title
        desc, desc_clipped = _clip(item.description), _clip(item.description) != item.description
        return ({'work_item_id': item.work_item_id, 'title': title, 'description': desc,
                 'state_id': item.state_id, 'assignee_ids': list(item.assignee_ids),
                 **_work_item_business_fields(item)}, title_clipped or desc_clipped)
    if isinstance(item, PlaneRef):
        return {'id': item.id, 'name': item.name, 'kind': item.kind}, False
    return {'type': type(item).__name__}, False


def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _fit_summary(payload: dict[str, Any], max_chars: int) -> tuple[str, bool]:
    """Lược bớt theo TỪNG ITEM (không cắt giữa JSON) và đánh dấu rõ phần LLM không thấy.

    Trả (summary, visible_complete). visible_complete=False → không được dùng observation này để kết luận
    "không có / không trùng" (SPEC §3.1, §4.3, §7.1).
    """
    summary = _dumps(payload)
    if len(summary) <= max_chars:
        return summary, True
    items = payload.get('items')
    if isinstance(items, list) and items:
        lo, hi = 0, len(items)  # tìm số item lớn nhất còn vừa
        while lo < hi:
            mid = (lo + hi + 1) // 2
            trial = {**payload, 'items': items[:mid], 'omitted_items': len(items) - mid, 'visible_complete': False}
            if len(_dumps(trial)) <= max_chars:
                lo = mid
            else:
                hi = mid - 1
        trimmed = {**payload, 'items': items[:lo], 'omitted_items': len(items) - lo, 'visible_complete': False}
        summary = _dumps(trimmed)
        if len(summary) <= max_chars:
            return summary, False
    minimal = {k: payload[k] for k in ('status', 'read_complete', 'error_code', 'next_cursor', 'clipped_fields') if k in payload}
    minimal.update({'visible_complete': False, 'omitted': 'payload_too_large'})
    return _dumps(minimal), False


def build_observation(result: ToolResult[Any], *, max_chars: int) -> tuple[ToolObservation, bool]:
    """D02: ToolResult (port) → ToolObservation (AgentState). Điểm chuyển đổi DUY NHẤT.

    Trả thêm visible_complete. Khi observation bị lược, complete của ToolObservation = False để LLM và
    guard không coi đây là lần đọc đầy đủ (dữ liệu đầy đủ ở adapter nhưng LLM không thấy hết).
    """
    records = extract_records(result)
    payload, clipped = _summary_payload(result)
    if clipped:
        payload['visible_complete'] = False  # báo cho LLM: có title/description bị cắt, không đủ để kết luận "không trùng"
    summary, fits = _fit_summary(payload, max_chars)
    visible_complete = fits and not clipped
    complete: bool | None
    if result.status == 'SUCCESS':
        complete = visible_complete
    elif result.status == 'INCOMPLETE':
        complete = False
    else:
        complete = None
    return ToolObservation(
        tool_contract=result.tool_name,
        call_id=result.call_id,
        status=result.status,
        observed_at=result.observed_at,
        source_ids=[r.source_id for r in records],
        complete=complete,
        safe_error_code=result.error_code,
        summary=summary,
    ), visible_complete


def to_observation(result: ToolResult[Any], *, max_chars: int) -> ToolObservation:
    return build_observation(result, max_chars=max_chars)[0]


DRAFT_DEPENDENT_TOOLS: dict[str, str] = {'search_work_items': 'duplicate', 'recommend_assignees': 'f03'}
"""Tool mà kết quả là bằng chứng phụ thuộc NỘI DUNG draft → gắn fingerprint draft (C3/C4)."""


def chain_key(tool_name: str, args: dict[str, Any], draft_fp: str | None = None) -> str:
    """Khóa của một chuỗi phân trang: tool + tham số trừ page_cursor (+ fingerprint draft với tool phụ thuộc draft,
    để trang của draft cũ không nối vào chuỗi của draft mới)."""
    key = args_key(tool_name, {k: v for k, v in args.items() if k != 'page_cursor'})
    return f'{key}#{draft_fp}' if draft_fp else key


def next_cursor_of(result: ToolResult[Any]) -> str | None:
    return result.data.next_cursor if isinstance(result.data, PaginatedResult) else None
