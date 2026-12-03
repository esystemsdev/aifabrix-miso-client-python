"""Server-only configuration for certificate-bound Keycloak workloads."""

from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator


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
