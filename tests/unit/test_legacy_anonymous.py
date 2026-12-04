"""``anonymous=True`` in legacy (non-managed) mode.

The rules tell callers to pass ``anonymous=True`` for routes that accept anonymous
requests. Legacy mode must accept the flag, never hand it to httpx, and send the
request without any principal: no SDK client token (no lookup, no header) and no
caller Authorization or Cookie, the same meaning it has in managed mode.
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from miso_client.models.config import MisoClientConfig
from miso_client.services.logger import LoggerService
from miso_client.utils.http_client import HttpClient
from miso_client.utils.internal_http_client import InternalHttpClient

CONTROLLER = "https://miso.test"


class _Recorder:
    def __init__(self, status: int = 200) -> None:
        self.requests: list[httpx.Request] = []
        self.status = status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json={"ok": True})


def _client(controller: _Recorder, external: _Recorder, **extra: Any) -> InternalHttpClient:
    client = InternalHttpClient(
        MisoClientConfig(
            controller_url=CONTROLLER, client_id="client", client_secret="secret", **extra
        )
    )
    client.client = httpx.AsyncClient(
        transport=httpx.MockTransport(controller),
        base_url=CONTROLLER,
        headers={"Content-Type": "application/json"},
    )
    client._external = httpx.AsyncClient(transport=httpx.MockTransport(external))
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get", "get_raw", "post", "put", "patch", "delete"])
async def test_legacy_anonymous_controller_request_carries_no_principal(method: str) -> None:
    controller, external = _Recorder(), _Recorder()
    client = _client(controller, external)
    assert client.client is not None
    client.client.headers["x-client-token"] = "cached-token"  # earlier controller call
    token = AsyncMock(return_value="tok")
    try:
        with patch.object(client.token_manager, "get_client_token", token):
            response = await getattr(client, method)(
                "/api/v1/auth/login",
                anonymous=True,
                headers={"Authorization": "Bearer human", "Cookie": "s=1", "x-client-id": "i"},
            )
        assert response is not None
        token.assert_not_called()
        sent = controller.requests[0]
        assert sent.url == CONTROLLER + "/api/v1/auth/login"
        for name in ("x-client-token", "x-client-id", "authorization", "cookie"):
            assert name not in sent.headers
        assert external.requests == []
        # The shared controller client keeps its cached token for normal requests.
        with patch.object(client.token_manager, "get_client_token", token):
            await client.get("/api/v1/roles")
        assert controller.requests[1].headers["x-client-token"] == "tok"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_legacy_anonymous_request_through_public_http_client() -> None:
    controller, external = _Recorder(), _Recorder()
    internal = _client(controller, external)
    http_client = HttpClient(
        internal.config, LoggerService(MagicMock(), MagicMock()), internal_client=internal
    )
    token = AsyncMock(return_value="tok")
    try:
        with patch.object(internal.token_manager, "get_client_token", token):
            assert await http_client.get("/x", anonymous=True) == {"ok": True}
        token.assert_not_called()
        assert "x-client-token" not in controller.requests[0].headers
    finally:
        await http_client.close()


@pytest.mark.asyncio
async def test_legacy_anonymous_external_request_strips_principal() -> None:
    controller, external = _Recorder(), _Recorder()
    client = _client(controller, external)
    token = AsyncMock(return_value="tok")
    try:
        with patch.object(client.token_manager, "get_client_token", token):
            await client.get(
                "https://provider.example/v1",
                anonymous=True,
                headers={"Authorization": "Bearer provider", "x-client-token": "leak"},
            )
        token.assert_not_called()
        assert controller.requests == []
        assert "authorization" not in external.requests[0].headers
        assert "x-client-token" not in external.requests[0].headers
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_legacy_anonymous_401_does_not_clear_client_token() -> None:
    controller, external = _Recorder(status=401), _Recorder()
    client = _client(controller, external)
    try:
        with patch.object(client.token_manager, "clear_token") as clear:
            with pytest.raises(Exception) as raised:
                await client.get("/api/v1/auth/login", anonymous=True)
        clear.assert_not_called()
        assert getattr(raised.value, "status_code", None) == 401
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_legacy_anonymous_false_keeps_client_token() -> None:
    controller, external = _Recorder(), _Recorder()
    client = _client(controller, external)
    try:
        with patch.object(client.token_manager, "get_client_token", AsyncMock(return_value="t")):
            await client.get("/api/v1/roles", anonymous=False)
        assert controller.requests[0].headers["x-client-token"] == "t"
    finally:
        await client.close()
