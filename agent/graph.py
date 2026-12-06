"""LangGraph của WI-09 (SPEC v7.2 §3).

START → load_minimal_context → reason_and_route
reason_and_route ─┬ CALL_READ_TOOL     → execute_read_tool → observe → reason_and_route
                  ├ RUN_F05_EXTRACTION → run_f05 → reason_and_route
                  ├ ASK_CLARIFY        → ask_clarify → wait_user[interrupt] → start_continuation → reason_and_route
                  ├ REGISTER_MEETING_SOURCE → register_meeting_source → reason_and_route
                  │                      (ô chat chung: LLM coi tin nhắn là biên bản → nguồn F02 phía server)
                  ├ RUN_F02_EXTRACTION → run_f02 → reason_and_route                (ngày 3, chỉ khi có biên bản họp)
                  ├ ANSWER_READ_ONLY   → answer_read_only → finish
                  ├ BUILD_PROPOSAL     → build_proposal ─┬ F07/F06 chưa nối → finish (BLOCKED, fail closed)
                  │                                      ├ F07 từ chối hết → reason_and_route (≤3 lần/run → BLOCKED)
                  │                                      └ ProposalBatch → request_review → wait_review[interrupt]
                  │                                          → apply_review (APPROVED/REJECTED) → finish (COMPLETED)
                  └ STOP / giới hạn    → finish
Không có cạnh cố định nào giữa F05/F02, các read tool và F03: chỉ reason_and_route có cạnh điều kiện tỏa ra
các nhánh, và nhánh nào chạy do LLM chọn (guard chỉ phủ quyết). LLM KHÔNG có nhánh nào để duyệt/từ chối:
quyết định chỉ đến từ ReviewServicePort sau khi người duyệt gửi qua runner.submit_review.

WAIT_USER / PENDING_REVIEW (SPEC §3, §6, §6.1): interrupt cần checkpointer (AgentRunner luôn cấp).
Ngày 3: review service là in-memory (MOCK) → chưa có durable resume PENDING_REVIEW sau restart (ngày 4).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from agent import trace
from agent.f02 import (
    F02_PROMPT_VERSION,
    F02Extraction,
    MeetingInput,
    build_f02_result,
    extract_meeting,
    meeting_span,
)
from agent import f01_scope
from agent.f01 import build_f01_result, f01_answer, goal_evidence, goal_ref
from agent.f05 import F05_PROMPT_VERSION, F05Extraction, build_f05_result, extract_chat_request, to_work_item_draft
from agent.hitl import (
    ApprovedActionValidatorPort,
    ExecutionStorePort,
    ExecutorPort,
    REVIEW_INTERRUPT_SCHEMA,
    ProposalValidatorPort,
    ReviewEditRecord,
    ReviewerContext,
    ReviewResumePayload,
    ReviewServicePort,
    pseudonymize,
    review_summary,
    revise_action,
)
from agent.ids import new_id
from agent.ports import (
    WAIT_USER_INTERRUPT_SCHEMA,
    Clock,
    LLMCall,
    LLMInvalidOutputError,
    LLMPort,
    LLMUnavailableError,
    MeetingSourceRegistrarPort,
    PlaneReadPort,
    RecommenderPort,
    TemplateCatalogError,
    TemplateCatalogPort,
    UserReply,
)
from agent.planning import check_plan, observe_for_replan, planning_view, read_only_violation
from agent.routing import (
    ROUTER_PROMPT_VERSION,
    change_recommendation,
    check_change_dates,
    RouterContext,
    RouterDecision,
    check_decision,
    current_draft_fp,
    due_answer_issues,
    observed_overdue_item,
    needs_due_evidence,
    read_only_recommendation,
    recommendation_scope,
    recommendation_summary,
    recommendations_by_item,
    records_of,
    tool_call_args,
    effective_project_id,
    expand_reads,
    f01_scope_analysis,
    full_project_search_complete,
    f02_member,
    validate_f02_assignee_selections,
    f02_duplicate_check_complete,
    fresh_recommendation,
    is_read_failure,
    item_recommendation_ids,
    latest_f03_call,
    norm_name,
    read_complete_for,
    resolve_member,
    unresolved_reads,
    work_item_due_view,
)
from agent.state import (
    AgentGraphState,
    AgentLimits,
    F03Outcome,
    F02AssigneeTarget,
    F02GroundedAssignee,
    F05TemplateMatch,
    NodeTimer,
    ObservedRecord,
    PendingObservation,
    ToolCallRecord,
    UserTurn,
    agent_time_ms,
    apply_update,
    conversation_text,
    latest_observation_time,
    record_key,
    time_exhausted,
)
from agent.tools import (
    DispatchRequest,
    RecommendAssigneesArgs,
    ToolDispatcher,
    args_key,
    build_observation,
    unseen_work_item_ids,
    chain_key,
    extract_records,
    next_cursor_of,
    tool_catalog,
)
from shared.errors import default_retryable
from shared.hashing import compute_payload_hash
from shared.errors import PolicyRuleId
from shared.models import (
    BUSINESS_TIMEZONE,
    ActionStatus,
    ApproverRole,
    AssignmentResolution,
    Clarification,
    ContractError,
    CreateWorkItemPayload,
    DuplicateCandidate,
    ErrorCode,
    Execution,
    ExecutionAttemptStatus,
    Intent,
    MessageRef,
    Operation,
    AssignPayload,
    EvidenceRef,
    UpdateWorkItemPayload,
    ProposalBatch,
    ProposedAction,
    Recommendation,
    RecommendAssigneesInput,
    ReviewDecision,
    SourceFeature,
    StopReason,
    ToolBudget,
    ValidationResult,
    WaitState,
    WorkItemDraft,
)

_EXECUTION_TO_ACTION_STATUS = {
    ExecutionAttemptStatus.EXECUTING: ActionStatus.EXECUTING,
    ExecutionAttemptStatus.SUCCESS: ActionStatus.SUCCESS,
    ExecutionAttemptStatus.PARTIAL_SUCCESS: ActionStatus.PARTIAL_SUCCESS,
    ExecutionAttemptStatus.UNKNOWN_RESULT: ActionStatus.UNKNOWN_RESULT,
    ExecutionAttemptStatus.FAILED: ActionStatus.FAILED,
}

PROMPT_VERSION = (f'{ROUTER_PROMPT_VERSION}+{F05_PROMPT_VERSION}+{F02_PROMPT_VERSION}'
                  f'+{f01_scope.F01_SCOPE_PROMPT_VERSION}')
_log = logging.getLogger(__name__)
F07_NOT_WIRED_MESSAGE ='F07 Validator/F06 Review chưa được nối: proposal giữ ở DRAFT, không chuyển sang review (fail closed)'
F07_LIMIT_MESSAGE = 'F07 từ chối đề xuất 3 lần trong run: dừng BLOCKED, không tự sửa tiếp (F07-LIMIT-001, §3.2)'
_GUARD_FEEDBACK_KEEP = 8


@dataclass
class AgentDeps:
    plane: PlaneReadPort
    llm: LLMPort
    clock: Clock
    recommender: RecommenderPort | None = None
    limits: AgentLimits = field(default_factory=AgentLimits)
    prompt_version: str = PROMPT_VERSION
    validator: ProposalValidatorPort | None = None
    """F07 validate_proposal. None → proposal giữ DRAFT, run BLOCKED (fail closed, hành vi ngày 2)."""
    review: ReviewServicePort | None = None
    """F06 Review Service. None → không có PENDING_REVIEW, run BLOCKED (fail closed)."""
    approval_validator: ApprovedActionValidatorPort | None = None
    """F07 revalidation boundary immediately before F08."""
    executor: ExecutorPort | None = None
    """F08 boundary; owns Plane WRITE credentials."""
    execution_store: ExecutionStorePort | None = None
    """Durable execution claim. None → dùng `review` nếu nó hiện thực ExecutionStorePort (SQLiteReviewService);
    có F08 mà không có store → fail closed, không gọi F08."""
    yield_to_interactive: Callable[[], bool] | None = None
    work_item_fingerprint: Callable[[Any], str] | None = None
    """B1: hàm before_state_fingerprint CỦA F07/F08 (validator.fingerprint) do runtime truyền vào — agent không import
    validator. None → không lập được đề xuất thay đổi Work Item đã có (fail closed)."""
    write_basis_plane: PlaneReadPort | None = None
    """B1: cổng đọc FRESH (không qua cache V3) để lấy trạng thái hiện tại + before_state_fingerprint khi Agent đề xuất
    thay đổi Work Item đã có. None → dùng `plane`."""
    meeting_sources: MeetingSourceRegistrarPort | None = None
    """Kho nguồn biên bản phía server (CÙNG kho F07 đọc để kiểm MEETING_SPAN). None → REGISTER_MEETING_SOURCE bị guard
    từ chối (F02 chỉ qua runner.start_meeting như trước)."""
    template_catalog: TemplateCatalogPort | None = None
    """Danh mục Work Item Template chỉ đọc; F05 chỉ dùng để bổ sung description/criteria còn trống."""


class _Nodes:
    def __init__(self, deps: AgentDeps):
        self.d = deps
        self.lim = deps.limits
        self.dispatcher = ToolDispatcher(
            plane=deps.plane,
            recommender=deps.recommender,
            clock=deps.clock,
            max_attempts=self.lim.max_read_attempts,
            read_timeout_s=self.lim.read_tool_timeout_s,
            f03_timeout_s=self.lim.f03_timeout_s,
            retry_backoff_s=self.lim.retry_backoff_s,
            max_inflight=self.lim.max_inflight_adapter_calls,
        )

    # ------------------------------------------------------------------ tiện ích chung

    def _now(self):
        return self.d.clock.now()

    def _stop(self, upd: dict[str, Any], reason: StopReason, limit_kind: str | None = None,
              error: ContractError | None = None, state: AgentGraphState | None = None) -> None:
        upd['pending_stop'] = reason
        upd['limit_kind'] = limit_kind
        upd['pending_decision'] = None
        upd['queued_reads'] = []
        if error is not None and state is not None:
            upd['errors'] = [*state.errors, error]

    def _feedback(self, state: AgentGraphState, reason: str) -> list[str]:
        return [*state.guard_feedback, reason][-_GUARD_FEEDBACK_KEEP:]

    def _usage_event(self, state: AgentGraphState, call: LLMCall, purpose: str):
        u = call.usage
        return trace.llm_usage(state, self._now(), purpose=purpose, model=u.model if u else None,
                               input_tokens=u.input_tokens if u else None, output_tokens=u.output_tokens if u else None,
                               latency_ms=u.latency_ms if u else None,
                               cache_read_input_tokens=getattr(u, 'cache_read_input_tokens', None),
                               cache_creation_input_tokens=getattr(u, 'cache_creation_input_tokens', None))

    def _model_mismatch(self, call: LLMCall) -> bool:
        return bool(call.usage and call.usage.model and call.usage.model != self.d.llm.model_version)

    def _llm_unavailable(self, state: AgentGraphState, upd: dict[str, Any], detail: str,
                         details: dict[str, Any] | None = None) -> None:
        self._stop(upd, StopReason.LLM_UNAVAILABLE, error=ContractError(
            code=ErrorCode.LLM_UNAVAILABLE, safe_message=detail, retryable=False, details=details), state=state)

    def _provider_unavailable(self, state: AgentGraphState, upd: dict[str, Any], stage: str, exc: Exception) -> None:
        """LLM_UNAVAILABLE kèm phân loại AN TOÀN của provider (RATE_LIMIT / TIMEOUT / CONNECTION / …, HTTP status, số
        lần thử, thời gian) — không nội dung, không khóa. Ghi vào ContractError (UI/eval/checkpoint) và log."""
        summary = exc.safe_summary() if isinstance(exc, LLMUnavailableError) else type(exc).__name__
        details = exc.safe_details() if isinstance(exc, LLMUnavailableError) else None
        _log.warning('llm unavailable stage=%s run=%s %s', stage, state.run_id,
                     ' '.join(f'{k}={v}' for k, v in (details or {}).items()) or type(exc).__name__)
        self._llm_unavailable(state, upd, f'{stage} LLM không khả dụng: {summary}', details=details)

    def _invalid_output(self, state: AgentGraphState, upd: dict[str, Any], detail: str) -> None:
        count = state.invalid_llm_outputs + 1
        upd['invalid_llm_outputs'] = count
        upd['guard_feedback'] = self._feedback(state, f'output trước sai schema: {detail}')
        upd['pending_decision'] = None
        if count >= self.lim.max_invalid_llm_outputs:
            self._llm_unavailable(state, upd, f'LLM trả sai schema {count} lần liên tiếp')

    def _bump_non_progress(self, state: AgentGraphState, upd: dict[str, Any]) -> None:
        streak = state.non_progress_streak + 1
        upd['non_progress_streak'] = streak
        if streak >= self.lim.max_non_progress_streak:
            self._stop(upd, StopReason.LIMIT_REACHED, 'non_progress')

    def _context(self, state: AgentGraphState, timer: NodeTimer) -> RouterContext:
        b = state.tool_budget
        # D27: cùng công thức reference_date của F05/F02 (Clock của deps → BUSINESS_TIMEZONE).
        business_date = self._now().astimezone(BUSINESS_TIMEZONE).date()
        due_rows, due_truncated = work_item_due_view(state, business_date)
        call_args = tool_call_args(state)
        f02_turn = next((t for t in reversed(state.user_turns)
                         if t.f02_assignee_targets or t.f02_assignee_extract_id), None)
        f02_clarification = None
        if f02_turn is not None:
            targets = list(f02_turn.f02_assignee_targets)
            if not targets and f02_turn.f02_assignee_extract_id:  # old checkpoint
                targets = [F02AssigneeTarget(extract_id=f02_turn.f02_assignee_extract_id)]
            items = {i.extract_id: i for i in state.f02_extraction.candidates()} if state.f02_extraction else {}
            f02_clarification = {
                'clarification_id': f02_turn.clarification_id,
                'reply': f02_turn.text,
                'targets': [{'extract_id': t.extract_id,
                             'title': items[t.extract_id].title if t.extract_id in items else None,
                             'candidate_member_ids': list(t.candidate_member_ids),
                             'already_grounded_member_id': (
                                 state.f02_grounded_assignees[t.extract_id].member_id
                                 if t.extract_id in state.f02_grounded_assignees else None)} for t in targets],
            }
        return RouterContext(
            business_date=business_date.isoformat(),
            work_item_due_status=due_rows,
            due_status_truncated=due_truncated,
            user_request=(f'Chuyển biên bản đã đăng ký {state.meeting_input.source_ref} thành đề xuất công việc'
                          if state.meeting_input is not None else state.user_request),
            user_replies=[t.text for t in state.user_turns],
            previous_exchange=state.previous_exchange,
            intent=state.intent.value if state.intent else None,
            project_id=state.project_id,
            f05_extraction=state.f05_extraction.model_dump(mode='json') if state.f05_extraction else None,
            # P1: each observation carries the actual arguments it answered (e.g. the title F03 ranked for).
            observations=[{'call_id': o.call_id, 'tool': o.tool_contract, 'args': call_args.get(o.call_id, {}),
                           'status': o.status, 'complete': o.complete,
                           'error_code': o.safe_error_code.value if o.safe_error_code else None, 'data': o.summary}
                          for o in state.observations],
            working_notes=state.working_notes,
            recommendations_by_item=recommendations_by_item(state),
            last_rejected_proposal=state.last_rejected_proposal,
            guard_feedback=list(state.guard_feedback),
            budget={'tool_calls_used': b.used_tool_calls, 'max_tool_calls': b.max_tool_calls,
                    'agent_ms_used': agent_time_ms(state, timer), 'max_agent_ms': b.max_run_seconds * 1000,
                    'reasoning_steps_used': state.reasoning_steps, 'max_reasoning_steps': self.lim.max_reasoning_steps},
            tools=tool_catalog(),
            recommendation_id=state.recommendation.recommendation_id if state.recommendation else None,
            f03_available=state.f03_available,
            unresolved_reads=unresolved_reads(state),
            input_kind='MEETING' if state.meeting_input is not None else 'CHAT',
            meeting_source_registrable=state.meeting_source_registrable and state.meeting_input is None,
            project_scope_locked=state.project_scope_locked,
            f02_extraction=_f02_view(state.f02_extraction),
            f02_assignee_clarification=f02_clarification,
            planning=planning_view(state) if self.lim.planning_enabled else None,
            read_only_entrypoint=self.lim.read_only,
        )

    def _remaining_s(self, state: AgentGraphState, timer: NodeTimer) -> float:
        """Thời gian Agent còn lại (giây) — dùng làm timeout cho lời gọi LLM (§3.2)."""
        return max(0.0, (state.tool_budget.max_run_seconds * 1000 - agent_time_ms(state, timer)) / 1000)

    def _verify_plan_step(self, state, upd):
        if not self.lim.planning_enabled or not state.active_plan_step:
            return
        step = next(
            (s for s in state.plan
             if s.step_id == state.active_plan_step),
            None
        )
        if step is not None:
            upd['verified_plan_steps'] = {
                **state.verified_plan_steps,
                step.step_id: [step.kind, step.goal]
            }
            if step.kind == 'READ':
                upd['plan'] = [
                    s.model_copy(update={'status': 'DONE'})
                    if s.step_id == step.step_id else s
                    for s in state.plan
                ]

    def _finish_time(self, state: AgentGraphState, upd: dict[str, Any], timer: NodeTimer) -> dict[str, Any]:
        upd['active_elapsed_ms'] = state.active_elapsed_ms + timer.elapsed_ms()
        return apply_update(state, upd)

    # ------------------------------------------------------------------ nodes

    def load_minimal_context(self, state: AgentGraphState) -> dict[str, Any]:
        """Không gọi tool, không đoán project (§3.1). Chỉ mở run và ghi agent.run.started."""
        ev = trace.run_started(state, self._now(), model_version=self.d.llm.model_version, prompt_version=self.d.prompt_version)
        return apply_update(state, {'trace_outbox': [*state.trace_outbox, ev],
                                    'f03_available': self.d.recommender is not None,
                                    'meeting_source_registrable': self.d.meeting_sources is not None})

    def reason_and_route(self, state: AgentGraphState) -> dict[str, Any]:
        timer = NodeTimer(self.d.clock)
        upd: dict[str, Any] = {'pending_decision': None}
        if self.d.yield_to_interactive and self.d.yield_to_interactive():
            self._stop(upd, StopReason.LIMIT_REACHED, 'interactive_priority')
            return self._finish_time(state, upd, timer)
        events = list(state.trace_outbox)

        if self.lim.planning_enabled:
            plan_upd = observe_for_replan(state)
            if plan_upd:
                upd.update(plan_upd)
                state = state.model_copy(update=plan_upd)

            if state.replan_required and state.queued_reads:
                upd['queued_reads'] = []
                state = state.model_copy(update={'queued_reads': []})

        if state.queued_reads and not time_exhausted(state, timer):
            decision, *tail = state.queued_reads
            reason = check_decision(decision, state)
            if reason:
                upd['queued_reads'] = []
                upd['guard_feedback'] = self._feedback(state, reason)
                self._bump_non_progress(state, upd)
                events.append(trace.decision_step(state, self._now(), decision, step_index=state.reasoning_steps,
                                                  accepted=False, guard_reason=reason, duration_ms=timer.elapsed_ms()))
            else:
                upd.update(pending_decision=decision, queued_reads=tail)
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)
        if state.reasoning_steps >= self.lim.max_reasoning_steps:
            self._stop(upd, StopReason.LIMIT_REACHED, 'reasoning_steps')
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)
        if time_exhausted(state, timer):
            self._stop(upd, StopReason.LIMIT_REACHED, 'agent_time')
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)

        step_index = state.reasoning_steps + 1
        upd['reasoning_steps'] = step_index
        try:
            call = self.d.llm.route(self._context(state, timer), timeout_s=self._remaining_s(state, timer))
        except (LLMUnavailableError, LLMInvalidOutputError) as exc:
            unavailable = isinstance(exc, LLMUnavailableError)
            code = 'LLM_UNAVAILABLE' if unavailable else 'INVALID_OUTPUT'
            events.append(trace.step(state, self._now(), step_index=step_index, selected='llm.route', decision_kind='ERROR',
                                     decision_summary=None, accepted=False, guard_reason=None,
                                     duration_ms=timer.elapsed_ms(), error=code))
            if time_exhausted(state, timer):  # hết hạn 60s được ưu tiên kể cả khi lời gọi lỗi (§3.2)
                self._stop(upd, StopReason.LIMIT_REACHED, 'agent_time')
            elif unavailable:
                self._provider_unavailable(state, upd, 'router', exc)
            else:
                self._invalid_output(state, upd, str(exc))
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)

        events.append(self._usage_event(state, call, 'route'))
        if self._model_mismatch(call):
            self._llm_unavailable(state, upd, 'model trả lời khác model đã cấu hình; không đổi model giữa run (§0.1)')
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)
        try:
            decision = call.value if isinstance(call.value, RouterDecision) else RouterDecision.model_validate(call.value)
        except Exception as exc:  # noqa: BLE001
            self._invalid_output(state, upd, type(exc).__name__)
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)
        upd['invalid_llm_outputs'] = 0

        if time_exhausted(state, timer):
            # Hard limit 60s (§3.2): lời gọi LLM vừa xong đã làm vượt ngân sách → bỏ quyết định, kể cả quyết định
            # kết thúc (trả lời / proposal), không chuyển sang bước nào khác.
            events.append(trace.decision_step(state, self._now(), decision, step_index=step_index, accepted=False,
                                              guard_reason='AGENT_TIME_EXHAUSTED_AFTER_LLM', duration_ms=timer.elapsed_ms()))
            self._stop(upd, StopReason.LIMIT_REACHED, 'agent_time')
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)

        selection_reason, grounded_rows = validate_f02_assignee_selections(decision, state)
        checked_state = state
        if selection_reason is None and grounded_rows:
            merged = dict(state.f02_grounded_assignees)
            merged.update({eid: F02GroundedAssignee.model_validate(row) for eid, row in grounded_rows.items()})
            checked_state = state.model_copy(update={'f02_grounded_assignees': merged})
            # A verified interpretation remains useful even if another guard rejects this step.
            upd['f02_grounded_assignees'] = merged
        reason = selection_reason
        calls = [decision]
        plan_adopt: dict[str, Any] = {}
        plan_exec: dict[str, Any] = {}
        if reason is None and self.lim.read_only:
            reason = read_only_violation(decision)
        if reason is None and self.lim.planning_enabled:
            reason, plan_adopt, plan_exec = check_plan(decision, checked_state)
            if __import__('os').getenv('TASKMATE_DEBUG_PLANNING') == '1':
                print('[PLAN_DEBUG]', {
                    'decision': decision.kind,
                    'selected_step': decision.plan_step_id,
                    'current': [
                        (s.step_id, s.kind, s.status)
                        for s in checked_state.plan
                    ],
                    'proposed': [
                        (s.step_id, s.kind, s.status)
                        for s in decision.plan
                    ],
                    'has_replan_reason': bool(decision.replan_reason),
                    'guard_code': reason.split(':', 1)[0] if reason else None,
                }, flush=True)
            if reason == 'REPLAN_LIMIT':
                events.append(trace.decision_step(state, self._now(), decision, step_index=step_index, accepted=False,
                                                  guard_reason='REPLAN_LIMIT', duration_ms=timer.elapsed_ms()))
                self._stop(upd, StopReason.LIMIT_REACHED, 'replan')
                upd['trace_outbox'] = events
                return self._finish_time(state, upd, timer)
        if reason is None:
            try:
                calls = expand_reads(decision, checked_state)
            except ValueError as exc:
                reason = str(exc)
            else:
                for call_decision in calls:
                    reason = check_decision(call_decision, checked_state)
                    if reason:
                        break
        if (reason is None and decision.kind == 'BUILD_PROPOSAL' and decision.proposal is not None
                and (decision.intent or checked_state.intent) == Intent.GOAL_TO_WORK):
            # F01 (router v17): guard cấu trúc đã đạt → kiểm chứng NGỮ NGHĨA căn cứ phạm vi (một lời gọi có cấu trúc,
            # có cache). Không đủ căn cứ → phủ quyết; verifier lỗi → fail-closed (dừng, không proposal).
            reason, failure = self._verify_f01_scope(checked_state, decision, upd, events, timer)
            if failure is not None:
                events.append(trace.decision_step(state, self._now(), decision, step_index=step_index, accepted=False,
                                                  guard_reason='F01_SCOPE_VERIFIER_FAILED',
                                                  duration_ms=timer.elapsed_ms()))
                if time_exhausted(state, timer):
                    self._stop(upd, StopReason.LIMIT_REACHED, 'agent_time')
                else:
                    self._llm_unavailable(state, upd, f'F01 scope verifier: {failure}; fail closed, không tạo proposal')
                upd['trace_outbox'] = events
                return self._finish_time(state, upd, timer)
        if (reason is None and decision.kind == 'BUILD_PROPOSAL' and decision.proposal is not None
                and decision.proposal.work_item_changes):
            reason = check_change_dates(decision, self._now().astimezone(BUSINESS_TIMEZONE).date())
        events.append(trace.decision_step(state, self._now(), decision, step_index=step_index, accepted=reason is None,
                                          guard_reason=reason, duration_ms=timer.elapsed_ms(),
                                          plan=({'plan_step_id': decision.plan_step_id,
                                                 'plan_version': plan_adopt.get('plan_version', state.plan_version),
                                                 'replanned': 'replan_count' in plan_adopt,
                                                 'plan_steps': len(plan_adopt.get('plan', state.plan))}
                                                if self.lim.planning_enabled else None)))
        upd.update(plan_adopt)                       # kế hoạch hợp lệ được ghi nhận kể cả khi bước bị từ chối
        if reason is None and plan_exec:
            upd.update(plan_exec)                    # bước chỉ thành DOING/attempted khi thực sự được chạy
        # Working context (P1): the model's own notes survive into the next step, even when this step is vetoed.
        if decision.working_notes.strip():
            upd['working_notes'] = decision.working_notes
        if decision.kind == 'BUILD_PROPOSAL' and decision.proposal is not None:
            upd['last_rejected_proposal'] = (decision.proposal.model_dump(mode='json', exclude_defaults=True)
                                             if reason is not None else None)
        if reason is not None:
            upd['guard_feedback'] = self._feedback(state, reason)
            self._bump_non_progress(state, upd)
        else:
            if decision.kind != 'CALL_READ_TOOL':
                upd['non_progress_streak'] = 0
            upd['pending_decision'] = calls[0]
            upd['queued_reads'] = calls[1:]
            if decision.intent is not None:
                upd['intent'] = decision.intent
            if decision.project_id and decision.project_id != state.project_id:
                upd['project_id'] = decision.project_id
            if decision.kind == 'CALL_READ_TOOL' and state.tool_budget.tool_calls_exhausted():
                self._stop(upd, StopReason.LIMIT_REACHED, 'tool_calls')
            elif decision.kind == 'STOP_READ_FAILED':
                self._stop(upd, StopReason.READ_FAILED, error=_read_failed_error(state), state=state)
        upd['trace_outbox'] = events
        return self._finish_time(state, upd, timer)

    def _verify_f01_scope(self, state: AgentGraphState, decision: RouterDecision, upd: dict[str, Any],
                          events: list, timer: NodeTimer) -> tuple[str | None, str | None]:
        """(lý do phủ quyết | None, lỗi verifier | None). Chỉ gọi LLM khi phán quyết cho đúng (hội thoại, hạng mục) này
        chưa có trong cache của run/thread."""
        items = decision.proposal.f01_items
        reason, plan = f01_scope_analysis(items, state)
        if reason is not None or plan is None:          # guard cấu trúc đã đạt thì không xảy ra; phòng thủ
            return reason, None
        payload, fp = f01_scope.scope_request(items, plan.indices, plan.roles, state)
        cached = state.f01_scope_verdicts.get(fp)
        if cached is not None:
            verdict = f01_scope.verdict_from(cached)
        else:
            verify = getattr(self.d.llm, 'verify_f01_scope', None)
            if verify is None:
                return None, 'LLM adapter không hỗ trợ kiểm chứng phạm vi'
            try:
                call = verify(payload, timeout_s=self._remaining_s(state, timer))
            except (LLMUnavailableError, LLMInvalidOutputError) as exc:
                return None, (f'{type(exc).__name__} ({exc.safe_summary()})' if isinstance(exc, LLMUnavailableError)
                              else type(exc).__name__)
            events.append(self._usage_event(state, call, 'f01_scope'))
            if self._model_mismatch(call):
                return None, 'model trả lời khác model đã cấu hình'
            try:
                verdict = f01_scope.verdict_from(call.value)
            except Exception as exc:  # noqa: BLE001
                return None, f'phán quyết sai schema ({type(exc).__name__})'
            upd['f01_scope_verdicts'] = {**state.f01_scope_verdicts, fp: verdict.model_dump(mode='json')}
        if time_exhausted(state, timer):
            return None, 'hết thời gian Agent sau khi kiểm chứng'
        try:
            return f01_scope.judge_scope(verdict, items, plan.indices, plan.roles, plan.inferred_parents), None
        except f01_scope.VerdictMismatch as exc:
            upd.pop('f01_scope_verdicts', None)          # không cache phán quyết không dùng được
            return None, str(exc)

    def execute_read_tool(self, state: AgentGraphState) -> dict[str, Any]:
        timer = NodeTimer(self.d.clock)
        if self.d.yield_to_interactive and self.d.yield_to_interactive():
            upd = {}
            self._stop(upd, StopReason.LIMIT_REACHED, 'interactive_priority')
            return self._finish_time(state, upd, timer)
        d = state.pending_decision
        assert d is not None and d.kind == 'CALL_READ_TOOL'
        upd: dict[str, Any] = {'pending_decision': None}
        events = list(state.trace_outbox)
        if time_exhausted(state, timer):
            self._stop(upd, StopReason.LIMIT_REACHED, 'agent_time')
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)

        remaining = state.tool_budget.max_run_seconds * 1000 - agent_time_ms(state, timer)
        planned: dict[str, str] = {}

        def build_f03_input(args: RecommendAssigneesArgs) -> RecommendAssigneesInput:
            if args.title:   # §4.5: bản nháp của MỘT hạng mục F01 CREATE (guard: chỉ khi không có F05/F02)
                return RecommendAssigneesInput(
                    action_id=new_id(), project_id=args.project_id, request_id=new_id(), explicit_assignee=None,
                    work_item_draft=WorkItemDraft(title=args.title.strip(), description=args.description or None))
            ex = state.f05_extraction
            assert ex is not None
            draft_extraction = _with_f05_template(ex, state.f05_template_match)
            action_id = state.planned_action_id or new_id()
            planned['action_id'] = action_id
            explicit = None
            if ex.assignee_text:
                res = resolve_member(state, args.project_id, ex.assignee_text)
                explicit = res.member_id if res.status == 'RESOLVED' else None
            return RecommendAssigneesInput(action_id=action_id, project_id=args.project_id,
                                           work_item_draft=to_work_item_draft(draft_extraction),
                                           explicit_assignee=explicit,
                                           request_id=new_id())

        outcome = self.dispatcher.dispatch(
            DispatchRequest(tool_name=d.tool_name or '', raw_args=d.tool_args(), session_user_id=state.session_user_id,
                            call_id=new_id(), remaining_agent_ms=remaining,
                            tool_calls_exhausted=state.tool_budget.tool_calls_exhausted(),
                            include_f03_in_agent_budget=(
                                self.d.limits.read_only
                                and state.session_user_id == 'system:proactive'
                            ),
                            # B1: cache đọc Plane của F03 chỉ trong CÙNG run + actor (không rò sang run/actor khác).
                            cache_scope=f'{state.run_id}|{state.session_user_id}'),
            build_f03_input=build_f03_input,
        )
        if not (self.d.limits.read_only
                and state.session_user_id == 'system:proactive'):
            timer.exclude(outcome.excluded_time_s)

        if not outcome.counted:
            upd['queued_reads'] = []
            reason = outcome.rejected_reason or 'REJECTED'
            events.append(trace.step(state, self._now(), step_index=state.reasoning_steps, selected=outcome.tool_name,
                                     decision_kind='TOOL_REJECTED', decision_summary=None, accepted=False,
                                     guard_reason=reason, duration_ms=timer.elapsed_ms()))
            upd['guard_feedback'] = self._feedback(state, reason)
            if reason == 'BUDGET_EXHAUSTED':
                self._stop(upd, StopReason.LIMIT_REACHED, 'tool_calls')
            elif reason == 'AGENT_TIME_EXHAUSTED':
                self._stop(upd, StopReason.LIMIT_REACHED, 'agent_time')
            else:
                self._bump_non_progress(state, upd)
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)

        result = outcome.result
        assert result is not None
        budget = state.tool_budget.model_copy(deep=True)
        budget.record_tool_call()
        records = extract_records(result)
        draft_fp = current_draft_fp(state, outcome.tool_name)  # bằng chứng gắn với draft lúc gọi (C3/C4)
        events.append(trace.tool_called(state, self._now(), outcome, draft_fp=draft_fp))
        events.append(trace.tool_result(state, self._now(), outcome, source_ids=[r.source_id for r in records]))
        has_rec = result.status in ('SUCCESS', 'INCOMPLETE') and isinstance(result.data, Recommendation)
        if has_rec:
            # INCOMPLETE = F03 trả Recommendation nhưng dữ liệu chưa đủ (data_complete/retrieval) — vẫn là gợi ý hợp lệ
            # cho draft này, không phải lỗi tool; bằng chứng F03 phải có trong trace (§10.2).
            events.append(trace.f03_recommendation(state, self._now(), result.data, call_id=outcome.call_id))
        upd.update({
            'tool_budget': budget,
            'physical_attempts': state.physical_attempts + len(outcome.attempts),
            'pending_observation': self._normalize(result, outcome.args, records, draft_fp, run_id=state.run_id,
                                                   attempt_count=max(1, len(outcome.attempts))),
            'trace_outbox': events,
        })
        if planned.get('action_id'):
            upd['planned_action_id'] = planned['action_id']
        if has_rec and not (outcome.args or {}).get('title'):
            upd['recommendation_draft_fp'] = draft_fp  # gợi ý này tính cho đúng draft (fingerprint 'f03') lúc gọi
        if time_exhausted(state, timer):
            # Hết hạn sau lời gọi tool (thành công HAY lỗi) → dừng ngay, không thêm lượt LLM (§3.2).
            self._stop(upd, StopReason.LIMIT_REACHED, 'agent_time')
        elif outcome.tool_name == 'recommend_assignees' and result.status == 'ERROR':
            # A1: chẩn đoán F03 (đã lọc whitelist) đi vào ContractError.details → lưu bền trong checkpoint.
            f03_details = {'f03_diagnostic': outcome.diagnostic} if outcome.diagnostic else None
            if result.error_code == ErrorCode.LLM_UNAVAILABLE or (
                result.error_code == ErrorCode.TIMEOUT and result.provenance == 'f03.ranker'
            ):
                self._llm_unavailable(state, upd, 'F03 không thể xếp hạng bằng LLM trong ngân sách hiện tại.',
                                      details=f03_details)
            elif result.error_code == ErrorCode.VALIDATION_FAILED:
                self._stop(upd, StopReason.BLOCKED, error=ContractError(
                    code=result.error_code, safe_message='F03 trả gợi ý không hợp lệ. Đã dừng trước Review.',
                    retryable=False, details=f03_details), state=state)
        return self._finish_time(state, upd, timer)

    def _normalize(self, result, args: dict[str, Any], records, draft_fp: str | None = None, *,
                   run_id: str | None = None, attempt_count: int = 1) -> PendingObservation:
        """ToolResult (port) → các model không-generic lưu được qua checkpoint (D02: observation = ToolObservation)."""
        obs, visible_complete = build_observation(result, max_chars=self.lim.observation_summary_max_chars,
                                                  table=args.get('view') == 'table')
        call_record = ToolCallRecord(
            call_id=result.call_id, tool_contract=result.tool_name, args_key=args_key(result.tool_name, args),
            status=result.status, complete=result.read_complete, visible_complete=visible_complete,
            unseen_ids=[] if visible_complete else unseen_work_item_ids(result, obs.summary),
            chain_key=chain_key(result.tool_name, args, draft_fp), page_cursor=args.get('page_cursor'), draft_fp=draft_fp,
            next_cursor=next_cursor_of(result), run_id=run_id, attempt_count=attempt_count)
        observed = [ObservedRecord(kind=r.kind, source_id=r.source_id, project_id=r.project_id, name=r.name,
                                   call_id=result.call_id, tool_contract=result.tool_name, observed_at=result.observed_at,
                                   attrs=r.attrs) for r in records]
        rec = result.data if isinstance(result.data, Recommendation) else None
        title = args.get('title') if rec is not None and result.tool_name == 'recommend_assignees' else None
        return PendingObservation(observation=obs, records=observed, call_record=call_record, recommendation=rec,
                                  recommendation_title=title or None)

    def observe(self, state: AgentGraphState) -> dict[str, Any]:
        """Đưa observation vào ngữ cảnh của vòng reasoning kế tiếp."""
        timer = NodeTimer(self.d.clock)
        pending = state.pending_observation
        assert pending is not None
        # Re-key legacy checkpoint entries from their stored project before merging a new page.
        observed = {record_key(r.kind, r.source_id, r.project_id): r for r in state.observed_records.values()}
        for r in pending.records:
            observed[record_key(r.kind, r.source_id, r.project_id)] = r
        upd: dict[str, Any] = {
            'observations': [*state.observations, pending.observation],
            'observed_records': observed,
            'tool_calls': [*state.tool_calls, pending.call_record],
            'pending_observation': None,
        }
        rec = pending.recommendation
        if rec is not None and pending.recommendation_title:   # F03 cho một hạng mục F01/F02: lưu riêng, không thay F05
            upd['item_recommendations'] = {**state.item_recommendations, rec.recommendation_id: rec}
            upd['item_recommendation_titles'] = {**state.item_recommendation_titles,
                                                 rec.recommendation_id: norm_name(pending.recommendation_title)}
        elif rec is not None:
            upd['recommendation'] = rec
        if not state.queued_reads:
            call = pending.call_record
            if ((call.status == 'SUCCESS' and call.complete
                 and call.next_cursor is None)
                    or (call.tool_contract == 'recommend_assignees'
                        and call.status in ('SUCCESS', 'INCOMPLETE')
                        and pending.recommendation is not None)):
                self._verify_plan_step(state, upd)

        if pending.observation.status != 'ERROR':
            upd['non_progress_streak'] = 0
        if pending.observation.status == 'ERROR':
            upd['queued_reads'] = []
        return self._finish_time(state, upd, timer)

    def run_f05(self, state: AgentGraphState) -> dict[str, Any]:
        timer = NodeTimer(self.d.clock)
        upd: dict[str, Any] = {'pending_decision': None}
        events = list(state.trace_outbox)
        if time_exhausted(state, timer):
            self._stop(upd, StopReason.LIMIT_REACHED, 'agent_time')
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)
        try:
            extraction, call = extract_chat_request(conversation_text(state), self.d.llm,
                                                    previous_exchange=state.previous_exchange,
                                                    timeout_s=self._remaining_s(state, timer),
                                                    reference_date=self._now().astimezone(BUSINESS_TIMEZONE).date())
        except (LLMUnavailableError, LLMInvalidOutputError) as exc:
            if time_exhausted(state, timer):
                self._stop(upd, StopReason.LIMIT_REACHED, 'agent_time')
            elif isinstance(exc, LLMUnavailableError):
                self._provider_unavailable(state, upd, 'F05', exc)
            else:
                self._invalid_output(state, upd, str(exc))
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)
        events.append(self._usage_event(state, call, 'f05_extract'))
        if self._model_mismatch(call):
            self._llm_unavailable(state, upd, 'model trả lời khác model đã cấu hình; không đổi model giữa run (§0.1)')
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)
        if time_exhausted(state, timer):  # hard limit 60s sau lời gọi LLM của F05 (§3.2)
            events.append(trace.step(state, self._now(), step_index=state.reasoning_steps, selected='f05_extract',
                                     decision_kind='RUN_F05_EXTRACTION', decision_summary=None, accepted=False,
                                     guard_reason='AGENT_TIME_EXHAUSTED_AFTER_LLM', duration_ms=timer.elapsed_ms()))
            self._stop(upd, StopReason.LIMIT_REACHED, 'agent_time')
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)
        template_match = None
        template_status = 'NOT_CONFIGURED'
        if self.d.template_catalog is not None:
            missing_description = not (extraction.description or '').strip()
            missing_criteria = not any(item.strip() for item in extraction.acceptance_criteria or [])
            if not (missing_description or missing_criteria):
                template_status = 'NOT_NEEDED'
            elif not state.project_id:
                template_status = 'NOT_NEEDED'
            else:
                try:
                    from agent.template_matching import find_template_match

                    candidates = self.d.template_catalog.list_visible_templates(project_id=state.project_id)
                    match = find_template_match(extraction, candidates)
                    if match is None:
                        template_status = 'NO_MATCH'
                    else:
                        candidate = match.template
                        applied_fields: list[str] = []
                        if missing_description and candidate.description.strip():
                            applied_fields.append('description')
                        if missing_criteria and candidate.acceptance_criteria:
                            applied_fields.append('acceptance_criteria')
                        if applied_fields:
                            template_match = F05TemplateMatch(
                                template_id=candidate.template_id,
                                template_name=candidate.name,
                                version=candidate.version,
                                score=match.score,
                                fields_applied=applied_fields,
                                template_description=(candidate.description
                                                      if 'description' in applied_fields else None),
                                template_acceptance_criteria=(list(candidate.acceptance_criteria)
                                                              if 'acceptance_criteria' in applied_fields else []),
                            )
                            template_status = 'MATCHED'
                        else:
                            template_status = 'NO_MATCH'
                except TemplateCatalogError:
                    _log.exception('Work Item template lookup failed')
                    template_status = 'UNAVAILABLE'
        if time_exhausted(state, timer):
            events.append(trace.step(state, self._now(), step_index=state.reasoning_steps,
                                     selected='template_lookup', decision_kind='F05_TEMPLATE_LOOKUP',
                                     decision_summary=None, accepted=False,
                                     guard_reason='AGENT_TIME_EXHAUSTED_AFTER_TEMPLATE_LOOKUP',
                                     duration_ms=timer.elapsed_ms()))
            self._stop(upd, StopReason.LIMIT_REACHED, 'agent_time')
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)
        if template_status == 'MATCHED' and template_match is not None:
            template_note = (f'Đã bổ sung {", ".join(template_match.fields_applied)} từ mẫu '
                             f'"{template_match.template_name}" v{template_match.version}')
        elif template_status == 'NO_MATCH':
            template_note = 'Không tìm thấy mẫu đủ phù hợp'
        elif template_status == 'UNAVAILABLE':
            template_note = 'Không thể truy cập thư viện mẫu'
        else:
            template_note = None
        events.append(trace.step(state, self._now(), step_index=state.reasoning_steps, selected='f05_extract',
                                 decision_kind='RUN_F05_EXTRACTION',
                                 decision_summary=_f05_summary(
                                     _with_f05_template(extraction, template_match), template_note=template_note),
                                 accepted=True, guard_reason=None, duration_ms=timer.elapsed_ms()))
        self._verify_plan_step(state, upd)
        upd.update({'f05_extraction': extraction, 'f05_turns_seen': len(state.user_turns), 'invalid_llm_outputs': 0,
                    'f05_template_match': template_match, 'f05_template_status': template_status,
                    'trace_outbox': events})
        if state.intent is None:
            upd['intent'] = Intent.CHAT_TO_WORK
        return self._finish_time(state, upd, timer)

    def run_f02(self, state: AgentGraphState) -> dict[str, Any]:
        """F02 Meeting-to-Work (§4.2): LLM phân loại + code kiểm tra span/hash. Không tính vào 15 lời gọi tool
        (giống F05 — quyết định tạm thời của Leader), vẫn tính bước reasoning và thời gian Agent."""
        timer = NodeTimer(self.d.clock)
        upd: dict[str, Any] = {'pending_decision': None}
        events = list(state.trace_outbox)
        meeting = state.meeting_input
        assert meeting is not None  # guard bảo đảm
        if time_exhausted(state, timer):
            self._stop(upd, StopReason.LIMIT_REACHED, 'agent_time')
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)
        try:
            extraction, call = extract_meeting(meeting, self.d.llm, new_id=new_id, timeout_s=self._remaining_s(state, timer),
                                               reference_date=self._now().astimezone(BUSINESS_TIMEZONE).date())
        except (LLMUnavailableError, LLMInvalidOutputError) as exc:
            if time_exhausted(state, timer):
                self._stop(upd, StopReason.LIMIT_REACHED, 'agent_time')
            elif isinstance(exc, LLMUnavailableError):
                self._provider_unavailable(state, upd, 'F02', exc)
            else:
                self._invalid_output(state, upd, str(exc))
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)
        events.append(self._usage_event(state, call, 'f02_extract'))
        if self._model_mismatch(call):
            self._llm_unavailable(state, upd, 'model trả lời khác model đã cấu hình; không đổi model giữa run (§0.1)')
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)
        accepted = not time_exhausted(state, timer)
        cands = extraction.candidates()
        events.append(trace.step(state, self._now(), step_index=state.reasoning_steps, selected='f02_extract',
                                 decision_kind='RUN_F02_EXTRACTION',
                                 decision_summary=f'F02: {len(extraction.items)} mục, {len(cands)} ứng viên đã chốt, '
                                                  f'{len(extraction.limitations)} hạn chế',
                                 accepted=accepted, guard_reason=None if accepted else 'AGENT_TIME_EXHAUSTED_AFTER_LLM',
                                 duration_ms=timer.elapsed_ms()))
        if not accepted:
            self._stop(upd, StopReason.LIMIT_REACHED, 'agent_time')
            upd['trace_outbox'] = events
            return self._finish_time(state, upd, timer)
        self._verify_plan_step(state, upd)
        upd.update({'f02_extraction': extraction, 'invalid_llm_outputs': 0, 'trace_outbox': events,
                    'f02_result': build_f02_result(extraction, project_id=state.project_id, now=self._now())
                    if state.project_id else None})
        if state.intent is None:
            upd['intent'] = Intent.MEETING_TO_WORK
        return self._finish_time(state, upd, timer)

    def register_meeting_source(self, state: AgentGraphState) -> dict[str, Any]:
        """Ô chat chung → F02 (Contracts §4: meeting_text, project_id, source_ref). LLM đã chọn coi tin nhắn là biên bản;
        node này (deterministic, không gọi LLM/tool) lấy NGUYÊN VĂN user_request — không cắt, không diễn giải — làm
        meeting_text, server cấp source_ref + source_hash (D11) và đăng ký vào kho nguồn phía server (cùng kho F07 dùng
        kiểm MEETING_SPAN) TRƯỚC khi có meeting_input. Sau đó các guard F02 hiện có áp dụng nguyên vẹn
        (F05_NOT_FOR_MEETING, INTENT_MISMATCH, F02_ALREADY_EXTRACTED...). Trace chỉ ghi source_ref/độ dài/hash."""
        timer = NodeTimer(self.d.clock)
        d = state.pending_decision
        assert d is not None and d.kind == 'REGISTER_MEETING_SOURCE'
        upd: dict[str, Any] = {'pending_decision': None}
        events = list(state.trace_outbox)
        registrar = self.d.meeting_sources
        assert registrar is not None and state.project_id  # guard bảo đảm (F02_SOURCE_UNAVAILABLE / F02_NO_PROJECT)
        meeting = MeetingInput.build(source_ref=f'meeting-{new_id()}', meeting_text=state.user_request)
        try:
            registrar.register(project_id=state.project_id, source_ref=meeting.source_ref,
                               meeting_text=meeting.meeting_text)
        except Exception as exc:  # noqa: BLE001 — không lưu được nguồn → F07 không kiểm được span → fail closed
            events.append(trace.step(state, self._now(), step_index=state.reasoning_steps,
                                     selected='register_meeting_source', decision_kind='REGISTER_MEETING_SOURCE',
                                     decision_summary='F02: không đăng ký được nguồn biên bản', accepted=False,
                                     guard_reason='F02_SOURCE_REGISTER_FAILED', duration_ms=timer.elapsed_ms()))
            upd['trace_outbox'] = events
            self._stop(upd, StopReason.BLOCKED, error=ContractError(
                code=ErrorCode.UPSTREAM_ERROR, safe_message=f'Không lưu được biên bản phía server ({type(exc).__name__})',
                retryable=False), state=state)
            return self._finish_time(state, upd, timer)
        events.append(trace.step(state, self._now(), step_index=state.reasoning_steps, selected='register_meeting_source',
                                 decision_kind='REGISTER_MEETING_SOURCE',
                                 decision_summary=f'F02: đăng ký biên bản {meeting.source_ref} '
                                                  f'({len(meeting.meeting_text)} ký tự, sha256 {meeting.source_hash[:12]})',
                                 accepted=True, guard_reason=None, duration_ms=timer.elapsed_ms()))
        self._verify_plan_step(state, upd)
        upd.update({'meeting_input': meeting, 'intent': Intent.MEETING_TO_WORK, 'trace_outbox': events})
        return self._finish_time(state, upd, timer)

    def ask_clarify(self, state: AgentGraphState) -> dict[str, Any]:
        """ASK_CLARIFY → WAIT_USER (§3). Run hiện tại kết thúc ở trạng thái chờ (D16: run.finished mang wait_state);
        graph dừng ở node wait_user (interrupt) và tiếp tục cùng thread khi có câu trả lời."""
        timer = NodeTimer(self.d.clock)
        d = state.pending_decision
        assert d is not None and d.kind == 'ASK_CLARIFY'
        if state.clarification_rounds >= self.lim.max_clarification_rounds:
            upd: dict[str, Any] = {}
            self._stop(upd, StopReason.LIMIT_REACHED, 'clarification_rounds')
            return self._finish_time(state, upd, timer)
        missing = list(d.missing_fields) or (list(state.f05_extraction.missing_fields) if state.f05_extraction else [])
        question = d.clarification_question
        extract_id = None
        f02_targets: list[F02AssigneeTarget] = []
        has_f02_assignee = any(value in ('assignee', 'assignee_text') or value.startswith('assignee:')
                               for value in missing)
        if state.f02_extraction and state.project_id and (not missing or has_f02_assignee):
            items = state.f02_extraction.candidates()
            named_ids = {value.split(':', 1)[1] for value in missing if value.startswith('assignee:')}
            named_ids.update(item.extract_id for item in items if item.extract_id in missing)
            named_items = [item for item in items if item.extract_id in named_ids]
            rows: list[str] = []
            for item in named_items or items:
                if not item.assignee_text:
                    continue
                member = f02_member(state, state.project_id, item)
                if member.status == 'UNKNOWN' or (member.status == 'RESOLVED' and member.eligible):
                    continue
                f02_targets.append(F02AssigneeTarget(
                    extract_id=item.extract_id, candidate_member_ids=list(member.candidates)))
                row = f'“{item.title}” (hiện ghi “{item.assignee_text}”)'
                if member.status == 'AMBIGUOUS':
                    options = [f'{r.name} ({r.source_id})' for r in state.observed_records.values()
                               if r.kind == 'MEMBER' and r.project_id == state.project_id and r.source_id in member.candidates]
                    row += '. Các tên khớp: ' + ', '.join(options)
                rows.append(row)
            if f02_targets:
                extract_id = f02_targets[0].extract_id if len(f02_targets) == 1 else None
                if len(rows) == 1:
                    question = (f'Với đầu việc {rows[0]}, chưa xác định được một người đủ điều kiện. '
                                'Hãy trả lời bằng họ tên đầy đủ hoặc member ID trong project.')
                else:
                    numbered = '\n'.join(f'{idx}. {row}' for idx, row in enumerate(rows, 1))
                    question = ('Hãy xác nhận người phụ trách cho từng đầu việc dưới đây bằng cách diễn đạt tự nhiên; '
                                'có thể nêu tên đầu việc hoặc trả lời theo thứ tự:\n' + numbered)
                missing = [f'assignee:{target.extract_id}' for target in f02_targets]
        clar = Clarification(question=question, missing_fields=missing,
                             context_action_ids=[a.action_id for a in state.draft_actions], created_at=self._now())
        upd = {'clarification': clar, 'wait_state': WaitState.WAIT_USER, 'pending_decision': None, 'pending_stop': None,
               'pending_clarification_id': new_id(), 'pending_f02_assignee_extract_id': extract_id,
               'pending_f02_assignee_targets': f02_targets,
               'clarification_rounds': state.clarification_rounds + 1,
               'active_elapsed_ms': state.active_elapsed_ms + timer.elapsed_ms()}
        tmp = state.model_copy(update=upd)
        ev = trace.run_finished(tmp, self._now(), stop_reason=None, wait_state=WaitState.WAIT_USER, limit_kind=None,
                                action_ids=[a.action_id for a in state.draft_actions])
        upd['trace_outbox'] = [*state.trace_outbox, ev]
        return apply_update(state, upd)

    def wait_user(self, state: AgentGraphState) -> dict[str, Any]:
        """Node CHỈ chứa interrupt (LangGraph chạy lại node từ đầu khi resume → không có side effect trước interrupt)."""
        clar = state.clarification
        assert clar is not None and state.pending_clarification_id is not None
        raw = interrupt({
            'kind': 'WAIT_USER',
            'schema': WAIT_USER_INTERRUPT_SCHEMA,
            'thread_id': state.thread_id,
            'run_id': state.run_id,
            'clarification_id': state.pending_clarification_id,
            'question': clar.question,
            'missing_fields': list(clar.missing_fields),
            'context_action_ids': list(clar.context_action_ids),
            'clarification_round': state.clarification_rounds,
            'created_at': clar.created_at.isoformat().replace('+00:00', 'Z'),
        })
        reply = UserReply.model_validate(raw)
        if reply.clarification_id != state.pending_clarification_id:  # runner đã kiểm; đây là phòng thủ lớp 2
            raise ValueError('reply không thuộc câu hỏi đang chờ')
        targets = list(state.pending_f02_assignee_targets)
        if not targets and state.pending_f02_assignee_extract_id:  # checkpoint WAIT_USER cũ
            targets = [F02AssigneeTarget(extract_id=state.pending_f02_assignee_extract_id)]
        turn = UserTurn(reply_id=reply.reply_id, clarification_id=reply.clarification_id, text=reply.text,
                        received_at=reply.received_at, f02_assignee_extract_id=state.pending_f02_assignee_extract_id,
                        f02_assignee_targets=targets)
        upd = {
            'user_turns': [*state.user_turns, turn],
            'processed_reply_ids': [*state.processed_reply_ids, reply.reply_id],
            'messages': [*state.messages, MessageRef(message_id=new_id(), role='USER', content_ref=f'user_turn:{reply.reply_id}',
                                                     created_at=reply.received_at)],
            'clarification': None,
            'pending_clarification_id': None,
            'pending_f02_assignee_extract_id': None,
            'pending_f02_assignee_targets': [],
            'wait_state': WaitState.NONE,
            'continuation_run_id': new_id(),
        }
        return apply_update(state, upd)

    def start_continuation(self, state: AgentGraphState) -> dict[str, Any]:
        """Quyết định MVP của Leader: cùng thread_id, run_id continuation mới, giữ nguyên ngữ cảnh (checkpoint),
        ngân sách mới cho continuation (ToolBudget.for_run, active_elapsed_ms=0)."""
        new_run = state.continuation_run_id or new_id()
        reply_id = state.user_turns[-1].reply_id if state.user_turns else None
        upd: dict[str, Any] = {
            'continuation_run_id': None,
            'run_id': new_run,
            'parent_run_id': state.run_id,
            'tool_budget': ToolBudget.for_run(new_run),
            'active_elapsed_ms': 0,
            'reasoning_steps': 0,
            'replan_count': 0,
            'non_progress_streak': 0,
            'invalid_llm_outputs': 0,
            'physical_attempts': 0,
            'pending_stop': None,
            'limit_kind': None,
            'stop_reason': None,
            'guard_feedback': [],
            'last_rejected_proposal': None,
            'queued_reads': [],
        }
        tmp = state.model_copy(update=upd)
        ev = trace.run_started(tmp, self._now(), model_version=self.d.llm.model_version, prompt_version=self.d.prompt_version,
                               continuation_of=state.run_id, trigger='USER_REPLY', reply_id=reply_id)
        upd['trace_outbox'] = [*state.trace_outbox, ev]
        return apply_update(state, upd)

    def answer_read_only(self, state: AgentGraphState) -> dict[str, Any]:
        timer = NodeTimer(self.d.clock)
        d = state.pending_decision
        assert d is not None and d.kind == 'ANSWER_READ_ONLY'
        pending = unresolved_reads(state)
        selected_id = None
        if pending:
            # B2: có lần đọc chưa xác minh được → KHÔNG hiển thị văn bản của LLM (có thể chứa kết luận "không có" mà
            # regex/cờ không bắt được). Câu trả lời cuối do backend dựng từ trạng thái READ.
            answer, basis = unverified_read_answer(pending), 'BACKEND_UNVERIFIED_READ'
        else:
            # P2-1/P2-2: câu trả lời về hạn chót cần bằng chứng riêng (đọc toàn project không lọc; không suy diễn
            # trạng thái hoàn thành). Thiếu → câu trả lời an toàn của backend, không hiển thị kết luận của LLM.
            business_date = self._now().astimezone(BUSINESS_TIMEZONE).date()
            issues = due_answer_issues(d, state, business_date)
            rec = read_only_recommendation(state, d.answer_text)
            only_f03 = all(call.tool_contract == 'recommend_assignees' for call in state.tool_calls)
            due_requested = needs_due_evidence(conversation_text(state))
            if rec and only_f03 and due_requested and needs_due_evidence(d.answer_text or '') and not issues:
                # Candidate aggregates cannot establish completion of particular items or project-wide absence.
                issues = ['COMPLETION_STATUS_UNKNOWN']
            if rec and not due_requested and (
                    issues or only_f03 or needs_due_evidence(d.answer_text or '')):
                selected_id = rec.recommendation_id
                scope = recommendation_scope(state, rec)
                names = {r.source_id: r.name for r in records_of(state, 'MEMBER', rec.project_id) if r.name}
                answer = recommendation_summary(rec, {mid: names.get(mid) or next(
                    (c.display_name for c in rec.candidates if c.member_id == mid), 'thành viên đã chọn')
                    for mid in scope} if scope else None)
                basis = 'F03_VERIFIED_RECOMMENDATION'
            elif (issues == ['COMPLETION_STATUS_UNKNOWN'] and due_requested
                  and (item := observed_overdue_item(state, business_date)) is not None):
                # Render only the verified subject. Never forward unsupported prose or a project-wide conclusion.
                answer = (f"Work Item {item.source_id} ({item.name}) quá hạn ngày {item.attrs['due_date']}. "
                          f"Trạng thái Plane khi đọc: {item.attrs['state_group']}. "
                          "Nên kiểm tra tiến độ và thống nhất lại hạn xử lý.")
                basis = 'VERIFIED_OVERDUE_ITEM'
            elif issues:
                pending = [{'tool': 'work_item_due_status', 'reason': code} for code in issues]
                answer, basis = unverified_read_answer(pending), 'BACKEND_UNVERIFIED_READ'
            else:
                read_any = any(c.tool_contract != 'recommend_assignees' for c in state.tool_calls)
                answer, basis = d.answer_text, ('LLM_VERIFIED_READ' if read_any else 'LLM_NO_READ')
        upd: dict[str, Any] = {'answer_text': answer, 'answer_basis': basis, 'answer_limitations': pending,
                               'answer_recommendation_id': selected_id,
                               'pending_decision': None, 'pending_stop': StopReason.ANSWER_READ_ONLY}
        if state.intent is None:
            upd['intent'] = Intent.READ_ONLY
        return self._finish_time(state, upd, timer)

    def build_proposal(self, state: AgentGraphState) -> dict[str, Any]:
        """Dựng ProposedAction (DRAFT) theo shared contract cho F05 hoặc F02, rồi:
        - F07/F06 chưa nối (deps.validator / deps.review None) → giữ DRAFT, BLOCKED (fail closed, hành vi ngày 2);
        - đã nối → F07 validate TỪNG action (§4.5) → action đạt = VALIDATED, gom ProposalBatch → request_review.
          Không action nào đạt → phản hồi cho LLM (đếm validator_reject_count, 3 lần/run → BLOCKED, F07-LIMIT-001).
        """
        timer = NodeTimer(self.d.clock)
        d = state.pending_decision
        assert d is not None and d.kind == 'BUILD_PROPOSAL' and d.proposal is not None
        project_id = effective_project_id(d, state)
        assert project_id is not None
        now = self._now()
        if (d.intent or state.intent) == Intent.MEETING_TO_WORK:
            actions, upd = self._f02_actions(state, d, project_id, now)
            source_feature, source_ref = SourceFeature.F02, state.meeting_input.source_ref
        elif (d.intent or state.intent) == Intent.GOAL_TO_WORK:
            actions, upd = self._f01_actions(state, d, project_id, now)
            source_feature, source_ref = SourceFeature.F01, goal_ref(state.user_request)
            if not actions:
                # §4.1: không có hạng mục CREATE → kết quả đối chiếu là câu trả lời read-only, không HITL.
                pending = unresolved_reads(state)
                if pending:
                    # B2 như answer_read_only: còn lần đọc chưa xác minh → câu trả lời an toàn của backend (rationale là
                    # văn bản LLM, có thể chứa kết luận "không có"); F01Result vẫn lưu để hiển thị có cấu trúc.
                    answer, basis = unverified_read_answer(pending), 'BACKEND_UNVERIFIED_READ'
                else:
                    titles = {r.source_id: r.name for r in state.observed_records.values()
                              if r.kind == 'WORK_ITEM' and r.name}
                    read_any = any(c.tool_contract != 'recommend_assignees' for c in state.tool_calls)
                    answer = f01_answer(upd['f01_result'], titles)
                    basis = 'LLM_VERIFIED_READ' if read_any else 'LLM_NO_READ'
                upd.update({'project_id': project_id, 'pending_decision': None, 'intent': Intent.GOAL_TO_WORK,
                            'answer_text': answer, 'answer_basis': basis, 'answer_limitations': pending,
                            'pending_stop': StopReason.ANSWER_READ_ONLY})
                return self._finish_time(state, upd, timer)
        elif d.proposal.work_item_changes:
            # B1: thay đổi Work Item đã có — đọc lại FRESH, before_state_fingerprint, rồi CÙNG F07 → F06 → F08.
            try:
                actions, upd = self._change_actions(state, d, project_id, now)
            except _ChangeBasisError as exc:
                upd = {'project_id': project_id, 'pending_decision': None,
                       'guard_feedback': self._feedback(state, str(exc)),
                       'last_rejected_proposal': d.proposal.model_dump(mode='json', exclude_defaults=True)}
                self._bump_non_progress(state, upd)
                return self._finish_time(state, upd, timer)
            source_feature, source_ref = SourceFeature.F05, None
        else:
            actions, upd = self._f05_action(state, d, project_id, now)
            source_feature, source_ref = SourceFeature.F05, None
        upd['project_id'] = project_id
        upd['pending_decision'] = None
        if self.d.validator is None or self.d.review is None:
            upd['draft_actions'] = [*state.draft_actions, *actions]
            self._stop(upd, StopReason.BLOCKED, error=ContractError(
                code=ErrorCode.UPSTREAM_ERROR, safe_message=F07_NOT_WIRED_MESSAGE, retryable=False,
                details={'action_ids': [a.action_id for a in actions], 'reason': 'validator_not_wired'}), state=state)
            return self._finish_time(state, upd, timer)
        self._validate_and_batch(state, upd, actions, project_id=project_id, source_feature=source_feature,
                                 source_ref=source_ref, now=now)
        return self._finish_time(state, upd, timer)

    def _f05_action(self, state: AgentGraphState, d, project_id: str, now) -> tuple[list[ProposedAction], dict[str, Any]]:
        spec = d.proposal
        source_extraction: F05Extraction = state.f05_extraction  # guard đã bảo đảm tồn tại
        ex = _with_f05_template(source_extraction, state.f05_template_match)
        action_id = state.planned_action_id or new_id()
        if any(r.action_id == action_id for r in state.validator_rejected_actions):
            # F07 đã từ chối action_id này: đề xuất lại dùng ID mới để (action_id, revision) không mang 2 payload khác nhau.
            action_id = new_id()
        payload = CreateWorkItemPayload(
            title=ex.title, description=ex.description, acceptance_criteria=ex.acceptance_criteria,
            priority=ex.priority, due_date=ex.due_date,
            assignee_ids=[spec.assignee_member_id] if spec.assignee_member_id else None,
            cycle_id=spec.cycle_id, label_ids=spec.label_ids or None,
        )
        duplicates = []
        for claim in spec.duplicate_candidates:
            rec = state.observed_records[record_key('WORK_ITEM', claim.work_item_id)]
            duplicates.append(DuplicateCandidate(work_item_id=claim.work_item_id, title=rec.name or claim.work_item_id,
                                                 match_basis=claim.match_basis, observed_at=rec.observed_at))
        # Kết luận "không trùng" cần: chuỗi trang đầy đủ, liền mạch VÀ LLM đã thấy hết item (H3/M4, §4.3, §7.1).
        read_complete = read_complete_for(state, 'search_work_items', project_id, require_visible=True, current_draft=True)
        evidence_refs = []
        if state.f05_template_match is not None:
            match = state.f05_template_match
            field_names = {
                'description': 'mô tả',
                'acceptance_criteria': 'tiêu chí nghiệm thu',
            }
            applied = ', '.join(field_names[field] for field in match.fields_applied)
            evidence_refs.append(EvidenceRef(
                kind='OTHER',
                source_id=f'work-item-template:{match.template_id}:v{match.version}',
                project_id=project_id,
                excerpt=(f'Đã điền {applied} từ mẫu "{match.template_name}" (v{match.version}). '
                         'Hãy rà soát nội dung trước khi duyệt.'),
                provenance='Work Item Template (SQLite, mẫu đang hoạt động trong phạm vi project)',
                captured_at=now,
            ))
        uses_rec = spec.assignment_resolution in (AssignmentResolution.RECOMMENDED, AssignmentResolution.EXPLICIT_COMPARED)
        rec = fresh_recommendation(state, project_id)
        action = _new_action(action_id=action_id, project_id=project_id, source_feature=SourceFeature.F05, payload=payload,
                             evidence_refs=evidence_refs, read_complete=read_complete, duplicates=duplicates,
                             assignment_resolution=spec.assignment_resolution,
                             recommendation_id=rec.recommendation_id if (uses_rec and rec) else None,
                             snapshot_at=latest_observation_time(state), now=now)
        f05_result = build_f05_result(project_id=project_id, request_text=state.user_request, extraction=ex,
                                      duplicate_candidates=duplicates, read_complete=read_complete,
                                      proposed_action_id=action_id)
        return [action], {'f05_result': f05_result, 'planned_action_id': action_id,
                          'f03_outcome': _f03_outcome(state, project_id, spec)}

    def _change_actions(self, state: AgentGraphState, d, project_id: str, now) -> tuple[list[ProposedAction], dict[str, Any]]:
        """B1: mỗi work_item_changes (guard đã kiểm căn cứ) → một ProposedAction ASSIGN / UPDATE_WORK_ITEM. Trạng thái
        hiện tại đọc LẠI từ cổng fresh (không cache) để tính before_state_fingerprint — F07 đối chiếu, F08 kiểm lại
        trước khi ghi. Dữ liệu hiện tại khác dữ liệu Agent đã dựa vào (đã đóng / đã giao người đó / không đọc được)
        → _ChangeBasisError (phản hồi cho LLM, không tạo proposal)."""
        fingerprint = self.d.work_item_fingerprint
        if fingerprint is None:
            raise _ChangeBasisError('CHANGE_NOT_SUPPORTED: runtime chưa nối fingerprint F07; không lập được đề xuất '
                                    'thay đổi Work Item đã có — trả lời khuyến nghị bằng văn bản')
        plane = self.d.write_basis_plane or self.d.plane
        actions: list[ProposedAction] = []
        for ch in d.proposal.work_item_changes:
            res = plane.get_work_item(project_id=project_id, work_item_id=ch.work_item_id,
                                      timeout_s=self.lim.read_tool_timeout_s)
            item = res.data if res.status == 'SUCCESS' else None
            if item is None or getattr(item, 'project_id', None) != project_id:
                raise _ChangeBasisError(f'CHANGE_BASIS_UNREADABLE: không đọc lại được Work Item {ch.work_item_id} '
                                        f'({res.status}); chưa lập đề xuất')
            if (getattr(item, 'state_group', None) or '').lower() in ('completed', 'cancelled'):
                raise _ChangeBasisError(f'CHANGE_TARGET_CLOSED: Work Item {ch.work_item_id} vừa được đóng trên Plane')
            evidence = [EvidenceRef(kind='PLANE_WORK_ITEM', source_id=ch.work_item_id, project_id=project_id,
                                    excerpt=ch.rationale[:500], provenance='Plane READ (đọc lại lúc lập đề xuất)',
                                    captured_at=now)]
            if ch.operation == 'ASSIGN':
                if ch.assignee_member_id in (item.assignee_ids or []):
                    raise _ChangeBasisError(f'CHANGE_NO_OP: {ch.assignee_member_id} đã là người phụ trách (dữ liệu mới)')
                payload: Any = AssignPayload(work_item_id=ch.work_item_id, assignee_ids=[ch.assignee_member_id])
                op = Operation.ASSIGN
                rec = None if ch.assignee_mention else change_recommendation(state, project_id, ch, item.title)
                resolution = AssignmentResolution.RECOMMENDED if rec is not None else AssignmentResolution.EXPLICIT_RESOLVED
                rid = rec.recommendation_id if rec is not None else None
            else:
                fields = {k: getattr(ch, k) for k in ('due_date', 'priority') if getattr(ch, k) is not None}
                payload = UpdateWorkItemPayload(work_item_id=ch.work_item_id, **fields)
                op, resolution, rid = Operation.UPDATE_WORK_ITEM, AssignmentResolution.UNASSIGNED, None
            action_id = new_id()
            actions.append(ProposedAction(
                action_id=action_id, project_id=project_id, source_feature=SourceFeature.F05, operation=op,
                payload=payload, evidence_refs=evidence, read_complete=True, assignment_resolution=resolution,
                recommendation_id=rid, based_on_snapshot_at=res.observed_at or now,
                before_state_fingerprint=fingerprint(item), revision=1,
                payload_hash=compute_payload_hash(action_id=action_id, project_id=project_id, operation=op, revision=1,
                                                  payload=payload),
                status=ActionStatus.DRAFT, created_at=now))
        return actions, {}

    def _f02_actions(self, state: AgentGraphState, d, project_id: str, now) -> tuple[list[ProposedAction], dict[str, Any]]:
        """§4.2/§4.5: mỗi ACTION/DECISION đã chốt (trừ mục LLM bỏ vì trùng đã kiểm chứng) → một CREATE riêng, có
        MEETING_SPAN (span + source_hash) làm evidence; assignee chỉ khi tên trong biên bản resolve duy nhất."""
        spec = d.proposal
        ex: F02Extraction = state.f02_extraction  # guard đã bảo đảm
        excluded = set(spec.f02_exclude_extract_ids)
        snapshot_at = latest_observation_time(state)
        limitations: list[str] = []
        actions: list[ProposedAction] = []
        for item in ex.candidates():
            if item.extract_id in excluded:
                limitations.append(f'{item.extract_id}: đã có Work Item trùng → không đề xuất tạo mới')
                continue
            read_complete = f02_duplicate_check_complete(state, project_id, item.title)
            assignee = None
            resolution = AssignmentResolution.UNASSIGNED
            if item.assignee_text:
                member = f02_member(state, project_id, item)
                if member.status != 'RESOLVED' or not member.eligible:
                    raise ValueError('F02 assignee must be resolved before building a proposal')
                assignee, resolution = member.member_id, AssignmentResolution.EXPLICIT_RESOLVED
            else:
                rec_ids = item_recommendation_ids(state, project_id, norm_name(item.title))
                rec = state.item_recommendations.get(rec_ids[-1]) if rec_ids else None
                if rec is not None:
                    resolution = AssignmentResolution.RECOMMENDED
                    limitations.extend(f'{item.extract_id}: {value}' for value in rec.limitations)
                else:
                    limitations.append(f'{item.extract_id}: chưa đủ evidence F03; để chưa phân công')
            duplicates = []
            for claim in (c for c in spec.f02_duplicates if c.extract_id == item.extract_id):
                rec = state.observed_records[record_key('WORK_ITEM', claim.work_item_id)]
                duplicates.append(DuplicateCandidate(work_item_id=claim.work_item_id, title=rec.name or claim.work_item_id,
                                                     match_basis=claim.match_basis, observed_at=rec.observed_at))
            payload = CreateWorkItemPayload(title=item.title, description=item.quote, due_date=item.due_date,
                                            assignee_ids=[assignee] if assignee else None)
            actions.append(_new_action(
                action_id=new_id(), project_id=project_id, source_feature=SourceFeature.F02, payload=payload,
                evidence_refs=[meeting_span(item, ex, project_id=project_id, now=now)], read_complete=read_complete,
                duplicates=duplicates, assignment_resolution=resolution,
                recommendation_id=rec.recommendation_id if not assignee and rec is not None else None,
                snapshot_at=snapshot_at, now=now))
        result = build_f02_result(ex, project_id=project_id, now=now, limitations=limitations)
        return actions, {'f02_result': result}

    def _f01_actions(self, state: AgentGraphState, d, project_id: str, now) -> tuple[list[ProposedAction], dict[str, Any]]:
        """§4.1/§4.5: mỗi hạng mục CREATE (guard đã kiểm: đọc đủ toàn project, ref đã thấy, không trùng tên) → một
        CREATE riêng, evidence GOAL_REFERENCE + PLANE_WORK_ITEM liên quan; KEEP/PARTIAL/CLARIFY chỉ nằm trong F01Result."""
        spec = d.proposal
        read_complete = full_project_search_complete(state)
        ref = goal_ref(state.user_request)
        snapshot_at = latest_observation_time(state)
        actions: list[ProposedAction] = []
        action_ids: dict[int, str] = {}
        for i, item in enumerate(spec.f01_items):
            if item.coverage != 'CREATE':
                continue
            payload = CreateWorkItemPayload(title=item.title.strip(), description=item.description or None)
            # §4.5: hạng mục có gợi ý F03 (guard đã đối chiếu id + title + project) → RECOMMENDED, người dùng chọn ở F06;
            # không có → UNASSIGNED. Không bao giờ tự gán assignee.
            rec_id = item.recommendation_id
            action = _new_action(action_id=new_id(), project_id=project_id, source_feature=SourceFeature.F01,
                                 payload=payload, evidence_refs=goal_evidence(item, ref=ref, project_id=project_id,
                                                                              now=now),
                                 read_complete=read_complete, duplicates=[],
                                 assignment_resolution=(AssignmentResolution.RECOMMENDED if rec_id
                                                        else AssignmentResolution.UNASSIGNED),
                                 recommendation_id=rec_id, snapshot_at=snapshot_at, now=now)
            actions.append(action)
            action_ids[i] = action.action_id
        result = build_f01_result(spec.f01_items, goal_text=state.user_request, project_id=project_id,
                                  read_complete=read_complete, action_ids=action_ids, now=now)
        return actions, {'f01_result': result}

    def _validate_and_batch(self, state: AgentGraphState, upd: dict[str, Any], actions: list[ProposedAction], *,
                            project_id: str, source_feature: SourceFeature, source_ref: str | None, now) -> None:
        events = list(state.trace_outbox)
        budget = state.tool_budget.model_copy(deep=True)
        results, passed, failed = [], [], []
        limit_hit = False
        for_batch = getattr(self.d.validator, 'for_batch', None)
        validate = for_batch(project_id) if callable(for_batch) else self.d.validator.validate_proposal
        for a in actions:
            try:
                vr = validate(a, session_user_id=state.session_user_id, session_member_id=state.session_member_id,
                              project_id=project_id, now=now)
            except Exception as exc:  # noqa: BLE001 — F07 lỗi → fail closed, không bao giờ coi là passed
                upd['draft_actions'] = [*state.draft_actions, *actions]
                upd['trace_outbox'] = events
                self._stop(upd, StopReason.BLOCKED, error=ContractError(
                    code=ErrorCode.UPSTREAM_ERROR, safe_message=f'F07 lỗi khi kiểm tra ({type(exc).__name__}); fail closed',
                    retryable=False, details={'action_id': a.action_id}), state=state)
                return
            ok = vr.passed and vr.action_id == a.action_id and vr.revision == a.revision
            results.append(vr)
            events.append(trace.f07_validation(state, self._now(), vr, accepted=ok))
            if ok:
                passed.append(_with_status(a, ActionStatus.VALIDATED))
            else:
                failed.append(a)
                limit_hit = budget.record_validator_reject(state.run_id) or limit_hit
        upd.update({'tool_budget': budget, 'trace_outbox': events,
                    'validation_results': [*state.validation_results, *results],
                    'validator_rejected_actions': [*state.validator_rejected_actions, *failed]})
        if limit_hit:
            upd['draft_actions'] = [*state.draft_actions, *passed]
            self._stop(upd, StopReason.BLOCKED, error=ContractError(
                code=ErrorCode.VALIDATION_FAILED, safe_message=F07_LIMIT_MESSAGE, retryable=False,
                policy_rule_id=PolicyRuleId.LIMIT_001.value,
                details={'validator_reject_count': budget.validator_reject_count}), state=state)
            return
        if not passed:
            rules = sorted({r for vr in results for r in vr.policy_rule_ids})
            reasons = list(dict.fromkeys(e.safe_message[:180] for vr in results for e in vr.errors))
            upd['guard_feedback'] = self._feedback(state, f'F07_REJECTED: Validator từ chối mọi action ({", ".join(rules)}); '
                                                          + ' / '.join(reasons[:4]))
            d = state.pending_decision
            if d is not None and d.proposal is not None:   # P1: let the model fix the rejected parts, not start over
                upd['last_rejected_proposal'] = d.proposal.model_dump(mode='json', exclude_defaults=True)
            return
        batch = ProposalBatch(batch_id=new_id(), project_id=project_id, source_feature=source_feature,
                              source_ref=source_ref, action_ids=[a.action_id for a in passed], created_at=now)
        passed = [_with(a, batch_id=batch.batch_id) for a in passed]
        upd['proposal_batch'] = batch
        upd['draft_actions'] = [*state.draft_actions, *passed]
        if source_feature == SourceFeature.F02 and upd.get('f02_result') is not None:
            upd['f02_result'] = upd['f02_result'].model_copy(update={'batch_id': batch.batch_id})
        if source_feature == SourceFeature.F01 and upd.get('f01_result') is not None:
            upd['f01_result'] = upd['f01_result'].model_copy(update={'batch_id': batch.batch_id})

    def seed_proposal(self, state: AgentGraphState) -> dict[str, Any]:
        """Điểm vào tối thiểu cho đề xuất lập từ khuyến nghị Proactive ĐÃ KIỂM CHỨNG: action do backend dựng sẵn (dữ liệu
        Plane đọc lại ngay lúc người dùng bấm) đi THẲNG vào cùng F07 → ProposalBatch → request_review → F06 → F08 như
        mọi đề xuất khác. Không router/LLM ở đây; F07 từ chối hết → dừng BLOCKED kèm lý do (không tự sửa)."""
        timer = NodeTimer(self.d.clock)
        now = self._now()
        events = [*state.trace_outbox, trace.run_started(state, now, model_version=self.d.llm.model_version,
                                                         prompt_version=self.d.prompt_version)]
        upd: dict[str, Any] = {'trace_outbox': events, 'intent': Intent.CHAT_TO_WORK}
        actions = list(state.seeded_actions)
        if self.d.validator is None or self.d.review is None:
            upd['draft_actions'] = [*state.draft_actions, *actions]
            self._stop(upd, StopReason.BLOCKED, error=ContractError(
                code=ErrorCode.UPSTREAM_ERROR, safe_message=F07_NOT_WIRED_MESSAGE, retryable=False,
                details={'action_ids': [a.action_id for a in actions], 'reason': 'validator_not_wired'}), state=state)
            return self._finish_time(state, upd, timer)
        self._validate_and_batch(state, upd, actions, project_id=state.project_id, source_feature=SourceFeature.PROACTIVE,
                                 source_ref=state.seeded_source_ref, now=now)
        if upd.get('proposal_batch') is None and 'pending_stop' not in upd:
            rules = sorted({r for vr in upd.get('validation_results', [])[len(state.validation_results):]
                            for r in vr.policy_rule_ids})
            self._stop(upd, StopReason.BLOCKED, error=ContractError(
                code=ErrorCode.VALIDATION_FAILED, retryable=False,
                safe_message=f'F07 từ chối đề xuất ({", ".join(rules) or "không rõ"}); dữ liệu hiện tại không còn khớp '
                             'khuyến nghị — hãy phân tích lại cảnh báo.'), state=state)
        return self._finish_time(state, upd, timer)

    @staticmethod
    def entry(state: AgentGraphState) -> str:
        return 'seed_proposal' if state.seeded_actions else 'load_minimal_context'

    def request_review(self, state: AgentGraphState) -> dict[str, Any]:
        """VALIDATED → PENDING_REVIEW (§6, §6.1): mở ReviewRequest ở F06 service (idempotent theo thread+batch) rồi
        run hiện tại kết thúc ở trạng thái CHỜ (wait_state=PENDING_REVIEW, D16); graph dừng ở wait_review (interrupt)."""
        timer = NodeTimer(self.d.clock)
        batch = state.proposal_batch
        assert batch is not None and self.d.review is not None
        in_batch = [a for a in state.draft_actions if a.action_id in batch.action_ids]
        upd: dict[str, Any] = {'pending_decision': None}
        req = None
        detail = 'review_request_mismatch'
        try:
            req = self.d.review.open_review(thread_id=state.thread_id, batch=batch, actions=in_batch,
                                            requester_member_id=state.session_member_id,
                                            summary=review_summary(in_batch), now=self._now())
            consistent = (req.status == 'PENDING' and req.thread_id == state.thread_id and req.batch_id == batch.batch_id
                          and req.action_ids == batch.action_ids
                          and req.payload_hashes == {a.action_id: a.payload_hash for a in in_batch})
        except Exception as exc:  # noqa: BLE001
            consistent, detail = False, type(exc).__name__
        if not consistent:
            self._stop(upd, StopReason.BLOCKED, error=ContractError(
                code=ErrorCode.UPSTREAM_ERROR, safe_message=f'F06 không mở được review hợp lệ ({detail}); fail closed',
                retryable=False, details={'batch_id': batch.batch_id}), state=state)
            return self._finish_time(state, upd, timer)
        ids = set(batch.action_ids)
        upd.update({
            'draft_actions': [_with_status(a, ActionStatus.PENDING_REVIEW) if a.action_id in ids else a
                              for a in state.draft_actions],
            'review_request': req, 'review_request_id': req.review_request_id,
            'wait_state': WaitState.PENDING_REVIEW, 'pending_stop': None,
            'active_elapsed_ms': state.active_elapsed_ms + timer.elapsed_ms(),
        })
        tmp = state.model_copy(update=upd)
        ev = trace.run_finished(tmp, self._now(), stop_reason=None, wait_state=WaitState.PENDING_REVIEW, limit_kind=None,
                                action_ids=list(batch.action_ids),
                                f03_outcome=state.f03_outcome.status if state.f03_outcome else None)
        upd['trace_outbox'] = [*state.trace_outbox, ev]
        return apply_update(state, upd)

    def wait_review(self, state: AgentGraphState) -> dict[str, Any]:
        """Node CHỈ chứa interrupt + đọc kết quả từ F06 service (không side effect). Quyết định KHÔNG lấy từ payload
        resume: payload chỉ báo review_request_id; kết quả lấy từ ReviewServicePort (server) — LLM/client không chèn được."""
        req = state.review_request
        assert req is not None and self.d.review is not None
        raw = interrupt({
            'kind': 'PENDING_REVIEW', 'schema': REVIEW_INTERRUPT_SCHEMA, 'thread_id': state.thread_id,
            'run_id': state.run_id, 'review_request_id': req.review_request_id, 'batch_id': req.batch_id,
            'action_ids': list(req.action_ids), 'payload_hashes': dict(req.payload_hashes),
            'review_summary': req.review_summary,
        })
        resume = ReviewResumePayload.model_validate(raw)
        if resume.review_request_id != state.review_request_id:
            raise ValueError('resume không thuộc review đang chờ')  # runner đã kiểm; phòng thủ lớp 2
        outcome = self.d.review.get_outcome(req.review_request_id)
        if outcome is None or outcome.review_request_id != req.review_request_id:
            raise ValueError('review chưa có kết quả cuối')  # runner chỉ resume khi service báo hoàn tất
        return apply_update(state, {'review_outcome': outcome})

    def apply_review(self, state: AgentGraphState) -> dict[str, Any]:
        """Apply durable decisions; APPROVE crosses F07 again before F08, EDIT re-enters review."""
        outcome = state.review_outcome
        assert outcome is not None
        new_run = new_id()
        base: dict[str, Any] = {
            'run_id': new_run, 'parent_run_id': state.run_id, 'tool_budget': ToolBudget.for_run(new_run),
            'active_elapsed_ms': 0, 'reasoning_steps': 0, 'non_progress_streak': 0, 'invalid_llm_outputs': 0,
            'physical_attempts': 0, 'limit_kind': None, 'stop_reason': None, 'guard_feedback': [],
            'wait_state': WaitState.NONE, 'pending_decision': None,
        }
        tmp = state.model_copy(update=base)
        now = self._now()
        events = [*state.trace_outbox, trace.run_started(tmp, now, model_version=self.d.llm.model_version,
                                                         prompt_version=self.d.prompt_version,
                                                         continuation_of=state.run_id, trigger='REVIEW_DECISION')]
        by_id = {i.action_id: i for i in outcome.items}
        current = {x.action_id: x for x in outcome.actions}
        errors = list(state.errors)
        actions: list[ProposedAction] = []
        executions = list(state.executions)
        validations = list(state.validation_results)
        edited: list[ProposedAction] = []
        for a in state.draft_actions:
            if a.status != ActionStatus.PENDING_REVIEW:
                actions.append(a)
                continue
            prior_execution_count = len(executions)
            it = by_id.get(a.action_id)
            cur = current.get(a.action_id)
            if cur is not None and cur.revision != a.revision:
                # EDIT đã áp tại chỗ trong F06 khi review còn mở: checkpoint giữ revision cũ. Chỉ nhận bản hiện tại khi
                # chuỗi revision/hash liền mạch từ bản đã checkpoint và F07 đạt trên đúng revision cuối; ngược lại
                # fail closed (INVALIDATED, không F08).
                chain = [e for e in outcome.edits if e.action_id == a.action_id]
                adopted = _adopt_edited_revision(a, cur, chain)
                if adopted is None:
                    errors.append(ContractError(code=ErrorCode.APPROVAL_INVALID,
                                                safe_message='bản sửa trong F06 không khớp chuỗi revision/hash/F07',
                                                policy_rule_id=PolicyRuleId.APPROVAL_001.value, retryable=False,
                                                details={'action_id': a.action_id}))
                    out = _with_status(a, ActionStatus.INVALIDATED)
                    actions.append(out)
                    events.append(trace.f06_review(tmp, now, review_request_id=outcome.review_request_id,
                                                   batch_id=a.batch_id, action_id=a.action_id, decision=None,
                                                   payload_hash=a.payload_hash, reviewer_ref=None,
                                                   result_status=ActionStatus.INVALIDATED.value))
                    continue
                for e in chain:
                    validations.append(e.validation)
                    events.append(trace.f07_validation(tmp, e.edited_at, e.validation, accepted=True))
                    events.append(trace.f06_review(tmp, e.edited_at, review_request_id=outcome.review_request_id,
                                                   batch_id=a.batch_id, action_id=a.action_id, decision='EDIT',
                                                   payload_hash=e.to_payload_hash,
                                                   reviewer_ref=pseudonymize(e.actor_id),
                                                   result_status=ActionStatus.PENDING_REVIEW.value))
                a = adopted
            if it is None or it.decision is None:
                status = ActionStatus.EXPIRED if outcome.status == 'EXPIRED' else ActionStatus.INVALIDATED
                out = _with_status(a, status)
            elif it.revision != a.revision or it.reviewed_payload_hash != a.payload_hash or not a.hash_is_valid():
                status = ActionStatus.INVALIDATED
                errors.append(ContractError(code=ErrorCode.APPROVAL_INVALID, safe_message='quyết định không khớp revision/hash',
                                            policy_rule_id=PolicyRuleId.APPROVAL_001.value, retryable=False,
                                            details={'action_id': a.action_id}))
                out = _with_status(a, status)
            elif it.decision == ReviewDecision.APPROVE:
                status = self._apply_approve(a, it, outcome, now=now, errors=errors, executions=executions)
                out = _with_status(a, status)
            elif it.decision == ReviewDecision.REJECT:
                status = ActionStatus.REJECTED
                out = _with_status(a, status)
            elif it.decision == ReviewDecision.EDIT and it.edited_payload is not None \
                    and it.edited_payload.operation == a.operation:
                out, status = self._apply_edit(a, it, state, now=now, errors=errors)
                if status == ActionStatus.VALIDATED:
                    edited.append(out)
            else:
                status = ActionStatus.INVALIDATED
                out = _with_status(a, status)
            actions.append(out)
            events.append(trace.f06_review(tmp, now, review_request_id=outcome.review_request_id, batch_id=a.batch_id,
                                           action_id=a.action_id, decision=it.decision.value if it and it.decision else None,
                                           payload_hash=a.payload_hash, reviewer_ref=it.reviewer_ref if it else None,
                                           result_status=status.value))
            for execution in executions[prior_execution_count:]:
                events.append(trace.f08_execution(tmp, self._now(), a.operation, execution))
        req = state.review_request
        get_request = getattr(self.d.review, 'get_request', None)
        fresh = get_request(outcome.review_request_id) if callable(get_request) else None
        if req is not None and fresh is not None and fresh.review_request_id == req.review_request_id:
            req = fresh   # payload_hashes/vai trò sau EDIT tại chỗ (F06 là nguồn đúng)
        upd = {**base, 'draft_actions': actions, 'errors': errors, 'trace_outbox': events,
               'executions': executions, 'validation_results': validations,
               'pending_stop': None if edited else StopReason.COMPLETED,
               'review_request': req.model_copy(update={'status': outcome.status}) if req else None}
        if edited:
            batch = ProposalBatch(batch_id=new_id(), project_id=edited[0].project_id,
                                  source_feature=edited[0].source_feature,
                                  action_ids=[a.action_id for a in edited], created_at=now)
            ids = set(batch.action_ids)
            upd['draft_actions'] = [_with(a, batch_id=batch.batch_id) if a.action_id in ids else a for a in actions]
            upd.update({'proposal_batch': batch, 'review_request': None, 'review_request_id': None,
                        'review_outcome': None})
        return apply_update(state, upd)

    def _execution_store(self) -> ExecutionStorePort | None:
        if self.d.execution_store is not None:
            return self.d.execution_store
        return self.d.review if isinstance(self.d.review, ExecutionStorePort) else None

    def _apply_approve(self, a: ProposedAction, it: Any, outcome: Any, *, now: datetime,
                       errors: list[ContractError], executions: list[Execution]) -> ActionStatus:
        """APPROVE: durable approval → (recovery | F07 revalidate → claim → F08 → bind Execution to claim).

        Fail closed. Once F08 has been invoked, a non-bindable result is UNKNOWN_RESULT (never assumed FAILED, never
        retried); the STARTED claim keeps blocking any further WRITE until reconciliation."""
        def err(code: ErrorCode, message: str, *, rule: str | None = None) -> None:
            errors.append(ContractError(code=code, safe_message=message, policy_rule_id=rule, retryable=False,
                                        details={'action_id': a.action_id}))

        def invalid() -> ActionStatus:
            err(ErrorCode.APPROVAL_INVALID, 'không có approval durable hợp lệ', rule=PolicyRuleId.APPROVAL_001.value)
            return ActionStatus.INVALIDATED

        def unknown(message: str, code: ErrorCode = ErrorCode.UNKNOWN_WRITE_RESULT) -> ActionStatus:
            err(code, message)
            return ActionStatus.UNKNOWN_RESULT

        def bound(execution: Any, approval_id: str) -> bool:
            return (isinstance(execution, Execution) and execution.action_id == a.action_id
                    and execution.revision == a.revision and execution.approval_id == approval_id)

        def record(execution: Execution) -> ActionStatus:
            if not any(x.action_id == execution.action_id and x.revision == execution.revision for x in executions):
                executions.append(execution)
            return _EXECUTION_TO_ACTION_STATUS[execution.status]

        approval = self.d.review.get_approval(it.approval_id) if it.approval_id else None
        # Identity of the durable approval must match the exact action revision being processed.
        if (approval is None or approval.approval_id != it.approval_id
                or approval.action_id != a.action_id or approval.revision != a.revision
                or approval.reviewed_payload_hash != a.payload_hash
                or approval.decision != ReviewDecision.APPROVE
                or approval.review_request_id != outcome.review_request_id
                or approval.project_id != a.project_id or approval.operation != a.operation):
            return invalid()

        store = self._execution_store()
        if store is not None:
            try:
                prior = store.get_execution(a.action_id, a.revision)
                started = prior is None and store.is_claimed(a.action_id, a.revision)
            except Exception as exc:  # noqa: BLE001 — cannot tell whether a WRITE happened
                return unknown(f'không đọc được execution claim ({type(exc).__name__}); không gọi F08, cần reconciliation')
            if prior is not None:
                # Recovery: the durable record is authoritative; F07/F08 are not called again.
                if not bound(prior, approval.approval_id):
                    return unknown('execution durable thuộc approval/action khác; không gọi lại F08, cần reconciliation',
                                   ErrorCode.APPROVAL_INVALID)
                if approval.consumed_at is None:
                    try:
                        store.consume_approval(approval.approval_id, now=now)
                    except Exception as exc:  # durable result remains authoritative; no F07/F08 retry
                        err(ErrorCode.UPSTREAM_ERROR,
                            f'không backfill consumed_at khi recovery ({type(exc).__name__})')
                return record(prior)
            if started:
                # STARTED claim without bound result (F08 crashed/timeout/output mismatch): stays UNKNOWN_RESULT even
                # if the approval has since expired — never reported as a NO-WRITE terminal state, never retried.
                return unknown('F08 đã được claim nhưng chưa có kết quả; cần reconciliation')

        # No durable execution yet: approval must still be live before anything can be executed.
        if (approval.invalidated_at is not None or approval.consumed_at is not None
                or approval.expires_at is None or now >= approval.expires_at
                or not approval.permission_snapshot.allowed):
            return invalid()
        if self.d.approval_validator is None and self.d.executor is None:
            return ActionStatus.APPROVED  # Agent ngày 3: APPROVED ≠ EXECUTED
        if self.d.approval_validator is None or self.d.executor is None or store is None:
            err(ErrorCode.UPSTREAM_ERROR, 'thiếu F07 revalidate, F08 hoặc execution store; fail closed')
            return ActionStatus.INVALIDATED

        member = next((p.split(':', 1)[1] for p in approval.permission_snapshot.permissions
                       if p.startswith('plane_member:')), approval.actor_id)
        actor = ReviewerContext(session_user_id=approval.actor_id, plane_member_id=member,
                                project_id=approval.project_id,
                                taskmate_role=ApproverRole(approval.permission_snapshot.taskmate_role),
                                plane_can_write=approval.permission_snapshot.allowed,
                                plane_role=approval.permission_snapshot.plane_role)
        try:
            # Approval durable đã được xác minh khớp action/revision ở trên → F07 kiểm lại action ĐÃ DUYỆT (cùng
            # trạng thái truyền cho F08 bên dưới; F07 revalidate từ chối action không ở APPROVED).
            validation = self.d.approval_validator.revalidate_approved_action(
                _with_status(a, ActionStatus.APPROVED), approval, actor=actor, now=now)
        except Exception as exc:  # noqa: BLE001
            err(ErrorCode.UPSTREAM_ERROR, f'F07 revalidate lỗi ({type(exc).__name__}); không gọi F08')
            return ActionStatus.INVALIDATED
        if not (isinstance(validation, ValidationResult) and validation.passed
                and validation.action_id == a.action_id and validation.revision == a.revision):
            before = len(errors)
            if isinstance(validation, ValidationResult):
                errors.extend(validation.errors)
            if len(errors) == before:
                err(ErrorCode.VALIDATION_FAILED, 'kết quả F07 revalidate không khớp action/revision; không gọi F08')
            return ActionStatus.INVALIDATED

        try:
            claimed = store.claim_execution(a, approval, now=now)
        except Exception as exc:  # noqa: BLE001 — F08 not invoked; a committed claim is detected on recovery
            err(ErrorCode.UPSTREAM_ERROR, f'không claim được execution ({type(exc).__name__}); không gọi F08')
            return ActionStatus.INVALIDATED
        if not claimed:
            return unknown('F08 đã được claim nhưng chưa có kết quả; cần reconciliation')

        try:
            execution = self.d.executor.execute_approved_action(
                _with_status(a, ActionStatus.APPROVED), approval, validation, actor=actor, now=now)
        except Exception as exc:  # noqa: BLE001 — claim stays STARTED; never retried blindly
            return unknown(f'F08 không trả kết quả chắc chắn ({type(exc).__name__}); cần reconciliation')
        if not bound(execution, approval.approval_id):
            # Executor output is not trusted: do not persist, consume, record or re-invoke F08.
            return unknown('F08 trả Execution không khớp action_id/revision/approval_id của claim; '
                           'không lưu, không gọi lại F08, cần reconciliation')
        try:
            store.save_execution(execution)
        except Exception as exc:  # noqa: BLE001
            return unknown(f'không gắn được Execution vào claim ({type(exc).__name__}); cần reconciliation')
        try:
            store.consume_approval(approval.approval_id, now=now)
        except Exception as exc:  # noqa: BLE001 — Execution is durable; the claim already blocks a second WRITE
            err(ErrorCode.UPSTREAM_ERROR, f'không ghi consumed_at cho approval ({type(exc).__name__})')
        return record(execution)

    def _apply_edit(self, a: ProposedAction, it: Any, state: AgentGraphState, *, now: datetime,
                    errors: list[ContractError]) -> tuple[ProposedAction, ActionStatus]:
        """EDIT → revision+1 with recomputed hash → F07 validate. Fail closed: any failure (incl. validator exception)
        returns INVALIDATED with a structured error; no new review request, no F08."""
        def err(code: ErrorCode, message: str) -> None:
            errors.append(ContractError(code=code, safe_message=message, retryable=False,
                                        details={'action_id': a.action_id}))
        try:
            revised = revise_action(a, it.edited_payload)
        except Exception as exc:  # noqa: BLE001
            err(ErrorCode.VALIDATION_FAILED, f'payload EDIT không hợp lệ ({type(exc).__name__})')
            return _with_status(a, ActionStatus.INVALIDATED), ActionStatus.INVALIDATED
        try:
            vr = self.d.validator.validate_proposal(
                revised, session_user_id=state.session_user_id, session_member_id=state.session_member_id,
                project_id=revised.project_id, now=now)
        except Exception as exc:  # noqa: BLE001
            err(ErrorCode.UPSTREAM_ERROR, f'F07 validate sau EDIT lỗi ({type(exc).__name__}); '
                                          'không mở review mới, không gọi F08')
            return _with_status(revised, ActionStatus.INVALIDATED), ActionStatus.INVALIDATED
        if (isinstance(vr, ValidationResult) and vr.passed
                and vr.action_id == revised.action_id and vr.revision == revised.revision):
            return _with_status(revised, ActionStatus.VALIDATED), ActionStatus.VALIDATED
        before = len(errors)
        if isinstance(vr, ValidationResult):
            errors.extend(vr.errors)
        if len(errors) == before:
            err(ErrorCode.VALIDATION_FAILED, 'kết quả F07 sau EDIT không khớp action/revision')
        return _with_status(revised, ActionStatus.INVALIDATED), ActionStatus.INVALIDATED

    def finish(self, state: AgentGraphState) -> dict[str, Any]:
        timer = NodeTimer(self.d.clock)
        waiting = state.wait_state != WaitState.NONE
        stop = None if waiting else (state.pending_stop or StopReason.COMPLETED)
        upd: dict[str, Any] = {'stop_reason': stop, 'pending_stop': None, 'pending_decision': None}
        tmp = state.model_copy(update={'active_elapsed_ms': state.active_elapsed_ms + timer.elapsed_ms()})
        ev = trace.run_finished(tmp, self._now(), stop_reason=stop, wait_state=state.wait_state,
                                limit_kind=state.limit_kind, action_ids=[a.action_id for a in state.draft_actions],
                                f03_outcome=state.f03_outcome.status if state.f03_outcome else None,
                                answer_basis=state.answer_basis)
        upd['trace_outbox'] = [*state.trace_outbox, ev]
        return self._finish_time(state, upd, timer)

    # ------------------------------------------------------------------ routing

    @staticmethod
    def after_reason(state: AgentGraphState) -> str:
        if state.pending_stop is not None:
            return 'finish'
        d = state.pending_decision
        if d is None:
            return 'reason_and_route'
        return {
            'CALL_READ_TOOL': 'execute_read_tool',
            'RUN_F05_EXTRACTION': 'run_f05',
            'REGISTER_MEETING_SOURCE': 'register_meeting_source',
            'RUN_F02_EXTRACTION': 'run_f02',
            'ASK_CLARIFY': 'ask_clarify',
            'ANSWER_READ_ONLY': 'answer_read_only',
            'BUILD_PROPOSAL': 'build_proposal',
            'STOP_READ_FAILED': 'finish',
        }[d.kind]

    @staticmethod
    def after_build(state: AgentGraphState) -> str:
        """Không có cạnh nào từ build_proposal tới kết thúc 'thành công' mà bỏ qua review: hoặc BLOCKED (finish),
        hoặc có ProposalBatch đã qua F07 → request_review, hoặc F07 từ chối hết → LLM chọn lại."""
        if state.pending_stop is not None:
            return 'finish'
        if state.proposal_batch is not None and state.review_request is None:
            return 'request_review'
        return 'reason_and_route'

    @staticmethod
    def after_request_review(state: AgentGraphState) -> str:
        return 'finish' if state.pending_stop is not None else 'wait_review'

    @staticmethod
    def after_apply_review(state: AgentGraphState) -> str:
        return 'request_review' if state.review_request is None and state.proposal_batch is not None else 'finish'

    @staticmethod
    def after_execute(state: AgentGraphState) -> str:
        if state.pending_stop is not None:
            return 'finish'
        return 'observe' if state.pending_observation is not None else 'reason_and_route'

    @staticmethod
    def after_loop_node(state: AgentGraphState) -> str:
        return 'finish' if state.pending_stop is not None else 'reason_and_route'

    @staticmethod
    def after_ask(state: AgentGraphState) -> str:
        return 'finish' if state.pending_stop is not None else 'wait_user'


_UNVERIFIED_REASON_TEXT = {
    'FORBIDDEN': 'tài khoản chưa được cấp quyền đọc dữ liệu này',
    'AUTH_FAILED': 'xác thực với nguồn dữ liệu thất bại',
    'SCOPE_VIOLATION': 'yêu cầu nằm ngoài phạm vi project được phép',
    'TIMEOUT': 'nguồn dữ liệu phản hồi quá thời gian',
    'RATE_LIMITED': 'nguồn dữ liệu đang giới hạn tần suất',
    'UPSTREAM_ERROR': 'nguồn dữ liệu tạm thời lỗi',
    'NOT_FOUND': 'phạm vi đọc không hợp lệ',
    'PAGINATION_INCOMPLETE': 'mới đọc được một phần kết quả (còn trang chưa đọc)',
    'OBSERVATION_TRUNCATED': 'nội dung bị rút gọn khi phân tích nên chưa đối chiếu được đầy đủ',
    'NO_FULL_PROJECT_SEARCH': 'chưa đọc đủ toàn bộ Work Item của project bằng tìm kiếm không lọc',
    'DUE_STATUS_TRUNCATED': 'danh sách hạn chót vượt giới hạn hiển thị nên chưa đối chiếu hết',
    'INVALID_DUE_DATE': 'có Work Item mang dữ liệu hạn chót không hợp lệ',
    'COMPLETION_STATUS_UNKNOWN': 'chưa có dữ liệu phân loại trạng thái hoàn thành đáng tin cậy',
}
_DUE_REASONS = frozenset({'NO_FULL_PROJECT_SEARCH', 'DUE_STATUS_TRUNCATED', 'INVALID_DUE_DATE',
                          'COMPLETION_STATUS_UNKNOWN'})


def unverified_read_answer(pending: list[dict[str, str]]) -> str:
    """Câu trả lời an toàn CỐ ĐỊNH, dựng hoàn toàn từ trạng thái READ (B2) — không kết luận tồn tại/vắng mặt."""
    lines = [f'- {p["tool"]}: {_UNVERIFIED_REASON_TEXT.get(p["reason"], "chưa đọc được đầy đủ")} ({p["reason"]})'
             for p in pending]
    if pending and all(p['reason'] in _DUE_REASONS for p in pending):
        conclusion = ('\nHệ thống chưa kết luận về việc quá hạn: hạn chót đã qua chỉ là so sánh ngày, không cho biết '
                      'công việc đã hoàn thành hay chưa.')
    else:
        conclusion = ('\nHệ thống chưa kết luận Work Item có tồn tại hay không. '
                      'Vui lòng kiểm tra quyền truy cập hoặc thử lại sau.')
    return 'Chưa thể trả lời chắc chắn vì dữ liệu cần thiết chưa được đọc đầy đủ:\n' + '\n'.join(lines) + conclusion


def _f03_outcome(state: AgentGraphState, project_id: str, spec) -> F03Outcome:
    """B3: ghi nhận F03 đã gọi/lỗi/bỏ qua và vì sao (guard đã kiểm chứng skip_reason)."""
    if spec.assignment_resolution in (AssignmentResolution.EXPLICIT_RESOLVED, AssignmentResolution.EXPLICIT_COMPARED) \
            and state.recommendation is None:
        return F03Outcome(status='NOT_REQUIRED')
    rec = fresh_recommendation(state, project_id)
    if rec is not None:
        return F03Outcome(status='RECOMMENDED', recommendation_id=rec.recommendation_id, data_complete=rec.data_complete,
                          limitations=list(rec.limitations))
    last = latest_f03_call(state, project_id)
    if last is not None and last.status == 'ERROR':
        code = next((o.safe_error_code for o in state.observations if o.call_id == last.call_id), None)
        return F03Outcome(status='FAILED', skip_reason=spec.f03_skip_reason, error_code=code)
    return F03Outcome(status='SKIPPED', skip_reason=spec.f03_skip_reason)


def _read_failed_error(state: AgentGraphState) -> ContractError:
    """READ_FAILED giữ mã lỗi gốc của lần đọc lỗi gần nhất và retryable theo shared.errors.default_retryable."""
    failed = [o for o in state.observations if is_read_failure(o)]
    last = failed[-1]
    code = last.safe_error_code or ErrorCode.PAGINATION_INCOMPLETE
    return ContractError(
        code=code,
        safe_message=f'Đọc {last.tool_contract} thất bại ({code.value}); Agent dừng READ_FAILED',
        retryable=default_retryable(code, is_write=False),
        details={'failed_reads': [{'call_id': o.call_id, 'tool_contract': o.tool_contract, 'status': o.status,
                                   'error_code': (o.safe_error_code or ErrorCode.PAGINATION_INCOMPLETE).value} for o in failed]},
    )


def _f05_summary(ex: F05Extraction, *, template_note: str | None = None) -> str:
    present = [k for k in ('title', 'priority', 'due_date', 'project_text', 'assignee_text', 'cycle_text') if getattr(ex, k)]
    summary = f'F05 trích xuất: có {present}; thiếu {ex.missing_fields}; bỏ {ex.dropped_fields}'
    return f'{summary}; template: {template_note}' if template_note else summary


def _with_f05_template(extraction: F05Extraction, match: F05TemplateMatch | None) -> F05Extraction:
    if match is None:
        return extraction
    updates: dict[str, Any] = {}
    if 'description' in match.fields_applied and not (extraction.description or '').strip():
        updates['description'] = match.template_description
    if ('acceptance_criteria' in match.fields_applied
            and not any(item.strip() for item in extraction.acceptance_criteria or [])):
        updates['acceptance_criteria'] = list(match.template_acceptance_criteria)
    if not updates:
        return extraction
    applied_fields = set(updates)
    updates['missing_fields'] = [
        field for field in extraction.missing_fields if field not in applied_fields
    ]
    return extraction.model_copy(update=updates)


class _ChangeBasisError(Exception):
    """B1: dữ liệu hiện tại không còn khớp căn cứ của thay đổi đề xuất (thông điệp 'CODE: ...' cho LLM)."""


def _new_action(*, action_id: str, project_id: str, source_feature: SourceFeature, payload: CreateWorkItemPayload,
                evidence_refs, read_complete: bool, duplicates, assignment_resolution, recommendation_id, snapshot_at,
                now) -> ProposedAction:
    """ProposedAction revision 1, payload_hash tính bằng shared.hashing (D03), trạng thái DRAFT (§6.1)."""
    return ProposedAction(
        action_id=action_id, project_id=project_id, source_feature=source_feature,
        operation=Operation.CREATE_WORK_ITEM, payload=payload, evidence_refs=evidence_refs, read_complete=read_complete,
        duplicate_candidates=duplicates, assignment_resolution=assignment_resolution, recommendation_id=recommendation_id,
        based_on_snapshot_at=snapshot_at, revision=1,
        payload_hash=compute_payload_hash(action_id=action_id, project_id=project_id,
                                          operation=Operation.CREATE_WORK_ITEM, revision=1, payload=payload),
        status=ActionStatus.DRAFT, created_at=now,
    )


def _with(action: ProposedAction, **changes: Any) -> ProposedAction:
    """Bản sao ĐƯỢC VALIDATE lại (không dùng model_copy để không bỏ qua validator). Đổi status/batch_id không đổi hash."""
    data = action.model_dump()
    data.update(changes)
    return ProposedAction.model_validate(data)


def _with_status(action: ProposedAction, status: ActionStatus) -> ProposedAction:
    return _with(action, status=status)


_EDIT_IDENTITY = ('action_id', 'project_id', 'batch_id', 'source_feature', 'operation')


def _adopt_edited_revision(base: ProposedAction, current: ProposedAction,
                           chain: list[ReviewEditRecord]) -> ProposedAction | None:
    """Bản hiện tại trong F06 (sau EDIT tại chỗ) thay bản checkpoint CHỈ khi: cùng danh tính action, revision tăng, hash
    hợp lệ, và lịch sử EDIT nối liền base → current (revision + hash từng bước) với F07 đạt trên đúng action/revision
    của mỗi bước. Mọi sai lệch → None (fail closed)."""
    if current.revision <= base.revision or not current.hash_is_valid() or not base.hash_is_valid():
        return None
    if any(getattr(current, f) != getattr(base, f) for f in _EDIT_IDENTITY):
        return None
    steps = sorted(chain, key=lambda e: e.from_revision)
    rev, digest = base.revision, base.payload_hash
    for e in steps:
        if e.from_revision < base.revision:
            continue  # bước trước bản checkpoint (không xảy ra trong một review) — bỏ qua
        v = e.validation
        if (e.from_revision != rev or e.from_payload_hash != digest or e.to_revision != rev + 1
                or not (v.passed and v.action_id == base.action_id and v.revision == e.to_revision)):
            return None
        rev, digest = e.to_revision, e.to_payload_hash
    if (rev, digest) != (current.revision, current.payload_hash):
        return None
    return _with_status(current, ActionStatus.PENDING_REVIEW)


def _f02_view(ex: F02Extraction | None) -> dict[str, Any] | None:
    if ex is None:
        return None
    return {'source_ref': ex.source_ref,
            'items': [{'extract_id': i.extract_id, 'category': i.category, 'title': i.title, 'quote': i.quote,
                       'is_finalized': i.is_finalized, 'is_action_candidate': i.is_action_candidate,
                       'assignee_text': i.assignee_text, 'due_date': i.due_date.isoformat() if i.due_date else None}
                      for i in ex.items],
            'limitations': list(ex.limitations)}


ROUTER_BRANCHES = ('execute_read_tool', 'run_f05', 'register_meeting_source', 'run_f02', 'ask_clarify', 'answer_read_only',
                   'build_proposal', 'finish', 'reason_and_route')


def execute_approved_from_review(deps: AgentDeps, action: ProposedAction, *, approval_id: str,
                                 review_request_id: str, now: datetime
                                 ) -> tuple[ActionStatus, Execution | None, list[ContractError]]:
    """F08 ở PROCESS RIÊNG (executor/run_approved.py): chạy đúng trình tự `_apply_approve` của graph cho MỘT action đã
    duyệt trong F06 bền — approval durable khớp revision/hash → (recovery nếu đã có Execution) → hết hạn/consumed →
    F07 revalidate → claim (action_id, revision) → F08 → save_execution → consume_approval. Không nhân bản logic;
    claim SQLite chặn WRITE trùng giữa các process. deps cần review (ExecutionStorePort), approval_validator, executor."""
    from types import SimpleNamespace
    errors: list[ContractError] = []
    executions: list[Execution] = []
    status = _Nodes(deps)._apply_approve(
        action, SimpleNamespace(approval_id=approval_id), SimpleNamespace(review_request_id=review_request_id),
        now=now, errors=errors, executions=executions)
    return status, (executions[0] if executions else None), errors


def build_graph(deps: AgentDeps, *, checkpointer: Any | None = None):
    n = _Nodes(deps)
    g = StateGraph(AgentGraphState)
    g.add_node('load_minimal_context', n.load_minimal_context)
    g.add_node('reason_and_route', n.reason_and_route)
    g.add_node('execute_read_tool', n.execute_read_tool)
    g.add_node('observe', n.observe)
    g.add_node('run_f05', n.run_f05)
    g.add_node('run_f02', n.run_f02)
    g.add_node('register_meeting_source', n.register_meeting_source)
    g.add_node('ask_clarify', n.ask_clarify)
    g.add_node('wait_user', n.wait_user)
    g.add_node('start_continuation', n.start_continuation)
    g.add_node('answer_read_only', n.answer_read_only)
    g.add_node('build_proposal', n.build_proposal)
    g.add_node('request_review', n.request_review)
    g.add_node('wait_review', n.wait_review)
    g.add_node('apply_review', n.apply_review)
    g.add_node('finish', n.finish)

    g.add_node('seed_proposal', n.seed_proposal)
    g.add_conditional_edges(START, n.entry, {'seed_proposal': 'seed_proposal',
                                             'load_minimal_context': 'load_minimal_context'})
    g.add_conditional_edges('seed_proposal', n.after_build, {'request_review': 'request_review', 'finish': 'finish',
                                                             'reason_and_route': 'finish'})
    g.add_edge('load_minimal_context', 'reason_and_route')
    g.add_conditional_edges('reason_and_route', n.after_reason, {b: b for b in ROUTER_BRANCHES})
    g.add_conditional_edges('execute_read_tool', n.after_execute,
                            {'observe': 'observe', 'reason_and_route': 'reason_and_route', 'finish': 'finish'})
    g.add_conditional_edges('observe', n.after_loop_node, {'reason_and_route': 'reason_and_route', 'finish': 'finish'})
    g.add_conditional_edges('run_f05', n.after_loop_node, {'reason_and_route': 'reason_and_route', 'finish': 'finish'})
    g.add_conditional_edges('run_f02', n.after_loop_node, {'reason_and_route': 'reason_and_route', 'finish': 'finish'})
    g.add_conditional_edges('register_meeting_source', n.after_loop_node,
                            {'reason_and_route': 'reason_and_route', 'finish': 'finish'})
    g.add_conditional_edges('ask_clarify', n.after_ask, {'wait_user': 'wait_user', 'finish': 'finish'})
    g.add_edge('wait_user', 'start_continuation')
    g.add_edge('start_continuation', 'reason_and_route')
    g.add_edge('answer_read_only', 'finish')
    g.add_conditional_edges('build_proposal', n.after_build,
                            {'request_review': 'request_review', 'reason_and_route': 'reason_and_route', 'finish': 'finish'})
    g.add_conditional_edges('request_review', n.after_request_review, {'wait_review': 'wait_review', 'finish': 'finish'})
    g.add_edge('wait_review', 'apply_review')
    g.add_conditional_edges('apply_review', n.after_apply_review,
                            {'request_review': 'request_review', 'finish': 'finish'})
    g.add_edge('finish', END)
    return g.compile(checkpointer=checkpointer)
