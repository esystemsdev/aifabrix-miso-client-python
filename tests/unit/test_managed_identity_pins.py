"""5.3.1 follow-up: pin the managed-mode guards that review mutants showed were untested.

- ``managed_identity`` is a strict boolean: only a real ``True`` selects managed mode.
- ``AuthApi.validate_client_token`` refuses in managed mode even when called directly.
- Caller-supplied legacy credential headers never leave a managed request.
- A certificate rotated mid-read is refused once, and the next read uses the new one.
"""

from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from miso_client import MisoClientConfig
from miso_client.errors import AuthenticationError
from miso_client.utils import managed_oauth
from miso_client.utils.managed_oauth import ManagedOAuth
from tests.unit.test_managed_identity import (
    CLIENT_ID,
    CONTROLLER,
    ISSUER,
    WorkloadFixture,
    _write_identity,
    workload,
)

__all__ = ["workload"]


@pytest.mark.parametrize("flag", ["true", 1])
def test_managed_identity_flag_refuses_non_boolean_values(
    workload: WorkloadFixture, flag: Any
) -> None:
    with pytest.raises(ValidationError) as raised:
        MisoClientConfig(
            controller_url=CONTROLLER,
            client_id=CLIENT_ID,
            managed_identity=flag,
            managed_identity_options=workload.options,
        )
    assert [error["loc"] for error in raised.value.errors()] == [("managed_identity",)]


@pytest.mark.asyncio
@pytest.mark.parametrize("send_as_header", [False, True])
async def test_auth_api_validate_client_token_refuses_in_managed_mode(
    workload: WorkloadFixture, send_as_header: bool
) -> None:
    client = workload.client()
    try:
        with pytest.raises(AuthenticationError, match="Legacy token operations"):
            await client.api_client.auth.validate_client_token(
                "synthetic", send_as_header=send_as_header
            )
        assert workload.requests == []
    finally:
        await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["/roles", "https://outside.example/data"])
async def test_managed_request_strips_caller_client_credential_headers(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    original = workload.dispatch
    received: list[httpx.Request] = []

    async def dispatch(request: httpx.Request, context: Any) -> httpx.Response:
        if request.url.host == httpx.URL(ISSUER).host:
            return await original(request, context)
        received.append(request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(workload, "dispatch", dispatch)
    client = workload.client()
    try:
        result = await client.http_client.get(
            target,
            headers={
                "X-Client-Id": "caller-id",
                "X-Client-Secret": "caller-secret",
                "X-Client-Token": "caller-token",
                "X-Trace": "kept",
            },
        )
        assert result == {"ok": True}
        assert len(received) == 1
        headers = received[0].headers
        assert headers.get_list("x-client-id") == []
        assert headers.get_list("x-client-secret") == []
        assert headers.get_list("x-client-token") == []
        assert headers["x-trace"] == "kept"
    finally:
        await client.disconnect()


def test_certificate_rotated_mid_read_is_refused_then_new_fingerprint_used(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    oauth = ManagedOAuth(CLIENT_ID, workload.options)
    old_fingerprint = workload.fingerprint
    read_certificate = managed_oauth._read_certificate
    rotated: list[str] = []

    def read_then_rotate(path: Path) -> str:
        fingerprint = read_certificate(path)
        if not rotated:
            rotated.append(_write_identity(workload.options))
        return fingerprint

    monkeypatch.setattr(managed_oauth, "_read_certificate", read_then_rotate)
    with pytest.raises(AuthenticationError, match="credentials are unavailable"):
        oauth.validate_credentials()
    assert rotated and rotated[0] != old_fingerprint

    credential = oauth._current_credential()
    assert credential.fingerprint == rotated[0]
    assert oauth._current_credential() is credential
