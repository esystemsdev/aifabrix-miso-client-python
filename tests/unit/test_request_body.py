"""Body selection and optional JSON parsing moved out of InternalHttpClient."""

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from miso_client.utils.request_body import (
    dispatch_with_body,
    extract_body_kwargs,
    parse_optional_json_response,
)


def test_parse_optional_json_response_tolerates_empty_and_non_json() -> None:
    assert parse_optional_json_response(httpx.Response(204)) == {}
    assert parse_optional_json_response(httpx.Response(200, content=b"  ")) == {}
    assert parse_optional_json_response(httpx.Response(200, content=b"not json")) == {}
    assert parse_optional_json_response(httpx.Response(200, json={"a": 1})) == {"a": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({"json": {"j": 1}}, {"json": {"j": 1}}),
        ({"content": b"c"}, {"content": b"c"}),
        ({"data": {"d": "1"}}, {"data": {"d": "1"}}),
        ({"files": {"f": b"x"}}, {"files": {"f": b"x"}}),
        ({}, {}),
    ],
)
async def test_dispatch_with_body_sends_one_body_style(
    kwargs: dict[str, object], expected: dict[str, object]
) -> None:
    client = MagicMock()
    client.put = AsyncMock(return_value=httpx.Response(200))
    request_kwargs = {**kwargs, "headers": {"h": "v"}}
    body = extract_body_kwargs(None, request_kwargs)
    await dispatch_with_body(client, "put", "/x", body, request_kwargs)
    client.put.assert_awaited_once_with("/x", **expected, headers={"h": "v"})
