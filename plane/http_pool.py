"""HTTP connection pooling cho Plane REST READ (V3.2 §10, §13.2). Cờ TASKMATE_HTTP_POOL_ENABLED (mặc định tắt).

- Tắt cờ hoặc có `transport` tiêm vào (test) → client mới mỗi lần như V2.
- Bật: một httpx.Client dùng chung/khóa (an toàn đa luồng) và một httpx.AsyncClient cho mỗi (event loop, khóa) — giữ
  kết nối TLS/keep-alive giữa các lần đọc roster/work item. Chỉ dùng cho READ; khóa là băm của API key (không lưu key
  thô làm khóa dict). Không đổi timeout, header, follow_redirects hay xử lý lỗi của nơi gọi.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import threading
import weakref
from contextlib import asynccontextmanager, contextmanager
from typing import Any, AsyncIterator, Iterator

_lock = threading.Lock()
_sync: dict[tuple[str, float], Any] = {}
_async: dict[tuple[int, str, float], tuple[Any, Any]] = {}


def enabled() -> bool:
    return (os.getenv('TASKMATE_HTTP_POOL_ENABLED') or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode('utf-8')).hexdigest()[:16]


@contextmanager
def sync_client(*, api_key: str, timeout: float, transport: Any = None) -> Iterator[Any]:
    import httpx

    if transport is not None or not enabled():
        with httpx.Client(headers={'X-Api-Key': api_key}, follow_redirects=False, transport=transport,
                          timeout=timeout) as client:
            yield client
        return
    k = (_key(api_key), timeout)
    with _lock:
        client = _sync.get(k)
        if client is None or client.is_closed:
            client = _sync[k] = httpx.Client(headers={'X-Api-Key': api_key}, follow_redirects=False, timeout=timeout)
    yield client


@asynccontextmanager
async def async_client(*, api_key: str, timeout: float, transport: Any = None) -> AsyncIterator[Any]:
    import httpx

    if transport is not None or not enabled():
        async with httpx.AsyncClient(headers={'X-Api-Key': api_key}, follow_redirects=False, transport=transport,
                                     timeout=timeout) as client:
            yield client
        return
    loop = asyncio.get_running_loop()
    k = (id(loop), _key(api_key), timeout)
    with _lock:
        entry = _async.get(k)
        client = entry[1] if entry is not None and entry[0]() is loop else None
        if client is None or client.is_closed:
            client = httpx.AsyncClient(headers={'X-Api-Key': api_key}, follow_redirects=False, timeout=timeout)
            _async[k] = (weakref.ref(loop), client)
    yield client


def stats() -> dict[str, int]:
    with _lock:
        return {'sync_clients': len(_sync), 'async_clients': len(_async)}


def close_all() -> None:
    with _lock:
        for c in _sync.values():
            c.close()
        _sync.clear()
        _async.clear()     # AsyncClient đóng theo vòng đời event loop của adapter
