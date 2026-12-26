"""Managed identity reaches Keycloak through an internal address behind SSL offload.

With SSL offload the internal side of Keycloak is plain http, while the issuer the tokens name is
the public https address. KEYCLOAK_SERVER_URL is the internal transport (token grant and JWKS) and
KEYCLOAK_PUBLIC_SERVER_URL the public issuer. The internal transport may be http only when a public
https issuer is configured; the assertion audience and the token issuer check stay public.
"""

import pytest

from miso_client import ManagedIdentityConfig, ManagedIdentityError, load_managed_config
from miso_client.utils.managed_token_manager import ManagedTokenManager

from . import test_managed_signed_jwt as shared

# Reuse the shared managed identity fixtures; managed_config below overrides the URLs.
config = shared.config
issuer = shared.issuer
key_file = shared.key_file

INTERNAL = "http://keycloak.internal:8080"
PUBLIC = "https://auth.example.test"


@pytest.fixture
def managed_config():
    return ManagedIdentityConfig(
        application_key="dataplane",
        server_url=INTERNAL,
        public_server_url=PUBLIC,
        realm="miso",
        controller_audience="miso-controller",
        receivers={"other": "https://other.example.test"},
    )


def test_the_internal_transport_may_be_http_and_the_issuer_stays_public(managed_config):
    assert managed_config.token_endpoint == INTERNAL + "/realms/miso/protocol/openid-connect/token"
    assert managed_config.jwks_endpoint == INTERNAL + "/realms/miso/protocol/openid-connect/certs"
    assert managed_config.issuer == PUBLIC + "/realms/miso"


async def test_the_grant_and_keys_go_internal_and_the_audience_stays_public(config, issuer):
    # The issuer fixture decodes the assertion with the public issuer as its audience.
    manager = ManagedTokenManager(config.signing_identity, config.client_id)
    try:
        assert await manager.get_token()
    finally:
        await manager.close()

    urls = [str(request.url) for request in issuer["requests"]]
    assert INTERNAL + "/realms/miso/protocol/openid-connect/token" in urls
    assert INTERNAL + "/realms/miso/protocol/openid-connect/certs" in urls
    assert not any(url.startswith(PUBLIC) for url in urls)


async def test_a_token_naming_the_internal_issuer_is_still_refused(config, issuer):
    issuer["token_body"] = {
        "access_token": issuer["token"](iss=INTERNAL + "/realms/miso"),
        "token_type": "Bearer",
        "expires_in": 300,
    }
    manager = ManagedTokenManager(config.signing_identity, config.client_id)
    try:
        with pytest.raises(ManagedIdentityError) as raised:
            await manager.get_token()
    finally:
        await manager.close()

    assert raised.value.code == "token_issuer_mismatch"


def test_http_is_refused_for_the_public_issuer():
    with pytest.raises(ValueError):
        ManagedIdentityConfig(
            application_key="app",
            server_url="https://keycloak.internal",
            public_server_url="http://auth.example.test",
            realm="miso",
            controller_audience="miso",
        )


def test_without_a_public_issuer_the_server_url_must_stay_https():
    with pytest.raises(ValueError):
        ManagedIdentityConfig(
            application_key="app", server_url=INTERNAL, realm="miso", controller_audience="miso"
        )


@pytest.mark.parametrize(
    "url",
    [
        "ftp://keycloak.internal",
        "http://user:secret@keycloak.internal",
        "http://keycloak.internal/?token=x",
        "http://keycloak.internal/#fragment",
        "http:///no-host",
    ],
)
def test_an_internal_http_address_is_still_checked(url):
    with pytest.raises(ValueError):
        ManagedIdentityConfig(
            application_key="app",
            server_url=url,
            public_server_url=PUBLIC,
            realm="miso",
            controller_audience="miso",
        )


def test_the_environment_settings_select_internal_transport_and_public_issuer(monkeypatch):
    for name, value in {
        "KEYCLOAK_SERVER_URL": INTERNAL,
        "KEYCLOAK_PUBLIC_SERVER_URL": PUBLIC,
        "KEYCLOAK_REALM": "miso",
        "KEYCLOAK_CLIENT_ID": "miso-controller",
        "MISO_CONTROLLER_URL": "https://controller.example.test",
        "MISO_CLIENTID": "fixture-workload-key",
    }.items():
        monkeypatch.setenv(name, value)

    managed = load_managed_config("dataplane").managed_identity

    assert isinstance(managed, ManagedIdentityConfig)
    assert managed.token_endpoint.startswith(INTERNAL + "/")
    assert managed.issuer == PUBLIC + "/realms/miso"
