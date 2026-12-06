"""Telemetry thời gian đọc Plane (login stability fix) — CHỈ đo, không đổi hành vi.

Ghi các chặng: discovery, roster_rest (REST v2 project members), mcp_profile_join (MCP get_workspace_members),
mcp_slot_wait (chờ suất transport MCP — dấu hiệu tranh chấp với Sync/Proactive), roster (một lần đọc roster của
bridge, gồm retry), overview. Mỗi bản ghi có tên thread để phân biệt luồng đăng nhập với worker nền.
Không ghi dữ liệu nghiệp vụ, token, URL.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Iterable


@dataclass(frozen=True)
class Event:
    at: float          # time.monotonic() lúc kết thúc
    stage: str
    ms: int
    ok: bool
    thread: str
    detail: str = ''


_lock = threading.Lock()
_events: deque[Event] = deque(maxlen=4000)


def record(stage: str, ms: float, *, ok: bool = True, detail: str = '') -> None:
    ev = Event(time.monotonic(), stage, int(ms), ok, threading.current_thread().name, detail[:60])
    with _lock:
        _events.append(ev)


class timed:
    """with timed('roster', detail=pid[:8]) as t: ...; t.ok = False khi thất bại."""

    def __init__(self, stage: str, *, detail: str = ''):
        self.stage, self.detail, self.ok = stage, detail, True

    def __enter__(self):
        self._t0 = time.monotonic()
        return self

    def __exit__(self, exc_type, *_):
        record(self.stage, (time.monotonic() - self._t0) * 1000, ok=self.ok and exc_type is None, detail=self.detail)
        return False


def since(t0: float) -> list[Event]:
    with _lock:
        return [e for e in _events if e.at >= t0]


def summary(events: Iterable[Event], *, own: tuple[str, ...] = ()) -> dict[str, dict[str, Any]]:
    """{stage: {n, total_ms, max_ms, failed, other_threads}} — other_threads = số bản ghi từ thread KHÔNG thuộc
    `own` (tiền tố tên thread của luồng đang đo) → worker nền đọc Plane song song trong cùng khoảng thời gian."""
    out: dict[str, dict[str, Any]] = {}
    for e in events:
        s = out.setdefault(e.stage, {'n': 0, 'total_ms': 0, 'max_ms': 0, 'failed': 0, 'other_threads': 0})
        if own and not e.thread.startswith(own):
            s['other_threads'] += 1
        s['n'] += 1
        s['total_ms'] += e.ms
        s['max_ms'] = max(s['max_ms'], e.ms)
        s['failed'] += not e.ok
    return out


def clear() -> None:
    with _lock:
        _events.clear()


__all__ = ['record', 'timed', 'since', 'summary', 'clear', 'Event']
