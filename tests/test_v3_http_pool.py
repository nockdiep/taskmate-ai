"""V3.2 HTTP pooling cho Plane REST READ (không gọi mạng thật: MockTransport / client không gửi request)."""
from __future__ import annotations

import asyncio

import httpx

from plane import http_pool


def test_pool_off_by_default_creates_fresh_clients(monkeypatch):
    monkeypatch.delenv('TASKMATE_HTTP_POOL_ENABLED', raising=False)
    with http_pool.sync_client(api_key='k', timeout=5.0) as a:
        pass
    assert a.is_closed                                                        # V2: đóng sau mỗi lần dùng


def test_pool_reuses_sync_and_async_clients_per_key(monkeypatch):
    monkeypatch.setenv('TASKMATE_HTTP_POOL_ENABLED', '1')
    http_pool.close_all()
    with http_pool.sync_client(api_key='k1', timeout=5.0) as a, http_pool.sync_client(api_key='k1', timeout=5.0) as b:
        assert a is b and not a.is_closed and a.headers['X-Api-Key'] == 'k1'
    with http_pool.sync_client(api_key='k2', timeout=5.0) as c:
        assert c is not a

    async def two():
        async with http_pool.async_client(api_key='k1', timeout=5.0) as x:
            async with http_pool.async_client(api_key='k1', timeout=5.0) as y:
                return x is y
    assert asyncio.run(two())
    assert all(len(k) == 16 for k, _ in http_pool._sync)                     # khóa là băm, không phải key thô
    http_pool.close_all()


def test_injected_transport_bypasses_pool(monkeypatch):
    monkeypatch.setenv('TASKMATE_HTTP_POOL_ENABLED', '1')
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={'ok': req.headers['X-Api-Key']}))
    with http_pool.sync_client(api_key='k', timeout=5.0, transport=transport) as c:
        assert c.get('https://api.plane.so/x').json() == {'ok': 'k'}
    assert c.is_closed and http_pool.stats()['sync_clients'] == 0
