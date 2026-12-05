"""AgentGraphState = AgentState (WI-06, giữ nguyên trường + validator) + trường runtime riêng của Agent.

Quy tắc với LangGraph (đã kiểm chứng bằng spike khi bắt đầu WI-09):
- Node nhận instance Pydantic, trả dict chứa phần thay đổi; invoke() trả dict.
- Cập nhật sai đi thẳng tới END KHÔNG bị validate → mọi node phải trả qua apply_update().
- Không sửa state tại chỗ: copy (model_copy(deep=True)) rồi mới gọi ToolBudget.record_tool_call().
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import Field

from agent.f02 import F02Extraction, MeetingInput
from agent.f05 import F05Extraction
from agent.hitl import ReviewOutcome
from agent.planning import PlanStep
from agent.routing import RouterDecision
from shared.models import (
    AgentState,
    ErrorCode,
    EventEnvelope,
    F01Result,
    F02Result,
    F05Result,
    ProposalBatch,
    ProposedAction,
    ReviewRequest,
    Execution,
    ValidationResult,
    InternalID,
    NonEmptyStr,
    Recommendation,
    StopReason,
    StrictModel,
    ToolObservation,
    UtcDatetime,
)


@dataclass(frozen=True)
class AgentLimits:
    """Giới hạn ngoài ToolBudget (15 calls / 60s / 3 rejects lấy từ shared ToolBudget, SPEC §3.2).

    Nguồn từng giá trị (CONFIGURABLE DEFAULTS — không phải quy định của SPEC trừ khi ghi rõ):
    - f03_timeout_s = 45: SPEC §3.2.
    - max_read_attempts = 2 (gồm lần đầu): Leader duyệt.
    - max_reasoning_steps / max_non_progress_streak / max_invalid_llm_outputs = 25/3/2: Leader duyệt, đo lại D2.
    - max_clarification_rounds = 3 mỗi thread: quyết định MVP của Leader (không phải quy định gốc SPEC).
    - F05 extraction KHÔNG tính vào 15 lời gọi tool (Leader quyết định tạm thời); vẫn tính bước reasoning và thời gian.
    - read_tool_timeout_s = 10, retry_backoff_s = 0.5, max_inflight_adapter_calls = 4: mặc định kỹ thuật CHƯA được
      duyệt; SPEC §9.1 chỉ yêu cầu "có timeout".
    - observation_summary_max_chars = 12000 (P0 2026-11-23, duyệt A1; trước: 4000): giới hạn NGỮ CẢNH, không phải thời
      gian. 4000 ký tự chỉ chứa ~10 Work Item (~366 ký tự/item) → project 16 item luôn bị lược, guard "LLM thấy trọn"
      của F01/F02 không thể đạt → LIMIT_REACHED. 12000 chứa ~30 item; lớn hơn vẫn lược như cũ (visible_complete=False).
    """
    max_reasoning_steps: int = 25
    max_non_progress_streak: int = 3
    max_invalid_llm_outputs: int = 2
    max_read_attempts: int = 2
    max_clarification_rounds: int = 3
    read_tool_timeout_s: float = 10.0
    f03_timeout_s: float = 45.0
    retry_backoff_s: float = 0.5
    observation_summary_max_chars: int = 12000
    max_inflight_adapter_calls: int = 4
    planning_enabled: bool = False
    """V3.2 §13.1: Planning/Replanning chi phối vòng lặp (cờ TASKMATE_PLANNING_ENABLED, mặc định tắt)."""
    read_only: bool = False
    """V3.2 §4: entrypoint Agent nền — chỉ đọc/phân tích; BUILD_PROPOSAL/ASK/F02/F05 bị guard chặn."""
    background_f03_budget_s: float | None = None
    """Agent nền: ngân sách RIÊNG cho tổng thời gian F03 của một job (TÁCH khỏi max_run_seconds dành cho suy luận +
    đọc Plane). None = hành vi cũ (F03 tính vào ngân sách Agent). Hết ngân sách → lời gọi F03 bị từ chối có phản hồi,
    Agent tự kết luận bằng dữ liệu hiện có."""
    interactive_wait_s: float = 0.0
    """Agent nền: khi người dùng đang chat, CHỜ tối đa chừng này giây tại điểm an toàn (trước lời gọi LLM / tool) rồi
    chạy tiếp, thay vì bỏ cả job (bỏ phí các bước LLM đã trả tiền). 0 = hoãn ngay như cũ."""
    interactive_wait_total_s: float = 0.0
    """Tổng thời gian chờ tối đa của một run (giữ giới hạn thời gian job khớp lease)."""
    f03_parallel: int = 1
    """Số lời gọi F03 ĐỘC LẬP (cùng một batch recommend_assignees, đã qua guard) được chạy đồng thời. 1 = tuần tự."""

    def recursion_limit(self) -> int:
        # Lưới an toàn cuối: mỗi vòng tối đa ~3 node (route → execute → observe) + node mở/đóng.
        return self.max_reasoning_steps * 4 + 10


ObservedKind = Literal['PROJECT', 'MEMBER', 'WORK_ITEM', 'CYCLE', 'LABEL', 'STATE', 'RECOMMENDATION']


class ObservedRecord(StrictModel):
    """Bản ghi tối thiểu của dữ liệu ĐÃ THỰC SỰ đọc qua tool — dùng để chống ID bịa và resolve tên."""
    kind: ObservedKind
    source_id: NonEmptyStr
    project_id: str | None = None
    name: str | None = None
    call_id: InternalID
    tool_contract: NonEmptyStr
    observed_at: UtcDatetime
    attrs: dict[str, Any] = Field(default_factory=dict)


class ToolCallRecord(StrictModel):
    call_id: InternalID
    tool_contract: NonEmptyStr
    args_key: str
    status: Literal['SUCCESS', 'ERROR', 'INCOMPLETE']
    complete: bool
    """Dữ liệu trang này đủ theo adapter (ToolResult.read_complete)."""
    visible_complete: bool = True
    """LLM thấy đủ mọi item của trang (False khi observation phải lược bớt item vì giới hạn độ dài)."""
    unseen_ids: list[str] = Field(default_factory=list)
    """Khi visible_complete=False: Work Item của trang mà LLM KHÔNG thấy trọn (bị lược hoặc title/description bị cắt).
    Rỗng = không xác định (bản ghi cũ) → không được coi là đã thấy bù qua get_work_item."""
    chain_key: str = ''
    """tool + tham số trừ page_cursor: các trang của cùng một truy vấn có cùng chain_key."""
    page_cursor: str | None = None
    next_cursor: str | None = None
    draft_fp: str | None = None
    """Fingerprint draft lúc gọi tool phụ thuộc nội dung task (search_work_items: 'duplicate', recommend_assignees: 'f03').
    Bằng chứng chỉ được dùng khi khớp fingerprint của draft HIỆN HÀNH (C3/C4)."""
    run_id: str | None = None
    """Run đã thực hiện lời gọi (guard REPEATED_TIMEOUT chỉ xét trong CÙNG run). None = bản ghi cũ trước P0."""
    attempt_count: int = Field(default=1, ge=1)
    """Số lần thử vật lý của lời gọi logic (dispatcher tự retry lỗi đọc tạm thời)."""


class PendingObservation(StrictModel):
    observation: ToolObservation
    records: list[ObservedRecord] = Field(default_factory=list)
    call_record: ToolCallRecord
    recommendation: Recommendation | None = None
    recommendation_title: str | None = None
    """Title bản nháp đã truyền cho recommend_assignees (hạng mục F01/F02); None = bản nháp F05."""


class F03Outcome(StrictModel):
    """Kết quả xử lý F03 cho proposal (B3). Ghi nhận cả khi KHÔNG gọi để có căn cứ audit/trace.

    status: NOT_REQUIRED (assignee được chỉ định rõ), RECOMMENDED (có Recommendation; người dùng chọn ở F06),
            FAILED (đã gọi nhưng lỗi), SKIPPED (không gọi, có skip_reason được backend kiểm chứng).
    """
    status: Literal['NOT_REQUIRED', 'RECOMMENDED', 'FAILED', 'SKIPPED']
    skip_reason: str | None = None
    error_code: ErrorCode | None = None
    recommendation_id: InternalID | None = None
    data_complete: bool | None = None
    limitations: list[str] = Field(default_factory=list)


class F02AssigneeTarget(StrictModel):
    """Một assignee field thuộc đúng F02 extraction đang được hỏi trong clarification."""
    extract_id: InternalID
    candidate_member_ids: list[NonEmptyStr] = Field(default_factory=list)


class F02GroundedAssignee(StrictModel):
    """Mapping đã được backend đối chiếu với reply và member records đã đọc từ Plane."""
    extract_id: InternalID
    member_id: NonEmptyStr
    clarification_id: InternalID
    reply_id: NonEmptyStr
    evidence_quote: NonEmptyStr


class UserTurn(StrictModel):
    """Câu trả lời của người dùng cho một Clarification (nội dung nằm trong checkpoint, không vào trace)."""
    reply_id: NonEmptyStr
    clarification_id: InternalID
    text: NonEmptyStr
    received_at: UtcDatetime
    f02_assignee_extract_id: InternalID | None = None
    # Field mới có default để checkpoint cũ (kể cả WAIT_USER) vẫn deserialize được.
    f02_assignee_targets: list[F02AssigneeTarget] = Field(default_factory=list)


class AgentGraphState(AgentState):
    run_id: InternalID
    trace_id: InternalID
    user_request: NonEmptyStr
    previous_exchange: list[dict[str, str]] = Field(default_factory=list)
    parent_run_id: InternalID | None = None

    pending_clarification_id: InternalID | None = None
    pending_f02_assignee_extract_id: InternalID | None = None
    pending_f02_assignee_targets: list[F02AssigneeTarget] = Field(default_factory=list)
    f02_grounded_assignees: dict[str, F02GroundedAssignee] = Field(default_factory=dict)
    clarification_rounds: int = Field(default=0, ge=0)
    user_turns: list[UserTurn] = Field(default_factory=list)
    processed_reply_ids: list[str] = Field(default_factory=list)
    continuation_run_id: InternalID | None = None
    """run_id của continuation, sinh CÙNG LÚC với việc ghi nhận reply (wait_user) → nếu process chết trước khi
    start_continuation xong, chạy lại vẫn ra đúng một continuation logic."""
    recommendation_draft_fp: str | None = None
    """Fingerprint ('f03') của draft mà Recommendation hiện có được tính cho (SR3/C4)."""
    f05_turns_seen: int | None = None
    """Số user_turns tại thời điểm trích xuất F05; có câu trả lời mới thì được trích xuất lại."""
    f01_scope_verdicts: dict[str, dict[str, Any]] = Field(default_factory=dict)
    seeded_actions: list[ProposedAction] = Field(default_factory=list)
    """Action dựng sẵn từ khuyến nghị Proactive ĐÃ KIỂM CHỨNG + dữ liệu Plane đọc lại ngay lúc bấm (backend). Graph đi
    thẳng vào F07 → F06 (không router/LLM); rỗng = luồng Agent bình thường."""
    seeded_source_ref: str | None = None
    """Cache phán quyết kiểm chứng phạm vi F01 (agent/f01_scope.py) theo fingerprint (hội thoại + hạng mục cần kiểm)."""

    active_elapsed_ms: int = Field(default=0, ge=0)
    f03_elapsed_ms: int = Field(default=0, ge=0)
    """Tổng thời gian F03 trong run (so với AgentLimits.background_f03_budget_s của Agent nền)."""
    interactive_wait_ms: int = Field(default=0, ge=0)
    """Tổng thời gian Agent nền đã chờ người dùng chat xong trong run (không tính vào ngân sách suy luận)."""
    reasoning_steps: int = Field(default=0, ge=0)
    non_progress_streak: int = Field(default=0, ge=0)
    invalid_llm_outputs: int = Field(default=0, ge=0)
    physical_attempts: int = Field(default=0, ge=0)

    pending_decision: RouterDecision | None = None
    queued_reads: list[RouterDecision] = Field(default_factory=list)
    pending_stop: StopReason | None = None
    limit_kind: str | None = None

    pending_observation: PendingObservation | None = None
    """Kết quả execute_read_tool đã chuẩn hóa (không dùng ToolResult generic trong state: checkpoint không
    khôi phục được kiểu generic). observe đưa vào ngữ cảnh rồi xóa."""
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
    observed_records: dict[str, ObservedRecord] = Field(default_factory=dict)
    guard_feedback: list[str] = Field(default_factory=list)

    f05_extraction: F05Extraction | None = None
    f05_result: F05Result | None = None
    planned_action_id: InternalID | None = None
    recommendation: Recommendation | None = None
    item_recommendations: dict[str, Recommendation] = Field(default_factory=dict)
    """F03 cho TỪNG hạng mục F01/F02 (SPEC §4.5), khóa recommendation_id. Chỉ chứa Recommendation F03 đã trả hợp lệ
    (F07 verify bên trong F03 đạt). Không thay `recommendation` (luồng F05)."""
    item_recommendation_titles: dict[str, str] = Field(default_factory=dict)
    """recommendation_id → title bản nháp (đã chuẩn hóa) dùng khi gọi F03 — guard F01/F02 đối chiếu đúng hạng mục."""
    f03_available: bool = True
    f03_outcome: F03Outcome | None = None
    working_notes: str = ''
    """Ghi chú làm việc gần nhất của LLM (RouterDecision.working_notes): mang tính liên tục giữa các lượt suy luận."""
    # V3.2 Planning/Replanning (agent/planning.py) — mặc định rỗng: checkpoint cũ và planning tắt không đổi hành vi.
    plan: list[PlanStep] = Field(default_factory=list)
    plan_version: int = 0
    replan_count: int = 0
    replan_history: list[str] = Field(default_factory=list)
    replan_required: str | None = None
    active_plan_step: str | None = None
    attempted_plan_steps: list[str] = Field(default_factory=list)
    verified_plan_steps: dict[str, list[str]] = Field(default_factory=dict)
    plan_observations_seen: int = 0
    last_rejected_proposal: dict[str, Any] | None = None
    """Proposal gần nhất bị guard/F07 từ chối (đã kèm lý do trong guard_feedback) — để LLM sửa đúng phần lỗi."""
    answer_text: str | None = None
    answer_recommendation_id: InternalID | None = None
    answer_basis: Literal['LLM_NO_READ', 'LLM_VERIFIED_READ', 'BACKEND_UNVERIFIED_READ', 'F03_VERIFIED_RECOMMENDATION',
                          'VERIFIED_OVERDUE_ITEM'] | None = None
    """B2: nguồn của câu trả lời hiển thị. BACKEND_UNVERIFIED_READ = có lần đọc chưa xác minh được → câu trả lời do
    backend dựng từ trạng thái READ, KHÔNG dùng văn bản của LLM."""
    answer_limitations: list[dict[str, str]] = Field(default_factory=list)

    # ---- ngày 3: phạm vi tin cậy, F02, ProposalBatch, HITL
    project_scope_locked: bool = False
    """True khi project_id do server session cấp: LLM không được đổi sang project khác (guard PROJECT_SCOPE_LOCKED)."""
    session_member_id: str | None = None
    """Plane member ID của người yêu cầu do server ánh xạ từ phiên (không từ LLM/client)."""
    meeting_input: MeetingInput | None = None
    meeting_source_registrable: bool = False
    """Có kho nguồn biên bản phía server (AgentDeps.meeting_sources) → LLM được chọn REGISTER_MEETING_SOURCE để biến
    tin nhắn chat thành nguồn F02. False → guard từ chối (F07 không thể kiểm MEETING_SPAN)."""
    f02_extraction: F02Extraction | None = None
    f02_result: F02Result | None = None
    f01_result: F01Result | None = None
    """F01 Goal-to-Work (§4.1): kết quả đối chiếu KEEP/PARTIAL/CREATE/CLARIFY của lần BUILD_PROPOSAL F01 gần nhất."""
    proposal_batch: ProposalBatch | None = None
    validation_results: list[ValidationResult] = Field(default_factory=list)
    validator_rejected_actions: list[ProposedAction] = Field(default_factory=list)
    review_request: ReviewRequest | None = None
    review_outcome: ReviewOutcome | None = None
    executions: list[Execution] = Field(default_factory=list)

    trace_outbox: list[EventEnvelope] = Field(default_factory=list)


def record_key(kind: str, source_id: str, project_id: str | None = None) -> str:
    if kind == 'MEMBER':
        return f'{kind}:' + json.dumps([project_id, source_id], ensure_ascii=False)
    return f'{kind}:{source_id}'


def apply_update(state: AgentGraphState, update: dict[str, Any]) -> dict[str, Any]:
    """Validate TOÀN BỘ state sau cập nhật ngay tại node (gồm validator chéo của AgentState) rồi trả update."""
    cls = type(state)
    merged = {name: getattr(state, name) for name in cls.model_fields}
    merged.update(update)
    cls.model_validate(merged)
    return update


class NodeTimer:
    """Đo thời gian chạy trong MỘT node bằng đồng hồ monotonic của process hiện tại.

    Thời gian Agent tích lũy nằm ở state.active_elapsed_ms (lưu được qua checkpoint); không so sánh
    monotonic giữa các process.
    """

    def __init__(self, clock: Any):
        self._clock = clock
        self._start = clock.monotonic()
        self._excluded = 0.0

    def exclude(self, seconds: float) -> None:
        """Trừ khoảng thời gian không tính vào ngân sách Agent (thời gian chạy bên trong F03, §3.2)."""
        self._excluded += max(0.0, seconds)

    def elapsed_ms(self) -> int:
        return max(0, int(round((self._clock.monotonic() - self._start - self._excluded) * 1000)))


def agent_time_ms(state: AgentGraphState, timer: NodeTimer) -> int:
    return state.active_elapsed_ms + timer.elapsed_ms()


def time_exhausted(state: AgentGraphState, timer: NodeTimer) -> bool:
    return agent_time_ms(state, timer) >= state.tool_budget.max_run_seconds * 1000


def latest_observation_time(state: AgentGraphState) -> datetime | None:
    times = [o.observed_at for o in state.observations]
    return max(times) if times else None


def conversation_text(state: AgentGraphState) -> str:
    """Yêu cầu gốc + các câu trả lời làm rõ (đầu vào F05 sau khi resume)."""
    return '\n'.join([state.user_request, *(t.text for t in state.user_turns)])
