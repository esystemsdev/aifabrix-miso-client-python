"""Explicit, immutable managed identity configuration and policy contracts."""

from typing import Dict, List, Optional
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..errors import AuthenticationError


class ManagedIdentityError(AuthenticationError):
    """Value-free managed authentication failure safe for application diagnostics."""

    def __init__(self, code: str):
        super().__init__(code, auth_method="bearer")
        self.code = code


def trusted_url(value: str, allow_http: bool = False) -> str:
    """Validate a configured destination without credentials or URL parameters.

    HTTPS is required unless `allow_http` is set. Only the internal transports use it, behind SSL
    offload: Keycloak when a public HTTPS issuer is configured, and the controller when a public
    HTTPS controller URL is configured.
    """
    parsed = urlsplit(value)
    if (
        parsed.scheme not in (("http", "https") if allow_http else ("https",))
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or "\\" in value
    ):
        raise ValueError("Managed identity requires a trusted HTTPS URL")
    return value.rstrip("/")


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _url_host(value: str) -> str:
    """The host[:port] a URL names, lowercase and without its scheme's default port."""
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower()
    if ":" in host:
        host = "[" + host + "]"
    port = parsed.port
    if port is None or port == _DEFAULT_PORTS.get(parsed.scheme.lower()):
        return host
    return host + ":" + str(port)


class ManagedIdentityConfig(BaseModel):
    """Select app-owned signing explicitly; absence preserves legacy authentication.

    Args:
        application_key: Application constant supplied in code.
        server_url: Trusted internal Keycloak base URL for the token grant and JWKS. It may be
            http (SSL offload) only when public_server_url is set.
        realm: Keycloak realm name.
        controller_audience: Miso's KEYCLOAK_CLIENT_ID.
        public_server_url: Public HTTPS issuer base, if different from internal transport. The
            assertion audience and the token issuer check always use the issuer base.
        key_id: Versionless Azure Key Vault key identifier; absent selects Docker's fixed file.
        azure_client_id: Optional existing user-assigned managed identity client ID.
        receivers: Trusted receiver application keys mapped to their API base URLs.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    application_key: str = Field(min_length=1)
    server_url: str
    realm: str = Field(min_length=1)
    controller_audience: str = Field(min_length=1)
    public_server_url: Optional[str] = None
    key_id: Optional[str] = None
    azure_client_id: Optional[str] = None
    receivers: Dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_destinations(self) -> "ManagedIdentityConfig":
        """Reject untrusted transport and versioned Azure configuration."""
        if self.public_server_url:
            trusted_url(self.public_server_url)
        trusted_url(self.server_url, self.internal_http_allowed)
        for key, url in self.receivers.items():
            if not key.strip():
                raise ValueError("Receiver application key is required")
            trusted_url(url)
        if self.key_id:
            trusted_url(self.key_id)
            parts = urlsplit(self.key_id).path.split("/")
            if len(parts) != 3 or parts[1] != "keys" or not parts[2]:
                raise ValueError("Azure key ID must be versionless")
        return self

    @property
    def issuer(self) -> str:
        """Exact public realm issuer used in assertions and access-token verification."""
        return trusted_url(self.public_server_url or self.server_url) + self.realm_path

    @property
    def realm_path(self) -> str:
        """Encoded realm path shared by trusted token and JWKS transports."""
        return "/realms/" + quote(self.realm, safe="")

    @property
    def internal_http_allowed(self) -> bool:
        """Plain http is allowed for the internal transport only beside a public issuer."""
        return bool(self.public_server_url)

    @property
    def token_endpoint(self) -> str:
        """Configured Keycloak grant endpoint; never derived from token claims."""
        base = trusted_url(self.server_url, self.internal_http_allowed)
        return base + self.realm_path + "/protocol/openid-connect/token"

    @property
    def jwks_endpoint(self) -> str:
        """Configured Keycloak verification-key endpoint."""
        base = trusted_url(self.server_url, self.internal_http_allowed)
        return base + self.realm_path + "/protocol/openid-connect/certs"

    def public_forward_headers(self) -> Dict[str, str]:
        """Name the public Keycloak host on the internal grant and JWKS calls.

        Keycloak behind a proxy that trusts forwarded headers stamps its issuer from the host a
        request names. When the public and internal hosts differ, the pair names the public host
        (lowercase, without its scheme's default port) and scheme, so the issuer Keycloak stamps
        is the public one the assertion audience and the token check use. The connection itself
        stays on server_url. One host, or no public URL, sends nothing.
        """
        if not self.public_server_url:
            return {}
        public = _url_host(self.public_server_url)
        if public == _url_host(self.server_url):
            return {}
        return {
            "X-Forwarded-Host": public,
            "X-Forwarded-Proto": urlsplit(self.public_server_url).scheme.lower(),
        }


class PolicyApplication(BaseModel):
    """Authoritative application binding returned by Miso."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    id: str = Field(min_length=1)
    key: str = Field(min_length=1)


class PolicyReceiver(PolicyApplication):
    """Receiver installation to which the policy applies."""

    environmentId: str = Field(min_length=1)


class ReceiverPolicy(BaseModel):
    """Validated receiver policy payload (not an unverified token claim)."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)
    authenticated: bool
    application: PolicyApplication
    environment: PolicyApplication
    receiver: PolicyReceiver
    permissions: List[str]
    expiresAt: str
    maxAgeSeconds: int = Field(ge=0, le=60)


def trusted_https_url(value: str) -> str:
    """Validate a configured TLS destination without exposing its value on failure."""
    try:
        parts = urlsplit(value)
        if (
            parts.scheme == "https"
            and parts.hostname
            and parts.username is None
            and parts.password is None
            and parts.port != 0
            and not any(c in value for c in ("?", "#", "\\", "%"))
            and all(32 < ord(c) < 127 for c in value)
            and "//" not in parts.path
            and all(part not in (".", "..") for part in parts.path.split("/"))
        ):
            return value.rstrip("/")
    except ValueError:
        pass
    raise ValueError("Managed identity requires a trusted HTTPS URL")


class ManagedIdentityOptions(BaseModel):
    """Paths to a workload certificate, key and optional CA trust bundle."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)
    issuer_url: str = Field(repr=False)
    audience: str = Field(min_length=1)
    certificate_path: str = Field(repr=False, min_length=1)
    private_key_path: str = Field(repr=False, min_length=1)
    ca_path: str | None = Field(default=None, repr=False, min_length=1)

    @field_validator("issuer_url")
    @classmethod
    def validate_issuer(cls, value: str) -> str:
        """Validate the configured Keycloak realm URL."""
        return trusted_https_url(value)
