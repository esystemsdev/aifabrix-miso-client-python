"""Managed identity integration through real cryptography and synthetic HTTP boundaries."""

import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt.algorithms import RSAAlgorithm

from miso_client import (
    AuthStrategy,
    ManagedIdentityConfig,
    ManagedIdentityError,
    ManagedReceiver,
    MisoClient,
    MisoClientConfig,
    load_managed_config,
)
from miso_client.models.bootstrap import BootstrapError
from miso_client.models.config import AuditConfig
from miso_client.utils import managed_signing, managed_token_manager
from miso_client.utils.bootstrap import init_secrets
from miso_client.utils.bootstrap_snapshot import parse_managed_snapshot, parse_snapshot
from miso_client.utils.environment_token import _request_environment_token
from miso_client.utils.internal_http_client import InternalHttpClient
from miso_client.utils.managed_http import ManagedHttp
from miso_client.utils.managed_signing import assertion_claims, docker_signing_key
from miso_client.utils.managed_token_manager import ManagedTokenManager

FIXTURES = Path(__file__).parents[1] / "fixtures" / "managed-identity"


def instant(seconds):
    return (
        datetime.fromtimestamp(seconds, timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def snapshot():
    now = int(time.time())
    return {
        "success": True,
        "data": {
            "protocolVersion": 1,
            "issuedAt": instant(now),
            "context": {
                "installationId": "installation",
                "applicationId": "receiver-app",
                "environmentId": "receiver-environment",
            },
            "configuration": {"BUSINESS_VALUE": "example"},
            "refreshAfter": instant(now + 120),
            "expiresAt": instant(now + 900),
        },
    }


@pytest.fixture
def key_file(tmp_path, monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    path = tmp_path / "signing-key.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    path.chmod(0o600)
    monkeypatch.setattr(managed_signing, "KEY_FILE", str(path))
    return path, key


@pytest.fixture
def managed_config():
    return ManagedIdentityConfig(
        application_key="dataplane",
        server_url="https://keycloak.example.test",
        realm="miso",
        controller_audience="miso-controller",
        receivers={"other": "https://other.example.test"},
    )


@pytest.fixture
def config(managed_config):
    return MisoClientConfig(
        controller_url="https://controller.example.test",
        client_id="fixture-workload-key",
        client_secret="retained-legacy-secret",
        managed_identity=managed_config,
        audit=AuditConfig(enabled=False),
    )


@pytest.fixture
def issuer(key_file, managed_config, monkeypatch):
    _, app_key = key_file
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = json.loads(RSAAlgorithm.to_jwk(private.public_key()))
    public.update(kid="issuer-key", alg="RS256", use="sig")
    state = {
        "requests": [],
        "status": 200,
        "policy_status": 200,
        "token_body": None,
        "snapshot": None,
        "public": public,
        "key": private,
        "app_key": app_key,
        "delay": 0,
    }

    def token(**changes):
        now = int(time.time())
        claims = {
            "iss": managed_config.issuer,
            "aud": ["miso-controller", "dataplane", "other"],
            "sub": "managed-sub",
            "azp": "fixture-workload-key",
            "typ": "Bearer",
            "iat": now,
            "exp": now + 300,
        }
        claims.update(changes)
        return jwt.encode(claims, private, algorithm="RS256", headers={"kid": "issuer-key"})

    state["token"] = token

    async def handler(request):
        state["requests"].append(request)
        if request.url.path.endswith("/certs"):
            return httpx.Response(200, json={"keys": [public]})
        if request.url.path.endswith("/openid-connect/token"):
            form = parse_qs(request.content.decode())
            assert set(form) == {
                "grant_type",
                "client_id",
                "client_assertion_type",
                "client_assertion",
            }
            assert not any(name.startswith("x-client") for name in request.headers)
            assertion = form["client_assertion"][0]
            claims = jwt.decode(
                assertion,
                state["app_key"].public_key(),
                algorithms=["ES256"],
                audience=managed_config.issuer,
            )
            assert claims["iss"] == claims["sub"] == "fixture-workload-key"
            assert claims["exp"] - claims["iat"] == 60
            if state["delay"]:
                await asyncio.sleep(state["delay"])
            return httpx.Response(
                state["status"],
                json=state["token_body"]
                or {"access_token": token(), "token_type": "Bearer", "expires_in": 300},
            )
        if request.url.path.endswith("/auth/validate"):
            fixture = json.loads((FIXTURES / "receiver-policy-contract.json").read_text())
            payload = fixture["response"]
            payload["expiresAt"] = instant(time.time() + 299)
            return httpx.Response(state["policy_status"], json={"success": True, "data": payload})
        if request.url.path.endswith("/auth/bootstrap"):
            return httpx.Response(200, json=state["snapshot"] or snapshot())
        return httpx.Response(200, json={"ok": True})

    state["handler"] = handler

    def initialize(self):
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)

    monkeypatch.setattr(ManagedHttp, "__init__", initialize)
    return state


async def internal(config, issuer):
    client = InternalHttpClient(config)
    client.client = httpx.AsyncClient(
        base_url=config.controller_url,
        transport=httpx.MockTransport(issuer["handler"]),
        trust_env=False,
    )
    return client


@pytest.mark.asyncio
async def test_real_assertion_and_shared_grant_fixture(config, issuer):
    manager = ManagedTokenManager(config.signing_identity, config.client_id)
    try:
        tokens = await asyncio.gather(*(manager.get_token() for _ in range(10)))
        assert len(set(tokens)) == 1
        grants = [r for r in issuer["requests"] if r.url.path.endswith("/token")]
        assert len(grants) == 1
        fixture = json.loads((FIXTURES / "sdk-oauth-contract.json").read_text())
        form = parse_qs(grants[0].content.decode())
        for name in ("grant_type", "client_id", "client_assertion_type"):
            assert form[name][0] == fixture["acquisition"]["request"]["form"][name]
        assert grants[0].headers["content-type"] == "application/x-www-form-urlencoded"
        key = await docker_signing_key()
        assertion = await key.sign(
            assertion_claims(config.client_id, config.managed_identity.issuer)
        )
        assert jwt.get_unverified_header(assertion)["kid"] == key.kid
        assert jwt.get_unverified_header(assertion)["alg"] == "ES256"
        await key.close()
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 302, 503])
async def test_grant_denial_never_uses_legacy(config, issuer, status):
    issuer["status"] = status
    manager = ManagedTokenManager(config.signing_identity, config.client_id)
    try:
        with pytest.raises(ManagedIdentityError):
            await manager.get_token()
        assert len(issuer["requests"]) == 1
        if status in (400, 401, 403):
            with pytest.raises(ManagedIdentityError):
                await manager.get_token()
            assert len(issuer["requests"]) == 1
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {},
        {"token_type": 5},
        {"token_type": "MAC", "access_token": "secret", "expires_in": 300},
        {"token_type": "Bearer", "access_token": "secret", "expires_in": True},
        {"token_type": "Bearer", "access_token": "secret", "expires_in": 301},
        {"token_type": "Bearer", "access_token": "secret", "expires_in": 5},
    ],
)
async def test_malformed_grants_are_sanitized(config, issuer, body):
    issuer["token_body"] = {**body, "error_description": "sensitive-value"}
    manager = ManagedTokenManager(config.signing_identity, config.client_id)
    try:
        with pytest.raises(ManagedIdentityError) as error:
            await manager.get_token()
        assert "sensitive-value" not in str(error.value)
        assert error.value.__context__ is None
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claims",
    [
        {"iss": "https://attacker"},
        {"aud": "wrong"},
        {"exp": 1},
        {"azp": "other-client"},
        {"typ": "ID"},
        {"sub": ""},
    ],
)
async def test_access_token_verification(config, issuer, claims):
    issuer["token_body"] = {
        "access_token": issuer["token"](**claims),
        "token_type": "Bearer",
        "expires_in": 300,
    }
    manager = ManagedTokenManager(config.signing_identity, config.client_id)
    try:
        with pytest.raises(ManagedIdentityError):
            await manager.get_token()
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("overlong", [False, True])
async def test_grant_lifetime_is_measured_from_issuance(config, issuer, monkeypatch, overlong):
    def clock():
        return time.time() - (0 if issuer["requests"] else 2)

    monkeypatch.setattr(
        managed_token_manager, "time", SimpleNamespace(time=clock, monotonic=time.monotonic)
    )
    manager = ManagedTokenManager(config.signing_identity, config.client_id)
    try:
        if overlong:
            issuer["token_body"] = {
                "access_token": issuer["token"](iat=int(time.time()) - 10),
                "token_type": "Bearer",
                "expires_in": 300,
            }
            with pytest.raises(ManagedIdentityError, match="token_lifetime_invalid"):
                await manager.get_token()
        else:
            assert await manager.get_token()
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_keycloak_thirty_second_token_renews_before_expiry(config, issuer, monkeypatch):
    wall = time.time()
    now = int(wall)
    issuer["token_body"] = {
        "access_token": issuer["token"](exp=now + 30),
        "token_type": "Bearer",
        "expires_in": 30,
    }
    monkeypatch.setattr(
        managed_token_manager, "time", SimpleNamespace(time=lambda: wall, monotonic=time.monotonic)
    )
    manager = ManagedTokenManager(config.signing_identity, config.client_id)
    try:
        token = await manager.get_token()
        assert await manager.get_token() == token
        assert len([r for r in issuer["requests"] if r.url.path.endswith("/token")]) == 1
        wall += 16
        await manager.get_token()
        assert len([r for r in issuer["requests"] if r.url.path.endswith("/token")]) == 2
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_expiry_and_audience_cache_isolation(config, issuer):
    manager = ManagedTokenManager(config.signing_identity, config.client_id)
    try:
        await manager.get_token()
        await manager.get_token("other")
        assert len([r for r in issuer["requests"] if r.url.path.endswith("/token")]) == 2
        manager.clear_token()
        await manager.get_token()
        assert len([r for r in issuer["requests"] if r.url.path.endswith("/token")]) == 3
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_cancellation_does_not_cancel_other_waiter(config, issuer):
    manager = ManagedTokenManager(config.signing_identity, config.client_id)
    issuer["delay"] = 0.02
    first = asyncio.create_task(manager.get_token())
    second = asyncio.create_task(manager.get_token())
    await asyncio.sleep(0.005)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await second
    await manager.close()
    with pytest.raises(ManagedIdentityError, match="closed"):
        await manager.get_token()


@pytest.mark.asyncio
async def test_request_principals_are_separate(config, issuer):
    client = await internal(config, issuer)
    try:
        await client.get("/managed")
        await client.authenticated_request("GET", "/user", "human-token")
        await client.get("/public", principal="anonymous")
        await client.get("https://other.example.test/action", receiver="other")
        calls = {r.url.path: r for r in issuer["requests"]}
        assert calls["/managed"].headers["authorization"].startswith("Bearer ")
        assert calls["/user"].headers["authorization"] == "Bearer human-token"
        assert "authorization" not in calls["/public"].headers
        assert "authorization" in calls["/action"].headers
        assert all("x-client-token" not in r.headers for r in issuer["requests"])
        assert client.client is not None
        assert "authorization" not in client.client.headers
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_managed_requests_keep_controller_ingress_prefix(config, issuer):
    config.controller_url += "/miso"
    client = await internal(config, issuer)
    try:
        await client.get("/api/v1/auth/roles?kind=app")
        await client.authenticated_request("GET", "api/v1/auth/user", "human-token")
        await client.get(config.controller_url + "/api/v1/auth/login", principal="anonymous")
        requests = [r for r in issuer["requests"] if r.url.host == "controller.example.test"]
        assert [r.url.raw_path for r in requests] == [
            b"/miso/api/v1/auth/roles?kind=app",
            b"/miso/api/v1/auth/user",
            b"/miso/api/v1/auth/login",
        ]
        assert requests[0].headers["authorization"].startswith("Bearer ")
        assert requests[1].headers["authorization"] == "Bearer human-token"
        assert "authorization" not in requests[2].headers
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"headers": {"X-Client-Token": "bad"}},
        {"headers": {"Authorization": "Bearer bad"}},
        {
            "principal": "bearer",
            "headers": [("Authorization", "Bearer one"), ("authorization", "Bearer two")],
        },
        {"principal": "bearer", "headers": {"Authorization": "Bearer one, Bearer two"}},
        {"headers": {"Cookie": "session=bad"}},
        {"auth": ("user", "secret")},
        {"principal": "legacy"},
    ],
)
async def test_conflicting_managed_credentials_rejected_before_grant(config, issuer, kwargs):
    client = await internal(config, issuer)
    try:
        with pytest.raises(ManagedIdentityError):
            await client.get("/test", **kwargs)
        assert not issuer["requests"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_untrusted_receiver_and_user_strategy_no_fallback(config, issuer):
    client = await internal(config, issuer)
    try:
        for url in ("https://evil.example/", "//evil.example/"):
            with pytest.raises(ManagedIdentityError):
                await client.get(url, receiver="other")
        with pytest.raises(ManagedIdentityError, match="untrusted_request_target"):
            await client.authenticated_request("GET", "https://external.example/test", "user")
        with pytest.raises(ManagedIdentityError):
            await client.authenticated_request("GET", "/test", "user", auth_strategy=AuthStrategy())
        assert not issuer["requests"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_receiver_policy_and_cache(config, issuer):
    client = MisoClient(config)
    receiver = ManagedReceiver(client, "receiver-app", "receiver-environment")
    try:
        token = issuer["token"]()
        policy = await receiver.authorize(token, "users:sync")
        policy.permissions.clear()
        assert (await receiver.authorize(token, "users:sync")).permissions == ["users:sync"]
        assert len([r for r in issuer["requests"] if r.url.path.endswith("/validate")]) == 1
        with pytest.raises(ManagedIdentityError, match="permission_denied"):
            await receiver.authorize(token, "admin")
        with pytest.raises(ManagedIdentityError):
            await receiver.verify(issuer["token"](aud="elsewhere"))
        with pytest.raises(ManagedIdentityError):
            ManagedReceiver(client, "receiver-app", "receiver-environment", 61)
    finally:
        await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 503])
async def test_receiver_policy_denials(config, issuer, status):
    client = MisoClient(config)
    issuer["policy_status"] = status
    try:
        with pytest.raises(ManagedIdentityError):
            await ManagedReceiver(client, "receiver-app", "receiver-environment").verify(
                issuer["token"]()
            )
    finally:
        await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["/certs", "/token", "/validate"])
async def test_receiver_invalidation_during_network_wait(config, issuer, during):
    active = True

    def guard():
        if not active:
            raise BootstrapError("snapshot-expired")

    async def expire(request):
        nonlocal active
        response = await issuer["handler"](request)
        if request.url.path.endswith(during):
            active = False
        return response

    config.runtime_guard = guard
    client = MisoClient(config)
    manager = client.http_client.get_internal_client().managed_tokens
    assert manager is not None
    await manager.transport.client.aclose()
    manager.transport.client = httpx.AsyncClient(transport=httpx.MockTransport(expire))
    try:
        receiver = ManagedReceiver(client, "receiver-app", "receiver-environment")
        with pytest.raises(BootstrapError, match="snapshot-expired"):
            await receiver.verify(issuer["token"]())
        assert not receiver._cache
        if during != "/validate":
            assert not any(r.url.path.endswith("/validate") for r in issuer["requests"])
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_wrong_receiver_binding(config, issuer):
    client = MisoClient(config)
    try:
        with pytest.raises(ManagedIdentityError):
            await ManagedReceiver(client, "other-app", "receiver-environment").verify(
                issuer["token"]()
            )
    finally:
        await client.disconnect()


def test_exact_managed_and_legacy_snapshot_schemas():
    body = snapshot()
    parsed = parse_managed_snapshot(json.dumps(body).encode(), time.time())
    assert parsed.configuration["BUSINESS_VALUE"].get_secret_value() == "example"
    with pytest.raises(BootstrapError):
        parse_snapshot(json.dumps(body).encode(), time.time())
    body["data"]["clientToken"] = "private"
    with pytest.raises(BootstrapError):
        parse_managed_snapshot(json.dumps(body).encode(), time.time())


@pytest.mark.asyncio
async def test_managed_bootstrap_has_independent_configuration(config, issuer):
    broker = httpx.AsyncClient(transport=httpx.MockTransport(issuer["handler"]), trust_env=False)
    runtime = await init_secrets(config=config, http_client=broker)
    try:
        assert runtime.secrets.require("BUSINESS_VALUE") == "example"
        assert runtime.client.config.application_token_provider is None
        assert runtime.context is not None
        assert runtime.context.applicationId == "receiver-app"
        assert all("x-client-token" not in r.headers for r in issuer["requests"])
        before = runtime.context
        assert await runtime.get_token()
        await runtime.client.get_environment_token()
        assert runtime.context == before
    finally:
        await runtime.close()
        await broker.aclose()
    with pytest.raises(BootstrapError):
        runtime.secrets.get("BUSINESS_VALUE")


@pytest.mark.asyncio
async def test_missing_key_fails_startup_without_legacy(config, issuer, key_file):
    key_file[0].unlink()
    client = MisoClient(config)
    try:
        with pytest.raises(ManagedIdentityError, match="signing_key_missing"):
            await client.initialize()
        assert not issuer["requests"]
    finally:
        await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [0o644, 0o400, 0o777])
async def test_unsafe_key_permissions_fail(key_file, mode):
    key_file[0].chmod(mode)
    with pytest.raises(ManagedIdentityError, match="signing_key_invalid"):
        await docker_signing_key()


@pytest.mark.asyncio
async def test_browser_helper_never_returns_managed_token(config, issuer, monkeypatch):
    client = MisoClient(config)
    legacy = AsyncMock(return_value="legacy-browser-token")
    monkeypatch.setattr(
        "miso_client.utils.environment_token.ClientTokenManager.get_client_token", legacy
    )
    try:
        assert await _request_environment_token(client) == "legacy-browser-token"
        assert not issuer["requests"]
        client.config.client_secret = None
        with pytest.raises(Exception, match="legacy_browser_credentials_missing"):
            await _request_environment_token(client)
    finally:
        await client.disconnect()


def test_environment_loading_is_explicit(monkeypatch, caplog):
    for key, value in {
        "MISO_CLIENTID": "primary-key",
        "MISO_CLIENT_ID": "alias",
        "MISO_CLIENTSECRET": "private-value",
        "KEYCLOAK_SERVER_URL": "https://keycloak.example.test",
        "KEYCLOAK_REALM": "miso",
        "KEYCLOAK_CLIENT_ID": "miso-controller",
    }.items():
        monkeypatch.setenv(key, value)
    config = load_managed_config("dataplane")
    assert config.signing_identity is not None
    assert config.signing_identity.application_key == "dataplane"
    assert config.client_id == "primary-key"
    assert "MISO_CLIENTSECRET" in caplog.text and "private-value" not in caplog.text


@pytest.mark.parametrize(
    "url",
    [
        "http://issuer/",
        "https://user:secret@issuer",
        "https://issuer/?token=x",
        "https://issuer/#fragment",
    ],
)
def test_untrusted_issuer_configuration(url):
    with pytest.raises(ValueError):
        ManagedIdentityConfig(
            application_key="app", server_url=url, realm="miso", controller_audience="miso"
        )


@pytest.mark.asyncio
async def test_key_rotation_after_denial_reloads_once(config, issuer, key_file):
    manager = ManagedTokenManager(config.signing_identity, config.client_id)
    original_handler = issuer["handler"]
    attempts = 0

    async def rotating(request):
        nonlocal attempts
        if request.url.path.endswith("/openid-connect/token"):
            attempts += 1
            if attempts == 1:
                replacement = ec.generate_private_key(ec.SECP256R1())
                key_file[0].write_bytes(
                    replacement.private_bytes(
                        serialization.Encoding.PEM,
                        serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption(),
                    )
                )
                issuer["app_key"] = replacement
                return httpx.Response(401)
        return await original_handler(request)

    await manager.transport.client.aclose()
    manager.transport.client = httpx.AsyncClient(transport=httpx.MockTransport(rotating))
    try:
        assert await manager.get_token()
        assert attempts == 2
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_stale_refresh_cannot_repopulate_cache(config, issuer):
    manager = ManagedTokenManager(config.signing_identity, config.client_id)
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked(request):
        if request.url.path.endswith("/token"):
            started.set()
            await release.wait()
        return await issuer["handler"](request)

    await manager.transport.client.aclose()
    manager.transport.client = httpx.AsyncClient(transport=httpx.MockTransport(blocked))
    task = asyncio.create_task(manager.get_token())
    await started.wait()
    manager.clear_token()
    release.set()
    with pytest.raises(ManagedIdentityError, match="invalidated"):
        await task
    assert not manager._cache
    await manager.close()


@pytest.mark.asyncio
async def test_unknown_jwks_kid_refresh_is_bounded(config, issuer):
    manager = ManagedTokenManager(config.signing_identity, config.client_id)
    try:
        token = issuer["token"]()
        await manager.verifier.verify(token, "dataplane")
        claims = jwt.decode(token, options={"verify_signature": False})
        for kid in ("unknown-1", "unknown-2"):
            unknown = jwt.encode(claims, issuer["key"], algorithm="RS256", headers={"kid": kid})
            with pytest.raises(ManagedIdentityError):
                await manager.verifier.verify(unknown, "dataplane")
        assert len([r for r in issuer["requests"] if r.url.path.endswith("/certs")]) == 1
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_defaults_and_cookies_cannot_leak_across_principals(config, issuer):
    client = await internal(config, issuer)
    assert client.client is not None
    client.client.headers["Authorization"] = "Bearer default-secret"
    client.client.headers["x-client-token"] = "default-legacy"
    client.client.cookies.set("miso_access_token", "cookie-secret")
    try:
        await client.post("/action", {"test": True}, principal="anonymous")
        call = issuer["requests"][-1]
        assert not {"authorization", "cookie", "x-client-token"}.intersection(call.headers)
        assert json.loads(call.content) == {"test": True}
        with pytest.raises(ManagedIdentityError):
            await client.get("/action", cookies={"session": "bad"})
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_receiver_policy_expires_and_revocation_is_observed(config, issuer):
    client = MisoClient(config)
    receiver = ManagedReceiver(client, "receiver-app", "receiver-environment")
    token = issuer["token"]()
    try:
        await receiver.verify(token)
        assert receiver._cache
        key = next(iter(receiver._cache))
        policy, _, _ = receiver._cache[key]
        receiver._cache[key] = (policy, time.time() + 60, time.monotonic() - 1)
        issuer["policy_status"] = 403
        with pytest.raises(ManagedIdentityError):
            await receiver.verify(token)
        assert not receiver._cache
    finally:
        await client.disconnect()
    with pytest.raises(ManagedIdentityError, match="closed"):
        await receiver.verify(token)


@pytest.mark.asyncio
async def test_managed_anonymous_login_does_not_acquire_token(config, issuer, key_file):
    client = MisoClient(config)
    internal_client = client.http_client.get_internal_client()
    internal_client.client = httpx.AsyncClient(
        base_url=config.controller_url, transport=httpx.MockTransport(issuer["handler"])
    )
    key_file[0].unlink()
    try:
        # The synthetic reply lacks login fields, but the outgoing request must be anonymous.
        try:
            await client.api_client.auth.login("https://app.example/callback")
        except ValueError:
            pass
        assert issuer["requests"]
        assert all("authorization" not in request.headers for request in issuer["requests"])
        assert not any(request.url.path.endswith("/token") for request in issuer["requests"])
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_azure_signer_uses_resolved_version_and_managed_identity(managed_config, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.utils import Prehashed, decode_dss_signature

    from miso_client.utils import managed_signing_azure

    key = ec.generate_private_key(ec.SECP256R1())
    numbers = key.public_key().public_numbers()
    public = SimpleNamespace(
        kty="EC",
        crv="P-256",
        d=None,
        x=numbers.x.to_bytes(32, "big"),
        y=numbers.y.to_bytes(32, "big"),
    )
    reference = "https://app.vault.azure.net/keys/signing"
    resolved = SimpleNamespace(
        id=reference + "/version-2", key=public, properties=SimpleNamespace(enabled=True)
    )

    def context(value):
        value.__aenter__ = AsyncMock(return_value=value)
        value.__aexit__ = AsyncMock(return_value=None)
        return value

    credential = context(MagicMock())
    keys = context(MagicMock())
    keys.get_key = AsyncMock(return_value=resolved)
    crypto = context(MagicMock())

    async def sign(algorithm, digest):
        assert algorithm == "ES256"
        r, s = decode_dss_signature(key.sign(digest, ec.ECDSA(Prehashed(hashes.SHA256()))))
        return SimpleNamespace(signature=r.to_bytes(32, "big") + s.to_bytes(32, "big"))

    crypto.sign = AsyncMock(side_effect=sign)
    identity_factory, key_factory, crypto_factory = (
        MagicMock(return_value=credential),
        MagicMock(return_value=keys),
        MagicMock(return_value=crypto),
    )
    modules = {
        "azure.identity.aio": SimpleNamespace(ManagedIdentityCredential=identity_factory),
        "azure.keyvault.keys.aio": SimpleNamespace(KeyClient=key_factory),
        "azure.keyvault.keys.crypto.aio": SimpleNamespace(CryptographyClient=crypto_factory),
        "azure.keyvault.keys.crypto": SimpleNamespace(
            SignatureAlgorithm=SimpleNamespace(es256="ES256")
        ),
    }
    monkeypatch.setattr(
        managed_signing_azure.importlib, "import_module", lambda name: modules[name]
    )
    config = managed_config.model_copy(
        update={"key_id": reference, "azure_client_id": "own-identity"}
    )
    signer = await managed_signing_azure.azure_signing_key(config)
    try:
        assertion = await signer.sign(assertion_claims("own-client", config.issuer))
        assert (
            jwt.decode(assertion, key.public_key(), algorithms=["ES256"], audience=config.issuer)[
                "sub"
            ]
            == "own-client"
        )
        identity_factory.assert_called_once_with(client_id="own-identity")
        crypto_factory.assert_called_once_with(reference + "/version-2", credential)
        keys.get_key.assert_awaited_once_with("signing")
    finally:
        await signer.close()
    credential.__aexit__.assert_awaited_once()
    resolved.properties.enabled = False
    with pytest.raises(ManagedIdentityError, match="signing_key_missing"):
        await managed_signing_azure.azure_signing_key(config)


@pytest.mark.asyncio
async def test_azure_missing_dependency_has_no_file_fallback(managed_config, key_file, monkeypatch):
    from miso_client.utils import managed_signing_azure

    def missing(name):
        raise ImportError("sensitive-path")

    monkeypatch.setattr(managed_signing_azure.importlib, "import_module", missing)
    with pytest.raises(ManagedIdentityError, match="azure_signing_dependency_missing") as error:
        await managed_signing.resolve_signing_key(
            managed_config.model_copy(update={"key_id": "https://app.vault.azure.net/keys/signing"})
        )
    assert error.value.__context__ is None


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"[]", b'{"secret":', b'"sensitive"', b"x" * (1024 * 1024 + 1)])
async def test_managed_json_transport_bounds_and_redaction(body):
    transport = ManagedHttp()
    await transport.client.aclose()
    transport.client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body))
    )
    try:
        with pytest.raises(ManagedIdentityError, match="managed_response_invalid") as error:
            await transport.json("GET", "https://example.test")
        assert error.value.__context__ is None
    finally:
        await transport.close()


@pytest.mark.asyncio
async def test_managed_network_error_does_not_expose_request_or_secret():
    transport = ManagedHttp()
    await transport.client.aclose()

    def fail(request):
        raise httpx.ConnectError("sensitive-value", request=request)

    transport.client = httpx.AsyncClient(transport=httpx.MockTransport(fail))
    try:
        with pytest.raises(ManagedIdentityError) as error:
            await transport.json(
                "POST", "https://example.test", data={"client_assertion": "secret"}
            )
        assert "sensitive-value" not in str(error.value)
        assert error.value.__context__ is None
    finally:
        await transport.close()


@pytest.mark.parametrize(
    "key,value",
    [
        ("MISO_CLIENT_KEY_ID", "reference"),
        ("APP_PRIVATE_KEY", "secret"),
        ("APP_SETTING", "-----BEGIN PRIVATE KEY-----\nsecret"),
        ("APP_SETTING", "kv://managed-identity-app-" + "a" * 64),
    ],
)
def test_managed_snapshot_rejects_authentication_material(key, value):
    body = snapshot()
    body["data"]["configuration"][key] = value
    with pytest.raises(BootstrapError):
        parse_managed_snapshot(json.dumps(body).encode(), time.time())


@pytest.mark.asyncio
async def test_managed_receiver_no_forged_cache_hit(config, issuer):
    client = MisoClient(config)
    receiver = ManagedReceiver(client, "receiver-app", "receiver-environment")
    try:
        token = issuer["token"]()
        await receiver.verify(token)
        claims = jwt.decode(token, options={"verify_signature": False})
        forged = jwt.encode(
            claims,
            rsa.generate_private_key(public_exponent=65537, key_size=2048),
            algorithm="RS256",
            headers={"kid": "issuer-key"},
        )
        with pytest.raises(ManagedIdentityError):
            await receiver.verify(forged)
        assert len([r for r in issuer["requests"] if r.url.path.endswith("/validate")]) == 1
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_runtime_invalidation_during_grant_cannot_dispatch(config, issuer):
    client = await internal(config, issuer)
    active = True

    def guard():
        if not active:
            raise BootstrapError("snapshot-expired")

    client.config.runtime_guard = guard
    assert client.managed_tokens is not None
    await client.managed_tokens.transport.client.aclose()

    async def expire(request):
        nonlocal active
        response = await issuer["handler"](request)
        if request.url.path.endswith("/token"):
            active = False
        return response

    client.managed_tokens.transport.client = httpx.AsyncClient(
        transport=httpx.MockTransport(expire)
    )
    try:
        with pytest.raises(BootstrapError, match="snapshot-expired"):
            await client.get("/protected")
        assert not any(request.url.path == "/protected" for request in issuer["requests"])
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_acquisition_has_total_budget_without_legacy_retry(config, issuer, monkeypatch):
    monkeypatch.setattr(managed_token_manager, "ACQUISITION_SECONDS", 0.01)
    manager = ManagedTokenManager(config.signing_identity, config.client_id)

    async def never_returns(request):
        await asyncio.Event().wait()
        return httpx.Response(200)

    await manager.transport.client.aclose()
    manager.transport.client = httpx.AsyncClient(transport=httpx.MockTransport(never_returns))
    try:
        with pytest.raises(ManagedIdentityError, match="managed_acquisition_timeout") as error:
            await manager.get_token()
        assert error.value.__context__ is None
        assert not manager._cache
    finally:
        await manager.close()
