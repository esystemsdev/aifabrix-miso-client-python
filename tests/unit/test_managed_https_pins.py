"""Only the internal Keycloak transport may be http; every other destination stays https.

The internal transport may use http behind SSL offload once a public https issuer is set. Receiver
URLs, the Azure key identifier and the controller never take that exception, even then.
"""

from typing import cast

import pytest

from miso_client import ManagedIdentityConfig
from miso_client.utils.managed_request import ManagedRequestAuth
from miso_client.utils.managed_token_manager import ManagedTokenManager

INTERNAL = "http://keycloak.internal:8080"
PUBLIC = "https://auth.example.test"
KEY_ID = "https://vault.example.test/keys/workload"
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
