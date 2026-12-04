"""Managed-identity branches not reached by the public-flow tests (plan 49.0 follow-up)."""

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from miso_client import ManagedIdentityOptions, init_secrets
from miso_client.api.auth_api import AuthApi
from miso_client.errors import AuthenticationError
from miso_client.models.bootstrap import BootstrapError
from miso_client.models.config import AuthStrategy, MisoClientConfig
from miso_client.models.managed_identity import trusted_https_url
from miso_client.services.auth import AuthService
from miso_client.services.browser_session_refresh import (
    REFRESH_ENDPOINT,
    SESSION_COOKIE_NAME,
    BrowserSessionRefreshService,
)
from miso_client.utils.bootstrap_snapshot import MAX_BODY
from miso_client.utils.client_token_manager import ClientTokenManager
from miso_client.utils.environment_token import get_environment_token
from miso_client.utils.managed_oauth import MAX_TOKEN_REPLY, managed_trust_context
from miso_client.utils.managed_transport import read_configuration
from tests.unit.test_managed_identity import (
    CONTROLLER,
    ISSUER,
    WorkloadFixture,
    _write_identity,
    workload,
)

__all__ = ["workload"]

LEGACY_REFUSAL = "Legacy token operations are unavailable in managed mode"


def _managed_config(options: ManagedIdentityOptions) -> SimpleNamespace:
    return SimpleNamespace(
        managed_identity=True,
        managed_identity_options=options,
        controller_url=CONTROLLER,
        runtime_guard=None,
        application_token_provider=None,
        client_id="client",
    )


class _Refresh:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(401, json={"detail": "No active browser session"})


def _refresh_service(
    options: ManagedIdentityOptions, miso: _Refresh
) -> BrowserSessionRefreshService:
    http_client = Mock()
    http_client.config = _managed_config(options)
    http_client.get_environment_token = AsyncMock(return_value="client-token")
    return BrowserSessionRefreshService(http_client, Mock(), transport=httpx.MockTransport(miso))


@pytest.fixture
def identity(tmp_path: Path) -> ManagedIdentityOptions:
    """Synthetic TLS files without the workload fixture's patched httpx client."""
    options = ManagedIdentityOptions(
        issuer_url=ISSUER,
        audience="miso",
        certificate_path=str(tmp_path / "client.pem"),
        private_key_path=str(tmp_path / "client-key.pem"),
    )
    _write_identity(options)
    return options


@pytest.mark.asyncio
@pytest.mark.parametrize("with_ca", [False, True])
async def test_managed_browser_refresh_sends_only_the_cookie(
    identity: ManagedIdentityOptions, with_ca: bool
) -> None:
    options = identity
    if with_ca:  # the synthetic self-signed workload certificate doubles as a CA bundle
        options = options.model_copy(update={"ca_path": options.certificate_path})
    miso = _Refresh()
    service = _refresh_service(options, miso)
    assert await service.refresh_browser_session("expired") is None
    request = miso.requests[0]
    assert request.url == CONTROLLER + REFRESH_ENDPOINT
    assert request.headers["cookie"] == f"{SESSION_COOKIE_NAME}=expired"
    assert "x-client-token" not in request.headers
    assert "authorization" not in request.headers
    cast(AsyncMock, service.http_client.get_environment_token).assert_not_called()


@pytest.mark.asyncio
async def test_managed_browser_refresh_missing_ca_fails_safely(
    identity: ManagedIdentityOptions, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    missing = str(tmp_path / "secret-location" / "missing-ca.pem")
    options = identity.model_copy(update={"ca_path": missing})
    miso = _Refresh()
    service = _refresh_service(options, miso)
    with pytest.raises(AuthenticationError, match="TLS trust is unavailable") as raised:
        await service._post_refresh("expired")
    assert "secret-location" not in str(raised.value)
    with caplog.at_level(logging.ERROR):
        assert await service.refresh_browser_session("expired") is None
    assert "secret-location" not in caplog.text
    assert miso.requests == []


def test_managed_trust_context_hides_ca_path(tmp_path: Path) -> None:
    with pytest.raises(AuthenticationError) as raised:
        managed_trust_context(str(tmp_path / "hidden-ca.pem"))
    assert "hidden-ca" not in str(raised.value)
    assert managed_trust_context(None).verify_mode.name == "CERT_REQUIRED"


@pytest.mark.asyncio
async def test_managed_login_is_anonymous_in_api_and_service() -> None:
    http_client = Mock()
    http_client.config = SimpleNamespace(managed_identity=True)
    http_client.get = AsyncMock(
        return_value={"success": True, "data": {"loginUrl": "https://login"}, "timestamp": "t"}
    )
    await AuthApi(http_client).login("https://app/cb", "s")
    assert http_client.get.await_args.kwargs["anonymous"] is True

    service = AuthService.__new__(AuthService)
    service.api_client = None
    service.config = cast(MisoClientConfig, SimpleNamespace(managed_identity=True))
    service.http_client = http_client
    result = await service.login("https://app/cb", "s")
    assert result["data"]["loginUrl"] == "https://login"
    assert http_client.get.await_args.args[0] == "/api/v1/auth/login"
    assert http_client.get.await_args.kwargs == {
        "params": {"redirect": "https://app/cb", "state": "s"},
        "anonymous": True,
    }


@pytest.mark.asyncio
async def test_managed_strategy_api_key_and_refusals(workload: WorkloadFixture) -> None:
    client = workload.client()
    http = client.http_client
    try:
        api_key = AuthStrategy(methods=["api-key"], apiKey="synthetic-key")
        assert await http.request_with_auth_strategy("GET", "/roles", api_key) == {"ok": True}
        assert workload.requests[-1][0].headers["authorization"] == "Bearer synthetic-key"
        assert workload.issued == 0
        sent = len(workload.requests)
        cases = [
            (AuthStrategy(methods=["client-token"], bearerToken=""), "explicit bearer"),
            (AuthStrategy(methods=["api-key"], bearerToken="human"), "explicit bearer"),
            (AuthStrategy(methods=["bearer"], apiKey=""), "explicit API key"),
            (AuthStrategy(methods=["client-token"], apiKey="k"), "explicit API key"),
            (AuthStrategy(methods=["bearer"]), "No compatible"),
        ]
        for strategy, message in cases:
            with pytest.raises(AuthenticationError, match=message):
                await http.request_with_auth_strategy("GET", "/roles", strategy)
        assert len(workload.requests) == sent
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_managed_legacy_token_operations_are_refused(workload: WorkloadFixture) -> None:
    config = _managed_config(workload.options)
    manager = ClientTokenManager(config)  # type: ignore[arg-type]
    with pytest.raises(AuthenticationError, match=LEGACY_REFUSAL):
        await manager.get_client_token()
    with pytest.raises(AuthenticationError, match=LEGACY_REFUSAL):
        await manager.fetch_client_token()
    with pytest.raises(AuthenticationError, match="server-only"):
        await get_environment_token(SimpleNamespace(config=config, logger=Mock()), {})
    http_client = Mock()
    http_client.config = config
    with pytest.raises(AuthenticationError, match=LEGACY_REFUSAL):
        await AuthApi(http_client).validate_client_token("synthetic")
    client = workload.client()
    try:
        with pytest.raises(AuthenticationError, match=LEGACY_REFUSAL):
            await client.validate_client_token("synthetic")
        with pytest.raises(AuthenticationError):
            await client.get_environment_token()
        with pytest.raises(AuthenticationError, match=LEGACY_REFUSAL):
            await client.http_client.get("/api/v1/auth/token")
        assert workload.requests == []
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_managed_bootstrap_refuses_a_caller_http_client(workload: WorkloadFixture) -> None:
    with pytest.raises(BootstrapError, match="invalid-bootstrap-http-client"):
        await init_secrets(
            managed_identity=True,
            managed_identity_options=workload.options,
            http_client=httpx.AsyncClient(),
        )
    assert workload.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response, code",
    [
        (httpx.Response(429), "temporarily-unavailable"),
        (httpx.Response(503), "temporarily-unavailable"),
        (httpx.Response(401), "authorization-denied"),
        (httpx.Response(200, headers={"Content-Encoding": "gzip"}), "protocol-error"),
        (httpx.Response(201, content=b"{}"), "protocol-error"),
        (httpx.Response(200, content=b"x" * (MAX_BODY + 1)), "protocol-error"),
    ],
)
async def test_read_configuration_rejects_unsafe_replies(
    response: httpx.Response, code: str
) -> None:
    with pytest.raises(BootstrapError, match=code):
        await read_configuration(response)


@pytest.mark.asyncio
async def test_read_configuration_accepts_bounded_identity_body() -> None:
    assert await read_configuration(httpx.Response(200, content=b"{}")) == b"{}"


def _fail_bootstrap(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    original = workload.dispatch

    async def dispatch(request: httpx.Request, context: Any) -> httpx.Response:
        if request.url.path.endswith("/api/v1/auth/bootstrap"):
            raise error
        return await original(request, context)

    monkeypatch.setattr(workload, "dispatch", dispatch)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("synthetic refused"), httpx.ReadTimeout("synthetic timeout")],
)
async def test_fetch_managed_configuration_transport_errors_are_safe(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    _fail_bootstrap(workload, monkeypatch, error)
    client = workload.client()
    try:
        internal = client.http_client.get_internal_client()
        with pytest.raises(BootstrapError, match="transport-error") as raised:
            await internal.fetch_managed_configuration()
        assert "synthetic" not in str(raised.value)
    finally:
        await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, code", [(401, "authorization-denied"), (503, "temporarily-unavailable")]
)
async def test_fetch_managed_configuration_issuer_failures_map_to_categories(
    workload: WorkloadFixture, status: int, code: str
) -> None:
    workload.issuer_status = status
    client = workload.client()
    try:
        internal = client.http_client.get_internal_client()
        with pytest.raises(BootstrapError, match=code):
            await internal.fetch_managed_configuration()
    finally:
        await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(200, content=b"x" * (MAX_TOKEN_REPLY + 1)),
        httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(b"not-gzip")
        ),
    ],
)
async def test_issuer_reply_cap_and_encoding(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch, reply: httpx.Response
) -> None:
    async def oversized(request: httpx.Request) -> httpx.Response:
        return reply

    monkeypatch.setattr(workload, "issue", oversized)
    client = workload.client()
    try:
        with pytest.raises(AuthenticationError, match="invalid grant"):
            await client.http_client.get("/roles")
        assert len(workload.requests) == 1
        assert workload.requests[0][0].url.host == httpx.URL(ISSUER).host
    finally:
        await client.disconnect()


@pytest.mark.parametrize(
    "value",
    [
        "https://user@issuer.example/realms/w",
        "https://user:pw@issuer.example/realms/w",
        "https://issuer.example/realms/w?x=1",
        "https://issuer.example/realms/../w",
        "https://issuer.example/realms/./w",
        "https://issuer.example:0/realms/w",
        "https://[::1/realms/w",
        "http://issuer.example/realms/w",
    ],
)
def test_trusted_https_url_rejects_unsafe_values(value: str) -> None:
    with pytest.raises(ValueError, match="trusted HTTPS URL") as raised:
        trusted_https_url(value)
    assert value not in str(raised.value)


def test_trusted_https_url_accepts_and_trims() -> None:
    assert trusted_https_url("https://issuer.example/realms/w/") == (
        "https://issuer.example/realms/w"
    )
