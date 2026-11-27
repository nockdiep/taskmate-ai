"""F08 ở PROCESS RIÊNG cho UI live: thực thi action đã được Owner duyệt trong store F06 bền của UI.

    python -m executor.run_approved --project-id <uuid> --data-dir <TASKMATE_UI_DATA_DIR của UI> [--action-id ...]
                                    [--dry-run] [--live-write]

- Process UI (`python -m ui.live_review`) chỉ có Plane READ: Approve dừng ở APPROVED (G07, không có credential WRITE).
- Process này (shell riêng, `TASKMATE_PROCESS_ROLE=executor` + PLANE_WRITE_TOKEN) mở CÙNG `agent_review.sqlite3`
  (F06) và `trace.sqlite3` của UI, chọn approval hợp lệ rồi chạy đúng trình tự của graph Agent
  (`agent.graph.execute_approved_from_review`): durable check → F07 revalidate → claim (action_id, revision) → F08 →
  bind Execution → consume approval. Claim SQLite `INSERT OR IGNORE` chặn WRITE trùng kể cả chạy lại / chạy song song.
- `--dry-run` chỉ liệt kê ứng viên, không dựng write adapter. Không có `--live-write` → từ chối chạy F08 live.
- Không in token. Kết quả: Execution bền trong F06 store (UI đọc lại), audit F08 + event `f08.execution` chép vào
  TraceStore của UI.
"""
from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from agent.graph import AgentDeps, execute_approved_from_review
from agent.trace import f08_execution
from shared.models import ActionStatus, Approval, ContractError, EventType, Execution, ProposedAction, ReviewDecision

PROCESS_ROLE_ENV = 'TASKMATE_PROCESS_ROLE'


@dataclass(frozen=True)
class Candidate:
    review_request_id: str
    approval: Approval
    action: ProposedAction


@dataclass
class RunResult:
    action_id: str
    revision: int
    status: ActionStatus | None
    execution: Execution | None = None
    errors: list[ContractError] = field(default_factory=list)


class _NoLLM:
    """F08 không dùng LLM; AgentDeps bắt buộc có trường llm."""
    model_version = 'none'

    def _fail(self, *_: Any, **__: Any):
        raise RuntimeError('executor.run_approved không gọi LLM')

    route = extract_f05 = extract_f02 = _fail


class _Clock:
    def __init__(self, now: Callable[[], datetime]):
        self._now = now

    def now(self) -> datetime:
        return self._now()

    def monotonic(self) -> float:
        import time
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        import time
        time.sleep(seconds)


def _prewrite_invalidation(store: Any, candidate: Candidate) -> datetime | None:
    if store is None:
        return None
    action, approval = candidate.action, candidate.approval
    saved = store.get_action(action.action_id, action.revision)
    if (saved is None or saved.status != ActionStatus.INVALIDATED
            or saved.project_id != action.project_id or saved.operation != action.operation
            or saved.payload_hash != action.payload_hash):
        return None
    persisted = store.get_approval(approval.approval_id)
    if (persisted is None or persisted.invalidated_at is None
            or persisted != approval.model_copy(update={'invalidated_at': persisted.invalidated_at})
            or store.get_claim(action.action_id, action.revision) is not None):
        return None
    return persisted.invalidated_at


def find_candidates(review: Any, project_id: str, *, now: datetime,
                    action_ids: Iterable[str] | None = None,
                    approved_from: datetime | None = None, executor_store: Any = None) -> list[Candidate]:
    """Approval APPROVE chưa invalidated/consumed/hết hạn của review COMPLETED trong ĐÚNG project; action trong review
    phải khớp revision + payload_hash của approval. Mọi thứ khác bị bỏ qua (fail closed)."""
    review.reload()
    wanted = set(action_ids) if action_ids else None
    out: list[Candidate] = []
    for rid, r in sorted(review._reviews.items()):
        if r.project_id != project_id or r.request.status != 'COMPLETED':
            continue
        for ap in r.approvals:
            action = r.actions.get(ap.action_id)
            if (ap.decision != ReviewDecision.APPROVE or ap.invalidated_at is not None or ap.consumed_at is not None
                    or ap.project_id != project_id or ap.review_request_id != rid
                    or ap.expires_at is None or not ap.permission_snapshot.allowed
                    or action is None or action.project_id != project_id or action.revision != ap.revision
                    or action.payload_hash != ap.reviewed_payload_hash or not action.hash_is_valid()
                    or r.request.payload_hashes.get(ap.action_id) != ap.reviewed_payload_hash
                    or (wanted is not None and ap.action_id not in wanted)):
                continue
            candidate = Candidate(rid, ap, action)
            if now >= ap.expires_at or (approved_from is not None and ap.decided_at < approved_from):
                if _prewrite_invalidation(executor_store, candidate) is None:
                    continue
            out.append(candidate)
    return out


def _agent_anchor(trace_store: Any, action_id: str) -> Any:
    """Event mới nhất của chính Agent (có thread_id) cho action — trace mà UI đang hiển thị cho thread đó."""
    return next((e for e in reversed(trace_store.events_by_action(action_id)) if e.thread_id and e.trace_id), None)


def _publish_observability(trace_store: Any, executor_store: Any, action: ProposedAction, execution: Execution,
                           now: datetime, anchor: Any) -> None:
    """Chép audit F08 (ExecutorStore) + event f08.execution vào TraceStore của UI. Idempotent (audit_id/attempt_id)."""
    if executor_store is not None:
        for ev in executor_store.list_audit_events(action.action_id):
            trace_store.insert_audit(ev)
    if any(e.event_type == EventType.F08_EXECUTION and e.payload.get('attempt_id') == execution.attempt_id
           for e in trace_store.events_by_action(action.action_id)):
        return
    if anchor is None:
        return  # không tìm thấy trace của Agent cho action: không bịa trace_id
    state = SimpleNamespace(trace_id=anchor.trace_id, run_id=anchor.run_id, thread_id=anchor.thread_id,
                            project_id=action.project_id)
    trace_store.insert_event(f08_execution(state, now, action.operation, execution))


def run_approved(*, review: Any, plane: Any, revalidator: Any, executor: Any, project_id: str,
                 now: Callable[[], datetime], trace_store: Any = None, executor_store: Any = None,
                 action_ids: Iterable[str] | None = None, dry_run: bool = False,
                 approved_from: datetime | None = None,
                 should_stop: Callable[[], bool] = lambda: False) -> list[RunResult]:
    """Lõi CLI (test offline được). `executor` = ExecutorPort F08 (vd. executor.agent_port.F08Executor)."""
    candidates = find_candidates(review, project_id, now=now(), action_ids=action_ids,
                                 approved_from=approved_from, executor_store=None if dry_run else executor_store)
    if dry_run:
        return [RunResult(c.action.action_id, c.action.revision, None) for c in candidates]
    deps = AgentDeps(plane=plane, llm=_NoLLM(), clock=_Clock(now), review=review, approval_validator=revalidator,
                     executor=executor, execution_store=review)
    results = []
    for c in candidates:
        if should_stop():
            break
        at = now()
        invalidated_at = _prewrite_invalidation(executor_store, c)
        if invalidated_at is not None:
            if review.record_prewrite_invalidation(c.approval, now=invalidated_at):
                results.append(RunResult(c.action.action_id, c.action.revision, ActionStatus.INVALIDATED))
            continue
        # Neo trace TRƯỚC khi F07/F08 chạy (event của F07 revalidate trong process này không thuộc thread Agent).
        anchor = _agent_anchor(trace_store, c.action.action_id) if trace_store is not None else None
        status, execution, errors = execute_approved_from_review(
            deps, c.action, approval_id=c.approval.approval_id, review_request_id=c.review_request_id, now=at)
        if status == ActionStatus.UNKNOWN_RESULT and execution is None:
            invalidated_at = _prewrite_invalidation(executor_store, c)
            if invalidated_at is not None and review.record_prewrite_invalidation(c.approval, now=invalidated_at):
                status, errors = ActionStatus.INVALIDATED, []
        if execution is not None and trace_store is not None:
            _publish_observability(trace_store, executor_store, c.action, execution, at, anchor)
        results.append(RunResult(c.action.action_id, c.action.revision, status, execution, errors))
    return results


def _summary(r: RunResult) -> str:
    line = f'{r.action_id} rev{r.revision}: {r.status.value if r.status else "CANDIDATE"}'
    if r.execution is not None:
        rb = r.execution.readback
        line += (f' · work_item={r.execution.plane_work_item_id} · readback='
                 f'{"CONFIRMED" if rb and rb.confirmed else "UNCONFIRMED"}')
    if r.errors:
        line += ' · ' + '; '.join(e.policy_rule_id or e.code.value for e in r.errors)
    return line


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--project-id', required=True, type=UUID)
    parser.add_argument('--data-dir', required=True, type=Path)
    parser.add_argument('--action-id', action='append', default=None)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--live-write', action='store_true', help='bắt buộc để F08 ghi Plane thật')
    args = parser.parse_args(argv)
    project = str(args.project_id)
    data = args.data_dir
    if not (data / 'agent_review.sqlite3').is_file():
        parser.error(f'không thấy agent_review.sqlite3 trong {data} (data dir của UI)')
    if not args.dry_run and not args.live_write:
        parser.error('từ chối: thiếu --live-write (F08 sẽ ghi Plane thật). Dùng --dry-run để chỉ liệt kê.')

    from shared.config import load_dotenv
    load_dotenv()
    if not args.dry_run and os.environ.get(PROCESS_ROLE_ENV) != 'executor':
        parser.error(f'từ chối: cần {PROCESS_ROLE_ENV}=executor (shell riêng của F08)')
    writer = None
    if not args.dry_run:
        # Fail closed TRƯỚC mọi kết nối/store: live WRITE bắt buộc PLANE_WRITE_TOKEN riêng (không fallback token READ).
        from executor.credentials import WriteCredentialError
        from executor.write_adapter import PlaneWriteAdapter
        try:
            writer = PlaneWriteAdapter.from_env()
        except WriteCredentialError as exc:
            parser.error(f'từ chối: {exc}')

    from contextlib import ExitStack

    from observability.store import TraceStore
    from plane.mcp_read_adapter import PlaneMCPReadAdapter
    from runtime.wiring import F07ApprovalRevalidator, RequesterTrackingReviewService, StaticSessionDirectory
    from ui.agent_backend import _load_actors

    clock = lambda: datetime.now(timezone.utc)  # noqa: E731
    with ExitStack() as stack:
        review = RequesterTrackingReviewService(data / 'agent_review.sqlite3')
        stack.callback(review.close)
        if args.dry_run:
            results = run_approved(review=review, plane=None, revalidator=None, executor=None, project_id=project,
                                   now=clock, action_ids=args.action_id, dry_run=True)
        else:
            from executor.agent_port import F08Executor
            from executor.store import ExecutorStore

            trace_store = TraceStore(data / 'trace.sqlite3')
            stack.callback(trace_store.close)
            actors, _ = _load_actors(os.getenv('TASKMATE_UI_ACTORS_FILE'))
            sessions = StaticSessionDirectory({(a.actor_id, a.project_id): a.taskmate_role for a in actors})
            plane = stack.enter_context(PlaneMCPReadAdapter.connect(allowed_project_ids=[project]))
            revalidator = F07ApprovalRevalidator(plane, review, sessions, trace_store=trace_store)
            store = ExecutorStore(data / 'executor.sqlite3')
            stack.callback(store.close)
            executor = F08Executor(store=store, write_adapter=writer, read_adapter=plane,
                                   revalidate=revalidator.revalidate_approved_action, now=clock)
            results = run_approved(review=review, plane=plane, revalidator=revalidator, executor=executor,
                                   project_id=project, now=clock, trace_store=trace_store, executor_store=store,
                                   action_ids=args.action_id)
    if not results:
        print('Không có approval hợp lệ nào chờ F08.')
    for r in results:
        print(_summary(r))
    return 0 if all(r.status in (None, ActionStatus.SUCCESS) for r in results) else 1


if __name__ == '__main__':
    sys.exit(main())
