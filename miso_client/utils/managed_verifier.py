"""Trusted RS256 verification, independent of unverified JWT context helpers."""

import asyncio
import time
from typing import Any, Dict, Optional, Tuple, Type, cast

import jwt

from ..models.managed_identity import ManagedIdentityConfig, ManagedIdentityError
from .managed_http import ManagedHttp

# PyJWT 2.10+ rejects a non-string sub itself; older releases leave it to the local check, which
# reports the same code.
_INVALID_SUBJECT: Optional[Type[Exception]] = getattr(jwt.exceptions, "InvalidSubjectError", None)

# One fixed code per failed check (family ``token_invalid``); never a claim value or token text.
# Order matters: the first matching class wins.
_DECODE_FAILURE_CODES: Tuple[Tuple[Type[Exception], str], ...] = (
    (jwt.InvalidSignatureError, "token_signature_invalid"),
    (jwt.ExpiredSignatureError, "token_expired"),
    (jwt.ImmatureSignatureError, "token_not_yet_valid"),
    (jwt.InvalidIssuerError, "token_issuer_mismatch"),
    (jwt.InvalidAudienceError, "token_audience_mismatch"),
    (jwt.MissingRequiredClaimError, "token_claims_missing"),
) + (((_INVALID_SUBJECT, "token_claims_invalid"),) if _INVALID_SUBJECT is not None else ())


def _decode_failure_code(error: Exception) -> str:
    for kind, code in _DECODE_FAILURE_CODES:
        if isinstance(error, kind):
            return code
    return "token_invalid"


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
            status, body = await self.transport.json(
                "GET", self.config.jwks_endpoint, headers=self.config.public_forward_headers()
            )
            if status != 200:
                raise ManagedIdentityError("issuer_unavailable")
            self._keys = self._parse_keys(body)
            self._loaded_at = now
            if kid not in self._keys:
                raise ManagedIdentityError("token_key_unknown")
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
        except Exception as error:
            code = _decode_failure_code(error)
        else:
            if (
                claims["typ"] == "Bearer"
                and isinstance(claims["sub"], str)
                and claims["sub"]
                and isinstance(claims["azp"], str)
                and claims["azp"]
                and type(claims["exp"]) is int
                and (client_id is None or claims["azp"] == client_id)
            ):
                return claims
            code = "token_claims_invalid"
        raise ManagedIdentityError(code)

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
        raise ManagedIdentityError("token_header_invalid")
