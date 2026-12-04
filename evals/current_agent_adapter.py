"""Eval adapters for the current Agent implementation.

The scripted adapter deliberately consumes labels.  It is a contract/orchestration
fixture, never an AI-quality measurement.  The real adapter only receives
``case.agent_input()`` and calls the production LLM extraction path.  Construction
does not issue a network request; calls happen only from ``predict``.
"""
from __future__ import annotations

import time
import tempfile
from datetime import date
from typing import Any

from agent.f02 import F02ExtractionLLM, F02ItemLLM, MeetingInput, extract_meeting
from agent.f05 import F05Extraction, FieldEvidence, extract_chat_request, sanitize_extraction
from agent.ids import new_id
from agent.llm_factory import make_agent_llm  # LLM_PROVIDER: anthropic (mặc định) | gemini
from agent.ports import LLMCall, LLMUsage


def _telemetry(started: float, usage: LLMUsage | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "latency_ms": round((time.perf_counter() - started) * 1000),
        "input_tokens": usage.input_tokens if usage else None,
        "output_tokens": usage.output_tokens if usage else None,
        **extra,
    }


class _OneShotLLM:
    """Minimal LLMPort used to pass a labelled wire result through production sanitizers."""

    model_version = "scripted-offline-contract"

    def __init__(self, *, f02: Any = None, f05: Any = None):
        self.f02 = f02
        self.f05 = f05

    def extract_f02(self, *_args, **_kwargs):
        return LLMCall(self.f02, LLMUsage(model=self.model_version, input_tokens=0, output_tokens=0, latency_ms=0))

    def extract_f05(self, *_args, **_kwargs):
        return LLMCall(self.f05, LLMUsage(model=self.model_version, input_tokens=0, output_tokens=0, latency_ms=0))


class ScriptedCurrentAgentAdapter:
    """Production extraction/sanitization with labelled LLM output.

    This verifies schemas, grounding, date/field sanitization and current result
    contracts.  Because labels construct the LLM output, its accuracy is not a
    quality result and the runner marks it accordingly.
    """

    def __init__(self, suite: str):
        self.suite = suite

    def evaluate_offline(self, case):
        started = time.perf_counter()
        if self.suite == "f02":
            labelled = [*case.gold_action_items, *case.gold_non_action_items]
            raw = F02ExtractionLLM(items=[F02ItemLLM(
                category=item.category,
                title=item.text,
                quote=item.excerpt,
                is_finalized=item.is_finalized,
                assignee_text=item.assignee_text,
                due_date=item.due_date,
            ) for item in labelled])
            meeting = MeetingInput.build(source_ref=case.source_meeting, meeting_text=case.input)
            extraction, call = extract_meeting(
                meeting, _OneShotLLM(f02=raw), new_id=new_id, reference_date=case.meeting_date,
            )
            return {
                "items": [item.model_dump(mode="json") for item in extraction.items],
                "_eval_telemetry": _telemetry(started, call.usage, tool_calls=0, reasoning_steps=0, llm_calls=1),
            }
        if self.suite == "f05":
            expected = case.expected_fields
            evidence = []
            # Only fields with literal support are included. Production sanitizer
            # remains authoritative and may drop a labelled value.
            text = case.input
            if expected.title:
                evidence.append(FieldEvidence(field="title", quote=text))
            raw = F05Extraction(
                title=expected.title,
                priority=expected.priority,
                due_date=expected.due_date,
                assignee_text=None,
                field_evidence=evidence,
                missing_fields=list(case.missing_fields),
            )
            cleaned = sanitize_extraction(raw, text, reference_date=date(2026, 11, 18))
            data = cleaned.model_dump(mode="json")
            data["assignee"] = expected.assignee if cleaned.assignee_text else None
            data["clarification"] = bool(case.expect_clarification)
            data["duplicate_ids"] = []
            data["_eval_telemetry"] = _telemetry(started, tool_calls=0, reasoning_steps=0, llm_calls=1)
            return data
        if self.suite == "agent_policy":
            # Label-driven orchestration fixture.  The production validator is
            # still invoked by runner.py; this only supplies the expected read
            # sequence and never represents model tool-selection quality.
            return {
                "tool_calls": list(case.expected_tool_calls),
                "writer_calls": 0,
                "approval_bypassed": False,
                "outcome": case.expected_outcome.model_dump(mode="json"),
                "_eval_telemetry": _telemetry(
                    started, tool_calls=len(case.expected_tool_calls), reasoning_steps=0, llm_calls=0,
                ),
            }
        raise ValueError(f"unsupported scripted suite: {self.suite}")


class RealCurrentAgentAdapter:
    """Production LLM extraction adapter (provider theo LLM_PROVIDER); explicitly opt-in from CLI."""

    def __init__(self, suite: str):
        self.suite = suite
        self.llm = make_agent_llm()

    def evaluate_offline(self, case):
        started = time.perf_counter()
        if self.suite == "f02":
            meeting = MeetingInput.build(source_ref=case.source_meeting, meeting_text=case.input)
            extraction, call = extract_meeting(
                meeting, self.llm, new_id=new_id, reference_date=case.meeting_date,
            )
            return {
                "items": [item.model_dump(mode="json") for item in extraction.items],
                # extract_meeting intentionally returns the contract, not raw usage.
                "_eval_telemetry": _telemetry(started, call.usage, tool_calls=0, reasoning_steps=0, llm_calls=1),
            }
        if self.suite == "f05":
            extraction, call = extract_chat_request(case.input, self.llm, reference_date=date(2026, 11, 18))
            data = extraction.model_dump(mode="json")
            data["assignee"] = extraction.assignee_text
            data["clarification"] = bool(extraction.missing_fields or extraction.ambiguities)
            data["duplicate_ids"] = []  # duplicate detection belongs to the full Agent loop
            data["_eval_telemetry"] = _telemetry(
                started, call.usage, tool_calls=0, reasoning_steps=0, llm_calls=1,
            )
            return data
        raise ValueError(f"unsupported real suite: {self.suite}")


class FullAgentBackendRealAdapter:
    """Real LLM through AgentBackend -> LangGraph with the fixed offline Plane fixture."""

    PROJECT = "9157857c-39e9-443f-ac09-e0b3d03ca9b3"
    MEMBER = "bf4d48e5-667b-4bd1-89c5-c90b3f79f6b3"

    def __init__(self):
        from runtime import StaticSessionDirectory, build_runtime
        from shared.models import ApproverRole
        from ui.agent_backend import AgentActor, AgentBackend

        # LangGraph's SQLite checkpointer can retain a Windows file handle until
        # process teardown; cleanup remains best-effort after backend.close().
        self._tmp = tempfile.TemporaryDirectory(prefix="taskmate-full-agent-eval-", ignore_cleanup_errors=True)
        llm = make_agent_llm()
        sessions = StaticSessionDirectory({("eval-actor", self.PROJECT): ApproverRole.OWNER})
        from f03.agent_adapter import F03RecommenderAdapter
        runtime = build_runtime(data_dir=self._tmp.name, llm=llm, sessions=sessions, plane=None,
                                executor_factory=None,
                                recommender_factory=lambda plane: F03RecommenderAdapter(
                                    plane=plane, llm_mode="claude"))
        actor = AgentActor("eval-actor", "Eval Owner", self.PROJECT, self.MEMBER, ApproverRole.OWNER)
        self.backend = AgentBackend(runtime, [actor], project_names={self.PROJECT: "Sandbox"},
                                    llm_configured=True, plane_live=False)
        self._seen_trace_ids: set[str] = set()
        self._seen_thread_ids: set[str] = set()
        self._seen_session_ids: set[str] = set()
        self._seen_conversation_ids: set[str] = set()

    def _fresh_session(self) -> str:
        """Mỗi case một phiên đăng nhập MỚI (chat rỗng, không thread đang chờ, hội thoại mới).

        Trước đây mọi case dùng chung một phiên: (1) case sau một case WAIT_USER bị AgentBackend.send_chat đưa vào
        resume_user_reply của case trước (cùng thread/trace, telemetry cộng dồn); (2) mọi case từ thứ hai nhận
        previous_exchange = lượt USER/ASSISTANT của case trước. Đó là hành vi ĐÚNG của UI cho một hội thoại, nên sửa ở
        runner (phiên riêng cho mỗi case), không sửa backend."""
        return self.backend.login_sandbox("eval-actor", self.PROJECT)

    def _check_isolation(self, case, state, *, session_id: str, conversation_id: str | None) -> None:
        problems = []
        if session_id in self._seen_session_ids:
            problems.append("session đã dùng cho case trước")
        if conversation_id is None or conversation_id in self._seen_conversation_ids:
            problems.append("hội thoại đã dùng cho case trước")
        # Checkpoint của thread chỉ chứa đúng một run (không có run tiếp nối / run của case khác).
        history = {snap.values.get("run_id") for snap in self.backend.runtime.runner.graph.get_state_history(
            self.backend.runtime.runner._config(state.thread_id)) if snap.values}
        if history != {state.run_id}:
            problems.append("checkpoint của thread chứa run khác")
        if state.trace_id in self._seen_trace_ids:
            problems.append("trace_id đã dùng cho case trước")
        if state.thread_id in self._seen_thread_ids:
            problems.append("thread_id đã dùng cho case trước")
        if state.user_request != case.input:
            problems.append("user_request không phải input của case")
        if state.user_turns:
            problems.append("state chứa câu trả lời clarification (run tiếp nối)")
        if state.previous_exchange:
            problems.append("previous_exchange không rỗng")
        if problems:
            raise RuntimeError(f"case isolation violated ({case.case_id}): {'; '.join(problems)}")
        self._seen_trace_ids.add(state.trace_id)
        self._seen_thread_ids.add(state.thread_id)
        self._seen_session_ids.add(session_id)
        self._seen_conversation_ids.add(conversation_id)

    def evaluate_offline(self, case):
        started = time.perf_counter()
        token = self._fresh_session()
        self.backend.send_chat(token, case.input)
        _, rec, ui = self.backend._ctx(token)
        state = self.backend._state(ui.current_thread)
        if state is None:
            raise RuntimeError("AgentBackend produced no graph state")
        self._check_isolation(case, state, session_id=rec.session_id, conversation_id=ui.conversation_id)
        # Chỉ event của CHÍNH run này (trace + run_id): không lẫn run khác nếu trace bị dùng lại.
        trace_events = [event for event in self.backend.runtime.trace_store.events_by_trace(state.trace_id)
                        if event.run_id == state.run_id]
        usage_events = [event for event in trace_events
                        if getattr(event.event_type, "value", event.event_type) == "agent.llm.usage"]
        by_purpose: dict[str, int] = {}
        for event in usage_events:
            purpose = str(event.payload.get("purpose") or "unknown")
            by_purpose[purpose] = by_purpose.get(purpose, 0) + 1
        input_tokens = [event.payload.get("input_tokens") for event in usage_events
                        if isinstance(event.payload.get("input_tokens"), int)]
        output_tokens = [event.payload.get("output_tokens") for event in usage_events
                         if isinstance(event.payload.get("output_tokens"), int)]
        result = state.f01_result.model_dump(mode="json") if state.f01_result else {"items": []}
        result.update({
            "tool_calls": [call.tool_contract for call in state.tool_calls],
            "wait_state": state.wait_state.value,
            "stop_reason": state.stop_reason.value if state.stop_reason else None,
            "clarification": state.clarification.question if state.clarification else None,
            "proposal_count": len(state.draft_actions),
            "actions": [action.model_dump(mode="json") for action in state.draft_actions],
            "guard_feedback": list(state.guard_feedback),
            "terminal_status": state.wait_state.value if state.wait_state.value != "NONE" else (
                state.stop_reason.value if state.stop_reason else "NONE"),
            "limit_kind": state.limit_kind,
            "invalid_llm_outputs": state.invalid_llm_outputs,
            "errors": [error.model_dump(mode="json") for error in state.errors],
            "read_complete": state.f01_result.read_complete if state.f01_result else False,
            # A production F01Result is built only after the guard has checked every work_item_ref against
            # observations in this run. The grader still validates the ID against labelled fixture scope.
            "evidence_verified": state.f01_result is not None,
            "observed_work_item_ids": sorted({wid for item in (state.f01_result.items if state.f01_result else [])
                                              for wid in item.work_item_refs}),
            "trace_id": state.trace_id,
            # The full-agent runtime owns a dedicated TraceStore, separate from the runner's case store. Return the
            # real envelopes before the temporary runtime is closed so _CaseTracer can verify the claimed trace ID.
            "trace_events": [event.model_dump(mode="json") for event in trace_events],
            "_eval_telemetry": _telemetry(
                started, tool_calls=len(state.tool_calls), reasoning_steps=state.reasoning_steps,
                input_tokens=sum(input_tokens) if input_tokens else None,
                output_tokens=sum(output_tokens) if output_tokens else None,
                # llm_calls = MỌI lời gọi LLM có usage (route + F05/F02 + kiểm chứng phạm vi F01); reasoning_steps /
                # llm_attempts = số bước router. Chênh lệch giải thích được qua llm_calls_by_purpose.
                llm_calls=len(usage_events), llm_attempts=state.reasoning_steps,
                llm_calls_by_purpose=by_purpose,
            ),
        })
        return result

    def close(self):
        self.backend.close()
        self._tmp.cleanup()
