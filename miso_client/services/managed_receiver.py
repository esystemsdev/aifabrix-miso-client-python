"""Receiver verification and current, installation-scoped Miso authorization."""

import hashlib
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Tuple

from ..models.managed_identity import ManagedIdentityError, ReceiverPolicy
from ..utils.bootstrap_snapshot import timestamp
from ..utils.controller_url_resolver import resolve_controller_url

if TYPE_CHECKING:
    from ..client import MisoClient


class ManagedReceiver:
    """Verify callers locally, then ask Miso as this receiver's managed identity.

    Args:
        client: Initialized managed SDK client owned by this receiver.
        application_id: This receiver's authoritative installation application ID.
        environment_id: This receiver's authoritative installation environment ID.
        cache_ttl: Maximum policy-cache lifetime, from zero to sixty seconds.
    """

    def __init__(
        self, client: "MisoClient", application_id: str, environment_id: str, cache_ttl: int = 60
    ):
        tokens = client.http_client.get_internal_client().managed_tokens
        if tokens is None or not application_id or not environment_id:
            raise ManagedIdentityError("managed_receiver_configuration_invalid")
        if type(cache_ttl) is not int or not 0 <= cache_ttl <= 60:
            raise ManagedIdentityError("policy_cache_lifetime_invalid")
        self._client = client
        self._tokens = tokens
        self._application_id = application_id
        self._environment_id = environment_id
        self._ttl = cache_ttl
        self._endpoint = resolve_controller_url(client.config).rstrip("/") + "/api/v1/auth/validate"
        self._cache: OrderedDict[str, Tuple[ReceiverPolicy, float, float]] = OrderedDict()

    def _ensure_active(self) -> None:
        self._tokens.ensure_active()
        if self._client.config.runtime_guard is not None:
            self._client.config.runtime_guard()

    async def verify(self, token: str) -> ReceiverPolicy:
        """Return verified policy or raise a sanitized denial; never use stale policy."""
        self._ensure_active()
        claims = await self._tokens.verifier.verify(token, self._tokens.config.application_key)
        self._ensure_active()
        key = hashlib.sha256(token.encode()).hexdigest()
        cached = self._cache.get(key)
        if cached and time.time() < cached[1] and time.monotonic() < cached[2]:
            return cached[0].model_copy(deep=True)
        self._cache.pop(key, None)
        requested_at, requested_mono = time.time(), time.monotonic()
        own_token = await self._tokens.get_token()
        self._ensure_active()
        status, response = await self._tokens.transport.json(
            "POST",
            self._endpoint,
            headers={"Authorization": "Bearer " + own_token},
            json={"token": token},
        )
        self._ensure_active()
        if status != 200 or response.get("success") is not True:
            raise ManagedIdentityError("receiver_policy_denied")
        policy, expiry = self._validate_policy(response.get("data"), float(claims["exp"]))
        lifetime = min(self._ttl, policy.maxAgeSeconds, expiry - requested_at)
        if lifetime > 0:
            self._cache[key] = (
                policy,
                min(expiry, requested_at + lifetime),
                requested_mono + lifetime,
            )
            if len(self._cache) > 1024:
                self._cache.popitem(last=False)
        return policy.model_copy(deep=True)

    def _validate_policy(
        self, payload: object, token_expiry: float
    ) -> Tuple[ReceiverPolicy, float]:
        try:
            policy = ReceiverPolicy.model_validate(payload)
            expiry = min(token_expiry, timestamp(policy.expiresAt))
            if (
                not policy.authenticated
                or not policy.permissions
                or expiry <= time.time()
                or policy.receiver.id != self._application_id
                or policy.receiver.key != self._tokens.config.application_key
                or policy.receiver.environmentId != self._environment_id
            ):
                raise ValueError("Invalid policy binding")
            return policy, expiry
        except Exception:
            pass
        raise ManagedIdentityError("receiver_policy_invalid")

    async def authorize(self, token: str, permission: str) -> ReceiverPolicy:
        """Require an exact current receiver permission, without wildcard inference."""
        policy = await self.verify(token)
        if permission not in policy.permissions:
            raise ManagedIdentityError("receiver_permission_denied")
        return policy
