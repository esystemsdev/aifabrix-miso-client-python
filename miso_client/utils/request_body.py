"""Request body selection and optional JSON parsing for :class:`InternalHttpClient`."""

import json
from typing import Any, Awaitable, Callable, Dict, Literal, Optional, Tuple, cast

import httpx

from .managed_request import ManagedRequestAuth

Body = Tuple[Optional[Any], Optional[Any], Optional[Any], Optional[Any]]


def parse_optional_json_response(response: httpx.Response) -> Any:
    """Return JSON object or ``{}`` when the body is empty or not JSON (e.g. DELETE 204)."""
    raw = response.content or b""
    if not raw.strip():
        return {}
    try:
        return response.json()
    except (ValueError, json.JSONDecodeError):
        return {}


def extract_body_kwargs(data: Optional[Dict[str, Any]], kwargs: Dict[str, Any]) -> Body:
    """Pop and normalize body-related kwargs to avoid duplicate payload args."""
    json_from_kwargs = kwargs.pop("json", None)
    content = kwargs.pop("content", None)
    data_from_kwargs = kwargs.pop("data", None)
    files = kwargs.pop("files", None)
    json_body = data if data is not None else json_from_kwargs
    return json_body, content, data_from_kwargs, files


async def dispatch_with_body(
    client: httpx.AsyncClient,
    method: Literal["post", "put", "patch"],
    url: str,
    body: Body,
    kwargs: Dict[str, Any],
    managed: Optional[ManagedRequestAuth] = None,
) -> httpx.Response:
    """Dispatch POST/PUT/PATCH request with one selected body style."""
    json_body, content, data_from_kwargs, files = body
    caller = cast(Callable[..., Awaitable[httpx.Response]], getattr(client, method))
    if managed is not None:

        async def send(url: str, **options: Any) -> httpx.Response:
            return await managed.request(client, method.upper(), url, **options)

        caller = send
    if json_body is not None:
        return await caller(url, json=json_body, **kwargs)
    if content is not None:
        return await caller(url, content=content, **kwargs)
    if data_from_kwargs is not None:
        return await caller(url, data=data_from_kwargs, **kwargs)
    if files is not None:
        return await caller(url, files=files, **kwargs)
    return await caller(url, **kwargs)
