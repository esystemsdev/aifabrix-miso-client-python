"""A managed identity failure keeps its code when a bootstrap fetch fails.

The broker transport caught every error from the managed token manager and reported
"temporarily-unavailable", so a denied client, an invalid token or a missing signing key looked
like a passing outage, and the real code was lost. The failure now carries the managed code, and
only the truly transient codes stay "temporarily-unavailable".
"""

from typing import cast

import pytest

from miso_client import BootstrapError, ManagedIdentityError
from miso_client.utils import bootstrap as bootstrap_module
from miso_client.utils.bootstrap_runtime import SecretsRuntime
from miso_client.utils.bootstrap_transport import BrokerTransport
from miso_client.utils.managed_token_manager import ManagedTokenManager

ENDPOINT = "https://miso.test/api/v1/auth/bootstrap"

TRANSIENT = ["issuer_unavailable", "managed_acquisition_timeout", "token_key_unavailable"]
TERMINAL = [
    "managed_client_denied",
    "token_invalid",
    "token_response_invalid",
    "issuer_keys_invalid",
    "signing_key_missing",
    "signing_key_invalid",
]


class FailingTokens:
    """Managed token source that fails with one fixed code."""

    def __init__(self, code: str):
        self.code = code

    async def get_token(self) -> str:
        raise ManagedIdentityError(self.code)


async def fetch_failure(code: str) -> BootstrapError:
    broker = BrokerTransport(
        ENDPOINT, "client", "", None, cast(ManagedTokenManager, FailingTokens(code))
    )
    try:
        with pytest.raises(BootstrapError) as raised:
            await broker.fetch()
    finally:
        await broker.client.aclose()
    return raised.value


@pytest.mark.parametrize("code", TERMINAL)
async def test_a_terminal_managed_code_is_kept_and_is_not_transient(code):
    error = await fetch_failure(code)

    assert error.managed_code == code
    assert error.code == "managed-identity-failed"


@pytest.mark.parametrize("code", TRANSIENT)
async def test_a_transient_managed_code_stays_transient_and_is_kept(code):
    error = await fetch_failure(code)

    assert error.code == "temporarily-unavailable"
    assert error.managed_code == code


async def test_a_closed_managed_client_reports_closed():
    error = await fetch_failure("managed_client_closed")

    assert error.code == "closed"
    assert error.managed_code == "managed_client_closed"


async def test_the_try_is_still_named_by_class_only():
    error = await fetch_failure("managed_client_denied")

    assert error.try_outcomes == ("miso_client.ManagedIdentityError",)


async def test_a_non_managed_failure_carries_no_managed_code():
    class BrokenTokens:
        async def get_token(self) -> str:
            raise RuntimeError("boom")

    broker = BrokerTransport(
        ENDPOINT, "client", "", None, cast(ManagedTokenManager, BrokenTokens())
    )
    try:
        with pytest.raises(BootstrapError) as raised:
            await broker.fetch()
    finally:
        await broker.client.aclose()

    assert raised.value.code == "temporarily-unavailable"
    assert raised.value.managed_code is None


@pytest.mark.parametrize(
    "value", ["has space", "https://miso.test/x", "UPPER", "a" * 65, "", 7, None]
)
def test_only_a_value_free_managed_code_is_kept(value):
    assert BootstrapError("managed-identity-failed", managed_code=value).managed_code is None


async def test_initialization_keeps_the_managed_code(monkeypatch):
    async def managed_init(runtime, options):
        raise BootstrapError("managed-identity-failed", managed_code="managed_client_denied")

    monkeypatch.setattr(bootstrap_module, "_initialize_managed_identity", managed_init)

    with pytest.raises(BootstrapError) as raised:
        await bootstrap_module._initialize_runtime("managed-identity", None, None)

    assert raised.value.code == "managed-identity-failed"
    assert raised.value.managed_code == "managed_client_denied"


async def test_initialization_maps_a_raw_managed_error_without_losing_it(monkeypatch):
    async def managed_init(runtime, options):
        raise ManagedIdentityError("token_invalid")

    monkeypatch.setattr(bootstrap_module, "_initialize_managed_identity", managed_init)

    with pytest.raises(BootstrapError) as raised:
        await bootstrap_module._initialize_runtime("managed-identity", None, None)

    assert raised.value.code == "managed-identity-failed"
    assert raised.value.managed_code == "token_invalid"


# Review follow-ups: an unreachable issuer is transient, a lasting managed failure leaves the
# runtime active, and only an exact fixed name is kept.


async def test_an_unreachable_issuer_is_transient():
    error = await fetch_failure("managed_transport_unavailable")

    assert error.code == "temporarily-unavailable"
    assert error.managed_code == "managed_transport_unavailable"


async def test_a_bad_issuer_response_is_not_transient():
    error = await fetch_failure("managed_response_invalid")

    assert error.code == "managed-identity-failed"


class FailingTransport:
    """Bootstrap transport whose fetch fails with one fixed BootstrapError."""

    def __init__(self, error: BootstrapError):
        self.error = error
        self.managed_tokens = None

    async def fetch(self) -> bytes:
        raise self.error

    def invalidate(self) -> None:
        self.invalidated = True


async def refresh_with(error: BootstrapError):
    runtime = SecretsRuntime()
    runtime.attach_transport(cast(BrokerTransport, FailingTransport(error)))
    reasons = []
    runtime.on_invalidated(reasons.append)
    with pytest.raises(BootstrapError):
        await runtime.refresh()
    return runtime, reasons


async def test_a_lasting_managed_failure_leaves_the_runtime_active():
    runtime, reasons = await refresh_with(
        BootstrapError("managed-identity-failed", managed_code="managed_client_denied")
    )

    assert reasons == []
    runtime.ensure_active()


async def test_control_an_authorization_denial_invalidates_the_runtime():
    runtime, reasons = await refresh_with(BootstrapError("authorization-denied"))

    assert reasons == ["authorization-denied"]
    with pytest.raises(BootstrapError):
        runtime.ensure_active()


def test_a_name_with_a_trailing_newline_is_not_kept():
    error = BootstrapError("managed-identity-failed", managed_code="managed_client_denied\n")

    assert error.managed_code is None


def test_a_try_outcome_with_a_trailing_newline_is_not_kept():
    error = BootstrapError("temporarily-unavailable", None, ["http-503\n", "http-502"])

    assert error.try_outcomes == ("http-502",)


def test_a_non_string_that_prints_as_a_name_is_not_kept():
    class LooksLikeAName:
        def __str__(self) -> str:
            return "managed_client_denied"

    assert (
        BootstrapError("managed-identity-failed", managed_code=LooksLikeAName()).managed_code
        is None
    )
