"""Nguyên nhân AN TOÀN của một lần đọc Plane không chứng minh được là đầy đủ (login stability fix).

Trước đây roster REST v2 / discovery trả None khi lỗi → mọi tầng trên chỉ thấy "INCOMPLETE", không phân biệt được
timeout, 429 (Retry-After), 401/403 hay dữ liệu thiếu → retry mù hoặc bỏ qua retry. ReadFailure chỉ mang mã ngắn,
mã lỗi chuẩn hóa và Retry-After (giây) — không body, không token, không URL.

transient=True: có thể hết nếu đọc lại (timeout, 429, 5xx, lỗi mạng, hồ sơ workspace chưa khớp roster). Lỗi quyền
(401/403) và dữ liệu sai giao thức (schema lạ, cursor mâu thuẫn, quá số trang) KHÔNG retry: đọc lại cho cùng kết quả.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

from shared.models import ErrorCode

RETRY_AFTER_MAX_S = 60.0
_TRANSIENT_CODES = frozenset({ErrorCode.TIMEOUT, ErrorCode.RATE_LIMITED, ErrorCode.UPSTREAM_ERROR})
_TRANSIENT_DATA = frozenset({'profile_missing'})        # hồ sơ workspace (MCP) chưa có member vừa thấy trong roster


@dataclass(frozen=True)
class ReadFailure:
    reason: str                       # mã ngắn an toàn: http_429, timeout, network, malformed_page, profile_missing…
    code: ErrorCode
    retry_after_s: float | None = None

    @property
    def transient(self) -> bool:
        return self.code in _TRANSIENT_CODES or self.reason in _TRANSIENT_DATA


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Retry-After dạng giây hoặc HTTP-date → số giây (0..RETRY_AFTER_MAX_S); không đọc được → None."""
    if not value:
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - (now or datetime.now(timezone.utc))).total_seconds()
    if seconds != seconds:             # NaN
        return None
    return max(0.0, min(seconds, RETRY_AFTER_MAX_S))


def from_status(status: int, headers: Any) -> ReadFailure:
    retry_after = parse_retry_after(headers.get('Retry-After') if headers is not None else None)
    if status == 429:
        code = ErrorCode.RATE_LIMITED
    elif status == 401:
        code = ErrorCode.AUTH_FAILED
    elif status == 403:
        code = ErrorCode.FORBIDDEN
    elif status == 404:
        code = ErrorCode.NOT_FOUND
    elif status == 408:
        code = ErrorCode.TIMEOUT
    elif status >= 500:
        code = ErrorCode.UPSTREAM_ERROR
    else:
        code = ErrorCode.PAGINATION_INCOMPLETE
    return ReadFailure(f'http_{status}', code, retry_after)


def from_exception(exc: BaseException) -> ReadFailure:
    try:
        import httpx
    except ImportError:  # pragma: no cover
        httpx = None
    if httpx is not None and isinstance(exc, httpx.TimeoutException):
        return ReadFailure('timeout', ErrorCode.TIMEOUT)
    if httpx is not None and isinstance(exc, httpx.TransportError):
        return ReadFailure('network', ErrorCode.UPSTREAM_ERROR)
    if isinstance(exc, (TimeoutError,)):
        return ReadFailure('timeout', ErrorCode.TIMEOUT)
    return ReadFailure(f'exception_{type(exc).__name__}'[:60], ErrorCode.PAGINATION_INCOMPLETE)


def data_failure(reason: str) -> ReadFailure:
    """Dữ liệu trả về không chứng minh được là đầy đủ (schema lạ, cursor mâu thuẫn, thiếu hồ sơ…)."""
    return ReadFailure(reason, ErrorCode.PAGINATION_INCOMPLETE)


__all__ = ['ReadFailure', 'parse_retry_after', 'from_status', 'from_exception', 'data_failure', 'RETRY_AFTER_MAX_S']
