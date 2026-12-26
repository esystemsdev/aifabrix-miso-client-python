"""Only the internal Keycloak and controller transports may be http; all else stays https.

Each may be http only beside its public https URL, behind SSL offload: the Keycloak transport
once a public https issuer is set, the controller transport once a public https controller URL is
set. Receiver URLs and the Azure key identifier never take that exception, even then.
"""

from typing import cast

import pytest

from miso_client import ManagedIdentityConfig, MisoClientConfig
from miso_client.models.config import AuditConfig
from miso_client.utils.internal_http_client import InternalHttpClient
from miso_client.utils.managed_request import ManagedRequestAuth
from miso_client.utils.managed_token_manager import ManagedTokenManager

INTERNAL = "http://keycloak.internal:8080"
PUBLIC = "https://auth.example.test"
KEY_ID = "https://vault.example.test/keys/workload"
INTERNAL_CONTROLLER = "http://miso-controller:3000"
PUBLIC_CONTROLLER = "https://miso.example.test/miso"
# The constructor only stores the token manager; these tests never request a token.
NO_TOKENS = cast(ManagedTokenManager, None)


def offload_config(**overrides):
    values = dict(
        application_key="dataplane",
        server_url=INTERNAL,
        public_server_url=PUBLIC,
        realm="miso",
        controller_audience="miso-controller",
        receivers={"other": "https://other.example.test"},
        key_id=KEY_ID,
    )
    values.update(overrides)
    return ManagedIdentityConfig.model_validate(values)


def test_control_https_receivers_and_key_id_are_accepted_beside_an_http_transport():
    config = offload_config()
    assert config.token_endpoint.startswith(INTERNAL)
    assert config.receivers == {"other": "https://other.example.test"}
    assert config.key_id == KEY_ID


def test_an_http_receiver_is_refused_even_beside_an_http_transport():
    with pytest.raises(ValueError, match="trusted HTTPS URL"):
        offload_config(receivers={"other": "http://other.example.test"})


def test_an_http_key_id_is_refused_even_beside_an_http_transport():
    with pytest.raises(ValueError, match="trusted HTTPS URL"):
        offload_config(key_id="http://vault.example.test/keys/workload")


def test_control_an_https_controller_is_accepted():
    auth = ManagedRequestAuth(offload_config(), "https://miso.example.test/miso/", tokens=NO_TOKENS)
    assert auth.controller == "https://miso.example.test/miso"


def test_an_http_controller_is_refused_even_beside_an_http_transport():
    with pytest.raises(ValueError, match="trusted HTTPS URL"):
        ManagedRequestAuth(offload_config(), "http://miso.example.test/miso", tokens=NO_TOKENS)


def test_an_http_controller_is_accepted_beside_a_public_https_controller():
    auth = ManagedRequestAuth(
        offload_config(),
        INTERNAL_CONTROLLER + "/",
        tokens=NO_TOKENS,
        public_controller=PUBLIC_CONTROLLER,
    )
    assert auth.controller == INTERNAL_CONTROLLER


def test_an_http_controller_is_refused_beside_an_http_public_controller():
    with pytest.raises(ValueError, match="trusted HTTPS URL"):
        ManagedRequestAuth(
            offload_config(),
            INTERNAL_CONTROLLER,
            tokens=NO_TOKENS,
            public_controller="http://miso.example.test/miso",
        )


@pytest.mark.parametrize(
    "controller",
    [
        "http://user:pass@miso-controller:3000",
        "http://user@miso-controller:3000",
        "http://miso-controller:3000?x=1",
        "http://miso-controller:3000#f",
        "ftp://miso-controller:3000",
    ],
)
def test_an_untrusted_http_controller_is_refused_even_beside_a_public_https_controller(controller):
    with pytest.raises(ValueError, match="trusted HTTPS URL"):
        ManagedRequestAuth(
            offload_config(), controller, tokens=NO_TOKENS, public_controller=PUBLIC_CONTROLLER
        )


def test_control_an_https_controller_needs_no_public_controller():
    auth = ManagedRequestAuth(
        offload_config(), "https://miso.example.test", tokens=NO_TOKENS, public_controller=None
    )
    assert auth.controller == "https://miso.example.test"


def signing_client_config(public):
    return MisoClientConfig(
        controller_url=INTERNAL_CONTROLLER,
        controllerPrivateUrl=INTERNAL_CONTROLLER,
        controllerPublicUrl=public,
        client_id="fixture-workload-key",
        managed_identity=offload_config(),
        audit=AuditConfig(enabled=False),
    )


def test_the_client_pins_the_internal_http_controller_beside_a_public_https_controller():
    client = InternalHttpClient(signing_client_config(PUBLIC_CONTROLLER))
    assert client._managed_auth is not None
    assert client._managed_auth.controller == INTERNAL_CONTROLLER


@pytest.mark.parametrize("public", [None, "http://miso.example.test/miso"])
def test_the_client_refuses_an_internal_http_controller_without_a_public_https_controller(public):
    with pytest.raises(ValueError, match="trusted HTTPS URL"):
        InternalHttpClient(signing_client_config(public))
