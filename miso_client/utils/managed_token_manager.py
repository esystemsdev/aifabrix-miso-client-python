"""Single-flight Keycloak acquisition with app-owned signing and no legacy fallback."""

import asyncio
import logging
import time
from typing import Any, Dict, Optional, Tuple

from ..models.managed_identity import ManagedIdentityConfig, ManagedIdentityError
from .managed_http import ManagedHttp
from .managed_signing import assertion_claims, resolve_signing_key
from .managed_verifier import ManagedTokenVerifier
from .shared_task import await_shared

logger = logging.getLogger(__name__)
ACQUISITION_SECONDS = 30


class ManagedTokenManager:
    """Own isolated access-token state for one immutable client/issuer configuration."""

    def __init__(self, config: ManagedIdentityConfig, client_id: str) -> None:
        self.config = config.model_copy(deep=True)
        self.client_id = client_id
        self.transport = ManagedHttp()
        self.verifier = ManagedTokenVerifier(self.config, self.transport)
        self._cache: Dict[str, Tuple[str, float, float, str]] = {}
        self._tasks: Dict[str, asyncio.Task[str]] = {}
        self._denied_kid: Optional[str] = None
        self._closed = False
        self._generation = 0

    async def initialize(self) -> None:
        """Check key availability at startup before any token request."""
        try:
            key = await resolve_signing_key(self.config)
            await key.close()
        except ManagedIdentityError as error:
            logger.error("Managed identity startup failed: %s", error.code)
            raise

    async def get_token(self, audience: Optional[str] = None) -> str:
        """Return a verified token for one audience, renewing through a fresh assertion."""
        self.ensure_active()
        audience = audience or self.config.controller_audience
        cached = self._cache.get(audience)
        if cached and time.time() < cached[1] and time.monotonic() < cached[2]:
            return cached[0]
        if audience not in self._tasks:
            task = asyncio.create_task(self._bounded_acquire(audience, self._generation))
            self._tasks[audience] = task
            task.add_done_callback(lambda completed: self._settle(audience, completed))
        return await await_shared(self._tasks[audience])

    def _settle(self, audience: str, task: asyncio.Task[str]) -> None:
        if self._tasks.get(audience) is task:
            del self._tasks[audience]
        if not task.cancelled():
            task.exception()

    async def _bounded_acquire(self, audience: str, generation: int) -> str:
        try:
            async with asyncio.timeout(ACQUISITION_SECONDS):
                return await self._acquire(audience, generation)
        except TimeoutError:
            pass
        raise ManagedIdentityError("managed_acquisition_timeout")

    async def _acquire(self, audience: str, generation: int) -> str:
        previous_kid: Optional[str] = None
        for attempt in range(2):
            key = await resolve_signing_key(self.config)
            try:
                if key.kid == self._denied_kid or (attempt and key.kid == previous_kid):
                    raise ManagedIdentityError("managed_client_denied")
                previous_kid = key.kid
                assertion = await key.sign(assertion_claims(self.client_id, self.config.issuer))
                started = time.time()
                status, body = await self.transport.json(
                    "POST",
                    self.config.token_endpoint,
                    headers=self.config.public_forward_headers(),
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self.client_id,
                        "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                        "client_assertion": assertion,
                    },
                )
                if status in (400, 401, 403):
                    self._denied_kid = key.kid
                    continue  # Reload once, retry only if the key actually changed.
                if status != 200:
                    raise ManagedIdentityError("issuer_unavailable")
                return await self._accept(body, audience, key.kid, started, generation)
            finally:
                await key.close()
        raise ManagedIdentityError("managed_client_denied")

    async def _accept(
        self, body: Dict[str, Any], audience: str, kid: str, started: float, generation: int
    ) -> str:
        token, lifetime = body.get("access_token"), body.get("expires_in")
        if (
            not isinstance(body.get("token_type"), str)
            or body["token_type"].lower() != "bearer"
            or not isinstance(token, str)
            or type(lifetime) is not int
            or not 5 < lifetime <= 300
        ):
            raise ManagedIdentityError("token_response_invalid")
        received = time.time()
        claims = await self.verifier.verify(token, audience, self.client_id)
        issued = claims.get("iat")
        # Issuance can happen after the request starts. Keep the cache deadline
        # anchored to request start, but validate the signed lifetime at receipt.
        if claims["exp"] > received + 300 or (
            issued is not None
            and (type(issued) is not int or not 0 < claims["exp"] - issued <= 300)
        ):
            raise ManagedIdentityError("token_lifetime_invalid")
        deadline = min(started + lifetime, claims["exp"])
        early_renewal = min(30, (deadline - started) / 2)
        expiry = deadline - early_renewal
        if expiry <= time.time() or self._closed or generation != self._generation:
            raise ManagedIdentityError("token_refresh_invalidated")
        self._cache[audience] = (token, expiry, time.monotonic() + expiry - time.time(), kid)
        self._denied_kid = None
        return token

    def ensure_active(self) -> None:
        """Reject use after close, including receiver cache hits."""
        if self._closed:
            raise ManagedIdentityError("managed_client_closed")

    def clear_token(self) -> None:
        """Invalidate cached/in-flight results without clearing terminal key denial."""
        self._generation += 1
        self._cache.clear()

    async def close(self) -> None:
        """Cancel shared acquisition and close the isolated transport."""
        self._closed = True
        self.clear_token()
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.transport.close()
