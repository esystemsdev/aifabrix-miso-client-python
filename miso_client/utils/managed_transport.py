"""Request-scoped TLS and bounded bootstrap responses for managed workloads."""

import ssl
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator

import httpx

from ..errors import AuthenticationError
from ..models.bootstrap import BootstrapError
from .bootstrap_snapshot import MAX_BODY
from .managed_oauth import ManagedOAuth

REPLAYABLE_METHODS = frozenset({"GET", "PUT", "DELETE"})


def replays_workload_grant(method: str, kwargs: dict[str, Any]) -> bool:
    """Whether a workload-grant request is idempotent and can be sent again unchanged."""
    headers = httpx.Headers(kwargs.get("headers"))
    content = kwargs.get("content")
    return (
        method.upper() in REPLAYABLE_METHODS
        and not kwargs.get("anonymous")
        and "authorization" not in headers
        and "cookie" not in headers
        and not kwargs.get("cookies")
        and kwargs.get("files") is None
        and (content is None or isinstance(content, (bytes, str)))
    )


def prepare_headers(kwargs: dict[str, Any]) -> bool:
    """Remove legacy credentials and honor explicit anonymous requests."""
    anonymous = bool(kwargs.pop("anonymous", False))
    headers = httpx.Headers(kwargs.get("headers"))
    for name in ("x-client-token", "x-client-id", "x-client-secret", "host"):
        headers.pop(name, None)
    if anonymous:
        headers.pop("authorization", None)
        headers.pop("cookie", None)
        kwargs.pop("cookies", None)
    kwargs["headers"] = headers
    kwargs["follow_redirects"] = False
    return anonymous


async def request_context(
    oauth: ManagedOAuth, url: str, kwargs: dict[str, Any], anonymous: bool
) -> ssl.SSLContext:
    """Select exactly one principal and pair workload grants with their certificate."""
    headers = kwargs["headers"]
    if anonymous or "authorization" in headers or "cookie" in headers or kwargs.get("cookies"):
        return oauth.trust_context()
    if (
        httpx.URL(url)
        .path.rstrip("/")
        .endswith(("/api/v1/auth/token", "/api/v1/auth/validate-client-token"))
    ):
        raise AuthenticationError("Legacy token operations are unavailable in managed mode")
    grant = await oauth.get_grant()
    headers["authorization"] = f"Bearer {grant.value}"
    return grant.context


@asynccontextmanager
async def controller_transport(
    oauth: ManagedOAuth, base: str, url: str, kwargs: dict[str, Any], anonymous: bool
) -> AsyncGenerator[httpx.AsyncClient, None]:
    """Keep retired certificate connections out of subsequent requests after rotation."""
    context = await request_context(oauth, url, kwargs, anonymous)
    async with httpx.AsyncClient(
        base_url=base, verify=context, timeout=30.0, trust_env=False, follow_redirects=False
    ) as client:
        yield client


async def read_configuration(response: httpx.Response) -> bytes:
    """Bound uncompressed bootstrap replies and expose only safe failure categories."""
    status = response.status_code
    if status in (401, 403):
        raise BootstrapError("authorization-denied", status)
    if status in (429, 502, 503, 504):
        raise BootstrapError("temporarily-unavailable", status)
    if status != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
        raise BootstrapError("protocol-error", status)
    body = bytearray()
    async for part in response.aiter_bytes():
        if len(body) + len(part) > MAX_BODY:
            raise BootstrapError("protocol-error")
        body.extend(part)
    return bytes(body)
