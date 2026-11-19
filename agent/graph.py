"""LangGraph của WI-09 (SPEC v7.2 §3).

START → load_minimal_context → reason_and_route
reason_and_route ─┬ CALL_READ_TOOL     → execute_read_tool → observe → reason_and_route
                  ├ RUN_F05_EXTRACTION → run_f05 → reason_and_route
                  ├ ASK_CLARIFY        → ask_clarify → wait_user[interrupt] → start_continuation → reason_and_route
                  ├ ANSWER_READ_ONLY   → answer_read_only → finish
                  ├ BUILD_PROPOSAL     → build_proposal → finish (fail closed: F07/F06 chưa nối → BLOCKED)
                  └ STOP / giới hạn    → finish
Không có cạnh cố định nào giữa F05, các read tool và F03: chỉ reason_and_route có cạnh điều kiện tỏa ra
các nhánh, và nhánh nào chạy do LLM chọn (guard chỉ phủ quyết).

WAIT_USER (SPEC §3, §6.1; docs/04 "state/checkpointer", "interrupt/resume"): interrupt cần checkpointer
(AgentRunner luôn cấp; SQLite qua agent.checkpoint.open_sqlite_checkpointer).
Ngoài phạm vi WI-09: F07 ProposalValidatorPort, F06 ReviewHandoffPort / PENDING_REVIEW.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from agent import trace
from agent.f05 import F05_PROMPT_VERSION, F05Extraction, build_f05_result, extract_chat_request, to_work_item_draft
from agent.ids import new_id
from agent.ports import (
    WAIT_USER_INTERRUPT_SCHEMA,
    Clock,
    LLMCall,
    LLMInvalidOutputError,
    LLMPort,
    LLMUnavailableError,
    PlaneReadPort,
    RecommenderPort,
    UserReply,
)
from agent.routing import (
    ROUTER_PROMPT_VERSION,
    RouterContext,
    RouterDecision,
    check_decision,
    current_draft_fp,
    effective_project_id,
    fresh_recommendation,
    latest_f03_call,
    read_complete_for,
    resolve_member,
    unresolved_reads,
)
from agent.state import (
    AgentGraphState,
    AgentLimits,
    F03Outcome,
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
    chain_key,
    extract_records,
    next_cursor_of,
    tool_catalog,
)
from shared.errors import default_retryable
from shared.hashing import compute_payload_hash
from shared.models import (
    BUSINESS_TIMEZONE,
    ActionStatus,
    AssignmentResolution,
    Clarification,
    ContractError,
    CreateWorkItemPayload,
    DuplicateCandidate,
    ErrorCode,
    Intent,
    MessageRef,
    Operation,
    ProposedAction,
    Recommendation,
    RecommendAssigneesInput,
    SourceFeature,
    StopReason,
    ToolBudget,
    WaitState,
)

PROMPT_VERSION = f'{ROUTER_PROMPT_VERSION}+{F05_PROMPT_VERSION}'
F07_NOT_WIRED_MESSAGE = 'F07 Validator/F06 Review chưa được nối: proposal giữ ở DRAFT, không chuyển sang review (fail closed)'
_GUARD_FEEDBACK_KEEP = 8


@dataclass
class AgentDeps:
    plane: PlaneReadPort
    llm: LLMPort
    clock: Clock
    recommender: RecommenderPort | None = None
    limits: AgentLimits = field(default_factory=AgentLimits)
    prompt_version: str = PROMPT_VERSION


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
        if error is not None and state is not None:
            upd['errors'] = [*state.errors, error]

    def _feedback(self, state: AgentGraphState, reason: str) -> list[str]:
        return [*state.guard_feedback, reason][-_GUARD_FEEDBACK_KEEP:]

    def _usage_event(self, state: AgentGraphState, call: LLMCall, purpose: str):
        u = call.usage
        return trace.llm_usage(state, self._now(), purpose=purpose, model=u.model if u else None,
                               input_tokens=u.input_tokens if u else None, output_tokens=u.output_tokens if u else None,
                               latency_ms=u.latency_ms if u else None)

    def _model_mismatch(self, call: LLMCall) -> bool:
        return bool(call.usage and call.usage.model and call.usage.model != self.d.llm.model_version)

    def _llm_unavailable(self, state: AgentGraphState, upd: dict[str, Any], detail: str) -> None:
        self._stop(upd, StopReason.LLM_UNAVAILABLE, error=ContractError(
            code=ErrorCode.LLM_UNAVAILABLE, safe_message=detail, retryable=False), state=state)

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
        return RouterContext(
            user_request=state.user_request,
            user_replies=[t.text for t in state.user_turns],
            intent=state.intent.value if state.intent else None,
            project_id=state.project_id,
            f05_extraction=state.f05_extraction.model_dump(mode='json') if state.f05_extraction else None,
            observations=[{'call_id': o.call_id, 'tool': o.tool_contract, 'status': o.status, 'complete': o.complete,
                           'error_code': o.safe_error_code.value if o.safe_error_code else None, 'data': o.summary}
                          for o in state.observations],
            guard_feedback=list(state.guard_feedback),
            budget={'tool_calls_used': b.used_tool_calls, 'max_tool_calls': b.max_tool_calls,
                    'agent_ms_used': agent_time_ms(state, timer), 'max_agent_ms': b.max_run_seconds * 1000,
                    'reasoning_steps_used': state.reasoning_steps, 'max_reasoning_steps': self.lim.max_reasoning_steps},
            tools=tool_catalog(),
            recommendation_id=state.recommendation.recommendation_id if state.recommendation else None,
            f03_available=state.f03_available,
            unresolved_reads=unresolved_reads(state),
        )

    def _remaining_s(self, state: AgentGraphState, timer: NodeTimer) -> float:
        """Thời gian Agent còn lại (giây) — dùng làm timeout cho lời gọi LLM (§3.2)."""
        return max(0.0, (state.tool_budget.max_run_seconds * 1000 - agent_time_ms(state, timer)) / 1000)

    def _finish_time(self, state: AgentGraphState, upd: dict[str, Any], timer: NodeTimer) -> dict[str, Any]:
        upd['active_elapsed_ms'] = state.active_elapsed_ms + timer.elapsed_ms()
        return apply_update(state, upd)

    # ------------------------------------------------------------------ nodes

    def load_minimal_context(self, state: AgentGraphState) -> dict[str, Any]:
        """Không gọi tool, không đoán project (§3.1). Chỉ mở run và ghi agent.run.started."""
        ev = trace.run_started(state, self._now(), model_version=self.d.llm.model_version, prompt_version=self.d.prompt_version)
        return apply_update(state, {'trace_outbox': [*state.trace_outbox, ev],
                                    'f03_available': self.d.recommender is not None})

    def reason_and_route(self, state: AgentGraphState) -> dict[str, Any]:
        timer = NodeTimer(self.d.clock)
        upd: dict[str, Any] = {'pending_decision': None}
        events = list(state.trace_outbox)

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
                self._llm_unavailable(state, upd, f'router LLM không khả dụng: {type(exc).__name__}')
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

        reason = check_decision(decision, state)
        events.append(trace.decision_step(state, self._now(), decision, step_index=step_index, accepted=reason is None,
                                          guard_reason=reason, duration_ms=timer.elapsed_ms()))
        if reason is not None:
            upd['guard_feedback'] = self._feedback(state, reason)
            self._bump_non_progress(state, upd)
        else:
            upd['non_progress_streak'] = 0
            upd['pending_decision'] = decision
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

    def execute_read_tool(self, state: AgentGraphState) -> dict[str, Any]:
        timer = NodeTimer(self.d.clock)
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
            ex = state.f05_extraction
            assert ex is not None
            action_id = state.planned_action_id or new_id()
            planned['action_id'] = action_id
            explicit = None
            if ex.assignee_text:
                res = resolve_member(state, args.project_id, ex.assignee_text)
                explicit = res.member_id if res.status == 'RESOLVED' else None
            return RecommendAssigneesInput(action_id=action_id, project_id=args.project_id,
                                           work_item_draft=to_work_item_draft(ex), explicit_assignee=explicit,
                                           request_id=new_id())

        outcome = self.dispatcher.dispatch(
            DispatchRequest(tool_name=d.tool_name or '', raw_args=d.tool_args(), session_user_id=state.session_user_id,
                            call_id=new_id(), remaining_agent_ms=remaining,
                            tool_calls_exhausted=state.tool_budget.tool_calls_exhausted()),
            build_f03_input=build_f03_input,
        )
        timer.exclude(outcome.excluded_time_s)  # thời gian chạy bên trong F03 không tính (§3.2)

        if not outcome.counted:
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
        upd.update({
            'tool_budget': budget,
            'physical_attempts': state.physical_attempts + len(outcome.attempts),
            'pending_observation': self._normalize(result, outcome.args, records, draft_fp),
            'trace_outbox': events,
        })
        if planned.get('action_id'):
            upd['planned_action_id'] = planned['action_id']
        if result.status == 'SUCCESS' and isinstance(result.data, Recommendation):
            upd['recommendation_draft_fp'] = draft_fp  # gợi ý này tính cho đúng draft (fingerprint 'f03') lúc gọi
        if time_exhausted(state, timer):
            # Hết hạn sau lời gọi tool (thành công HAY lỗi) → dừng ngay, không thêm lượt LLM (§3.2).
            self._stop(upd, StopReason.LIMIT_REACHED, 'agent_time')
        return self._finish_time(state, upd, timer)

    def _normalize(self, result, args: dict[str, Any], records, draft_fp: str | None = None) -> PendingObservation:
        """ToolResult (port) → các model không-generic lưu được qua checkpoint (D02: observation = ToolObservation)."""
        obs, visible_complete = build_observation(result, max_chars=self.lim.observation_summary_max_chars)
        call_record = ToolCallRecord(
            call_id=result.call_id, tool_contract=result.tool_name, args_key=args_key(result.tool_name, args),
            status=result.status, complete=result.read_complete, visible_complete=visible_complete,
            chain_key=chain_key(result.tool_name, args, draft_fp), page_cursor=args.get('page_cursor'), draft_fp=draft_fp,
            next_cursor=next_cursor_of(result))
        observed = [ObservedRecord(kind=r.kind, source_id=r.source_id, project_id=r.project_id, name=r.name,
                                   call_id=result.call_id, tool_contract=result.tool_name, observed_at=result.observed_at,
                                   attrs=r.attrs) for r in records]
        rec = result.data if isinstance(result.data, Recommendation) else None
        return PendingObservation(observation=obs, records=observed, call_record=call_record, recommendation=rec)

    def observe(self, state: AgentGraphState) -> dict[str, Any]:
        """Đưa observation vào ngữ cảnh của vòng reasoning kế tiếp."""
        timer = NodeTimer(self.d.clock)
        pending = state.pending_observation
        assert pending is not None
        observed = dict(state.observed_records)
        for r in pending.records:
            observed[record_key(r.kind, r.source_id)] = r
        upd: dict[str, Any] = {
            'observations': [*state.observations, pending.observation],
            'observed_records': observed,
            'tool_calls': [*state.tool_calls, pending.call_record],
            'pending_observation': None,
        }
        if pending.recommendation is not None:
            upd['recommendation'] = pending.recommendation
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
                                                    timeout_s=self._remaining_s(state, timer),
                                                    reference_date=self._now().astimezone(BUSINESS_TIMEZONE).date())
        except (LLMUnavailableError, LLMInvalidOutputError) as exc:
            if time_exhausted(state, timer):
                self._stop(upd, StopReason.LIMIT_REACHED, 'agent_time')
            elif isinstance(exc, LLMUnavailableError):
                self._llm_unavailable(state, upd, f'F05 LLM không khả dụng: {type(exc).__name__}')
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
        events.append(trace.step(state, self._now(), step_index=state.reasoning_steps, selected='f05_extract',
                                 decision_kind='RUN_F05_EXTRACTION', decision_summary=_f05_summary(extraction),
                                 accepted=True, guard_reason=None, duration_ms=timer.elapsed_ms()))
        upd.update({'f05_extraction': extraction, 'f05_turns_seen': len(state.user_turns), 'invalid_llm_outputs': 0,
                    'trace_outbox': events})
        if state.intent is None:
            upd['intent'] = Intent.CHAT_TO_WORK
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
        clar = Clarification(question=d.clarification_question, missing_fields=missing,
                             context_action_ids=[a.action_id for a in state.draft_actions], created_at=self._now())
        upd = {'clarification': clar, 'wait_state': WaitState.WAIT_USER, 'pending_decision': None, 'pending_stop': None,
               'pending_clarification_id': new_id(), 'clarification_rounds': state.clarification_rounds + 1,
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
        turn = UserTurn(reply_id=reply.reply_id, clarification_id=reply.clarification_id, text=reply.text,
                        received_at=reply.received_at)
        upd = {
            'user_turns': [*state.user_turns, turn],
            'processed_reply_ids': [*state.processed_reply_ids, reply.reply_id],
            'messages': [*state.messages, MessageRef(message_id=new_id(), role='USER', content_ref=f'user_turn:{reply.reply_id}',
                                                     created_at=reply.received_at)],
            'clarification': None,
            'pending_clarification_id': None,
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
            'non_progress_streak': 0,
            'invalid_llm_outputs': 0,
            'physical_attempts': 0,
            'pending_stop': None,
            'limit_kind': None,
            'stop_reason': None,
            'guard_feedback': [],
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
        if pending:
            # B2: có lần đọc chưa xác minh được → KHÔNG hiển thị văn bản của LLM (có thể chứa kết luận "không có" mà
            # regex/cờ không bắt được). Câu trả lời cuối do backend dựng từ trạng thái READ.
            answer, basis = unverified_read_answer(pending), 'BACKEND_UNVERIFIED_READ'
        else:
            read_any = any(c.tool_contract != 'recommend_assignees' for c in state.tool_calls)
            answer, basis = d.answer_text, ('LLM_VERIFIED_READ' if read_any else 'LLM_NO_READ')
        upd: dict[str, Any] = {'answer_text': answer, 'answer_basis': basis, 'answer_limitations': pending,
                               'pending_decision': None, 'pending_stop': StopReason.ANSWER_READ_ONLY}
        if state.intent is None:
            upd['intent'] = Intent.READ_ONLY
        return self._finish_time(state, upd, timer)

    def build_proposal(self, state: AgentGraphState) -> dict[str, Any]:
        """Dựng ProposedAction (DRAFT) theo shared contract rồi fail closed vì F07/F06 chưa nối.

        Không đặt VALIDATED/PENDING_REVIEW; không tạo ValidationResult; không tăng validator_reject_count.
        """
        timer = NodeTimer(self.d.clock)
        d = state.pending_decision
        assert d is not None and d.kind == 'BUILD_PROPOSAL' and d.proposal is not None
        spec = d.proposal
        ex: F05Extraction = state.f05_extraction  # guard đã bảo đảm tồn tại
        project_id = effective_project_id(d, state)
        assert project_id is not None
        action_id = state.planned_action_id or new_id()
        now = self._now()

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
        uses_rec = spec.assignment_resolution in (AssignmentResolution.RECOMMENDED, AssignmentResolution.EXPLICIT_COMPARED)
        rec = fresh_recommendation(state, project_id)
        action = ProposedAction(
            action_id=action_id, project_id=project_id, source_feature=SourceFeature.F05,
            operation=Operation.CREATE_WORK_ITEM, payload=payload, evidence_refs=[], read_complete=read_complete,
            duplicate_candidates=duplicates, assignment_resolution=spec.assignment_resolution,
            recommendation_id=rec.recommendation_id if (uses_rec and rec) else None,
            based_on_snapshot_at=latest_observation_time(state), revision=1,
            payload_hash=compute_payload_hash(action_id=action_id, project_id=project_id,
                                              operation=Operation.CREATE_WORK_ITEM, revision=1, payload=payload),
            status=ActionStatus.DRAFT, created_at=now,
        )
        f05_result = build_f05_result(project_id=project_id, request_text=state.user_request, extraction=ex,
                                      duplicate_candidates=duplicates, read_complete=read_complete,
                                      proposed_action_id=action_id)
        upd: dict[str, Any] = {
            'draft_actions': [*state.draft_actions, action],
            'f05_result': f05_result,
            'planned_action_id': action_id,
            'project_id': project_id,
            'f03_outcome': _f03_outcome(state, project_id, spec),
        }
        self._stop(upd, StopReason.BLOCKED, error=ContractError(
            code=ErrorCode.UPSTREAM_ERROR, safe_message=F07_NOT_WIRED_MESSAGE, retryable=False,
            details={'action_id': action_id, 'reason': 'validator_not_wired'}), state=state)
        return self._finish_time(state, upd, timer)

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
            'ASK_CLARIFY': 'ask_clarify',
            'ANSWER_READ_ONLY': 'answer_read_only',
            'BUILD_PROPOSAL': 'build_proposal',
            'STOP_READ_FAILED': 'finish',
        }[d.kind]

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
}


def unverified_read_answer(pending: list[dict[str, str]]) -> str:
    """Câu trả lời an toàn CỐ ĐỊNH, dựng hoàn toàn từ trạng thái READ (B2) — không kết luận tồn tại/vắng mặt."""
    lines = [f'- {p["tool"]}: {_UNVERIFIED_REASON_TEXT.get(p["reason"], "chưa đọc được đầy đủ")} ({p["reason"]})'
             for p in pending]
    return ('Chưa thể trả lời chắc chắn vì dữ liệu cần thiết chưa được đọc đầy đủ:\n' + '\n'.join(lines) +
            '\nHệ thống chưa kết luận Work Item có tồn tại hay không. '
            'Vui lòng kiểm tra quyền truy cập hoặc thử lại sau.')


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
    failed = [o for o in state.observations if o.status in ('ERROR', 'INCOMPLETE')]
    last = failed[-1]
    code = last.safe_error_code or ErrorCode.PAGINATION_INCOMPLETE
    return ContractError(
        code=code,
        safe_message=f'Đọc {last.tool_contract} thất bại ({code.value}); Agent dừng READ_FAILED',
        retryable=default_retryable(code, is_write=False),
        details={'failed_reads': [{'call_id': o.call_id, 'tool_contract': o.tool_contract, 'status': o.status,
                                   'error_code': (o.safe_error_code or ErrorCode.PAGINATION_INCOMPLETE).value} for o in failed]},
    )


def _f05_summary(ex: F05Extraction) -> str:
    present = [k for k in ('title', 'priority', 'due_date', 'project_text', 'assignee_text', 'cycle_text') if getattr(ex, k)]
    return f'F05 trích xuất: có {present}; thiếu {ex.missing_fields}; bỏ {ex.dropped_fields}'


ROUTER_BRANCHES = ('execute_read_tool', 'run_f05', 'ask_clarify', 'answer_read_only', 'build_proposal', 'finish', 'reason_and_route')


def build_graph(deps: AgentDeps, *, checkpointer: Any | None = None):
    n = _Nodes(deps)
    g = StateGraph(AgentGraphState)
    g.add_node('load_minimal_context', n.load_minimal_context)
    g.add_node('reason_and_route', n.reason_and_route)
    g.add_node('execute_read_tool', n.execute_read_tool)
    g.add_node('observe', n.observe)
    g.add_node('run_f05', n.run_f05)
    g.add_node('ask_clarify', n.ask_clarify)
    g.add_node('wait_user', n.wait_user)
    g.add_node('start_continuation', n.start_continuation)
    g.add_node('answer_read_only', n.answer_read_only)
    g.add_node('build_proposal', n.build_proposal)
    g.add_node('finish', n.finish)

    g.add_edge(START, 'load_minimal_context')
    g.add_edge('load_minimal_context', 'reason_and_route')
    g.add_conditional_edges('reason_and_route', n.after_reason, {b: b for b in ROUTER_BRANCHES})
    g.add_conditional_edges('execute_read_tool', n.after_execute,
                            {'observe': 'observe', 'reason_and_route': 'reason_and_route', 'finish': 'finish'})
    g.add_conditional_edges('observe', n.after_loop_node, {'reason_and_route': 'reason_and_route', 'finish': 'finish'})
    g.add_conditional_edges('run_f05', n.after_loop_node, {'reason_and_route': 'reason_and_route', 'finish': 'finish'})
    g.add_conditional_edges('ask_clarify', n.after_ask, {'wait_user': 'wait_user', 'finish': 'finish'})
    g.add_edge('wait_user', 'start_continuation')
    g.add_edge('start_continuation', 'reason_and_route')
    g.add_edge('answer_read_only', 'finish')
    g.add_edge('build_proposal', 'finish')
    g.add_edge('finish', END)
    return g.compile(checkpointer=checkpointer)
