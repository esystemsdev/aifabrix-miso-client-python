"""An application opts in to one fixed private-credential binding; every other one stays refused.

Miso delivers the Dataplane's CERTIFICATE_PRIVATE_KEY in its managed snapshot. The SDK refuses a
private key in a snapshot by default, so a Miso misdelivery is still caught for every application
that did not ask for this one name.
"""

import json
import time
from types import SimpleNamespace

import pytest

from miso_client.models.bootstrap import BootstrapError
from miso_client.models.config import ManagedIdentityConfig, MisoClientConfig
from miso_client.utils import bootstrap, bootstrap_snapshot
from miso_client.utils.bootstrap_runtime import SecretsRuntime
from miso_client.utils.bootstrap_snapshot import parse_managed_snapshot
from tests.unit.test_managed_signed_jwt import snapshot

NAME = "CERTIFICATE_PRIVATE_KEY"
PEM = "-----BEGIN PRIVATE KEY-----\nMIIfixture\n-----END PRIVATE KEY-----"
REFERENCE = "kv://managed-identity-app-" + "a" * 64
PEM_HEADERS = [
    "-----BEGIN PRIVATE KEY-----",
    "-----BEGIN RSA PRIVATE KEY-----",
    "-----BEGIN EC PRIVATE KEY-----",
    "-----BEGIN ENCRYPTED PRIVATE KEY-----",
    "-----BEGIN OPENSSH PRIVATE KEY-----",
]


def body(configuration):
    value = snapshot()
    value["data"]["configuration"] = configuration
    return json.dumps(value).encode()


def parse(configuration, allowed=None):
    if allowed is None:
        return parse_managed_snapshot(body(configuration), time.time())
    return parse_managed_snapshot(
        body(configuration), time.time(), allowed_private_bindings=frozenset(allowed)
    )


def test_the_sdk_offers_exactly_one_binding():
    assert getattr(bootstrap_snapshot, "ALLOWED_PRIVATE_BINDINGS", None) == frozenset({NAME})


def test_without_the_opt_in_the_certificate_key_is_still_refused():
    with pytest.raises(BootstrapError) as error:
        parse({NAME: PEM})
    assert error.value.code == "protocol-error"


@pytest.mark.parametrize("header", PEM_HEADERS)
def test_with_the_opt_in_the_certificate_key_is_accepted(header):
    value = header + "\nMIIfixture\n" + header.replace("BEGIN", "END")
    result = parse({NAME: value, "APP_SETTING": "ok"}, {NAME})
    assert result.configuration[NAME].get_secret_value() == value


def test_the_opt_in_still_refuses_a_managed_identity_reference_under_that_name():
    with pytest.raises(BootstrapError):
        parse({NAME: REFERENCE}, {NAME})


@pytest.mark.parametrize("header", PEM_HEADERS)
def test_the_opt_in_still_refuses_a_pem_value_under_another_name(header):
    with pytest.raises(BootstrapError):
        parse({NAME: PEM, "APP_SETTING": header + "\nsecret"}, {NAME})


def test_the_opt_in_still_refuses_another_private_key_name():
    with pytest.raises(BootstrapError):
        parse({NAME: PEM, "APP_PRIVATE_KEY": "secret"}, {NAME})


def test_the_parser_ignores_a_name_outside_the_sdk_constant():
    with pytest.raises(BootstrapError):
        parse({"APP_PRIVATE_KEY": "secret"}, {"APP_PRIVATE_KEY"})


@pytest.mark.parametrize("header", PEM_HEADERS)
def test_any_private_key_pem_is_refused_by_default(header):
    with pytest.raises(BootstrapError):
        parse({"APP_SETTING": header + "\nsecret"})


async def test_init_refuses_an_opt_in_outside_the_sdk_constant():
    with pytest.raises(BootstrapError) as error:
        await bootstrap.init_secrets(allowed_private_bindings=["APP_PRIVATE_KEY"])
    assert error.value.code == "invalid-bootstrap-settings"


async def test_init_hands_the_opt_in_to_the_runtime(monkeypatch):
    seen = {}

    class Stop(Exception):
        pass

    def runtime(**kwargs):
        seen.update(kwargs)
        raise Stop()

    monkeypatch.setattr(bootstrap, "SecretsRuntime", runtime)
    monkeypatch.setenv("MISO_AUTH_MODE", "client-credentials")
    with pytest.raises(Exception):
        await bootstrap.init_secrets(allowed_private_bindings=[NAME])
    assert seen.get("allowed_private_bindings") == frozenset({NAME})


async def test_init_hands_the_opt_in_to_the_signed_config_runtime(monkeypatch):
    seen = {}

    class Stop(Exception):
        pass

    def runtime(**kwargs):
        seen.update(kwargs)
        raise Stop()

    monkeypatch.setattr(bootstrap, "SecretsRuntime", runtime)
    config = MisoClientConfig(
        controller_url="https://controller.example.test",
        client_id="client",
        managed_identity=ManagedIdentityConfig(
            application_key="dataplane",
            server_url="https://keycloak.example.test",
            realm="miso",
            controller_audience="miso-controller",
        ),
    )
    with pytest.raises(Stop):
        await bootstrap.init_secrets(config=config, allowed_private_bindings=[NAME])
    assert seen.get("allowed_private_bindings") == frozenset({NAME})


async def test_the_runtime_parses_with_its_opt_in():
    class Transport:
        managed_tokens = object()

        async def fetch(self):
            return body({NAME: PEM})

    runtime = SecretsRuntime(allowed_private_bindings=frozenset({NAME}))
    runtime.attach_transport(Transport())  # type: ignore[arg-type]
    result = await runtime._fetch_snapshot()
    assert result.configuration[NAME].get_secret_value() == PEM

    plain = SecretsRuntime()
    plain.attach_transport(Transport())  # type: ignore[arg-type]
    with pytest.raises(BootstrapError):
        await plain._fetch_snapshot()


async def test_the_managed_identity_runtime_parses_with_its_opt_in():
    class Internal:
        async def fetch_managed_configuration(self):
            return body({NAME: PEM})

    client = SimpleNamespace(
        config=SimpleNamespace(managed_identity=True),
        http_client=SimpleNamespace(get_internal_client=lambda: Internal()),
    )
    runtime = SecretsRuntime(allowed_private_bindings=frozenset({NAME}))
    runtime._client = client  # type: ignore[assignment]
    result = await runtime._fetch_snapshot()
    assert result.configuration[NAME].get_secret_value() == PEM

    plain = SecretsRuntime()
    plain._client = client  # type: ignore[assignment]
    with pytest.raises(BootstrapError):
        await plain._fetch_snapshot()


async def test_init_hands_the_opt_in_to_the_managed_identity_runtime(monkeypatch):
    seen = {}

    class Stop(Exception):
        pass

    def runtime(**kwargs):
        seen.update(kwargs)
        raise Stop()

    monkeypatch.setattr(bootstrap, "SecretsRuntime", runtime)
    with pytest.raises(Stop):
        await bootstrap.init_secrets(managed_identity=True, allowed_private_bindings=[NAME])
    assert seen.get("allowed_private_bindings") == frozenset({NAME})


def test_the_opt_in_refuses_an_uppercase_managed_identity_reference_under_that_name():
    with pytest.raises(BootstrapError):
        parse({NAME: REFERENCE.upper()}, {NAME})


OTHER_PEM_HEADERS = [
    "-----BEGIN PGP PRIVATE KEY BLOCK-----",
    "-----begin private key-----",
    "-----Begin Rsa Private Key-----",
    "-----begin pgp private key block-----",
]


@pytest.mark.parametrize("header", OTHER_PEM_HEADERS)
def test_pgp_and_any_case_private_keys_are_refused_by_default(header):
    with pytest.raises(BootstrapError):
        parse({"APP_SETTING": header + "\nsecret"})


@pytest.mark.parametrize("header", OTHER_PEM_HEADERS)
def test_the_opt_in_still_refuses_pgp_and_any_case_keys_under_another_name(header):
    with pytest.raises(BootstrapError):
        parse({NAME: PEM, "APP_SETTING": header + "\nsecret"}, {NAME})


@pytest.mark.parametrize(
    "names",
    [
        [NAME, "OTHER_PRIVATE_KEY"],
        ["OTHER_PRIVATE_KEY", NAME],
        [NAME.lower()],
        [NAME, NAME.lower()],
    ],
)
async def test_init_refuses_any_name_that_is_not_exactly_in_the_sdk_constant(names):
    with pytest.raises(BootstrapError) as error:
        await bootstrap.init_secrets(allowed_private_bindings=names)
    assert error.value.code == "invalid-bootstrap-settings"


@pytest.mark.parametrize("name", [NAME.lower(), "Certificate_Private_Key"])
def test_the_opt_in_name_matches_exactly_not_case_insensitively(name):
    with pytest.raises(BootstrapError):
        parse({name: PEM}, {NAME})


@pytest.mark.parametrize(
    "value",
    [
        REFERENCE.upper(),
        "  " + REFERENCE + "  ",
        "\t" + REFERENCE.upper() + " \t ",
    ],
)
def test_the_opt_in_refuses_a_padded_or_any_case_managed_identity_reference(value):
    with pytest.raises(BootstrapError):
        parse({NAME: value}, {NAME})


@pytest.mark.parametrize("name", ["app_setting", "App_Setting", "aPP_SETTING"])
@pytest.mark.parametrize("allowed", [None, {NAME}])
def test_a_lowercase_non_private_key_is_a_protocol_error(name, allowed):
    with pytest.raises(BootstrapError) as error:
        parse({name: "ok"}, allowed)
    assert error.value.code == "protocol-error"
