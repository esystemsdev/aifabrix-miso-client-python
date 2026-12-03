"""Plan 49.0: a managed 401 clears the cached grant and retries once when replayable.

"Retry at most once for an expired credential on an operation that can be replayed."
Replayable here means an idempotent method (GET, PUT, DELETE) whose request is
authorized by the workload grant (no caller Authorization/Cookie, not anonymous)
and whose body can be sent again unchanged (no file upload or streamed content).
"""

from typing import Any, AsyncIterator

import httpx
import pytest

from miso_client.errors import MisoClientError
from miso_client.models.config import AuthStrategy
from tests.unit.test_managed_identity import CONTROLLER, ISSUER, WorkloadFixture, workload

__all__ = ["workload"]


def _script(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch, statuses: list[int]
) -> list[httpx.Request]:
    """Answer controller requests with ``statuses`` in order, then 200."""
    original = workload.dispatch
    receiver: list[httpx.Request] = []

    async def dispatch(request: httpx.Request, context: Any) -> httpx.Response:
        if request.url.host == httpx.URL(ISSUER).host or request.url.path.endswith("/logs"):
            return await original(request, context)
        workload.requests.append((request, context))
        receiver.append(request)
        status = statuses.pop(0) if statuses else 200
        return httpx.Response(status, json={"ok": status == 200})

    monkeypatch.setattr(workload, "dispatch", dispatch)
    return receiver


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get", "get_raw", "put", "delete"])
async def test_managed_401_clears_grant_and_retries_exactly_once(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    receiver = _script(workload, monkeypatch, [401])
    client = workload.client()
    try:
        args: tuple[Any, ...] = ("/roles", {"a": 1}) if method == "put" else ("/roles",)
        response = await getattr(client.http_client, method)(*args)
        assert response is not None
        assert len(receiver) == 2
        assert workload.issued == 2
        for request in receiver:
            assert request.url == CONTROLLER + "/roles"
            assert request.headers["authorization"].startswith("Bearer ")
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_managed_second_401_is_not_retried_again(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    receiver = _script(workload, monkeypatch, [401, 401, 401])
    client = workload.client()
    try:
        with pytest.raises(MisoClientError) as raised:
            await client.http_client.get("/roles")
        assert raised.value.status_code == 401
        assert len(receiver) == 2
        assert workload.issued == 2
    finally:
        await client.disconnect()


async def _stream() -> AsyncIterator[bytes]:
    yield b"chunk"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call",
    [
        ("post", ("/roles", {"a": 1}), {}),
        ("patch", ("/roles", {"a": 1}), {}),
        ("put", ("/roles",), {"files": {"f": b"x"}}),
        ("put", ("/roles",), {"content": "stream"}),
        ("get", ("/roles",), {"headers": {"Authorization": "Bearer human"}}),
        ("get", ("/roles",), {"headers": {"Cookie": "miso_session=s"}}),
        ("get", ("/roles",), {"anonymous": True}),
    ],
)
async def test_managed_401_is_not_retried_for_non_replayable_requests(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch, call: tuple[str, Any, Any]
) -> None:
    method, args, kwargs = call
    if kwargs.get("content") == "stream":
        kwargs = {"content": _stream()}
    receiver = _script(workload, monkeypatch, [401])
    client = workload.client()
    try:
        with pytest.raises(MisoClientError) as raised:
            await getattr(client.http_client, method)(*args, **kwargs)
        assert raised.value.status_code == 401
        assert len(receiver) == 1
        assert workload.issued <= 1
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_managed_403_and_external_401_are_never_retried(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    receiver = _script(workload, monkeypatch, [403, 401])
    client = workload.client()
    try:
        with pytest.raises(MisoClientError):
            await client.http_client.get("/roles")
        assert len(receiver) == 1
        with pytest.raises(MisoClientError):
            await client.http_client.get("https://outside.example/data")
        assert len(receiver) == 2
        assert workload.issued == 1
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_managed_strategy_client_token_get_retries_once(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    receiver = _script(workload, monkeypatch, [401])
    client = workload.client()
    try:
        strategy = AuthStrategy(methods=["client-token"])
        assert await client.http_client.request_with_auth_strategy("GET", "/roles", strategy) == {
            "ok": True
        }
        assert len(receiver) == 2
    finally:
        await client.disconnect()
