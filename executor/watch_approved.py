"""F08 worker cho UI live: khởi động MỘT lần, tự thực thi mọi approval hợp lệ ngay sau khi người dùng duyệt trên UI.

    python -m executor.watch_approved --project-id <uuid> --data-dir <TASKMATE_UI_DATA_DIR của UI> --live-write
                                      [--interval 3] [--retry-after 60]

Không phải chức năng mới: mỗi chu kỳ gọi lại ĐÚNG lõi của `executor.run_approved` (find_candidates → run_approved →
execute_approved_from_review: durable check → F07 revalidate → claim (action_id, revision) → F08 → read-back → bind
Execution → consume approval → audit/trace) trên CÙNG store F06/trace của UI. UI đọc lại Execution bền và hiển thị.

- Process riêng, giữ nguyên ranh giới G07: process UI không có WRITE credential; worker cần TASKMATE_PROCESS_ROLE=executor,
  PLANE_WRITE_TOKEN (shell riêng) và cờ --live-write như run_approved.
- Chống ghi trùng: approval đã consume không còn là ứng viên; claim SQLite INSERT OR IGNORE chặn WRITE trùng kể cả khi
  chạy nhiều worker / chạy kèm run_approved.
- Approval bị chặn TRƯỚC claim (vd. F07 revalidate từ chối) vẫn là ứng viên theo thiết kế của run_approved: worker chỉ
  thử lại sau --retry-after giây (không lặp mỗi chu kỳ). Lỗi bất ngờ của một chu kỳ được ghi lại, worker chạy tiếp.
- Không in token. Ctrl+C để dừng.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from executor import run_approved as core


def watch(*, review: Any, plane: Any, revalidator: Any, executor: Any, project_id: str,
          now: Callable[[], datetime], trace_store: Any = None, executor_store: Any = None,
          interval_s: float = 3.0, retry_after_s: float = 60.0, max_polls: int | None = None,
          sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
          log: Callable[[str], None] = print) -> list[core.RunResult]:
    """Vòng lặp worker (test offline được). Trả mọi RunResult đã thực hiện (khi max_polls kết thúc vòng)."""
    retry_at: dict[tuple[str, int], float] = {}
    done: list[core.RunResult] = []
    polls = 0
    while max_polls is None or polls < max_polls:
        polls += 1
        try:
            candidates = core.find_candidates(review, project_id, now=now())
            due = [c for c in candidates if retry_at.get((c.action.action_id, c.action.revision), 0.0) <= monotonic()]
            if due:
                results = core.run_approved(review=review, plane=plane, revalidator=revalidator, executor=executor,
                                            project_id=project_id, now=now, trace_store=trace_store,
                                            executor_store=executor_store,
                                            action_ids=[c.action.action_id for c in due])
                for r in results:
                    log(core._summary(r))
                    if r.execution is None:   # chặn trước claim → approval vẫn còn: thử lại sau, không lặp liên tục
                        retry_at[(r.action_id, r.revision)] = monotonic() + retry_after_s
                done.extend(results)
        except Exception as exc:  # noqa: BLE001 — một chu kỳ lỗi không dừng worker; không in nội dung lỗi (có thể chứa URL)
            log(f'Chu kỳ F08 lỗi ({type(exc).__name__}); thử lại ở chu kỳ sau.')
        if max_polls is None or polls < max_polls:
            sleep(interval_s)
    return done


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--project-id', required=True, type=UUID)
    parser.add_argument('--data-dir', required=True, type=Path)
    parser.add_argument('--live-write', action='store_true', help='bắt buộc: worker sẽ ghi Plane thật')
    parser.add_argument('--interval', type=float, default=3.0, help='giây giữa hai lần kiểm tra approval mới')
    parser.add_argument('--retry-after', type=float, default=60.0,
                        help='giây trước khi thử lại approval bị chặn trước claim')
    parser.add_argument('--max-polls', type=int, default=None, help=argparse.SUPPRESS)   # chỉ cho kiểm thử
    args = parser.parse_args(argv)
    project = str(args.project_id)
    data = args.data_dir
    if not (data / 'agent_review.sqlite3').is_file():
        parser.error(f'không thấy agent_review.sqlite3 trong {data} (data dir của UI)')
    if not args.live_write:
        parser.error('từ chối: thiếu --live-write (worker sẽ ghi Plane thật). Liệt kê thử: run_approved --dry-run.')
    if args.interval <= 0 or args.retry_after < 0:
        parser.error('--interval phải > 0 và --retry-after >= 0')

    from shared.config import load_dotenv
    load_dotenv()
    if os.environ.get(core.PROCESS_ROLE_ENV) != 'executor':
        parser.error(f'từ chối: cần {core.PROCESS_ROLE_ENV}=executor (shell riêng của F08)')
    # Fail closed TRƯỚC mọi kết nối/store: live WRITE bắt buộc PLANE_WRITE_TOKEN riêng (giống run_approved).
    from executor.credentials import WriteCredentialError
    from executor.write_adapter import PlaneWriteAdapter
    try:
        writer = PlaneWriteAdapter.from_env()
    except WriteCredentialError as exc:
        parser.error(f'từ chối: {exc}')

    from contextlib import ExitStack

    from executor.agent_port import F08Executor
    from executor.store import ExecutorStore
    from observability.store import TraceStore
    from plane.mcp_read_adapter import PlaneMCPReadAdapter
    from runtime.wiring import F07ApprovalRevalidator, RequesterTrackingReviewService, StaticSessionDirectory
    from ui.agent_backend import _load_actors

    clock = lambda: datetime.now(timezone.utc)  # noqa: E731
    with ExitStack() as stack:   # cùng wiring với run_approved.main, giữ mở suốt vòng đời worker
        review = RequesterTrackingReviewService(data / 'agent_review.sqlite3')
        stack.callback(review.close)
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
        print(f'F08 worker đang chạy cho project {project} (kiểm tra mỗi {args.interval:g}s). Ctrl+C để dừng.',
              flush=True)
        try:
            watch(review=review, plane=plane, revalidator=revalidator, executor=executor, project_id=project,
                  now=clock, trace_store=trace_store, executor_store=store, interval_s=args.interval,
                  retry_after_s=args.retry_after, max_polls=args.max_polls,
                  log=lambda line: print(line, flush=True))
        except KeyboardInterrupt:
            print('F08 worker đã dừng.', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
