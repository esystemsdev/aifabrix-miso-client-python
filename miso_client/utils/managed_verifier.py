"""Trusted RS256 verification, independent of unverified JWT context helpers."""

import asyncio
import time
from typing import Any, Dict, Optional, cast

import jwt

from ..models.managed_identity import ManagedIdentityConfig, ManagedIdentityError
from .managed_http import ManagedHttp


class ManagedTokenVerifier:
    """Verify Keycloak tokens with bounded JWKS caching and unknown-kid refresh."""

    def __init__(self, config: ManagedIdentityConfig, transport: ManagedHttp) -> None:
        self.config = config
        self.transport = transport
        self._keys: Dict[str, jwt.PyJWK] = {}
        self._loaded_at = float("-inf")
        self._attempted_at = float("-inf")
        self._lock = asyncio.Lock()

    async def _key(self, kid: str) -> jwt.PyJWK:
        async with self._lock:
            now = time.monotonic()
            if now - self._loaded_at < 300 and kid in self._keys:
                return self._keys[kid]
            if now - self._attempted_at < 30:
                raise ManagedIdentityError("token_key_unavailable")
            self._attempted_at = now
            status, body = await self.transport.json("GET", self.config.jwks_endpoint)
            if status != 200:
                raise ManagedIdentityError("issuer_unavailable")
            self._keys = self._parse_keys(body)
            self._loaded_at = now
            if kid not in self._keys:
                raise ManagedIdentityError("token_invalid")
            return self._keys[kid]

    @staticmethod
    def _parse_keys(body: Dict[str, Any]) -> Dict[str, jwt.PyJWK]:
        try:
            keys = body["keys"]
            if not isinstance(keys, list) or not 1 <= len(cast(list[object], keys)) <= 100:
                raise ValueError("Invalid JWKS")
            result: Dict[str, jwt.PyJWK] = {}
            for raw in cast(list[Dict[str, Any]], keys):
                if raw.get("kty") != "RSA" or raw.get("use", "sig") != "sig":
                    continue
                if raw.get("alg", "RS256") != "RS256" or "d" in raw:
                    continue
                kid = raw.get("kid")
                if not isinstance(kid, str) or not kid or kid in result:
                    raise ValueError("Invalid kid")
                result[kid] = jwt.PyJWK.from_dict(raw, algorithm="RS256")
            if result:
                return result
        except Exception:
            pass
        raise ManagedIdentityError("issuer_keys_invalid")

    async def verify(
        self, token: str, audience: str, client_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Verify issuer/audience/signature/expiry before returning any claims.

        Miso must still establish managed eligibility and current resource permissions.
        """
        kid = self._header_kid(token)
        key = await self._key(kid)
        try:
            claims: Dict[str, Any] = jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                issuer=self.config.issuer,
                audience=audience,
                options={"require": ["exp", "sub", "azp", "typ", "iss", "aud"]},
            )
            if (
                claims["typ"] != "Bearer"
                or not isinstance(claims["sub"], str)
                or not claims["sub"]
                or not isinstance(claims["azp"], str)
                or not claims["azp"]
                or type(claims["exp"]) is not int
                or (client_id is not None and claims["azp"] != client_id)
            ):
                raise ValueError("Invalid claims")
            return claims
        except Exception:
            pass
        raise ManagedIdentityError("token_invalid")

    @staticmethod
    def _header_kid(token: str) -> str:
        try:
            if not token or len(token) > 65536:
                raise ValueError("Invalid token")
            header = jwt.get_unverified_header(token)
            kid = header.get("kid")
            if (
                header.get("alg") == "RS256"
                and isinstance(kid, str)
                and kid
                and not header.get("crit")
            ):
                return kid
        except Exception:
            pass
        raise ManagedIdentityError("token_invalid")
