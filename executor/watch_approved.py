"""F08 worker cho UI live: khởi động MỘT lần, tự thực thi mọi approval hợp lệ ngay sau khi người dùng duyệt trên UI.

    python -m executor.watch_approved --project-id <uuid> --data-dir <TASKMATE_UI_DATA_DIR của UI> --live-write
                                      --approved-from <UTC-ISO8601> [--interval 3] [--retry-after 60]
    python -m executor.watch_approved --workspace ...   (mọi project: discovery Plane, hoặc danh bạ nếu
                                                          TASKMATE_ROLE_SOURCE=directory)

Không phải chức năng mới: mỗi chu kỳ gọi lại ĐÚNG lõi của `executor.run_approved` (find_candidates → run_approved →
execute_approved_from_review: durable check → F07 revalidate → claim (action_id, revision) → F08 → read-back → bind
Execution → consume approval → audit/trace) trên CÙNG store F06/trace của UI. UI đọc lại Execution bền và hiển thị.

- Process riêng, giữ nguyên ranh giới G07: process UI không có WRITE credential; worker cần TASKMATE_PROCESS_ROLE=executor,
  PLANE_WRITE_TOKEN (shell riêng) và cờ --live-write như run_approved.
- Chống ghi trùng: approval đã consume không còn là ứng viên; claim SQLite INSERT OR IGNORE chặn WRITE trùng kể cả khi
  chạy nhiều worker / chạy kèm run_approved.
- Dùng lại cùng --approved-from khi restart để tiếp tục approval hợp lệ chưa claim. Approval trước mốc vẫn lưu trong
  store; dùng run_approved --dry-run để kiểm tra và chỉ thực thi từng action đã được vận hành cho phép.
- Approval bị chặn TRƯỚC claim (vd. F07 revalidate từ chối) vẫn là ứng viên theo thiết kế của run_approved: worker chỉ
  thử lại sau --retry-after giây (không lặp mỗi chu kỳ). Lỗi bất ngờ của một chu kỳ được ghi lại, worker chạy tiếp.
- Không in token. Ctrl+C để dừng.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from executor import run_approved as core


def watch(*, review: Any, plane: Any, revalidator: Any, executor: Any, project_id: str | None = None,
          now: Callable[[], datetime], trace_store: Any = None, executor_store: Any = None,
          interval_s: float = 3.0, retry_after_s: float = 60.0, max_polls: int | None = None,
          sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
          log: Callable[[str], None] = print,
          approved_from: datetime | None = None,
          stop: Callable[[], bool] = lambda: False,
          enabled: Callable[[], bool] = lambda: True,
          heartbeat: Callable[[str], None] = lambda _status: None,
          project_ids: Callable[[], Iterable[str]] | None = None) -> list[core.RunResult]:
    """Vòng lặp worker (test offline được). Trả mọi RunResult đã thực hiện (khi max_polls kết thúc vòng).

    project_id: một project (chế độ cũ). project_ids: workspace — callable đọc lại MỖI chu kỳ tập project của danh bạ
    phiên; mỗi project chạy đúng lõi cũ (find_candidates/run_approved lọc theo project của approval + action đã lưu),
    lỗi ở một project không chặn project khác. Project của lần ghi luôn là action.project_id, không phụ thuộc UI."""
    if (project_id is None) == (project_ids is None):
        raise ValueError('cần đúng một trong project_id / project_ids')
    retry_at: dict[tuple[str, int], float] = {}
    done: list[core.RunResult] = []
    polls = 0
    while not stop() and (max_polls is None or polls < max_polls):
        polls += 1
        degraded = False
        try:
            projects = [project_id] if project_ids is None else sorted(set(project_ids()))
        except Exception as exc:  # noqa: BLE001 — không tra được phạm vi: chu kỳ này không thực thi gì
            projects, degraded = [], True
            heartbeat('DEGRADED')
            log(f'Không đọc được danh sách project ({type(exc).__name__}); thử lại ở chu kỳ sau.')
        for pid in projects:
            if stop():
                break
            try:
                candidates = core.find_candidates(review, pid, now=now(), approved_from=approved_from,
                                                  executor_store=executor_store)
                heartbeat('READY')
                due = [c for c in candidates
                       if retry_at.get((c.action.action_id, c.action.revision), 0.0) <= monotonic()]
                if due and enabled() and not stop():
                    heartbeat('BUSY')
                    results = core.run_approved(review=review, plane=plane, revalidator=revalidator,
                                                executor=executor, project_id=pid, now=now, trace_store=trace_store,
                                                executor_store=executor_store,
                                                action_ids=[c.action.action_id for c in due],
                                                approved_from=approved_from, should_stop=stop)
                    for r in results:
                        log(core._summary(r))
                        if r.execution is None:   # chặn trước claim → approval vẫn còn: thử lại sau, không lặp liên tục
                            retry_at[(r.action_id, r.revision)] = monotonic() + retry_after_s
                    if max_polls is not None:
                        done.extend(results)
                    heartbeat('READY')
            except Exception as exc:  # noqa: BLE001 — một chu kỳ lỗi không dừng worker; không in nội dung lỗi (có thể chứa URL)
                degraded = True
                heartbeat('DEGRADED')
                log(f'Chu kỳ F08 lỗi ({type(exc).__name__}); thử lại ở chu kỳ sau.')
        if project_ids is not None and degraded:
            heartbeat('DEGRADED')
        elif project_ids is not None and not projects:
            heartbeat('READY')   # danh bạ chưa có project: worker vẫn sống, không có gì để thực thi
        if max_polls is None or polls < max_polls:
            sleep(interval_s)
    return done


def safe_console(*streams) -> None:
    """Windows console (cp1252/cp437) không mã hóa được tiếng Việt → print ném UnicodeEncodeError và làm chết worker.
    Giữ nguyên encoding, chỉ thay ký tự không mã hóa được (errors='replace'): log không bao giờ dừng F08."""
    for stream in streams or (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if callable(reconfigure):
            try:
                reconfigure(errors='replace')
            except (ValueError, OSError):   # stream đã đóng / không hỗ trợ — không làm hỏng worker
                pass


def main(argv: list[str] | None = None) -> int:
    safe_console()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument('--project-id', type=UUID, help='chế độ cũ: chỉ một project')
    scope.add_argument('--workspace', action='store_true',
                       help='mọi project của workspace (discovery Plane; hoặc danh bạ khi TASKMATE_ROLE_SOURCE=directory)')
    parser.add_argument('--data-dir', required=True, type=Path)
    parser.add_argument('--live-write', action='store_true', help='bắt buộc: worker sẽ ghi Plane thật')
    parser.add_argument('--approved-from', required=True, metavar='UTC-ISO8601',
                        help='mốc cố định đã được vận hành cho phép; dùng lại cùng mốc khi restart')
    parser.add_argument('--interval', type=float, default=3.0, help='giây giữa hai lần kiểm tra approval mới')
    parser.add_argument('--retry-after', type=float, default=60.0,
                        help='giây trước khi thử lại approval bị chặn trước claim')
    parser.add_argument('--max-polls', type=int, default=None, help=argparse.SUPPRESS)   # chỉ cho kiểm thử
    parser.add_argument('--control-dir', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    project = str(args.project_id) if args.project_id is not None else None
    data = args.data_dir
    if not (data / 'agent_review.sqlite3').is_file():
        parser.error(f'không thấy agent_review.sqlite3 trong {data} (data dir của UI)')
    if not args.live_write:
        parser.error('từ chối: thiếu --live-write (worker sẽ ghi Plane thật). Liệt kê thử: run_approved --dry-run.')
    try:
        approved_from = datetime.fromisoformat(args.approved_from.replace('Z', '+00:00'))
        if approved_from.utcoffset() != timezone.utc.utcoffset(None):
            raise ValueError
    except ValueError:
        parser.error('--approved-from phải là thời điểm ISO 8601 theo UTC')
    if args.interval <= 0 or args.retry_after < 0:
        parser.error('--interval phải > 0 và --retry-after >= 0')

    from shared.config import load_dotenv
    if args.control_dir is None:
        load_dotenv()
    if os.environ.get(core.PROCESS_ROLE_ENV) != 'executor':
        parser.error(f'từ chối: cần {core.PROCESS_ROLE_ENV}=executor (shell riêng của F08)')
    from ui.agent_backend import role_source_from_env
    try:
        role_source = role_source_from_env(True) if project is None else 'directory'
    except ValueError as exc:
        parser.error(f'từ chối: {exc}')
    if project is None and role_source == 'directory' and not os.getenv('TASKMATE_UI_ACTORS_FILE'):
        parser.error('từ chối: --workspace với TASKMATE_ROLE_SOURCE=directory cần TASKMATE_UI_ACTORS_FILE')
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
    from ui.agent_backend import ActorDirectory, PlaneRoleDirectory, _load_actors

    clock = lambda: datetime.now(timezone.utc)  # noqa: E731
    def heartbeat(status: str) -> None:
        if args.control_dir is None:
            return

        tmp = args.control_dir / 'worker.tmp'
        target = args.control_dir / 'worker.json'

        for attempt in range(5):
            try:
                tmp.write_text(
                    json.dumps({'status': status, 'at': time.time()}),
                    encoding='utf-8',
                )
                tmp.replace(target)
                return
            except PermissionError:
                if attempt < 4:
                    time.sleep(0.05 * (attempt + 1))
                else:
                    print(
                        '[F08] Heartbeat update failed: PermissionError',
                        flush=True,
                    )

    def stopping() -> bool:
        if args.control_dir is None:
            return False
        try:
            return ((args.control_dir / 'stop').exists()
                    or time.time() - (args.control_dir / 'supervisor').stat().st_mtime > 15)
        except OSError:
            return True

    with ExitStack() as stack:   # cùng wiring với run_approved.main, giữ mở suốt vòng đời worker
        review = RequesterTrackingReviewService(data / 'agent_review.sqlite3')
        stack.callback(review.close)
        trace_store = TraceStore(data / 'trace.sqlite3')
        stack.callback(trace_store.close)
        directory = None
        if project is None and role_source == 'plane':
            # Workspace, nguồn vai trò Plane: phạm vi = discovery REST v2; vai trò = project role đọc lại mỗi lần F07
            # revalidate (cùng chính sách với UI). Project của lần ghi vẫn là project của approval/action đã lưu.
            from plane.mcp_read_adapter import resolve_live_config
            from plane.workspace_discovery import CloudWorkspaceProjects
            cfg = resolve_live_config()
            directory = PlaneRoleDirectory(CloudWorkspaceProjects(workspace_slug=cfg['slug'], api_key=cfg['key']))
            sessions: Any = directory
            plane = stack.enter_context(PlaneMCPReadAdapter.connect(allowed_project_ids=directory.project_ids))
            directory.bind(plane)
        elif project is None:
            # Workspace: phạm vi project + vai trò TaskMate từ CÙNG danh bạ phiên với UI, đọc lại khi file đổi.
            directory = ActorDirectory(os.environ['TASKMATE_UI_ACTORS_FILE'])
            sessions = directory
            plane = stack.enter_context(PlaneMCPReadAdapter.connect(allowed_project_ids=directory.project_ids))
        else:
            actors, _ = _load_actors(os.getenv('TASKMATE_UI_ACTORS_FILE'))
            sessions = StaticSessionDirectory({(a.actor_id, a.project_id): a.taskmate_role for a in actors})
            plane = stack.enter_context(PlaneMCPReadAdapter.connect(allowed_project_ids=[project]))
        revalidator = F07ApprovalRevalidator(plane, review, sessions, trace_store=trace_store)
        store = ExecutorStore(data / 'executor.sqlite3')
        stack.callback(store.close)
        executor = F08Executor(store=store, write_adapter=writer, read_adapter=plane,
                               revalidate=revalidator.revalidate_approved_action, now=clock)
        where = f'project {project}' if project else f'mọi project của workspace (vai trò: {role_source})'
        print(f'F08 worker đang chạy cho {where} (kiểm tra mỗi {args.interval:g}s). Ctrl+C để dừng.', flush=True)
        try:
            watch(review=review, plane=plane, revalidator=revalidator, executor=executor, project_id=project,
                  project_ids=directory.project_ids if directory is not None else None,
                  now=clock, trace_store=trace_store, executor_store=store, interval_s=args.interval,
                  retry_after_s=args.retry_after, max_polls=args.max_polls,
                  log=lambda line: print(line, flush=True), approved_from=approved_from,
                  stop=stopping, heartbeat=heartbeat,
                  enabled=lambda: args.control_dir is None or (args.control_dir / 'enable').exists())
        except KeyboardInterrupt:
            print('F08 worker đã dừng.', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
