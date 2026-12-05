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
from agent.f02 import MeetingInput
from agent.graph import AgentDeps, build_graph
from agent.hitl import PreparedEdit, ReviewerContext, ReviewResumePayload, revise_action
from agent.ids import new_id
from agent.ports import TraceSink, UserReply
from agent.state import AgentGraphState
from shared.models import (
    ContractError,
    ErrorCode,
    MessageRef,
    ReviewDecision,
    ReviewDecisionInput,
    ReviewDecisionResponse,
    StopReason,
    ToolBudget,
    ValidationResult,
    WaitState,
)

log = logging.getLogger(__name__)


class ThreadBusyError(RuntimeError):
    """Thread đang chờ câu trả lời (WAIT_USER); phải resume, không bắt đầu turn mới đè lên."""


@dataclass(frozen=True)
class ResumeResult:
    status: Literal['RESUMED', 'ALREADY_PROCESSED', 'REJECTED']
    state: AgentGraphState | None
    reason: str | None = None


@dataclass(frozen=True)
class ReviewSubmitResult:
    """RESUMED: review đã có kết quả cuối, graph chạy tiếp (đúng 1 lần). WAITING: còn action chưa quyết định.
    NOT_WAITING: graph không còn chờ review (đã xử lý trước đó). REJECTED: bị chặn trước khi tới service."""
    status: Literal['RESUMED', 'WAITING', 'NOT_WAITING', 'REJECTED']
    response: ReviewDecisionResponse | None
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
                   project_id: str | None = None, session_member_id: str | None = None,
                   previous_exchange: list[dict[str, str]] | None = None) -> AgentGraphState:
        """F05/chat. session_user_id, project_id và session_member_id (nếu có) phải lấy từ phiên phía server,
        không từ LLM/client. Có project_id → phạm vi project bị khóa (LLM không đổi được project)."""
        with self._lock(thread_id):
            self._ensure_idle(thread_id)
            return self._start(thread_id, session_user_id=session_user_id, user_request=user_request,
                               project_id=project_id, session_member_id=session_member_id,
                               previous_exchange=previous_exchange)

    def resume_background(self, thread_id: str, request: str, project_id: str) -> tuple[AgentGraphState, int] | None:
        """Continue a paid read-only turn at the router's safe point, retaining its original budgets."""
        with self._lock(thread_id):
            prior = self.get_state(thread_id)
            if (prior is None or not self.deps.limits.read_only or prior.session_user_id != 'system:proactive'
                    or prior.project_id != project_id or prior.user_request != request
                    or prior.limit_kind != 'interactive_priority'):
                return None
            config = self._config(thread_id)
            self.graph.update_state(config, {'limit_kind': None, 'stop_reason': None}, as_node='load_minimal_context')
            return self._drive(thread_id, None, prior), len(prior.trace_outbox)

    def start_meeting(self, *, thread_id: str, session_user_id: str, project_id: str, source_ref: str,
                      meeting_text: str, session_member_id: str | None = None) -> AgentGraphState:
        """F02 Meeting-to-Work (Contracts §4: meeting_text, project_id, source_ref). project_id BẮT BUỘC từ phiên;
        source_hash do server tính (D11). meeting_text chỉ đi vào F02 extraction như dữ liệu không tin cậy."""
        if not project_id:
            raise ValueError('F02 cần project_id từ server session')
        meeting = MeetingInput.build(source_ref=source_ref, meeting_text=meeting_text)
        with self._lock(thread_id):
            self._ensure_idle(thread_id)
            return self._start(thread_id, session_user_id=session_user_id,
                               user_request=f'Chuyển biên bản họp {source_ref} thành đề xuất công việc (F02)',
                               project_id=project_id, session_member_id=session_member_id, meeting=meeting)

    def submit_review(self, *, thread_id: str, reviewer: ReviewerContext,
                      decision: ReviewDecisionInput) -> ReviewSubmitResult:
        """POST /reviews/{id}/decisions phía Agent (Contracts §6, §12; D25). reviewer do backend dựng từ server session.

        Thứ tự: (1) thread tồn tại và có review service, (2) review_request_id thuộc thread này, (3) service kiểm
        scope/quyền/revision/hash/trạng thái/hết hạn + idempotency submission_id, (4) CHỈ khi service báo review đã có
        kết quả cuối VÀ graph đang dừng ở wait_review thì resume (một lần duy nhất; khóa thread chống chạy song song).
        Quyết định trùng / sai không bao giờ làm graph chạy lại."""
        review = self.deps.review
        with self._lock(thread_id):
            snapshot = self.graph.get_state(self._config(thread_id))
            if review is None or not snapshot.values:
                return ReviewSubmitResult('REJECTED', None, None, 'thread hoặc review service không tồn tại')
            state = AgentGraphState.model_validate(snapshot.values)
            if state.review_request_id is None or decision.review_request_id != state.review_request_id:
                return ReviewSubmitResult('REJECTED', None, None, 'review_request_id không thuộc thread')
            if reviewer.project_id != state.project_id:
                # Không gọi service với reviewer khác project; không trả state cho reviewer ngoài phạm vi.
                return ReviewSubmitResult('REJECTED', None, None, 'reviewer khác project (SCOPE_VIOLATION)')
            now = self.deps.clock.now()
            prepared = self._prepare_edits(state, decision, now)
            if prepared is None:
                response = review.submit_decisions(decision, reviewer=reviewer, now=now)
            else:
                # EDIT không phải quyết định cuối: service áp bản sửa ĐÃ QUA F07 ngay trong review đang mở (kiểm lại
                # revision/hash trong transaction) và review vẫn chờ → không resume, không F08.
                response = review.submit_decisions(decision, reviewer=reviewer, now=now, prepared_edits=prepared,
                                                   requester_member_id=state.session_member_id)
            waiting = 'wait_review' in snapshot.next
            outcome = review.get_outcome(state.review_request_id)
            if waiting and outcome is not None:  # review đã có kết quả cuối (lần gửi này hoặc trước đó) → resume đúng 1 lần
                final = self._drive(thread_id, Command(resume=ReviewResumePayload(
                    review_request_id=state.review_request_id, submission_id=decision.submission_id).model_dump()), state)
                return ReviewSubmitResult('RESUMED', response, final)
            return ReviewSubmitResult('WAITING' if waiting else 'NOT_WAITING', response, state)

    def _prepare_edits(self, state: AgentGraphState, decision: ReviewDecisionInput,
                       now) -> dict[str, PreparedEdit] | None:
        """Dựng revision mới cho từng EDIT từ bản HIỆN TẠI trong F06 và chạy F07 validate_proposal trên ĐÚNG bản đó
        (ngoài khóa service). None = không có EDIT. Không có bản chuẩn bị cho một EDIT → service từ chối (fail closed).
        Service kiểm lại trong transaction rằng bản gốc chưa đổi, nên F07 gắn chính xác payload + revision được lưu."""
        edits = [d for d in decision.decisions if d.decision == ReviewDecision.EDIT]
        if not edits:
            return None
        current_of = getattr(self.deps.review, 'current_actions', None)
        current = current_of(decision.review_request_id) if callable(current_of) else {}
        # Một bản đọc Plane MỚI cho mọi EDIT của lần gửi này (như build_proposal): F07 không đọc lại roster/danh sách
        # cho từng action; vẫn là dữ liệu đọc ngay lúc gửi, không dùng lại bản đọc của lần dựng trang.
        for_batch = getattr(self.deps.validator, 'for_batch', None)
        validate = for_batch(state.project_id) if callable(for_batch) else self.deps.validator.validate_proposal
        out: dict[str, PreparedEdit] = {}
        for item in edits:
            cur = current.get(item.action_id)
            if (cur is None or item.edited_payload is None or cur.revision != item.revision
                    or cur.payload_hash != item.reviewed_payload_hash or item.edited_payload.operation != cur.operation):
                continue
            try:
                candidate = revise_action(cur, item.edited_payload)
            except Exception:  # noqa: BLE001 — payload không tạo được revision hợp lệ → service từ chối
                continue
            try:
                vr = validate(
                    candidate, session_user_id=state.session_user_id, session_member_id=state.session_member_id,
                    project_id=state.project_id, now=now)
            except Exception as exc:  # noqa: BLE001 — F07 lỗi → không bao giờ coi là đạt
                out[item.action_id] = PreparedEdit(candidate, None, (ContractError(
                    code=ErrorCode.UPSTREAM_ERROR, retryable=False,
                    safe_message=f'Không kiểm tra được bản sửa ({type(exc).__name__}); bản trước đó được giữ nguyên.'),))
                continue
            if not isinstance(vr, ValidationResult):
                out[item.action_id] = PreparedEdit(candidate, None, (ContractError(
                    code=ErrorCode.UPSTREAM_ERROR, retryable=False,
                    safe_message='Kết quả kiểm tra bản sửa không hợp lệ; bản trước đó được giữ nguyên.'),))
                continue
            out[item.action_id] = PreparedEdit(candidate, vr, tuple(vr.errors))
        return out

    def expire_review(self, *, thread_id: str) -> ReviewSubmitResult:
        """Job phía server (D20): review quá 24h → EXPIRED; graph tiếp tục, action EXPIRED (không write)."""
        review = self.deps.review
        with self._lock(thread_id):
            snapshot = self.graph.get_state(self._config(thread_id))
            if review is None or not snapshot.values:
                return ReviewSubmitResult('REJECTED', None, None, 'thread hoặc review service không tồn tại')
            state = AgentGraphState.model_validate(snapshot.values)
            if 'wait_review' not in snapshot.next or state.review_request_id is None or not hasattr(review, 'expire_if_due'):
                return ReviewSubmitResult('NOT_WAITING', None, state)
            if not review.expire_if_due(state.review_request_id, self.deps.clock.now()):
                return ReviewSubmitResult('WAITING', None, state)
            final = self._drive(thread_id, Command(resume=ReviewResumePayload(
                review_request_id=state.review_request_id, submission_id='system:expiry').model_dump()), state)
            return ReviewSubmitResult('RESUMED', None, final)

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
                if snapshot.next and 'wait_user' not in snapshot.next and 'wait_review' not in snapshot.next:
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

    def _ensure_idle(self, thread_id: str) -> None:
        snapshot = self.graph.get_state(self._config(thread_id))
        if snapshot.next:
            raise ThreadBusyError(f'thread {thread_id} đang chờ ở {snapshot.next}; dùng resume_user_reply/submit_review')

    def start_seeded_proposal(self, *, thread_id: str, session_user_id: str, project_id: str, session_member_id: str,
                              user_request: str, actions: list, source_ref: str | None = None) -> AgentGraphState:
        """Đề xuất từ khuyến nghị Proactive ĐÃ KIỂM CHỨNG: action dựng sẵn (backend đọc lại Plane ngay lúc bấm) đi vào
        CÙNG F07 → F06 → F08 của graph (node seed_proposal). session_user_id/project_id/member lấy từ phiên server."""
        if not actions:
            raise ValueError('cần ít nhất một action')
        if any(a.project_id != project_id for a in actions):
            raise ValueError('action ngoài project của phiên')
        with self._lock(thread_id):
            self._ensure_idle(thread_id)
            run_id = new_id()
            now = self.deps.clock.now()
            initial = AgentGraphState(
                thread_id=thread_id, session_user_id=session_user_id, project_id=project_id,
                project_scope_locked=True, session_member_id=session_member_id,
                messages=[MessageRef(message_id=new_id(), role='USER', content_ref='user_request', created_at=now)],
                tool_budget=ToolBudget.for_run(run_id), run_id=run_id, trace_id=new_id(), user_request=user_request,
                seeded_actions=list(actions), seeded_source_ref=source_ref,
            )
            return self._drive(thread_id, initial, initial)

    def _start(self, thread_id: str, *, session_user_id: str, user_request: str, project_id: str | None,
               session_member_id: str | None, meeting: MeetingInput | None = None,
               previous_exchange: list[dict[str, str]] | None = None) -> AgentGraphState:
        run_id = new_id()
        now = self.deps.clock.now()
        initial = AgentGraphState(
            thread_id=thread_id,
            session_user_id=session_user_id,
            project_id=project_id,
            project_scope_locked=project_id is not None,
            session_member_id=session_member_id,
            meeting_input=meeting,
            previous_exchange=previous_exchange or [],
            messages=[MessageRef(message_id=new_id(), role='USER',
                                 content_ref='meeting_input' if meeting else 'user_request', created_at=now)],
            tool_budget=(
                ToolBudget.for_run(run_id).model_copy(
                    update={'max_run_seconds': 60}
                )
                if self.deps.limits.read_only
                and session_user_id == 'system:proactive'
                else ToolBudget.for_run(run_id)
            ),
            run_id=run_id,
            trace_id=new_id(),
            user_request=user_request,
        )
        return self._drive(thread_id, initial, initial)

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
        for index, ev in enumerate(state.trace_outbox[emitted:], start=emitted):
            try:
                self.sink.emit(ev)
            except Exception:  # noqa: BLE001 — trace không thay thế audit (§10.1), không đổi kết quả Agent
                log.warning('TraceSink.emit lỗi cho event %s (%s)', ev.event_id, ev.event_type.value, exc_info=True)
                return index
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
