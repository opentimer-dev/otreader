"""OTReader REST API client used by the display."""

from __future__ import annotations

from typing import Any

import httpx


class ApiError(Exception):
    pass


class Api:
    def __init__(self, base_url: str, api_key: str | None = None, timeout: float = 3.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        headers = {'X-API-Key': api_key} if api_key else {}
        self.base_url = base_url.rstrip('/')
        self._http = httpx.AsyncClient(base_url=self.base_url + '/api/v1', headers=headers, timeout=timeout,
                                       transport=transport)

    async def request(self, method: str, path: str, body: Any = None, timeout: float | None = None) -> Any:
        kwargs: dict[str, Any] = {}
        if body is not None:
            kwargs['json'] = body
        if timeout is not None:
            kwargs['timeout'] = timeout
        try:
            r = await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ApiError(f'OTReader not reachable ({type(exc).__name__})') from None
        if r.status_code >= 400:
            try:
                message = r.json()['error']['message']
            except Exception:
                message = f'HTTP {r.status_code}'
            raise ApiError(message)
        return r.json()

    async def get(self, path: str) -> Any:
        return await self.request('GET', path)

    async def post(self, path: str, body: Any = None) -> Any:
        return await self.request('POST', path, body, timeout=70)  # reader operations can take a while

    async def put(self, path: str, body: Any = None) -> Any:
        return await self.request('PUT', path, body, timeout=70)

    async def close(self) -> None:
        await self._http.aclose()
