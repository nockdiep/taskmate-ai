"""Ranh giới tích hợp của WI-09 (Protocol do bên dùng khai báo; nhánh khác hiện thực, không cần import agent/).

- PlaneReadPort  : WI-07 (Plane READ adapter). Chỉ READ; mỗi lời gọi thử ĐÚNG 1 lần (retry do dispatcher
                   của Agent quản lý để đếm physical attempt); lỗi dự kiến trả ToolResult(status=ERROR).
- RecommenderPort: WI-08 (F03 recommend_assignees, tool tổng hợp; ngân sách nội bộ 45s do F03 tự quản).
- TraceSink      : WI-11 (trace logger). Phải bỏ qua bản trùng theo event_id (UNIQUE(event_id), docstring EventEnvelope).
- MeetingSourceRegistrarPort: kho nguồn biên bản phía server (F02 từ ô chat chung; cùng kho F07 kiểm MEETING_SPAN).
- LLMPort        : WI-09 (adapter Claude ở agent/llm_anthropic.py; test dùng LLM giả).
- Clock          : đồng hồ tiêm vào để test giới hạn thời gian.

Chỉ dùng DTO dùng chung của WI-06. Không có port WRITE. Port F07/F06 (ngày 3) nằm ở agent/hitl.py.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from shared.contracts import ToolResult
from shared.models import (
    EventEnvelope,
    InternalID,
    MemberSummary,
    NonEmptyStr,
    StrictModel,
    UtcDatetime,
    PaginatedResult,
    PlaneRef,
    ProjectSummary,
    Recommendation,
    RecommendAssigneesInput,
    WorkItemDetail,
    WorkItemSummary,
)

if TYPE_CHECKING:  # tránh import vòng
    from agent.f05 import F05Extraction
    from agent.routing import RouterContext, RouterDecision


@runtime_checkable
class PlaneReadPort(Protocol):
    """Internal read contracts SPEC §9.1 / Contracts §3, §12 (+ timeout_s do Agent cấp)."""

    def list_projects(self, *, actor_scope: str, page_cursor: str | None, timeout_s: float) -> ToolResult[PaginatedResult[ProjectSummary]]: ...
    def list_members(self, *, project_id: str, page_cursor: str | None, timeout_s: float) -> ToolResult[PaginatedResult[MemberSummary]]: ...
    def search_work_items(self, *, project_id: str, query: str | None, page_cursor: str | None, timeout_s: float) -> ToolResult[PaginatedResult[WorkItemSummary]]: ...
    def get_work_item(self, *, project_id: str, work_item_id: str, timeout_s: float) -> ToolResult[WorkItemDetail]: ...
    def list_cycles(self, *, project_id: str, page_cursor: str | None, timeout_s: float) -> ToolResult[PaginatedResult[PlaneRef]]: ...
    def list_labels(self, *, project_id: str, page_cursor: str | None, timeout_s: float) -> ToolResult[PaginatedResult[PlaneRef]]: ...
    def list_states(self, *, project_id: str, page_cursor: str | None, timeout_s: float) -> ToolResult[PaginatedResult[PlaneRef]]: ...


@runtime_checkable
class RecommenderPort(Protocol):
    """F03 tool tổng hợp (SPEC §5, Contracts §4). Trả Recommendation; Agent không tự giao việc."""

    def recommend_assignees(self, request: RecommendAssigneesInput, *, timeout_s: float) -> ToolResult[Recommendation]: ...


@runtime_checkable
class TraceSink(Protocol):
    def emit(self, event: EventEnvelope) -> None: ...


@runtime_checkable
class MeetingSourceRegistrarPort(Protocol):
    """Kho văn bản GỐC biên bản họp phía server (runtime.MeetingSourceStore) — CÙNG kho F07 dùng để kiểm MEETING_SPAN.

    Dùng khi LLM chọn REGISTER_MEETING_SOURCE từ ô chat chung: Agent đăng ký nguyên văn tin nhắn người dùng làm nguồn
    F02 (Contracts §4: meeting_text, project_id, source_ref) trước khi RUN_F02_EXTRACTION. source_ref do server cấp.
    source_ref đã dùng cho văn bản khác → ValueError (không ghi đè bằng chứng)."""

    def register(self, *, project_id: str, source_ref: str, meeting_text: str) -> None: ...


@dataclass(frozen=True)
class WorkItemTemplateCandidate:
    """Read-only template data used by F05; no UI/store types cross this boundary."""

    template_id: str
    name: str
    description: str
    acceptance_criteria: tuple[str, ...]
    keywords: tuple[str, ...]
    version: int


class TemplateCatalogError(RuntimeError):
    """The optional template catalog could not be read."""


@runtime_checkable
class TemplateCatalogPort(Protocol):
    """Read active templates visible to one already-selected project."""

    def list_visible_templates(self, *, project_id: str) -> list[WorkItemTemplateCandidate]: ...


@runtime_checkable
class Clock(Protocol):
    def monotonic(self) -> float: ...
    def now(self) -> datetime: ...
    def sleep(self, seconds: float) -> None: ...


@dataclass(frozen=True)
class LLMUsage:
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: int | None = None
    cache_read_input_tokens: int | None = None      # prompt caching (Claude); None = provider không báo
    cache_creation_input_tokens: int | None = None


@dataclass(frozen=True)
class LLMCall:
    """Kết quả một lời gọi LLM logic: giá trị đã parse + usage để ghi agent.llm.usage."""
    value: Any
    usage: LLMUsage | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class LLMError(Exception):
    """Lỗi gọi LLM. Adapter dịch lỗi SDK về hai loại dưới đây."""


LLMFailureCategory = Literal['RATE_LIMIT', 'TIMEOUT', 'CONNECTION', 'SERVER', 'AUTH', 'BAD_REQUEST', 'REFUSAL',
                             'AGENT_TIME', 'NOT_CONFIGURED', 'UNKNOWN']


def llm_failure_category(kind: str | None, http_status: int | None) -> LLMFailureCategory:
    """Phân loại AN TOÀN lỗi provider cho log/báo cáo (chỉ mã + HTTP status, không nội dung/khóa).
    kind: phân loại của adapter ('timeout' | 'retryable' | 'fatal' | None)."""
    if http_status == 429:
        return 'RATE_LIMIT'
    if http_status == 408 or kind == 'timeout':
        return 'TIMEOUT'
    if http_status in (401, 403):
        return 'AUTH'
    if http_status is not None and http_status >= 500:
        return 'SERVER'
    if http_status is not None and 400 <= http_status < 500:
        return 'BAD_REQUEST'
    if http_status is None and kind == 'retryable':
        return 'CONNECTION'
    return 'UNKNOWN'


class LLMUnavailableError(LLMError):
    """LLM không dùng được sau retry của SDK (mạng, 429, 5xx, refusal, model lệch) → stop LLM_UNAVAILABLE.

    Trường chẩn đoán AN TOÀN (không nội dung prompt/output, không khóa): category, http_status của lần thử cuối,
    số lần thử, thời gian đã chờ. Mặc định UNKNOWN → mọi chỗ dựng lỗi cũ vẫn hợp lệ."""

    def __init__(self, message: str = '', *, category: LLMFailureCategory = 'UNKNOWN', http_status: int | None = None,
                 attempts: int | None = None, elapsed_ms: int | None = None):
        super().__init__(message)
        self.category = category
        self.http_status = http_status
        self.attempts = attempts
        self.elapsed_ms = elapsed_ms

    def safe_details(self) -> dict[str, Any]:
        return {'provider_error': self.category, 'http_status': self.http_status, 'attempts': self.attempts,
                'elapsed_ms': self.elapsed_ms}

    def safe_summary(self) -> str:
        parts = [self.category]
        if self.http_status is not None:
            parts.append(f'HTTP {self.http_status}')
        if self.attempts is not None:
            parts.append(f'{self.attempts} lần thử')
        if self.elapsed_ms is not None:
            parts.append(f'{self.elapsed_ms / 1000:.1f}s')
        return ', '.join(parts)


class LLMInvalidOutputError(LLMError):
    """LLM trả nội dung không đúng schema → Agent đếm invalid output, quá ngưỡng → LLM_UNAVAILABLE."""


class UserReply(StrictModel):
    """Câu trả lời của người dùng cho câu hỏi làm rõ (WI-10 gửi qua backend → AgentRunner.resume_user_reply).

    - clarification_id: phải khớp câu hỏi đang chờ (WaitUserInterrupt.clarification_id).
    - reply_id: khóa idempotency do UI/backend cấp; gửi lặp cùng reply_id → ALREADY_PROCESSED, không chạy lại.
    Actor KHÔNG nằm trong body: runner nhận session_user_id từ phiên phía server.
    """
    clarification_id: InternalID
    reply_id: NonEmptyStr
    text: NonEmptyStr
    received_at: UtcDatetime


WAIT_USER_INTERRUPT_SCHEMA = 'wi09.wait_user.v1'


@runtime_checkable
class LLMPort(Protocol):
    model_version: str

    def route(self, context: 'RouterContext', *, timeout_s: float | None = None) -> LLMCall:  # value: RouterDecision
        """timeout_s = thời gian Agent còn lại (§3.2); adapter không được chờ lâu hơn."""
        ...

    def extract_f05(self, request_text: str, *, timeout_s: float | None = None,
                    reference_date: 'date | None' = None) -> LLMCall:  # value: F05Extraction
        """reference_date: ngày nghiệp vụ hiện tại (Asia/Ho_Chi_Minh, D27) để hiểu hạn chót không ghi năm."""
        ...

    def extract_f02(self, meeting_text: str, *, timeout_s: float | None = None,
                    reference_date: 'date | None' = None) -> LLMCall:  # value: agent.f02.F02ExtractionLLM
        """Ngày 3: F02 Meeting-to-Work. meeting_text là dữ liệu KHÔNG TIN CẬY (§7.2)."""
        ...

    def verify_f01_scope(self, payload_json: str, *, timeout_s: float | None = None) -> LLMCall:
        """F01 (router v17): kiểm chứng ngữ nghĩa căn cứ phạm vi; value: agent.f01_scope.F01ScopeVerdict.
        payload_json do backend dựng (agent.f01_scope.scope_request); nội dung hội thoại là dữ liệu không tin cậy."""
        ...
