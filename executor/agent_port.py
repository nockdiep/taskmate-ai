"""WI-22 — agent.hitl.ExecutorPort hiện thực TRONG process F08 (G07: chỉ executor/ được giữ write adapter/credential).

`F08Executor.execute_approved_action(action, approval, validation, *, actor, now)` khớp ExecutorPort của Agent theo
cấu trúc (structural typing — không import agent/), bọc `executor.service.execute_approved_action`:

1. Dependency contract của F08 (service.py §1): lưu action (APPROVED) + Approval vào ExecutorStore trước khi gọi.
2. Agent đã chạy F07 production ngay trước khi claim và truyền `validation` qua port. Adapter chuyển đúng
   kết quả bất biến đó cho service (service vẫn kiểm tra action/revision/passed/errors), không đọc Plane lần hai.
3. Kết quả không phải EXECUTED (REJECTED / DUPLICATE / INVALIDATED / BLOCKED: chưa ghi gì) → ném F08NotExecuted.
   ExecutorPort chỉ trả được Execution, nên graph Agent coi đó là UNKNOWN_RESULT (fail-safe: claim giữ STARTED,
   không retry, cần đối soát); kết quả thật nằm ở `F08NotExecuted.outcome` và ExecutorStore.

Kênh gọi giữa process backend/Agent và process F08 CHƯA có hợp đồng (NOT WIRED): đối tượng này dùng trong process F08
hoặc trong test harness E2E (tests/), không được import từ module ngoài executor/.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from executor.service import ExecutionOutcome, ReadAdapterSource, execute_approved_action
from executor.store import ExecutorStore
from shared.models import Approval, ContractError, Execution, ProposedAction, ValidationResult

RevalidateFn = Callable[..., ValidationResult]
"""revalidate(action, approval, *, actor, now) -> ValidationResult — F07 production đã bind server session."""


class F08NotExecuted(RuntimeError):
    """F08 không thực thi (REJECTED / DUPLICATE / INVALIDATED / BLOCKED): không có Execution, chưa ghi gì."""

    def __init__(self, outcome: ExecutionOutcome):
        self.outcome = outcome
        self.kind = outcome.kind
        self.errors: tuple[ContractError, ...] = tuple(outcome.errors)
        super().__init__(f'F08 {outcome.kind}: ' + ', '.join(
            e.policy_rule_id or e.code.value for e in outcome.errors))


class F08Executor:
    """ExecutorPort (Agent) → executor.service.execute_approved_action (F08 production). Chỉ lớp này giữ writer."""

    def __init__(self, *, store: ExecutorStore, write_adapter: Any, read_adapter: ReadAdapterSource,
                 revalidate: RevalidateFn, now: Callable[[], datetime]):
        if not callable(revalidate):
            raise TypeError('revalidate (F07 production) là bắt buộc')
        self.store = store
        self._write = write_adapter
        self._read = read_adapter
        self._revalidate = revalidate
        self._now = now
        self.outcomes: list[ExecutionOutcome] = []

    def execute_approved_action(self, action: ProposedAction, approval: Approval, validation: ValidationResult, *,
                                actor: Any, now: datetime) -> Execution:
        self.store.save_action(action)
        self.store.save_approval(approval)
        # `validation` là kết quả F07 production do graph vừa thực hiện cho chính approval này. Trước đây
        # adapter bỏ qua nó và gọi F07 lần hai; hai snapshot liền nhau có thể khác completeness, làm
        # approval hợp lệ bị INVALIDATED. Service vẫn fail-closed bằng baseline và _validate_f07_result.
        outcome = execute_approved_action(
            action, approval, store=self.store, write_adapter=self._write, read_adapter=self._read,
            revalidate_fn=lambda _a, _p: validation, clock=self._now)
        self.outcomes.append(outcome)
        if outcome.kind == 'EXECUTED' and outcome.execution is not None:
            return outcome.execution
        raise F08NotExecuted(outcome)


__all__ = ['F08Executor', 'F08NotExecuted', 'RevalidateFn']
