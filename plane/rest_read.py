"""Retry a transient failure on the same GET page within the caller's deadline."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx


async def get_page(client: httpx.AsyncClient, url: str, params: dict[str, str]) -> httpx.Response:
    import httpx

    try:
        response = await client.get(url, params=params)
    except httpx.TransportError:
        pass
    else:
        if response.status_code not in (408, 429, 500, 502, 503, 504):
            return response
        # Leave a server-requested waiting period to the caller.
        if response.headers.get('Retry-After', '0') != '0':
            return response
    await asyncio.sleep(0.1)
    return await client.get(url, params=params)
