"""Client token manager for InternalHttpClient.

This module provides client token management functionality including token fetching,
caching, and correlation ID extraction.
"""

import asyncio
from datetime import datetime, timedelta
from typing import Any, Optional, cast

import httpx

from ..errors import AuthenticationError, ConnectionError
from ..models.config import ClientTokenResponse, MisoClientConfig
from .controller_url_resolver import resolve_controller_url
from .jwt_tools import decode_token
from .shared_task import await_shared

CORRELATION_HEADERS = [
    "x-correlation-id",
    "x-request-id",
    "correlation-id",
    "correlationId",
    "x-correlationid",
    "request-id",
]

JsonDict = dict[str, Any]


class ClientTokenManager:
    """Manages client token lifecycle including fetching, caching, and expiration.

    This class handles all client token operations for InternalHttpClient.
    """

    def __init__(self, config: MisoClientConfig):
        """Initialize client token manager.

        Args:
            config: MisoClient configuration

        """
        self.config = config
        self.client_token: Optional[str] = None
        self.token_expires_at: Optional[datetime] = None
        self.token_refresh_lock = asyncio.Lock()
        self._refresh_task: Optional[asyncio.Task[str]] = None
        self._generation = 0

    def extract_correlation_id(self, response: Optional[httpx.Response] = None) -> Optional[str]:
        """Extract correlation ID from response headers."""
        if not response:
            return None

        for header_name in CORRELATION_HEADERS:
            correlation_id = response.headers.get(header_name) or response.headers.get(
                header_name.lower()
            )
            if correlation_id:
                return str(correlation_id)

        return None

    def _is_token_valid(self, now: Optional[datetime] = None) -> bool:
        """Return True when cached client token is still valid."""
        current_time = now or datetime.now()
        return bool(
            self.client_token and self.token_expires_at and self.token_expires_at > current_time
        )

    def _build_auth_error_message(
        self, base: str, client_id: str, correlation_id: Optional[str]
    ) -> str:
        """Build consistent auth error message with optional context."""
        error_msg = base
        if client_id:
            error_msg += f" (clientId: {client_id})"
        if correlation_id:
            error_msg += f" (correlationId: {correlation_id})"
        return error_msg

    def _create_temp_client(self, client_id: str) -> httpx.AsyncClient:
        """Create temporary client for token endpoint without interceptor recursion."""
        resolved_url = resolve_controller_url(self.config)
        return httpx.AsyncClient(
            base_url=resolved_url,
            timeout=30.0,
            headers={
                "Content-Type": "application/json",
                "x-client-id": client_id,
                "x-client-secret": self.config.client_secret or "",
            },
        )

    async def _request_token_response(self, client_id: str) -> httpx.Response:
        """Request raw token response from controller."""
        token_uri = self.config.clientTokenUri or "/api/v1/auth/token"
        temp_client = self._create_temp_client(client_id)
        try:
            return await temp_client.post(token_uri)
        finally:
            await temp_client.aclose()

    def _normalize_token_response_data(self, payload: object) -> JsonDict:
        """Normalize token response payload with nested-data support."""
        if not isinstance(payload, dict):
            return {}
        data = cast(JsonDict, payload.copy())
        nested_payload = data.get("data")
        if isinstance(nested_payload, dict):
            nested_data = cast(JsonDict, nested_payload.copy())
            if "success" in data:
                nested_data["success"] = data["success"]
            return nested_data
        return data

    def _ensure_token_defaults(self, data: JsonDict) -> JsonDict:
        """Ensure response has success and expiresIn defaults when token is present."""
        result: JsonDict = dict(data)
        if "token" not in result:
            return result
        if "success" not in result:
            result["success"] = True
        if "expiresIn" not in result and "expiresAt" in result:
            result["expiresIn"] = self._expires_in_from_expires_at(result.get("expiresAt"))
        return result

    @staticmethod
    def _expires_in_from_expires_at(expires_at_raw: object) -> int:
        """Convert expiresAt ISO string to expiresIn seconds."""
        try:
            if not isinstance(expires_at_raw, str):
                return 1800
            expires_at = datetime.fromisoformat(expires_at_raw.replace("Z", "+00:00"))
            now = datetime.now(expires_at.tzinfo) if expires_at.tzinfo else datetime.now()
            return max(0, int((expires_at - now).total_seconds()))
        except Exception:
            return 1800

    def _expires_in_from_token_claims(self, token: str) -> int:
        """Calculate expiresIn from JWT exp claim, or default."""
        try:
            decoded = decode_token(token)
            if not isinstance(decoded, dict):
                return 1800
            exp_raw = decoded.get("exp")
            if isinstance(exp_raw, (int, float)):
                token_exp = datetime.fromtimestamp(exp_raw)
                now = datetime.now()
                return max(0, int((token_exp - now).total_seconds()))
        except Exception:
            return 1800
        return 1800

    def _resolve_expires_in(self, token_response: ClientTokenResponse) -> int:
        """Resolve token lifetime in seconds."""
        expires_in = token_response.expiresIn
        if expires_in and expires_in > 0:
            return expires_in
        return self._expires_in_from_token_claims(token_response.token)

    def _store_token_with_expiration(self, token_response: ClientTokenResponse) -> None:
        """Store token and computed expiration with safety buffer."""
        self.client_token = token_response.token
        expires_in = max(0, self._resolve_expires_in(token_response) - 30)
        self.token_expires_at = datetime.now() + timedelta(seconds=expires_in)

    def _validate_http_status(
        self, response: httpx.Response, client_id: str, correlation_id: Optional[str]
    ) -> None:
        """Validate token endpoint HTTP status."""
        if response.status_code in [200, 201]:
            return
        error_msg = self._build_auth_error_message(
            f"Failed to get client token: HTTP {response.status_code}",
            client_id,
            correlation_id,
        )
        raise AuthenticationError(
            error_msg,
            status_code=response.status_code,
            auth_method="client-credentials",
        )

    def _validate_token_response(
        self, token_response: ClientTokenResponse, client_id: str, correlation_id: Optional[str]
    ) -> None:
        """Validate semantic token response contents."""
        if token_response.success and token_response.token:
            return
        error_msg = self._build_auth_error_message(
            "Failed to get client token: Invalid response", client_id, correlation_id
        )
        raise AuthenticationError(error_msg, auth_method="client-credentials")

    async def get_client_token(self) -> str:
        """Get client token, fetching if needed.

        Returns cached token while it is not expired so that the same token
        is reused for all client-credential requests (e.g. logger and application
        status). Concurrent callers share one mint, including its failure.
        A subsequent call may retry immediately after a failed attempt.

        Returns:
            Client token string

        Raises:
            AuthenticationError: If token fetch fails

        """
        if self.config.managed_identity is True:
            raise AuthenticationError("Legacy token operations are unavailable in managed mode")
        if self.config.runtime_guard is not None:
            self.config.runtime_guard()
        if self.config.application_token_provider is not None:
            return await self.config.application_token_provider.get_token()
        if self._is_token_valid():
            assert self.client_token is not None
            return self.client_token

        generation = self._generation
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = asyncio.create_task(self._refresh_client_token(generation))
            self._refresh_task.add_done_callback(self._settle_refresh)
        token = await await_shared(self._refresh_task)
        self._check_generation(generation)
        return token

    async def _refresh_client_token(self, generation: int) -> str:
        """Mint once for the current waiters, rechecking state after the lock."""
        async with self.token_refresh_lock:
            self._check_generation(generation)
            if not self._is_token_valid():
                await self.fetch_client_token()
            self._check_generation(generation)
            assert self.client_token is not None
            return self.client_token

    def _check_generation(self, generation: int) -> None:
        """Reject results belonging to an invalidated token generation."""
        if generation != self._generation:
            raise AuthenticationError("Client token refresh invalidated")
        if self.config.runtime_guard is not None:
            self.config.runtime_guard()

    def _settle_refresh(self, task: asyncio.Task[str]) -> None:
        """Release finished work and retrieve errors even if all waiters left."""
        if self._refresh_task is task:
            self._refresh_task = None
        if not task.cancelled():
            task.exception()

    async def close(self) -> None:
        """Invalidate cached state and cancel and await the outstanding mint."""
        self.clear_token()
        task = self._refresh_task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def fetch_client_token(self) -> None:
        """Fetch and cache client token from controller."""
        if self.config.managed_identity is True:
            raise AuthenticationError("Legacy token operations are unavailable in managed mode")
        if self.config.application_token_provider is not None:
            await self.config.application_token_provider.get_token()
            return
        client_id = self.config.client_id
        generation = self._generation
        response: Optional[httpx.Response] = None
        correlation_id: Optional[str] = None

        try:
            response = await self._request_token_response(client_id)
            correlation_id = self.extract_correlation_id(response)
            self._validate_http_status(response, client_id, correlation_id)
            data = self._normalize_token_response_data(response.json())
            token_response = ClientTokenResponse(**self._ensure_token_defaults(data))
            self._validate_token_response(token_response, client_id, correlation_id)
            self._check_generation(generation)
            self._store_token_with_expiration(token_response)
        except httpx.HTTPError as error:
            error_msg = self._build_auth_error_message(
                f"Failed to get client token: {str(error)}", client_id, correlation_id
            )
            raise ConnectionError(error_msg)
        except Exception as error:
            if isinstance(error, (AuthenticationError, ConnectionError)):
                raise
            error_msg = self._build_auth_error_message(
                f"Failed to get client token: {str(error)}", client_id, correlation_id
            )
            raise AuthenticationError(error_msg, auth_method="client-credentials")

    def clear_token(self) -> None:
        """Clear cached client token.

        Forces token refresh on next request.
        """
        self.client_token = None
        self.token_expires_at = None
        self._generation += 1
