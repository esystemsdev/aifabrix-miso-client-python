"""Managed workload transport through the public SDK, with synthetic TLS material."""

import asyncio
import base64
import json
import ssl
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pydantic import ValidationError

from miso_client import ManagedIdentityOptions, MisoClient, MisoClientConfig, init_secrets
from miso_client.errors import AuthenticationError, MisoClientError
from miso_client.models.bootstrap import BootstrapError
from miso_client.models.config import AuthStrategy
from miso_client.utils.fastapi_endpoints import create_fastapi_client_token_endpoint
from miso_client.utils.flask_endpoints import create_flask_client_token_endpoint

CONTRACT = json.loads(
    (
        Path(__file__).parents[1] / "fixtures/managed-identity/sdk-oauth-certificate-contract.json"
    ).read_text()
)
CONTROLLER = "https://controller.example/miso"
ISSUER = CONTRACT["cacheScope"]["issuer"]
AUDIENCE = CONTRACT["cacheScope"]["audience"]
CLIENT_ID = CONTRACT["cacheScope"]["clientId"]
ISSUER_PATH = httpx.URL(CONTRACT["acquisition"]["request"]["url"]).path


def _replace(destination: Path, data: bytes) -> None:
    temporary = destination.with_suffix(".tmp")
    temporary.write_bytes(data)
    temporary.replace(destination)


def _write_identity(options: ManagedIdentityOptions) -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CLIENT_ID)])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(minutes=5))
        .sign(key, hashes.SHA256())
    )
    _replace(
        Path(options.private_key_path),
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    _replace(Path(options.certificate_path), cert.public_bytes(serialization.Encoding.PEM))
    return base64.urlsafe_b64encode(cert.fingerprint(hashes.SHA256())).rstrip(b"=").decode()


def _now_json(instant: datetime) -> str:
    return instant.isoformat(timespec="seconds").replace("+00:00", "Z")


class WorkloadFixture:
    def __init__(self, path: Path, monkeypatch: pytest.MonkeyPatch):
        self.options = ManagedIdentityOptions(
            issuer_url=ISSUER,
            audience=AUDIENCE,
            certificate_path=str(path / "client.pem"),
            private_key_path=str(path / "client-key.pem"),
        )
        self.fingerprint = _write_identity(self.options)
        self.requests: list[tuple[httpx.Request, Any]] = []
        self.reply_claims: dict[str, Any] = {}
        self.issuer_status = 200
        self.api_status = 200
        self.bootstrap_token = False
        self.issuer_error = False
        self.access_token = ""
        self.issued = 0
        self.pending_issuance: asyncio.Event | None = None
        client_type = httpx.AsyncClient

        def client(**kwargs: Any) -> httpx.AsyncClient:
            context = kwargs.get("verify")
            if isinstance(context, ssl.SSLContext):
                assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
                assert kwargs["trust_env"] is False
            return client_type(
                **kwargs,
                transport=httpx.MockTransport(lambda request: self.dispatch(request, context)),
            )

        monkeypatch.setattr(httpx, "AsyncClient", client)
        monkeypatch.setenv("MISO_CONTROLLER_URL", CONTROLLER)
        monkeypatch.setenv("MISO_CLIENTID", CLIENT_ID)
        monkeypatch.delenv("MISO_CLIENTSECRET", raising=False)

    def client(self) -> MisoClient:
        return MisoClient(
            MisoClientConfig(
                controller_url=CONTROLLER,
                client_id=CLIENT_ID,
                managed_identity=True,
                managed_identity_options=self.options,
            )
        )

    async def dispatch(self, request: httpx.Request, context: Any) -> httpx.Response:
        self.requests.append((request, context))
        assert not request.headers.get_list("x-client-token")
        assert not request.headers.get_list("x-client-secret")
        assert not request.headers.get_list("x-client-id")
        if request.url.host == httpx.URL(ISSUER).host:
            return await self.issue(request)
        if request.url.path == "/miso/api/v1/auth/bootstrap":
            now = datetime.now(UTC)
            data: dict[str, Any] = {
                "protocolVersion": 1,
                "issuedAt": _now_json(now),
                "context": {
                    "installationId": "fixture",
                    "environmentId": "test",
                    "applicationId": "managed",
                },
                "configuration": {"TEST_CONFIGURATION": "synthetic-config"},
                "refreshAfter": _now_json(now + timedelta(seconds=120)),
                "expiresAt": _now_json(now + timedelta(seconds=900)),
            }
            if self.bootstrap_token:
                data["clientToken"] = "synthetic-leaked-token"
            return httpx.Response(self.api_status, json={"success": True, "data": data})
        if self.api_status != 200:
            return httpx.Response(
                self.api_status,
                json={"detail": f"sensitive response {self.access_token}"},
                headers={"Location": "https://outside.example/redirected"},
            )
        return httpx.Response(200, json={"ok": True})

    async def issue(self, request: httpx.Request) -> httpx.Response:
        self.issued += 1
        fingerprint = self.fingerprint
        assert request.url.path == ISSUER_PATH
        assert request.method == "POST"
        assert not request.headers.get_list("authorization")
        assert parse_qs(request.content.decode()) == {
            key: [value] for key, value in CONTRACT["acquisition"]["request"]["form"].items()
        }
        assert request.headers["content-type"] == CONTRACT["acquisition"]["request"]["contentType"]
        if self.issuer_error:
            raise httpx.ConnectError("synthetic TLS verification failure", request=request)
        if self.pending_issuance is not None:
            await self.pending_issuance.wait()
        if self.issuer_status != 200:
            return httpx.Response(
                self.issuer_status,
                text="sensitive issuer diagnostic",
                headers={"Location": "https://outside.example/redirected"},
            )
        self.access_token = jwt.encode(
            {
                "iss": ISSUER,
                "azp": CLIENT_ID,
                "aud": [AUDIENCE],
                "cnf": {"x5t#S256": fingerprint},
                "exp": int(time.time()) + 300,
                **self.reply_claims,
            },
            "synthetic signing key used only in unit fixtures",
            algorithm="HS256",
        )
        return httpx.Response(
            200,
            json={"access_token": self.access_token, "token_type": "Bearer", "expires_in": 300},
        )


@pytest.fixture
def workload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WorkloadFixture:
    return WorkloadFixture(tmp_path, monkeypatch)


@pytest.mark.asyncio
async def test_protected_transport_shares_cache_and_certificate(workload: WorkloadFixture) -> None:
    client = workload.client()
    try:
        workload.pending_issuance = asyncio.Event()
        requests = [
            asyncio.create_task(client.http_client.get("/api/v1/auth/roles")) for _ in range(8)
        ]
        await asyncio.sleep(0)
        workload.pending_issuance.set()
        assert await asyncio.gather(*requests) == [{"ok": True}] * len(requests)
        assert workload.issued == 1
        _, issuer_context = workload.requests[0]
        receiver_requests = [
            (request, context)
            for request, context in workload.requests[1:]
            if request.url.path != "/miso/api/v1/logs"
        ]
        assert len(receiver_requests) == len(requests)
        for request, receiver_context in receiver_requests:
            assert request.headers.get_list("authorization") == ["Bearer " + workload.access_token]
            assert request.url == CONTROLLER + "/api/v1/auth/roles"
            assert receiver_context is issuer_context
            assert not any("tenant" in name for name in request.headers)
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_expiry_and_certificate_rotation_use_new_grants(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = workload.client()
    try:
        clock = time.monotonic
        offset = 0.0
        monkeypatch.setattr(time, "monotonic", lambda: clock() + offset)
        await client.http_client.get("/roles")
        first_context = workload.requests[-1][1]
        offset = 290
        await client.http_client.get("/roles")
        assert workload.issued == 2
        assert workload.requests[-1][1] is first_context
        workload.fingerprint = _write_identity(workload.options)
        await client.http_client.get("/roles")
        assert workload.issued == 3
        assert workload.requests[-1][1] is workload.requests[-2][1]
        assert workload.requests[-1][1] is not first_context
        Path(workload.options.private_key_path).unlink()
        with pytest.raises(AuthenticationError, match="credentials are unavailable"):
            await client.http_client.get("/roles")
        assert workload.issued == 3
    finally:
        await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claims",
    [
        {"aud": "foreign-service"},
        {"azp": "other-application"},
        {"cnf": {"x5t#S256": "wrong-certificate"}},
        {"iss": "https://other.example/realms/workloads"},
        {"exp": 0},
    ],
)
async def test_inconsistent_issuer_token_is_never_forwarded(
    workload: WorkloadFixture, claims: dict[str, Any]
) -> None:
    client = workload.client()
    workload.reply_claims = claims
    try:
        with pytest.raises(AuthenticationError, match="invalid grant"):
            await client.http_client.get("/roles")
        assert len(workload.requests) == 1
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_external_user_and_anonymous_never_mint_or_attach_managed_grant(
    workload: WorkloadFixture,
) -> None:
    client = workload.client()
    try:
        await client.http_client.get(
            "https://outside.example/data", headers={"X-Client-Token": "legacy"}
        )
        await client.http_client.get("/user", headers={"Authorization": "Bearer human"})
        await client.http_client.get("/user", headers={"Cookie": "miso_session=synthetic"})
        await client.http_client.get(
            "/login", anonymous=True, headers={"Authorization": "Bearer human", "Cookie": "human"}
        )
        assert workload.issued == 0
        assert [req.headers.get("authorization") for req, _ in workload.requests] == [
            None,
            "Bearer human",
            None,
            None,
        ]
        assert [req.headers.get("cookie") for req, _ in workload.requests] == [
            None,
            None,
            "miso_session=synthetic",
            None,
        ]
    finally:
        await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    [
        "https://controller.example/foreign/roles",
        "https://controller.example/miso-other/roles",
        "/../foreign/roles",
        "https://controller.example/miso/%2e%2e/foreign/roles",
        "/%252e%252e/foreign/roles",
        "/%2f/foreign/roles",
    ],
)
async def test_controller_base_path_rejects_foreign_receivers(
    workload: WorkloadFixture, target: str
) -> None:
    client = workload.client()
    try:
        with pytest.raises(BootstrapError, match="untrusted-request-target"):
            await client.http_client.get(target)
        assert workload.requests == []
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_managed_denials_and_redirects_never_replay_with_another_principal(
    workload: WorkloadFixture,
) -> None:
    client = workload.client()
    try:
        workload.api_status = 403
        strategy = AuthStrategy(methods=["bearer", "client-token"], bearerToken="human")
        with pytest.raises(MisoClientError):
            await client.http_client.request_with_auth_strategy("GET", "/roles", strategy)
        assert workload.issued == 0
        assert len(workload.requests) == 1
        workload.api_status = 302
        with pytest.raises(MisoClientError) as raised:
            await client.http_client.get("/roles", follow_redirects=True)
        assert workload.issued == 1
        assert len(workload.requests) == 3
        assert workload.access_token not in str(raised.value)
    finally:
        await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [302, 401, 403, 503])
async def test_issuer_redirects_and_errors_do_not_leak_or_fall_back(
    workload: WorkloadFixture, status: int
) -> None:
    client = workload.client()
    workload.issuer_status = status
    try:
        with pytest.raises(AuthenticationError, match="grant failed") as raised:
            await client.http_client.get("/roles")
        assert raised.value.status_code == status
        assert "sensitive issuer diagnostic" not in str(raised.value)
        assert len(workload.requests) == 1
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_issuer_network_errors_are_safe(workload: WorkloadFixture) -> None:
    client = workload.client()
    workload.issuer_error = True
    try:
        with pytest.raises(AuthenticationError, match="issuer is unavailable") as raised:
            await client.http_client.get("/roles")
        assert "synthetic TLS verification failure" not in str(raised.value)
        assert len(workload.requests) == 1
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_configuration_bootstrap_reuses_workload_transport(workload: WorkloadFixture) -> None:
    runtime = await init_secrets(managed_identity=True, managed_identity_options=workload.options)
    try:
        assert runtime.secrets.require("TEST_CONFIGURATION") == "synthetic-config"
        await runtime.refresh()
        await runtime.client.http_client.get("/roles")
        assert workload.issued == 1
        assert workload.requests[1][0].url == CONTROLLER + "/api/v1/auth/bootstrap"
        for request, context in workload.requests[1:]:
            assert context is workload.requests[0][1]
            assert request.headers.get("authorization") == "Bearer " + workload.access_token
        with pytest.raises(AuthenticationError):
            await runtime.client.get_environment_token()
        with pytest.raises(AuthenticationError):
            await runtime.client.validate_client_token("synthetic")
        with pytest.raises(BootstrapError, match="token-unavailable"):
            await runtime.get_token()
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_managed_bootstrap_rejects_legacy_token_response(workload: WorkloadFixture) -> None:
    workload.bootstrap_token = True
    with pytest.raises(BootstrapError, match="protocol-error") as raised:
        await init_secrets(managed_identity=True, managed_identity_options=workload.options)
    assert "synthetic-leaked-token" not in str(raised.value)


@pytest.mark.asyncio
async def test_extra_tenant_claim_does_not_change_api_context(workload: WorkloadFixture) -> None:
    workload.reply_claims = {"tenantId": "irrelevant-tenant"}
    client = workload.client()
    try:
        await client.http_client.get("/roles")
        request, _ = workload.requests[-1]
        assert not any("tenant" in name for name in request.headers)
        assert "irrelevant-tenant" not in str(request.url)
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_rotation_discards_grant_from_an_inflight_old_certificate(
    workload: WorkloadFixture,
) -> None:
    client = workload.client()
    try:
        workload.pending_issuance = asyncio.Event()
        request = asyncio.create_task(client.http_client.get("/roles"))
        for _ in range(10):
            await asyncio.sleep(0)
            if workload.issued:
                break
        assert workload.issued == 1
        workload.fingerprint = _write_identity(workload.options)
        workload.pending_issuance.set()
        with pytest.raises(AuthenticationError):
            await request
        assert all(req.url.host == httpx.URL(ISSUER).host for req, _ in workload.requests)
        assert await client.http_client.get("/roles") == {"ok": True}
        assert workload.issued == 2
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_managed_startup_rejects_missing_key_before_network(
    workload: WorkloadFixture,
) -> None:
    client = workload.client()
    Path(workload.options.private_key_path).unlink()
    with pytest.raises(AuthenticationError, match="credentials are unavailable"):
        await client.initialize()
    assert workload.requests == []


@pytest.mark.asyncio
async def test_browser_token_helpers_fail_closed(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    class HTTPException(Exception):
        def __init__(self, status_code: int, detail: dict[str, str]) -> None:
            super().__init__(detail["message"])
            self.status_code = status_code

    monkeypatch.setattr(
        "miso_client.utils.fastapi_endpoints._import_fastapi_http_exception",
        lambda: HTTPException,
    )
    client = workload.client()
    try:
        await client.initialize()
        handler = create_fastapi_client_token_endpoint(client)
        with pytest.raises(HTTPException) as raised:
            await handler(SimpleNamespace(headers={"Origin": CONTROLLER}))
        assert raised.value.status_code == 403
        assert create_flask_client_token_endpoint(client)()[1] == 403
        assert workload.requests == []
    finally:
        await client.disconnect()


def test_startup_options_only_enable_with_an_explicit_flag(workload: WorkloadFixture) -> None:
    config = MisoClientConfig(
        controller_url=CONTROLLER,
        client_id=CLIENT_ID,
        client_secret="legacy-secret",
        managed_identity_options=workload.options,
    )
    assert config.managed_identity is False
    assert "client-key" not in repr(config)
    assert "managed_identity_options" not in config.model_dump()
    invalid_options: dict[str, Any] = {"controller_url": "http://controller.example"}
    with pytest.raises(ValidationError):
        MisoClientConfig(
            client_id=CLIENT_ID,
            managed_identity=True,
            managed_identity_options=workload.options,
            **invalid_options,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        {},
        {"access_token": "invalid", "token_type": "Bearer", "expires_in": 90},
        {"access_token": "invalid", "token_type": "Basic", "expires_in": 90},
        {"access_token": "invalid", "token_type": "Bearer", "expires_in": 0},
        {"access_token": "invalid", "token_type": "Bearer", "expires_in": "90"},
    ],
)
async def test_malformed_grant_never_reaches_receiver(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any]
) -> None:
    async def malformed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=reply)

    monkeypatch.setattr(workload, "issue", malformed)
    client = workload.client()
    try:
        with pytest.raises(AuthenticationError, match="invalid grant"):
            await client.http_client.get("/roles")
        assert len(workload.requests) == 1
        assert workload.requests[0][0].url.host == httpx.URL(ISSUER).host
    finally:
        await client.disconnect()
