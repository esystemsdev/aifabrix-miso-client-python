"""Managed sign-in names the public Keycloak host while it connects to the internal one.

Keycloak behind a proxy that trusts forwarded headers stamps its issuer from the host a request
names. A grant sent to the internal address would otherwise be judged against an issuer on the
internal host, and the public audience of the assertion would not match it. When the public and
internal hosts differ, the token grant and the JWKS read carry X-Forwarded-Host and
X-Forwarded-Proto for the public address, the same pair Miso sends on its own Keycloak calls.
The connection, the assertion audience and the token issuer check do not change.
"""

import pytest

from miso_client import ManagedIdentityConfig
from miso_client.utils.managed_token_manager import ManagedTokenManager

from . import test_managed_signed_jwt as shared

config = shared.config
issuer = shared.issuer
key_file = shared.key_file

INTERNAL = "http://keycloak.internal:8080/auth"
PUBLIC = "https://sso.example.test/auth"
FORWARDED = {"x-forwarded-host": "sso.example.test", "x-forwarded-proto": "https"}


def _config(server_url, public_server_url=None):
    return ManagedIdentityConfig(
        application_key="dataplane",
        server_url=server_url,
        public_server_url=public_server_url,
        realm="miso",
        controller_audience="miso-controller",
        receivers={"other": "https://other.example.test"},
    )


@pytest.fixture
def managed_config(request):
    return _config(*getattr(request, "param", (INTERNAL, PUBLIC)))


def _forwarded(request):
    return {
        name: value for name, value in request.headers.items() if name.startswith("x-forwarded")
    }


async def _grant(config):
    manager = ManagedTokenManager(config.signing_identity, config.client_id)
    try:
        assert await manager.get_token()
    finally:
        await manager.close()


async def test_the_grant_and_keys_name_the_public_host_but_go_internal(config, issuer):
    await _grant(config)

    keycloak = [r for r in issuer["requests"] if r.url.path.endswith(("/token", "/certs"))]
    assert {r.url.path.rsplit("/", 1)[1] for r in keycloak} == {"token", "certs"}
    for request in keycloak:
        assert str(request.url).startswith(INTERNAL + "/realms/miso/protocol/openid-connect/")
        assert _forwarded(request) == FORWARDED


@pytest.mark.parametrize(
    "managed_config",
    [
        ("https://keycloak.example.test/auth", None),
        ("https://sso.example.test/internal", PUBLIC),
        ("https://SSO.example.test:443/auth", PUBLIC),
    ],
    indirect=True,
)
async def test_one_host_sends_no_forwarded_headers(config, issuer):
    await _grant(config)

    assert issuer["requests"]
    assert all(not _forwarded(r) for r in issuer["requests"])


async def test_controller_calls_never_carry_forwarded_headers(config, issuer):
    client = await shared.internal(config, issuer)
    try:
        await client.request("GET", "/api/v1/ping")
    finally:
        await client.close()

    controller = [r for r in issuer["requests"] if r.url.host == "controller.example.test"]
    assert controller
    assert all(not _forwarded(r) for r in controller)


@pytest.mark.parametrize(
    ("server_url", "public_server_url", "headers"),
    [
        (INTERNAL, PUBLIC, FORWARDED),
        (INTERNAL, "https://SSO.Example.Test:443/auth", FORWARDED),
        (
            INTERNAL,
            "https://sso.example.test:8443/auth",
            {"X-Forwarded-Host": "sso.example.test:8443", "X-Forwarded-Proto": "https"},
        ),
        ("https://keycloak.example.test", None, {}),
        ("https://sso.example.test/a", "https://sso.example.test/b", {}),
    ],
)
def test_the_forwarded_pair_names_the_public_host_and_scheme(
    server_url, public_server_url, headers
):
    expected = {
        {"x-forwarded-host": "X-Forwarded-Host", "x-forwarded-proto": "X-Forwarded-Proto"}.get(
            name, name
        ): value
        for name, value in headers.items()
    }

    managed = _config(server_url, public_server_url)

    assert managed.public_forward_headers() == expected
    assert managed.issuer == (public_server_url or server_url).rstrip("/") + "/realms/miso"
    assert managed.token_endpoint.startswith(server_url.rstrip("/") + "/")
