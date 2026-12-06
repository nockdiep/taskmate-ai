"""UUIDv7 (RFC 9562) cho ID nội bộ theo D09, chạy được trên Python 3.11 (thư viện chuẩn chưa có uuid7).

Bố cục 128 bit: unix_ts_ms (48) | version=7 (4) | rand_a (12) | variant=0b10 (2) | rand_b (62).
rand_a dùng làm bộ đếm tăng dần trong cùng mili-giây (RFC 9562 §6.2, method 3) để ID sinh liên tiếp
luôn sắp xếp tăng dần, kể cả khi đồng hồ hệ thống lùi.
"""
from __future__ import annotations

import secrets
import threading
import time
import uuid
from typing import Callable

_MAX_COUNTER = 0xFFF
_TS_MASK = (1 << 48) - 1


class UUIDv7Generator:
    def __init__(self, time_ms: Callable[[], int] | None = None, randbits: Callable[[int], int] = secrets.randbits):
        self._time_ms = time_ms or (lambda: time.time_ns() // 1_000_000)
        self._randbits = randbits
        self._last_ms = -1
        self._counter = 0
        self._lock = threading.Lock()

    def __call__(self) -> uuid.UUID:
        with self._lock:
            ms = self._time_ms()
            if ms > self._last_ms:
                self._last_ms = ms
                # Bắt đầu bộ đếm ở nửa dưới để còn chỗ tăng trong cùng mili-giây.
                self._counter = self._randbits(11)
            else:
                # Cùng mili-giây hoặc đồng hồ lùi: giữ timestamp cũ, tăng bộ đếm.
                self._counter += 1
                if self._counter > _MAX_COUNTER:
                    self._last_ms += 1
                    self._counter = 0
            value = ((self._last_ms & _TS_MASK) << 80) | (0x7 << 76) | (self._counter << 64) | (0b10 << 62) | self._randbits(62)
            return uuid.UUID(int=value)


_default = UUIDv7Generator()


def uuid7() -> uuid.UUID:
    return _default()


def new_id() -> str:
    """ID nội bộ dạng chuỗi (InternalID)."""
    return str(_default())


def uuid7_timestamp_ms(value: uuid.UUID | str) -> int:
    u = value if isinstance(value, uuid.UUID) else uuid.UUID(value)
    return u.int >> 80
