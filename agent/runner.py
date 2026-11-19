"""Điểm vào của Agent cho backend/UI: start_turn() và resume_user_reply().

- Mỗi run có run_id/trace_id (UUIDv7) và ToolBudget.for_run(run_id) (D16, ToolBudget docstring).
- Graph chạy với checkpointer (SPEC §6.1). Mặc định InMemorySaver; production truyền
  agent.checkpoint.open_sqlite_checkpointer(path) để khôi phục được sau restart (A15).
- WAIT_USER: graph dừng ở interrupt; resume_user_reply() tiếp tục CÙNG thread_id (quyết định MVP của Leader:
  run_id continuation mới, giữ ngữ cảnh, ngân sách mới, tối đa 3 lần làm rõ mỗi thread).
  Chống resume lặp: khóa theo thread (trong process) + reply_id đã xử lý lưu trong checkpoint.
- Sau mỗi bước graph, event mới trong trace_outbox được đẩy ra TraceSink. Sau restart, runner đẩy lại từ đầu
  outbox; sink bỏ trùng theo event_id (UNIQUE(event_id), EventEnvelope docstring).
- recursion_limit là lưới an toàn cuối; chạm thì runner tự kết thúc run LIMIT_REACHED và ghi lại vào checkpoint.

Quyết định Leader (MVP): một AgentRunner dùng chung trong một process backend; chưa hỗ trợ đa worker
(khóa thread là khóa trong process).
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any, Literal

from langgraph.errors import GraphRecursionError
from langgraph.types import Command

from agent import trace
from agent.checkpoint import memory_checkpointer
from agent.graph import AgentDeps, build_graph
from agent.ids import new_id
from agent.ports import TraceSink, UserReply
from agent.state import AgentGraphState
from shared.models import MessageRef, StopReason, ToolBudget, WaitState

log = logging.getLogger(__name__)


class ThreadBusyError(RuntimeError):
    """Thread đang chờ câu trả lời (WAIT_USER); phải resume, không bắt đầu turn mới đè lên."""


@dataclass(frozen=True)
class ResumeResult:
    status: Literal['RESUMED', 'ALREADY_PROCESSED', 'REJECTED']
    state: AgentGraphState | None
    reason: str | None = None


class AgentRunner:
    def __init__(self, deps: AgentDeps, *, trace_sink: TraceSink | None = None, checkpointer: Any | None = None):
        self.deps = deps
        self.sink = trace_sink
        self.checkpointer = checkpointer if checkpointer is not None else memory_checkpointer()
        self.graph = build_graph(deps, checkpointer=self.checkpointer)
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    # ------------------------------------------------------------------ API

    def start_turn(self, *, thread_id: str, session_user_id: str, user_request: str,
                   project_id: str | None = None) -> AgentGraphState:
        """session_user_id và project_id (nếu có) phải lấy từ phiên phía server, không từ LLM."""
        with self._lock(thread_id):
            snapshot = self.graph.get_state(self._config(thread_id))
            if snapshot.next:
                raise ThreadBusyError(f'thread {thread_id} đang chờ ở {snapshot.next}; dùng resume_user_reply')
            run_id = new_id()
            now = self.deps.clock.now()
            initial = AgentGraphState(
                thread_id=thread_id,
                session_user_id=session_user_id,
                project_id=project_id,
                messages=[MessageRef(message_id=new_id(), role='USER', content_ref='user_request', created_at=now)],
                tool_budget=ToolBudget.for_run(run_id),
                run_id=run_id,
                trace_id=new_id(),
                user_request=user_request,
            )
            return self._drive(thread_id, initial, initial)

    def resume_user_reply(self, *, thread_id: str, session_user_id: str, reply: UserReply) -> ResumeResult:
        """Thứ tự kiểm tra: (1) thread tồn tại, (2) ACTOR — trước mọi dedup/flush/trả state, (3) reply đã nhận?
        (4) đang chờ đúng câu hỏi? Actor sai / thread không tồn tại: không trả state, không đẩy event."""
        with self._lock(thread_id):
            snapshot = self.graph.get_state(self._config(thread_id))
            if not snapshot.values:
                return ResumeResult('REJECTED', None, 'thread không tồn tại')
            state = AgentGraphState.model_validate(snapshot.values)
            if session_user_id != state.session_user_id:
                return ResumeResult('REJECTED', None, 'actor không có quyền với thread')
            if reply.reply_id in state.processed_reply_ids:
                if snapshot.next and 'wait_user' not in snapshot.next:
                    # Reply ĐÃ NHẬN (checkpoint sau wait_user) nhưng continuation CHƯA HOÀN TẤT (process chết giữa
                    # các node) → chạy tiếp từ checkpoint, không ghi reply lần hai, không tạo continuation thứ hai.
                    final = self._drive(thread_id, None, state)
                    return ResumeResult('RESUMED', final, 'recovered_after_restart')
                self._flush(state, 0)  # đẩy lại outbox (sink bỏ trùng theo event_id)
                return ResumeResult('ALREADY_PROCESSED', state)
            if 'wait_user' not in snapshot.next or state.wait_state != WaitState.WAIT_USER:
                return ResumeResult('REJECTED', state, 'thread không ở trạng thái WAIT_USER')
            if reply.clarification_id != state.pending_clarification_id:
                return ResumeResult('REJECTED', state, 'clarification_id không khớp câu hỏi đang chờ')
            final = self._drive(thread_id, Command(resume=reply.model_dump(mode='json')), state)
            return ResumeResult('RESUMED', final)

    def get_state(self, thread_id: str) -> AgentGraphState | None:
        snapshot = self.graph.get_state(self._config(thread_id))
        return AgentGraphState.model_validate(snapshot.values) if snapshot.values else None

    # ------------------------------------------------------------------ nội bộ

    def _config(self, thread_id: str) -> dict[str, Any]:
        return {'recursion_limit': self.deps.limits.recursion_limit(), 'configurable': {'thread_id': thread_id}}

    def _lock(self, thread_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(thread_id, threading.Lock())

    def _drive(self, thread_id: str, graph_input: Any, before: AgentGraphState) -> AgentGraphState:
        config = self._config(thread_id)
        last = before
        emitted = 0
        try:
            # durability='sync': checkpoint của mỗi bước được ghi XONG trước bước sau và trước khi runner đẩy trace
            # → không có event nào cho state chưa được lưu, và crash giữa hai node để lại checkpoint xác định.
            for values in self.graph.stream(graph_input, config=config, stream_mode='values', durability='sync'):
                if not isinstance(values, dict) or '__interrupt__' in values:
                    continue
                last = AgentGraphState.model_validate(values)
                emitted = self._flush(last, emitted)
        except GraphRecursionError:
            last = self._recursion_stop(last)
            self.graph.update_state(config, {k: getattr(last, k) for k in AgentGraphState.model_fields}, as_node='finish')
            emitted = self._flush(last, emitted)
        snapshot = self.graph.get_state(config)
        if snapshot.values:
            last = AgentGraphState.model_validate(snapshot.values)
            self._flush(last, emitted)
        return last

    def _flush(self, state: AgentGraphState, emitted: int) -> int:
        if self.sink is None:
            return len(state.trace_outbox)
        for ev in state.trace_outbox[emitted:]:
            try:
                self.sink.emit(ev)
            except Exception:  # noqa: BLE001 — trace không thay thế audit (§10.1), không đổi kết quả Agent
                log.warning('TraceSink.emit lỗi cho event %s (%s)', ev.event_id, ev.event_type.value, exc_info=True)
        return len(state.trace_outbox)

    def _recursion_stop(self, state: AgentGraphState) -> AgentGraphState:
        waiting = state.wait_state != WaitState.NONE
        stop = None if waiting else StopReason.LIMIT_REACHED
        base = state.model_copy(update={'pending_stop': None, 'pending_decision': None, 'limit_kind': 'recursion_limit'})
        ev = trace.run_finished(base, self.deps.clock.now(), stop_reason=stop, wait_state=state.wait_state,
                                limit_kind='recursion_limit', action_ids=[a.action_id for a in state.draft_actions])
        return AgentGraphState.model_validate({
            **{k: getattr(base, k) for k in AgentGraphState.model_fields},
            'stop_reason': stop,
            'trace_outbox': [*state.trace_outbox, ev],
        })
