"""Optional Azure SDK adapter: managed identity and remote Key Vault ES256 sign only."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
from contextlib import AsyncExitStack
from typing import Any, Awaitable, Callable, Dict
from urllib.parse import urlsplit

from jwt.utils import base64url_encode

from ..models.managed_identity import ManagedIdentityConfig, ManagedIdentityError
from .managed_signing import SigningKey, thumbprint


def _segment(value: Dict[str, Any]) -> bytes:
    return base64url_encode(json.dumps(value, separators=(",", ":"), sort_keys=True).encode())


async def azure_signing_key(config: ManagedIdentityConfig) -> SigningKey:
    """Resolve latest public key and sign with that exact version using the app identity.

    Requires the optional ``azure`` package extra. No default credential chain is used.
    """
    stack = AsyncExitStack()
    failure = "signing_key_unavailable"
    try:
        identity: Any = importlib.import_module("azure.identity.aio")
        keys: Any = importlib.import_module("azure.keyvault.keys.aio")
        crypto: Any = importlib.import_module("azure.keyvault.keys.crypto.aio")
        algorithms: Any = importlib.import_module("azure.keyvault.keys.crypto")
        parsed = urlsplit(config.key_id or "")
        credential = await stack.enter_async_context(
            identity.ManagedIdentityCredential(client_id=config.azure_client_id)
        )
        client = await stack.enter_async_context(
            keys.KeyClient(vault_url=f"https://{parsed.netloc}", credential=credential)
        )
        key = await client.get_key(parsed.path.split("/")[2])
        if key.properties.enabled is False:
            raise ManagedIdentityError("signing_key_missing")
        public = key.key
        if public.kty != "EC" or public.crv != "P-256" or public.d is not None:
            raise ManagedIdentityError("signing_key_invalid")
        jwk = {
            "kty": "EC",
            "crv": "P-256",
            "x": base64url_encode(public.x).decode(),
            "y": base64url_encode(public.y).decode(),
        }
        kid = thumbprint(jwk)
        if not isinstance(key.id, str) or not key.id.startswith((config.key_id or "") + "/"):
            raise ManagedIdentityError("signing_key_invalid")
        signer = await stack.enter_async_context(crypto.CryptographyClient(key.id, credential))
        return SigningKey(
            kid, _assertion_signer(signer, algorithms.SignatureAlgorithm.es256, kid), stack.aclose
        )
    except asyncio.CancelledError:
        await stack.aclose()
        raise
    except ImportError:
        failure = "azure_signing_dependency_missing"
    except ManagedIdentityError as error:
        failure = error.code
    except Exception as error:
        if getattr(error, "status_code", None) == 404:
            failure = "signing_key_missing"
    await stack.aclose()
    raise ManagedIdentityError(failure)


def _assertion_signer(
    signer: Any, algorithm: Any, kid: str
) -> Callable[[Dict[str, Any]], Awaitable[str]]:
    async def sign(claims: Dict[str, Any]) -> str:
        message = _segment({"alg": "ES256", "typ": "JWT", "kid": kid}) + b"." + _segment(claims)
        try:
            result = await signer.sign(algorithm, hashlib.sha256(message).digest())
            signature: bytes = result.signature
            if len(signature) != 64:
                raise ValueError("Invalid signature")
            return (message + b"." + base64url_encode(signature)).decode()
        except Exception:
            pass
        raise ManagedIdentityError("signing_failed")

    return sign
