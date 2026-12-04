"""Server-side Keycloak grant and certificate-scoped token lifetime management."""

from __future__ import annotations

import asyncio
import base64
import math
import re
import ssl
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, cast

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from ..errors import AuthenticationError
from ..models.managed_identity import ManagedIdentityOptions
from .jwt_tools import decode_token
from .shared_task import await_shared

MAX_TOKEN_REPLY = 1024 * 1024


def managed_trust_context(ca_path: Optional[str]) -> ssl.SSLContext:
    """Create a server-trust context; an unreadable CA bundle never leaks its path."""
    try:
        return ssl.create_default_context(cafile=ca_path)
    except (OSError, ValueError):
        pass
    raise AuthenticationError("Managed identity TLS trust is unavailable")


def _file_revision(path: Path) -> tuple[int, int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _read_certificate(path: Path) -> str:
    certificate = x509.load_pem_x509_certificate(path.read_bytes())
    return base64.urlsafe_b64encode(certificate.fingerprint(hashes.SHA256())).rstrip(b"=").decode()


@dataclass(frozen=True)
class _Credential:
    fingerprint: str
    revision: tuple[tuple[int, int, int, int, int], ...]
    context: ssl.SSLContext


@dataclass(frozen=True)
class _Grant:
    value: str = field(repr=False)
    renew_at: float
    context: ssl.SSLContext


class _TokenReply(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)
    access_token: SecretStr = Field(min_length=1, max_length=65_536)
    token_type: str
    expires_in: float = Field(gt=0, allow_inf_nan=False)


class ManagedOAuth:
    """A fixed issuer, client and audience with one cache per active certificate."""

    def __init__(self, client_id: str, options: ManagedIdentityOptions) -> None:
        self._options = options
        self._client_id = client_id
        self._credential: Optional[_Credential] = None
        self._grant: Optional[_Grant] = None
        self._pending: Optional[asyncio.Task[_Grant]] = None
        self._tasks: set[asyncio.Task[_Grant]] = set()
        self._generation = 0

    def _revision(self) -> tuple[tuple[int, int, int, int, int], ...]:
        paths = (
            self._options.certificate_path,
            self._options.private_key_path,
            self._options.ca_path,
        )
        return tuple(_file_revision(Path(p)) for p in paths if p)

    def _current_credential(self) -> _Credential:
        credential: Optional[_Credential] = None
        try:
            revision = self._revision()
            cached = self._credential
            if cached is not None and revision == cached.revision:
                return cached
            fingerprint = _read_certificate(Path(self._options.certificate_path))
            context = self.trust_context()
            context.load_cert_chain(
                self._options.certificate_path, self._options.private_key_path, password=b""
            )
            if revision == self._revision():
                credential = _Credential(fingerprint, revision, context)
        except (OSError, ValueError, AuthenticationError):
            pass
        self.clear()
        self._credential = credential
        if credential is None:
            raise AuthenticationError("Managed identity TLS credentials are unavailable")
        return credential

    def trust_context(self) -> ssl.SSLContext:
        """Create a server-trust context without installing a client credential."""
        return managed_trust_context(self._options.ca_path)

    def validate_credentials(self) -> None:
        """Check startup TLS material without requesting an access token."""
        self._current_credential()

    async def get_grant(self) -> _Grant:
        """Obtain a usable grant and the TLS context for exactly its certificate."""
        credential = self._current_credential()
        if self._grant is not None and self._grant.renew_at > time.monotonic():
            return self._grant
        if self._pending is None or self._pending.done():
            task = asyncio.create_task(self._acquire(credential, self._generation))
            self._pending = task
            self._tasks.add(task)
            task.add_done_callback(self._settle)
        return await await_shared(self._pending)

    def _settle(self, task: asyncio.Task[_Grant]) -> None:
        self._tasks.discard(task)
        if self._pending is task:
            self._pending = None
        if not task.cancelled():
            task.exception()

    async def _acquire(self, credential: _Credential, generation: int) -> _Grant:
        started = time.monotonic()
        body: Optional[bytes] = None
        try:
            body = await asyncio.wait_for(self._read_issuer_reply(credential.context), timeout=5.0)
        except (httpx.HTTPError, OSError, asyncio.TimeoutError):
            pass
        if body is None:
            raise AuthenticationError("Managed identity issuer is unavailable")
        grant = self._parse_grant(body, credential, started)
        self._current_credential()
        if generation != self._generation:
            raise AuthenticationError("Managed identity credentials changed during renewal")
        self._grant = grant
        return grant

    async def _read_issuer_reply(self, context: ssl.SSLContext) -> bytes:
        async with (
            httpx.AsyncClient(
                verify=context, timeout=5.0, trust_env=False, follow_redirects=False
            ) as issuer,
            issuer.stream(
                "POST",
                self._options.issuer_url + "/protocol/openid-connect/token",
                data={"grant_type": "client_credentials", "client_id": self._client_id},
                headers={"Accept-Encoding": "identity"},
            ) as response,
        ):
            if response.status_code != 200:
                raise AuthenticationError(
                    "Managed identity grant failed", status_code=response.status_code
                )
            if response.headers.get("content-encoding", "identity") != "identity":
                raise AuthenticationError("Managed identity issuer returned an invalid grant")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > MAX_TOKEN_REPLY:
                    raise AuthenticationError("Managed identity issuer returned an invalid grant")
                body.extend(chunk)
            return bytes(body)

    def _parse_grant(self, body: bytes, credential: _Credential, started: float) -> _Grant:
        grant: Optional[_Grant] = None
        try:
            reply = _TokenReply.model_validate_json(body)
            token = reply.access_token.get_secret_value()
            claims = decode_token(token)
            if (
                reply.token_type.lower() == "bearer"
                and re.fullmatch(r"[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+", token)
                and claims
                and self._matches(claims, credential)
            ):
                expiry = claims.get("exp")
                if (
                    isinstance(expiry, (float, int))
                    and not isinstance(expiry, bool)
                    and math.isfinite(expiry)
                ):
                    ttl = min(reply.expires_in, expiry - time.time())
                    renew_at = started + ttl - min(30, ttl * 0.1)
                    if ttl > 0 and renew_at > time.monotonic():
                        grant = _Grant(token, renew_at, credential.context)
        except (ValueError, OverflowError):
            pass
        if grant is None:
            raise AuthenticationError("Managed identity issuer returned an invalid grant")
        return grant

    def _matches(self, claims: dict[str, object], credential: _Credential) -> bool:
        # Decode to reject inconsistent replies from the authenticated issuer. Miso still
        # verifies signature, binding and authorization when it receives the token.
        binding = claims.get("cnf")
        audience = claims.get("aud")
        return (
            claims.get("iss") == self._options.issuer_url
            and claims.get("azp") == self._client_id
            and (
                audience == self._options.audience
                or isinstance(audience, list)
                and self._options.audience in cast(list[object], audience)
            )
            and isinstance(binding, dict)
            and cast(dict[str, object], binding).get("x5t#S256") == credential.fingerprint
        )

    def clear(self) -> None:
        """Discard the current grant and invalidate outstanding acquisition results."""
        self._generation += 1
        self._grant = None
        self._pending = None

    async def close(self) -> None:
        """Settle outstanding acquisition work and remove private TLS state."""
        self.clear()
        self._credential = None
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
