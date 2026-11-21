"""TraceContext và span lồng nhau.

trace_id nối agent → tool → F03 → validator → review → executor (§10.2). Mỗi lần agent chạy là
một run_id; khi resume sau PENDING_REVIEW dùng ctx.continuation(): cùng trace/thread/project, run mới.

Cách dùng:
    ctx = TraceContext.new(thread_id='th_1', project_id='proj_1')
    with use_trace(ctx):              # mở span gốc của run
        with span() as sp:            # span con: sp.parent_span_id = span gốc
            emit(...)                 # emit tự lấy ctx, span_id, parent_span_id, thời gian

Context lưu bằng contextvars: mỗi thread (Streamlit) và mỗi task asyncio có ngữ cảnh riêng.
Thread mới KHÔNG kế thừa ngữ cảnh — truyền ctx rồi gọi use_trace(ctx) trong thread đó.
"""
from __future__ import annotations

import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Iterator


def new_id(prefix: str) -> str:
    return f'{prefix}_{uuid.uuid4().hex}'


@dataclass(frozen=True)
class TraceContext:
    """Định danh tương quan cho một run. actor_ref là ID người dùng từ server session (sẽ được
    pseudonymize khi ghi), KHÔNG lấy từ client."""
    trace_id: str
    run_id: str
    thread_id: str | None = None
    project_id: str | None = None
    actor_ref: str | None = None

    @classmethod
    def new(cls, *, thread_id: str | None = None, project_id: str | None = None,
            actor_ref: str | None = None, trace_id: str | None = None, run_id: str | None = None) -> 'TraceContext':
        return cls(trace_id=trace_id or new_id('trc'), run_id=run_id or new_id('run'),
                   thread_id=thread_id, project_id=project_id, actor_ref=actor_ref)

    def continuation(self, run_id: str | None = None) -> 'TraceContext':
        """Resume sau PENDING_REVIEW: giữ trace_id/thread_id/project_id, tạo run_id mới."""
        return replace(self, run_id=run_id or new_id('run'))


@dataclass
class Span:
    span_id: str
    parent_span_id: str | None
    name: str | None = None
    started: float = field(default_factory=time.perf_counter)
    ended: float | None = None

    def elapsed_ms(self) -> int:
        """Số mili giây từ lúc mở span (hoặc tới lúc đóng nếu đã đóng)."""
        end = self.ended if self.ended is not None else time.perf_counter()
        return max(0, int(round((end - self.started) * 1000)))


_current_ctx: ContextVar[TraceContext | None] = ContextVar('taskmate_trace_ctx', default=None)
_current_span: ContextVar[Span | None] = ContextVar('taskmate_trace_span', default=None)


def current_context() -> TraceContext | None:
    return _current_ctx.get()


def current_span() -> Span | None:
    return _current_span.get()


@contextmanager
def use_trace(ctx: TraceContext, *, name: str | None = 'run') -> Iterator[Span]:
    """Kích hoạt ctx cho khối lệnh và mở span gốc của run (dùng để đo duration_ms của run)."""
    t_ctx = _current_ctx.set(ctx)
    root = Span(span_id=new_id('spn'), parent_span_id=None, name=name)
    t_span = _current_span.set(root)
    try:
        yield root
    finally:
        root.ended = time.perf_counter()
        _current_span.reset(t_span)
        _current_ctx.reset(t_ctx)


@contextmanager
def span(name: str | None = None) -> Iterator[Span]:
    """Mở span con của span hiện tại; tự đo thời gian. Cần đang ở trong use_trace(...)."""
    if _current_ctx.get() is None:
        raise RuntimeError('span() phải nằm trong use_trace(ctx)')
    parent = _current_span.get()
    sp = Span(span_id=new_id('spn'), parent_span_id=parent.span_id if parent else None, name=name)
    token = _current_span.set(sp)
    try:
        yield sp
    finally:
        sp.ended = time.perf_counter()
        _current_span.reset(token)
