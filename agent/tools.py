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
    view: Literal['table'] | None = Field(default=None, description='table = giữ nguyên nội dung từng trường, dùng chung tiêu đề cột cho cả trang.')


class GetWorkItemArgs(StrictModel):
    project_id: NonEmptyStr
    work_item_id: NonEmptyStr


class RecommendAssigneesArgs(StrictModel):
    """project_id do LLM chọn. Mặc định work_item_draft lấy từ kết quả F05; explicit_assignee lấy từ việc resolve tên
    người dùng nêu (deterministic); action_id/request_id do Agent cấp — LLM không tự điền các trường này.

    title/description (tùy chọn, SPEC §4.5 "F03 cho từng action chưa có assignee"): bản nháp của MỘT hạng mục F01 CREATE
    hoặc MỘT action F02 đã trích xuất. Guard đối chiếu title/description với đúng hạng mục hiện hành."""
    project_id: NonEmptyStr
    title: str | None = Field(default=None, max_length=300)
    description: str | None = Field(default=None, max_length=2000)
    candidate_member_ids: list[NonEmptyStr] | None = Field(default=None, min_length=1, max_length=25,
        description='Chỉ so sánh những thành viên này. Dùng ID từ list_members. null = xét toàn project.')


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
                 'F03: gợi ý tối đa 3 người, không tự giao việc. Cách gọi theo luồng: (1) Work Item đang soạn từ F05 '
                 '(đã có f05_extraction): CHỈ truyền project_id (và candidate_member_ids nếu cần) — KHÔNG truyền '
                 'title/description, backend dùng bản nháp F05 đã trích xuất; (2) MỘT hạng mục F01 CREATE: truyền '
                 'title/description đúng của hạng mục; (3) MỘT action F02 chưa có người phụ trách: truyền project_id, '
                 'extract_id từ F02 extraction và candidate_member_ids (null nếu xét toàn dự án). Router nhận '
                 'extract_id trước khi backend chuyển thành title/description theo schema thực thi bên dưới.',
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
    if tool_name == 'search_work_items':
        args = {k: v for k, v in args.items() if k != 'view'}  # presentation does not change the query
    if tool_name == 'recommend_assignees':
        # A shortlist is unordered. Preserve keys from checkpoints predating this optional argument.
        args = dict(args)
        scope = args.pop('candidate_member_ids', None)
        if scope:
            args['candidate_member_ids'] = sorted(set(scope))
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
    diagnostic: dict[str, Any] | None = None
    """Chẩn đoán AN TOÀN của lời gọi F03 (recommender có `pop_diagnostic`, đã lọc whitelist ở f03.agent_adapter).
    Lưu vào trace agent.tool.result và ContractError.details khi F03 lỗi; không đưa vào ngữ cảnh LLM."""


class DispatchRequest(BaseModel):
    tool_name: str
    raw_args: dict[str, Any]
    session_user_id: str
    call_id: str
    remaining_agent_ms: int
    tool_calls_exhausted: bool
    include_f03_in_agent_budget: bool = False
    f03_remaining_ms: int | None = None
    """Ngân sách F03 RIÊNG còn lại của run (Agent nền); None = chỉ dùng f03_timeout_s."""
    cache_scope: str | None = None
    """Phạm vi cache đọc Plane của F03 (run + actor), chỉ truyền cho recommender có `recommend_assignees_scoped`."""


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
        if (spec.counts_agent_time or req.include_f03_in_agent_budget) and req.remaining_agent_ms <= 0:
            return DispatchOutcome(req.tool_name, None, counted=False, rejected_reason='AGENT_TIME_EXHAUSTED')
        if spec.target == 'f03' and req.f03_remaining_ms is not None and req.f03_remaining_ms <= 0:
            return DispatchOutcome(req.tool_name, None, counted=False,
                                   rejected_reason='F03_BUDGET_EXHAUSTED: ngân sách thời gian F03 của job nền đã dùng '
                                                   'hết; kết luận bằng dữ liệu đã có hoặc nêu rõ giới hạn')
        if spec.target == 'f03' and (self._recommender is None or build_f03_input is None):
            return DispatchOutcome(req.tool_name, None, counted=False, rejected_reason='F03_UNAVAILABLE: chưa nối RecommenderPort')
        if isinstance(args, RecommendAssigneesArgs) and args.candidate_member_ids and not callable(
                getattr(self._recommender, 'recommend_assignees_for_members', None)):
            return DispatchOutcome(req.tool_name, None, counted=False,
                                   rejected_reason='F03_SCOPE_UNAVAILABLE: chưa thể so sánh đúng nhóm đã chọn')

        f03_input = build_f03_input(args) if spec.target == 'f03' else None
        outcome = DispatchOutcome(req.tool_name, req.call_id, counted=True, args=args.model_dump(mode='json'))
        agent_ms = 0
        excluded_s = 0.0
        result: ToolResult[Any] | None = None
        # F03: MỘT ngân sách f03_timeout_s cho cả lời gọi logic (mọi lần thử + backoff), riêng với thời gian Agent
        # (§3.2). Lần retry chỉ nhận phần CÒN LẠI, không được cấp lại trọn f03_timeout_s (P2-3).
        f03_budget_s = self._f03_timeout_s
        if req.include_f03_in_agent_budget:
            f03_budget_s = min(f03_budget_s, req.remaining_agent_ms / 1000)
        if req.f03_remaining_ms is not None:
            f03_budget_s = min(f03_budget_s, req.f03_remaining_ms / 1000)
        f03_deadline = None if spec.counts_agent_time else self._clock.monotonic() + f03_budget_s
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
            call: Callable[[], Any] = self._bind(spec, args, req.session_user_id, f03_input, timeout_s,
                                                 cache_scope=req.cache_scope)
            t0 = self._clock.monotonic()
            result, abandoned, saturated = self._attempt(call, spec, req.call_id, timeout_s)
            dt = self._clock.monotonic() - t0
            if spec.counts_agent_time:
                agent_ms += int(round(dt * 1000))
            else:
                excluded_s += dt
            outcome.attempts.append(AttemptRecord(attempt_no, result.status, result.error_code.value if result.error_code else None,
                                                  int(round(dt * 1000)), abandoned=abandoned, saturated=saturated))
            if spec.counts_agent_time:
                budget_left_ms = req.remaining_agent_ms - agent_ms
            else:
                assert f03_deadline is not None
                budget_left_ms = int((f03_deadline - self._clock.monotonic()) * 1000)
            # The ranker owns its provider retries. Never repeat a potentially billable ranking at the tool layer.
            if spec.target == 'f03' and (abandoned or saturated or result.provenance == 'f03.ranker'):
                break
            if not self._should_retry(result, attempt_no, budget_left_ms):
                break
            t1 = self._clock.monotonic()
            self._clock.sleep(self._backoff_s)
            slept = self._clock.monotonic() - t1
            if spec.counts_agent_time:
                agent_ms += int(round(slept * 1000))
            else:
                excluded_s += slept  # backoff của F03 trừ vào ngân sách F03, không vào thời gian Agent
        if (result is not None and isinstance(args, RecommendAssigneesArgs) and args.candidate_member_ids
                and isinstance(result.data, Recommendation)
                and any(c.member_id not in set(args.candidate_member_ids) for c in result.data.candidates)):
            # Boundary check: a recommender that ignored the requested comparison group must not reach the user.
            # Reject (no silent filtering) — same path as an invalid F03 output.
            result = _error_result(spec.name, req.call_id, ErrorCode.VALIDATION_FAILED, self._clock.now()).model_copy(
                update={'provenance': 'f03.scope'})
        if result is None:
            result = _error_result(spec.name, req.call_id, ErrorCode.TIMEOUT, self._clock.now())
        outcome.result = result
        outcome.agent_time_ms = agent_ms
        outcome.excluded_time_s = excluded_s
        if f03_input is not None:
            outcome.diagnostic = self._f03_diagnostic(getattr(f03_input, 'request_id', None))
            if result is not None and result.provenance == 'f03.scope':
                outcome.diagnostic = {**(outcome.diagnostic or {}), 'stage': 'agent_scope_check',
                                      'reason_code': 'candidate_outside_requested_scope'}
        return outcome

    def _f03_diagnostic(self, request_id: str | None) -> dict[str, Any] | None:
        """Lấy chẩn đoán của lời gọi F03 nếu recommender hỗ trợ (tùy chọn, không thuộc RecommenderPort). Lỗi khi lấy
        chẩn đoán không bao giờ làm hỏng lời gọi tool."""
        pop = getattr(self._recommender, 'pop_diagnostic', None)
        if not request_id or not callable(pop):
            return None
        try:
            value = pop(request_id)
        except Exception:  # noqa: BLE001
            return None
        return dict(value) if isinstance(value, dict) else None

    # -- nội bộ

    def _should_retry(self, result: ToolResult[Any], attempt_no: int, remaining_ms: int) -> bool:
        if result.status != 'ERROR' or attempt_no >= self._max_attempts or result.error_code is None:
            return False
        if result.error_code == ErrorCode.PAGINATION_INCOMPLETE:
            return False
        if not default_retryable(result.error_code, is_write=False):
            return False
        return remaining_ms > int(self._backoff_s * 1000)

    def _attempt(self, call: Callable[[], Any], spec: ToolSpec, call_id: str,
                 timeout_s: float) -> tuple[ToolResult[Any], bool, bool]:
        try:
            raw = self.runner.run(call, timeout_s)
        except AdapterSaturated:
            return _error_result(spec.name, call_id, ErrorCode.UPSTREAM_ERROR, self._clock.now()), False, True
        except concurrent.futures.TimeoutError:
            return _error_result(spec.name, call_id, ErrorCode.TIMEOUT, self._clock.now()), True, False
        except Exception:  # noqa: BLE001 — lỗi lạ từ adapter không được làm sập run
            return _error_result(spec.name, call_id, ErrorCode.UPSTREAM_ERROR, self._clock.now()), False, False
        if not isinstance(raw, ToolResult):
            return _error_result(spec.name, call_id, ErrorCode.UPSTREAM_ERROR, self._clock.now()), False, False
        # Gắn đúng tool_name/call_id của lời gọi logic (adapter không tự sinh định danh trace).
        return raw.model_copy(update={'tool_name': spec.name, 'call_id': call_id}), False, False

    def _bind(self, spec: ToolSpec, args: StrictModel, actor_scope: str, f03_input: Any, timeout_s: float,
              *, cache_scope: str | None = None) -> Callable[[], Any]:
        p = self._plane
        t = timeout_s
        if spec.name == 'list_projects':
            return lambda: p.list_projects(actor_scope=actor_scope, page_cursor=args.page_cursor, timeout_s=t)
        if spec.name == 'list_members':
            return lambda: p.list_members(project_id=args.project_id, page_cursor=args.page_cursor, timeout_s=t)
        if spec.name in ('search_work_items', 'get_work_item'):
            method = getattr(p, spec.name)
            kwargs = args.model_dump(exclude={'view'})
            scope_context = getattr(p, 'read_snapshot_scope', None)
            def read_items():
                if cache_scope and callable(scope_context):
                    with scope_context(cache_scope):
                        return method(**kwargs, timeout_s=t)
                return method(**kwargs, timeout_s=t)
            return read_items
        if spec.name == 'list_cycles':
            return lambda: p.list_cycles(project_id=args.project_id, page_cursor=args.page_cursor, timeout_s=t)
        if spec.name == 'list_labels':
            return lambda: p.list_labels(project_id=args.project_id, page_cursor=args.page_cursor, timeout_s=t)
        if spec.name == 'list_states':
            return lambda: p.list_states(project_id=args.project_id, page_cursor=args.page_cursor, timeout_s=t)
        if spec.name == 'recommend_assignees':
            r = self._recommender
            if args.candidate_member_ids:
                return lambda: r.recommend_assignees_for_members(
                    f03_input, timeout_s=t, cache_scope=cache_scope, member_ids=frozenset(args.candidate_member_ids))
            scoped = getattr(r, 'recommend_assignees_scoped', None)
            if cache_scope and callable(scoped):   # tùy chọn, ngoài RecommenderPort (B1: cache trong cùng run+actor)
                return lambda: scoped(f03_input, timeout_s=t, cache_scope=cache_scope)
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
_UNSEEN_IDS_SHOWN = 20   # số ID chưa thấy trọn nêu trong observation (phần còn lại: unseen_more)
_FULL_TEXT_LIMIT = 4000  # per field upper bound when a whole list page fits observation_summary_max_chars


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
        # Nhóm trạng thái Plane đã xác minh (StateGroup) do READ adapter map; None = nguồn không cung cấp. Không suy
        # từ tên/ID state. Chỉ nói về trạng thái thực hiện của Work Item, không phải mức đáp ứng mục tiêu.
        'state_group': item.state_group,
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


def _summary_payload(result: ToolResult[Any], text_limit: int = _UNTRUSTED_TEXT_LIMIT) -> tuple[dict[str, Any], bool]:
    """(payload cho LLM, có trường văn bản nào bị cắt không). Bị cắt → LLM không thấy đủ nội dung để so trùng."""
    data = result.data
    payload: dict[str, Any] = {'status': result.status, 'read_complete': result.read_complete}
    clipped = False
    if result.error_code:
        payload['error_code'] = result.error_code.value
    if isinstance(data, PaginatedResult):
        payload['next_cursor'] = data.next_cursor
        views = [_item_view(i, text_limit) for i in data.items]
        payload['items'] = [v for v, _ in views]
        clipped = any(c for _, c in views)
        if clipped:
            payload['clipped_fields'] = True
    elif isinstance(data, Recommendation):
        payload['recommendation'] = {
            'recommendation_id': data.recommendation_id,
            'project_id': data.project_id,
            'data_complete': data.data_complete,
            'retrieval_complete': data.retrieval_coverage.read_complete,
            'limitations': data.limitations,
            'candidates': [{'member_id': c.member_id, 'display_name': c.display_name, 'rank': c.rank,
                            'fit_level': c.fit_level.value, 'rationale': c.rationale,
                            'workload': c.workload_snapshot.model_dump(mode='json'),
                            'related_experience': c.related_experience,
                            'evidence_work_item_ids': c.evidence_work_item_ids,
                            'skill_evidence_refs': c.skill_evidence_refs,
                            'gaps': c.gaps, 'limitations': c.limitations}
                           for c in data.candidates],
        }
    elif data is not None:
        view, clipped = _item_view(data, text_limit)
        payload['item'] = view
        if clipped:
            payload['clipped_fields'] = True
    return payload, clipped


def _item_view(item: Any, text_limit: int = _UNTRUSTED_TEXT_LIMIT) -> tuple[dict[str, Any], bool]:
    if isinstance(item, ProjectSummary):
        return {'project_id': item.project_id, 'name': item.name}, False
    if isinstance(item, MemberSummary):
        return {'member_id': item.member_id, 'full_name': item.full_name,
                'display_name': item.display_name, 'status': item.status, 'eligible': item.eligible}, False
    if isinstance(item, (WorkItemSummary, WorkItemDetail)):
        # title/description là nội dung từ Plane → dữ liệu không tin cậy (§7.2), cắt ngắn; bị cắt thì đánh dấu.
        title, desc = _clip(item.title, text_limit), _clip(item.description, text_limit)
        title_clipped, desc_clipped = title != item.title, desc != item.description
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
    # Recommendation chi co toi da ba ung vien. Khong bo ca payload (va mat lien ket ung vien-bang chung)
    # khi qua gioi han: cat cac truong text untrusted theo tung ung vien, giu nguyen ID/rank/ref va danh dau ro.
    recommendation = payload.get('recommendation')
    if isinstance(recommendation, dict) and isinstance(recommendation.get('candidates'), list):
        compact = json.loads(json.dumps(payload, ensure_ascii=False, default=str))
        for candidate in compact['recommendation']['candidates']:
            candidate['rationale'] = _clip(str(candidate.get('rationale') or ''), 600)
            for field in ('related_experience', 'gaps', 'limitations'):
                candidate[field] = [_clip(str(value), 240) for value in candidate.get(field, [])[:8]]
        compact['recommendation']['limitations'] = [
            _clip(str(value), 240) for value in compact['recommendation'].get('limitations', [])[:8]
        ]
        compact['visible_complete'] = False
        compact['clipped_fields'] = True
        summary = _dumps(compact)
        if len(summary) <= max_chars:
            return summary, False
        # Preserve identities, relative order and workload even when long evidence lists exceed the budget.
        rec = compact['recommendation']
        rec['limitations'] = rec['limitations'][:1]
        rec['candidates'] = [
            {k: c[k] for k in ('member_id', 'display_name', 'rank', 'fit_level', 'workload') if k in c}
            for c in rec['candidates']
        ]
        summary = _dumps(compact)
        if len(summary) <= max_chars:
            return summary, False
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


def build_observation(result: ToolResult[Any], *, max_chars: int, table: bool = False) -> tuple[ToolObservation, bool]:
    """D02: ToolResult (port) → ToolObservation (AgentState). Điểm chuyển đổi DUY NHẤT.

    Trả thêm visible_complete. Khi observation bị lược, complete của ToolObservation = False để LLM và
    guard không coi đây là lần đọc đầy đủ (dữ liệu đầy đủ ở adapter nhưng LLM không thấy hết).
    """
    records = extract_records(result)
    payload, clipped = _summary_payload(result)
    if table and isinstance(result.data, PaginatedResult) and result.data.items:
        # One header for the page. Never promote a clipped projection to complete.
        full, _ = _summary_payload(result, text_limit=max_chars)
        if not full.get('clipped_fields'):
            views = full.pop('items')
            columns = list(views[0])
            packed = {**full, 'columns': columns, 'rows': [[row[k] for k in columns] for row in views]}
            if len(json.dumps(packed, ensure_ascii=False, separators=(',', ':'))) <= max_chars:
                payload, clipped = packed, False
    if clipped and isinstance(result.data, (PaginatedResult, WorkItemSummary, WorkItemDetail)):
        # Live F01 timeout: clipping every description >200 chars made a fully read list permanently "not visible",
        # so re-reads could never satisfy the coverage guard. Show full text when the page still fits the SAME
        # observation budget; otherwise keep the clipped, flagged view below (guard semantics unchanged).
        full, full_clipped = _summary_payload(result, _FULL_TEXT_LIMIT)
        if not full_clipped and len(_dumps(full)) <= max_chars:
            payload, clipped = full, False
    if clipped:
        payload['visible_complete'] = False  # báo cho LLM: có title/description bị cắt, không đủ để kết luận "không trùng"
    if 'columns' in payload:
        summary, fits = json.dumps(payload, ensure_ascii=False, separators=(',', ':')), True
    else:
        summary, fits = _fit_summary(payload, max_chars)
    visible_complete = fits and not clipped
    if not visible_complete and (unseen := unseen_work_item_ids(result, summary)):
        # Nêu NGAY các Work Item LLM chưa thấy trọn (bị lược hoặc bị cắt) để LLM đọc bù bằng get_work_item trước khi
        # đề xuất — không đợi guard F01 phủ quyết (live 01a217c6: chỉ đoán được mục bị lược, mất cả run). Chỉ dành
        # đúng chỗ cho danh sách (ID dài nhất × số ID nêu) nên summary vẫn ≤ max_chars.
        longest = max(len(i.work_item_id) for i in result.data.items)
        for _ in range(4):
            shown_n = min(len(unseen), _UNSEEN_IDS_SHOWN)
            reserve = len(_dumps({'unseen_work_item_ids': ['x' * longest] * shown_n, 'unseen_more': 9999})) + 2
            if max_chars <= reserve:
                break
            fitted, _ = _fit_summary(payload, max_chars - reserve)
            refit = unseen_work_item_ids(result, fitted)
            if min(len(refit), _UNSEEN_IDS_SHOWN) <= shown_n and fitted.endswith('}'):
                extra = {'unseen_work_item_ids': refit[:shown_n]}
                if len(refit) > shown_n:
                    extra['unseen_more'] = len(refit) - shown_n
                summary = fitted[:-1] + ', ' + _dumps(extra)[1:]
                break
            unseen = refit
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


def unseen_work_item_ids(result: ToolResult[Any], summary: str) -> list[str]:
    """Work Item của trang mà LLM KHÔNG thấy trọn trong observation `summary` (bị lược hoặc title/description bị cắt).
    Live F01 (project 28 Work Item): trang đọc đủ nhưng vượt observation_summary_max_chars → guard "LLM thấy trọn"
    không bao giờ đạt. Ghi lại đúng các ID này để LLM đọc bù bằng get_work_item (xem full_project_search_complete)."""
    data = result.data
    if result.status == 'ERROR' or not isinstance(data, PaginatedResult):
        return []
    if not data.items or not all(isinstance(i, (WorkItemSummary, WorkItemDetail)) for i in data.items):
        return []
    try:
        shown_items = json.loads(summary).get('items')
    except (ValueError, AttributeError):
        shown_items = None
    shown = {v.get('work_item_id'): v for v in shown_items or [] if isinstance(v, dict)}
    return [i.work_item_id for i in data.items
            if (v := shown.get(i.work_item_id)) is None
            or v.get('title') != i.title or v.get('description') != i.description]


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
