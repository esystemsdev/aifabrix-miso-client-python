"""Strict v1 parsing and independent wall/monotonic snapshot deadlines."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Dict, FrozenSet, List, Optional, Tuple, cast

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictInt, ValidationError

from ..models.bootstrap import BootstrapContext, BootstrapError

MAX_BODY = 1024 * 1024
# The only private credentials an application may opt in to receiving in its managed snapshot. Miso
# delivers each one to one application only, through a fixed key vault binding.
ALLOWED_PRIVATE_BINDINGS: FrozenSet[str] = frozenset({"CERTIFICATE_PRIVATE_KEY"})
# Any private key armor header, in any case: plain, RSA, EC, ENCRYPTED, OPENSSH and the like,
# and a PGP PRIVATE KEY BLOCK.
_PEM_PRIVATE_KEY = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----", re.IGNORECASE
)
_MANAGED_REFERENCE = (
    r"(?:^|[/\\])managed-identity-[a-z0-9-]+-[a-f0-9]{64}(?:\.pem|keyvault)?(?:$|[/?#])"
)
RESERVED_KEYS = {
    "MISO_AUTH_MODE",
    "MISO_AUTH_STRATEGY",
    "MISO_AUTH_STRATEGY",
    "MISO_CONTROLLER_URL",
    "MISO_CLIENTID",
    "MISO_CLIENT_ID",
    "MISO_CLIENTSECRET",
    "MISO_CLIENT_SECRET",
    "MISO_CLIENT_TOKEN_URI",
}


class ConfigurationSnapshot(BaseModel):
    """Confidential validated response; values never appear in repr/dumps."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    protocolVersion: StrictInt
    issuedAt: str
    context: BootstrapContext
    configuration: Dict[str, SecretStr] = Field(repr=False, exclude=True)
    refreshAfter: str
    expiresAt: str


class Snapshot(ConfigurationSnapshot):
    """Legacy snapshot carries its own proprietary token."""

    clientId: str = Field(min_length=1, max_length=256)
    clientToken: SecretStr = Field(repr=False, exclude=True)
    clientTokenExpiresAt: str


def unique_object(pairs: List[Tuple[str, object]]) -> Dict[str, object]:
    """Reject duplicate members before model construction."""
    result: Dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate member")
        result[key] = value
    return result


def timestamp(value: str) -> float:
    """Parse an explicit UTC RFC3339 timestamp."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{3})?Z", value, flags=re.ASCII):
        raise ValueError("invalid timestamp")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _validate_values(snapshot: ConfigurationSnapshot, now: float) -> None:
    """Enforce fixed v1 types, bounds and timing policy."""
    issued = timestamp(snapshot.issuedAt)
    if snapshot.protocolVersion != 1 or abs(now - issued) > 30:
        raise ValueError("protocol or clock")
    for value, delta in (
        (snapshot.refreshAfter, 120),
        (snapshot.expiresAt, 900),
    ):
        if timestamp(value) != issued + delta:
            raise ValueError("invalid deadline")
    if timestamp(snapshot.refreshAfter) <= now:
        raise ValueError("past refresh")
    if isinstance(snapshot, Snapshot):
        token = snapshot.clientToken.get_secret_value()
        if (
            not token
            or len(token) > 65536
            or timestamp(snapshot.clientTokenExpiresAt) != issued + 300
        ):
            raise ValueError("invalid token")
    if len(snapshot.configuration) > 256:
        raise ValueError("invalid bounds")
    for name, secret in snapshot.configuration.items():
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", name) or name in RESERVED_KEYS:
            raise ValueError("invalid key")
        if len(secret.get_secret_value().encode("utf-8")) > 65536:
            raise ValueError("oversize value")


def parse_snapshot(body: bytes, now: float) -> Snapshot:
    """Parse broker bytes without retaining sensitive validation exceptions.

    Args:
        body: Decoded, size-bounded HTTP response bytes.
        now: Wall-clock receipt time in seconds.

    Returns:
        Validated confidential snapshot.
    """
    result: Optional[Snapshot] = None
    try:
        if len(body) > MAX_BODY:
            raise ValueError("oversize")
        raw = cast(object, json.loads(body, object_pairs_hook=unique_object))
        if not isinstance(raw, dict):
            raise ValueError("envelope")
        envelope = cast(Dict[str, object], raw)
        if set(envelope) != {"success", "data"} or envelope.get("success") is not True:
            raise ValueError("envelope")
        candidate = Snapshot.model_validate(envelope.get("data"))
        _validate_values(candidate, now)
        result = candidate
    except (ValueError, TypeError, ValidationError, RecursionError):
        result = None  # Discard sensitive input/errors before raising a safe category.
    if result is None:
        raise BootstrapError("protocol-error")
    return result


class SnapshotClock:
    """Conservative deadlines that cannot be extended by a wall-clock rollback."""

    def __init__(self, snapshot: ConfigurationSnapshot, wall: float, monotonic: float):
        self.token = (
            timestamp(snapshot.clientTokenExpiresAt) - 30 if isinstance(snapshot, Snapshot) else 0
        )
        self.secrets = timestamp(snapshot.expiresAt) - 30
        self.wall = wall
        self.monotonic = monotonic

    def now(self, wall: float, monotonic: float) -> float:
        """Return the later of wall time and monotonic elapsed time."""
        return max(wall, self.wall + max(0, monotonic - self.monotonic))


def parse_managed_snapshot(
    body: bytes, now: float, allowed_private_bindings: FrozenSet[str] = frozenset()
) -> ConfigurationSnapshot:
    """Parse the strict six-field managed variant, refusing legacy token fields.

    Args:
        body: Decoded, size-bounded HTTP response bytes.
        now: Wall-clock receipt time in seconds.
        allowed_private_bindings: Names the application opted in to receiving as private
            credentials. Only names in ALLOWED_PRIVATE_BINDINGS count; any other is ignored.

    Returns:
        Validated confidential snapshot.
    """
    allowed = allowed_private_bindings & ALLOWED_PRIVATE_BINDINGS
    try:
        if len(body) > MAX_BODY:
            raise ValueError("oversize")
        raw: object = json.loads(body, object_pairs_hook=unique_object)
        if not isinstance(raw, dict):
            raise ValueError("envelope")
        envelope = cast(Dict[str, object], raw)
        if set(envelope) != {"success", "data"} or envelope.get("success") is not True:
            raise ValueError("envelope")
        result = ConfigurationSnapshot.model_validate(envelope.get("data"))
        _validate_values(result, now)
        protected = RESERVED_KEYS | {
            "MISO_CLIENT_KEY_ID",
            "AZURE_CLIENT_ID",
            "KEYCLOAK_SERVER_URL",
            "KEYCLOAK_PUBLIC_SERVER_URL",
            "KEYCLOAK_REALM",
            "KEYCLOAK_CLIENT_ID",
        }
        if any(
            name in protected or _refused_value(name, value.get_secret_value(), allowed)
            for name, value in result.configuration.items()
        ):
            raise ValueError("authentication settings")
        return result
    except (ValueError, TypeError, RecursionError):
        pass
    raise BootstrapError("protocol-error")


def _refused_value(name: str, value: str, allowed: FrozenSet[str]) -> bool:
    """An opted-in binding skips the name and PEM checks, never the managed-reference one."""
    if name in allowed:
        return bool(re.search(_MANAGED_REFERENCE, value.strip(), re.IGNORECASE))
    return _private_auth_value(name, value)


def _private_auth_value(name: str, value: str) -> bool:
    """Match Miso's reserved private-auth names and managed credential references."""
    normalized = re.sub("[^a-z0-9]", "", name.lower())
    aliases = (normalized, normalized.removesuffix("keyvault"), normalized.removesuffix("vault"))
    suffixes = (
        "privatekey",
        "mtlskey",
        "tlsclientkey",
        "clienttlskey",
        "clientcertificatekey",
        "workloadcredential",
        "managedidentitycredential",
        "misoclientsecret",
        "misoclienttoken",
        "jwtsecret",
    )
    reference = _MANAGED_REFERENCE
    return (
        any(alias.endswith(suffixes) for alias in aliases)
        or bool(re.search(reference, name.strip(), re.IGNORECASE))
        or bool(re.search(reference, value.strip(), re.IGNORECASE))
        or bool(_PEM_PRIVATE_KEY.search(value))
    )


def parse_configuration_snapshot(
    body: bytes, now: float, allowed_private_bindings: FrozenSet[str] = frozenset()
) -> ConfigurationSnapshot:
    """Parse the token-free Miso bootstrap response."""
    return parse_managed_snapshot(body, now, allowed_private_bindings)
