"""Bounded credential transport without proxy environment, redirects or audit interceptors."""

import asyncio
from typing import Any, Dict, Tuple, cast

import httpx

from ..models.managed_identity import ManagedIdentityError


class ManagedHttp:
    """Own a dedicated transport; never include response bodies in exceptions."""

    def __init__(self) -> None:
        self.client = httpx.AsyncClient(timeout=5, trust_env=False, follow_redirects=False)

    async def json(self, method: str, url: str, **kwargs: Any) -> Tuple[int, Dict[str, Any]]:
        """Read bounded JSON within a total budget, without credential-bearing errors."""
        failure = "managed_response_invalid"
        try:
            async with asyncio.timeout(10):
                return await self._exchange(method, url, kwargs)
        except (httpx.HTTPError, TimeoutError):
            failure = "managed_transport_unavailable"
        except (ValueError, TypeError, RecursionError):
            pass
        raise ManagedIdentityError(failure)

    async def _exchange(
        self, method: str, url: str, kwargs: Dict[str, Any]
    ) -> Tuple[int, Dict[str, Any]]:
        request = httpx.Request(
            method,
            url,
            **kwargs,
            extensions={"timeout": {key: 5.0 for key in ("connect", "read", "write", "pool")}},
        )
        response = await self.client.send(request, auth=None, stream=True, follow_redirects=False)
        try:
            if response.status_code != 200:
                return response.status_code, {}
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ValueError("Encoded response")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > 1024 * 1024:
                    raise ValueError("Oversize response")
                body.extend(chunk)
            payload: object = httpx.Response(200, content=bytes(body)).json()
            if not isinstance(payload, dict):
                raise ValueError("Invalid envelope")
            return 200, cast(Dict[str, Any], payload)
        finally:
            await response.aclose()

    async def close(self) -> None:
        """Close this transport only."""
        await self.client.aclose()
