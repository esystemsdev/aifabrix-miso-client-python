"""App-owned ES256 assertion signing. Private keys never leave their owner."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from jwt.utils import base64url_encode

from ..models.managed_identity import ManagedIdentityConfig, ManagedIdentityError

KEY_FILE = "/mnt/miso-key/signing-key.pem"


def thumbprint(public: Dict[str, str]) -> str:
    """Compute an RFC 7638 thumbprint using only canonical P-256 public members."""
    canonical = {name: public[name] for name in ("crv", "kty", "x", "y")}
    if canonical["crv"] != "P-256" or canonical["kty"] != "EC":
        raise ManagedIdentityError("signing_key_invalid")
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
    return base64url_encode(hashlib.sha256(raw).digest()).decode()


def assertion_claims(client_id: str, issuer: str) -> Dict[str, Any]:
    """Build a unique assertion with a maximum sixty-second lifetime."""
    now = int(time.time())
    return {
        "iss": client_id,
        "sub": client_id,
        "aud": issuer,
        "iat": now,
        "exp": now + 60,
        "jti": str(uuid.uuid4()),
    }


@dataclass(repr=False)
class SigningKey:
    """One resolved key version and its assertion signer."""

    kid: str
    sign: Callable[[Dict[str, Any]], Awaitable[str]]
    close: Callable[[], Awaitable[None]]


async def _nothing() -> None:
    pass


def _read_docker_key() -> ec.EllipticCurvePrivateKey:
    """Read an owner-only regular file without following symlinks."""
    descriptor = os.open(KEY_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.geteuid()
            or info.st_size > 16384
        ):
            raise ManagedIdentityError("signing_key_invalid")
        raw = stream.read(16385)
    if not raw.startswith(b"-----BEGIN PRIVATE KEY-----"):
        raise ManagedIdentityError("signing_key_invalid")
    key = serialization.load_pem_private_key(raw, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ManagedIdentityError("signing_key_invalid")
    return key


async def docker_signing_key() -> SigningKey:
    """Reload Docker's fixed file each sign-in and sanitize all parser failures."""
    failure = "signing_key_invalid"
    try:
        key = await asyncio.to_thread(_read_docker_key)
        numbers = key.public_key().public_numbers()
        public = {
            "kty": "EC",
            "crv": "P-256",
            "x": base64url_encode(numbers.x.to_bytes(32, "big")).decode(),
            "y": base64url_encode(numbers.y.to_bytes(32, "big")).decode(),
        }
        kid = thumbprint(public)

        async def sign(claims: Dict[str, Any]) -> str:
            return jwt.encode(claims, key, algorithm="ES256", headers={"kid": kid})

        return SigningKey(kid, sign, _nothing)
    except FileNotFoundError:
        failure = "signing_key_missing"
    except Exception:
        pass
    raise ManagedIdentityError(failure)


async def resolve_signing_key(config: ManagedIdentityConfig) -> SigningKey:
    """Resolve exactly one configured platform; never fall back between platforms."""
    if config.key_id:
        from .managed_signing_azure import azure_signing_key

        return await azure_signing_key(config)
    return await docker_signing_key()
