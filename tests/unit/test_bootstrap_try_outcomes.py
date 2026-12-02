"""Each transport try of a bootstrap fetch is named on the failure: a class name or an HTTP status.

A failed fetch said only "temporarily-unavailable", so an application that could not reach the
controller could not tell a refused connection from a timeout or a TLS failure. The error now
carries one fixed token per try: `http-<status>` or the exception class as `<root>.<Class>`.
Never a message, a URL or a value.
"""

import re
import ssl
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from miso_client import BootstrapError
from miso_client.utils import bootstrap_transport
from miso_client.utils.bootstrap_transport import BrokerTransport, try_outcome_token

TOKEN = re.compile(r"^(http-[1-5][0-9]{2}|[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*)$")
ENDPOINT = "https://miso.test/api/v1/auth/bootstrap"
SECRET = "credential-sentinel"


async def fetch_with(handler):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        broker = BrokerTransport(ENDPOINT, "client", SECRET, client)
        with patch.object(bootstrap_transport.asyncio, "sleep", AsyncMock()):
            with pytest.raises(BootstrapError) as raised:
                await broker.fetch()
    return raised.value


def assert_safe(error: BootstrapError) -> None:
    assert all(TOKEN.match(entry) for entry in error.try_outcomes)
    assert SECRET not in repr(error.try_outcomes)
    assert "miso.test" not in repr(error.try_outcomes)


async def test_three_refused_connections_name_the_class_of_each_try():
    def handler(request):
        raise httpx.ConnectError("connection refused to miso.test", request=request)

    error = await fetch_with(handler)

    assert error.code == "temporarily-unavailable"
    assert error.try_outcomes == ("httpx.ConnectError",) * 3
    assert_safe(error)


async def test_mixed_tries_keep_their_order_and_statuses():
    answers = iter([None, 503, 401])

    def handler(request):
        answer = next(answers)
        if answer is None:
            raise httpx.ReadTimeout("read timed out", request=request)
        return httpx.Response(answer)

    error = await fetch_with(handler)

    assert error.code == "authorization-denied"
    assert error.try_outcomes == ("httpx.ReadTimeout", "http-503", "http-401")
    assert_safe(error)


async def test_a_tls_failure_is_named_and_not_retried():
    def handler(request):
        raise httpx.ConnectError("certificate verify failed", request=request) from (
            ssl.SSLCertVerificationError("certificate verify failed")
        )

    error = await fetch_with(handler)

    assert error.code == "transport-error"
    assert error.try_outcomes == ("httpx.ConnectError",)


async def test_an_unexpected_status_is_named():
    error = await fetch_with(lambda request: httpx.Response(404))

    assert error.code == "protocol-error"
    assert error.try_outcomes == ("http-404",)


async def test_an_unexpected_exception_in_a_try_is_named_by_class_only():
    async with httpx.AsyncClient(trust_env=False) as client:
        broker = BrokerTransport(ENDPOINT, "client", SECRET, client)
        failing = AsyncMock(side_effect=ValueError(f"bad value {SECRET}"))
        with patch.object(broker, "_request", failing):
            with pytest.raises(BootstrapError) as raised:
                await broker.fetch()

    assert raised.value.code == "temporarily-unavailable"
    assert raised.value.try_outcomes == ("builtins.ValueError",)
    assert_safe(raised.value)


async def test_the_total_budget_running_out_is_named_once():
    async def never(_mint, _attempt):
        await bootstrap_transport.asyncio.sleep(10)

    async with httpx.AsyncClient(trust_env=False) as client:
        broker = BrokerTransport(ENDPOINT, "client", SECRET, client)
        with patch.object(bootstrap_transport, "FETCH_BUDGET_SECONDS", 0.01):
            with patch.object(bootstrap_transport, "TRY_SECONDS", 5):
                with patch.object(broker, "_request", never):
                    with pytest.raises(BootstrapError) as raised:
                        await broker.fetch()

    assert raised.value.code == "temporarily-unavailable"
    assert raised.value.try_outcomes == ("builtins.TimeoutError",)


def test_an_error_without_tries_has_no_outcomes():
    assert BootstrapError("closed").try_outcomes == ()


def test_outcomes_are_a_tuple_of_at_most_six_tokens():
    error = BootstrapError("temporarily-unavailable", try_outcomes=["http-503"] * 9)
    assert error.try_outcomes == ("http-503",) * 6


def test_tokens_use_the_root_module_and_class_name():
    request = httpx.Request("POST", ENDPOINT)
    assert try_outcome_token(httpx.ConnectTimeout("x", request=request)) == "httpx.ConnectTimeout"
    assert try_outcome_token(TimeoutError()) == "builtins.TimeoutError"
    assert try_outcome_token(ssl.SSLCertVerificationError()) == "ssl.SSLCertVerificationError"


def test_a_class_name_outside_the_token_pattern_becomes_other_exception():
    odd = type("Wéird", (Exception,), {})
    assert try_outcome_token(odd()) == "other.Exception"


def test_an_entry_outside_the_pattern_is_never_kept():
    error = BootstrapError(
        "temporarily-unavailable", try_outcomes=["http-503", "https://miso.test/x", SECRET]
    )
    assert error.try_outcomes == ("http-503",)


def test_past_six_tries_the_last_six_are_kept_so_the_final_cause_stays():
    tries = ["http-503", "http-502", "http-201", "http-503", "http-503", "http-504"]
    error = BootstrapError(
        "temporarily-unavailable", try_outcomes=tries + ["builtins.TimeoutError"]
    )
    assert error.try_outcomes == tuple(tries[1:]) + ("builtins.TimeoutError",)


async def test_each_fetch_names_only_its_own_tries():
    def handler(request):
        raise httpx.ConnectError("connection refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        broker = BrokerTransport(ENDPOINT, "client", SECRET, client)
        with patch.object(bootstrap_transport.asyncio, "sleep", AsyncMock()):
            for _ in range(2):
                with pytest.raises(BootstrapError) as raised:
                    await broker.fetch()
                assert raised.value.try_outcomes == ("httpx.ConnectError",) * 3
