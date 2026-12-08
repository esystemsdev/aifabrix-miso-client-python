"""Configuration types for MisoClient SDK.

This module contains Pydantic models that define the configuration structure
and data types used throughout the MisoClient SDK.
"""

from typing import Any, Callable, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from .bootstrap import ApplicationTokenProvider
from .managed_identity import ManagedIdentityConfig, ManagedIdentityOptions, trusted_https_url

# Authentication method types
AuthMethod = Literal["bearer", "client-token", "client-credentials", "api-key"]
LogLevel = Literal["error", "warn", "audit", "info", "debug"]


class RedisConfig(BaseModel):
    """Redis connection configuration."""

    host: str = Field(..., description="Redis host")
    port: int = Field(default=6379, description="Redis port")
    password: Optional[str] = Field(default=None, description="Redis password")
    db: int = Field(default=0, description="Redis database number")
    key_prefix: str = Field(default="miso:", description="Key prefix for Redis keys")


class AuditConfig(BaseModel):
    """Audit logging configuration for HTTP client."""

    enabled: Optional[bool] = Field(
        default=True, description="Enable/disable audit logging (default: true)"
    )
    level: Optional[Literal["minimal", "standard", "detailed", "full"]] = Field(
        default="detailed", description="Audit detail level (default: 'detailed')"
    )
    maxResponseSize: Optional[int] = Field(
        default=10000, description="Truncate responses larger than this (default: 10000 bytes)"
    )
    maxMaskingSize: Optional[int] = Field(
        default=50000,
        description="Skip masking for objects larger than this (default: 50000 bytes)",
    )
    batchSize: Optional[int] = Field(
        default=10, description="Batch size for queued logs (default: 10)"
    )
    batchInterval: Optional[int] = Field(
        default=100, description="Flush interval in milliseconds (default: 100)"
    )
    skipEndpoints: Optional[List[str]] = Field(
        default=None, description="Array of endpoint patterns to exclude from audit logging"
    )
    circuitBreaker: Optional["CircuitBreakerConfig"] = Field(
        default=None, description="Circuit breaker configuration for HTTP logging"
    )


class AuthStrategy(BaseModel):
    """Authentication strategy configuration.

    Defines which authentication methods to try and in what priority order.
    Methods are tried in the order specified until one succeeds.
    """

    methods: List[AuthMethod] = Field(
        default=["bearer", "client-token"],
        description="Array of auth methods in priority order (default: ['bearer', 'client-token'])",
    )
    bearerToken: Optional[str] = Field(
        default=None, description="Optional bearer token for bearer auth"
    )
    apiKey: Optional[str] = Field(default=None, description="Optional API key for api-key auth")


class MisoClientConfig(BaseModel):
    """Main MisoClient configuration.

    Required fields:
    - controller_url: Miso Controller base URL
    - client_id: Client identifier for authentication
    - client_secret: Client secret for authentication

    Optional fields:
    - redis: Redis configuration for caching
    - log_level: Logging level (debug, info, warn, error)
    - cache: Cache TTL settings for roles and permissions
    - api_key: API key for testing (bypasses OAuth2 authentication)
    """

    controller_url: str = Field(..., description="Miso Controller base URL")
    client_id: str = Field(..., description="Client identifier for authentication")
    model_config = ConfigDict(arbitrary_types_allowed=True, hide_input_in_errors=True)
    client_secret: Optional[str] = Field(
        default=None, repr=False, description="Legacy client secret"
    )
    managed_identity: StrictBool | ManagedIdentityConfig = False
    managed_identity_options: Optional[ManagedIdentityOptions] = Field(
        default=None, exclude=True, repr=False
    )
    application_token_provider: SkipJsonSchema[Optional[ApplicationTokenProvider]] = Field(
        default=None, exclude=True, repr=False
    )
    runtime_guard: SkipJsonSchema[Optional[Callable[[], None]]] = Field(
        default=None, exclude=True, repr=False
    )

    @field_validator("managed_identity", mode="before")
    @classmethod
    def validate_identity_selection(cls, value: Any) -> Any:
        """Reject coerced certificate flags and unsupported identity options."""
        if isinstance(value, dict):
            return ManagedIdentityConfig.model_validate(value)
        if not isinstance(value, (bool, ManagedIdentityConfig)):
            raise ValueError("Managed identity must be a Boolean or signed-JWT configuration")
        return value

    @model_validator(mode="after")
    def validate_authentication(self) -> "MisoClientConfig":
        """Choose either managed OAuth, legacy credentials or a legacy runtime provider."""
        if self.signing_identity is not None:
            if (
                self.managed_identity_options is not None
                or self.application_token_provider is not None
            ):
                raise ValueError("Signing identity cannot be combined with another token provider")
            if not self.client_id or any(character.isspace() for character in self.client_id):
                raise ValueError("Managed identity requires a valid client identifier")
            return self
        if self.managed_identity is True:
            if self.managed_identity_options is None or self.application_token_provider is not None:
                raise ValueError("Managed authentication requires its own TLS options")
            if not self.client_id.strip():
                raise ValueError("Managed authentication requires a client identifier")
            trusted_https_url(self.controller_url)
            # Managed workloads are pinned to controller_url regardless of legacy URL aliases.
            return self
        if self.application_token_provider is None and self.client_secret is None:
            raise ValueError("client_secret is required without an application token provider")
        if self.application_token_provider is not None and self.client_secret is not None:
            raise ValueError("Choose credentials or an application token provider")
        return self

    @property
    def signing_identity(self) -> Optional[ManagedIdentityConfig]:
        """Return explicit signed assertion configuration, when selected."""
        if isinstance(self.managed_identity, ManagedIdentityConfig):
            return self.managed_identity
        return None

    redis: Optional[RedisConfig] = Field(default=None, description="Optional Redis configuration")
    log_level: Literal["debug", "info", "warn", "error"] = Field(
        default="info", description="Log level"
    )
    cache: Optional[Dict[str, int]] = Field(
        default=None,
        description="Cache TTL settings: permission_ttl, role_ttl, user_ttl, validation_ttl",
    )
    api_key: Optional[str] = Field(
        default=None,
        description="API key for testing - bypasses OAuth2 validation when bearer token matches",
    )
    sensitive_fields_config: Optional[str] = Field(
        default=None, description="Path to sensitive fields configuration JSON file"
    )
    audit: Optional["AuditConfig"] = Field(default=None, description="Audit logging configuration")
    emit_events: Optional[bool] = Field(
        default=False,
        description="Emit log events instead of sending via HTTP/Redis (default: false)",
    )
    authStrategy: Optional["AuthStrategy"] = Field(
        default=None,
        description="Authentication strategy configuration (default: ['bearer', 'client-token'])",
    )
    clientTokenUri: Optional[str] = Field(
        default=None,
        description="URI for client token endpoint (default: '/api/v1/auth/token')",
    )
    allowedOrigins: Optional[List[str]] = Field(
        default=None,
        description="Array of allowed origins for CORS validation",
    )
    controllerPublicUrl: Optional[str] = Field(
        default=None,
        description="Public controller URL for browser environments (accessible from internet)",
    )
    controllerPrivateUrl: Optional[str] = Field(
        default=None,
        description="Private controller URL for server environments (internal network access)",
    )
    encryption_key: Optional[str] = Field(
        default=None,
        description="Encryption key for encrypt/decrypt operations (MISO_ENCRYPTION_KEY or ENCRYPTION_KEY env var)",
    )

    @property
    def role_ttl(self) -> int:
        """Get role cache TTL in seconds."""
        if self.cache and "role_ttl" in self.cache:
            return self.cache["role_ttl"]
        return self.cache.get("roleTTL", 900) if self.cache else 900  # 15 minutes default

    @property
    def permission_ttl(self) -> int:
        """Get permission cache TTL in seconds."""
        if self.cache and "permission_ttl" in self.cache:
            return self.cache["permission_ttl"]
        return self.cache.get("permissionTTL", 900) if self.cache else 900  # 15 minutes default

    @property
    def validation_ttl(self) -> int:
        """Get token validation cache TTL in seconds."""
        if self.cache and "validation_ttl" in self.cache:
            return self.cache["validation_ttl"]
        return self.cache.get("validationTTL", 120) if self.cache else 120  # 2 minutes default

    @property
    def user_ttl(self) -> int:
        """Get user info cache TTL in seconds."""
        if self.cache and "user_ttl" in self.cache:
            return self.cache["user_ttl"]
        return self.cache.get("userTTL", 300) if self.cache else 300  # 5 minutes default

    @property
    def encryption_cache_ttl(self) -> int:
        """Get encryption result cache TTL in seconds. 0 = disabled."""
        if self.cache and "encryption_cache_ttl" in self.cache:
            return int(self.cache["encryption_cache_ttl"])
        if self.cache and "encryptionCacheTTL" in self.cache:
            return int(self.cache["encryptionCacheTTL"])
        return self.cache.get("encryptionCacheTTL", 300) if self.cache else 300  # 5 min default


class ForeignKeyReference(BaseModel):
    """Foreign key reference object for API responses.

    Provides essential context about referenced entities without requiring additional lookups.
    Used consistently across all foreign keys in API response models.
    """

    id: str = Field(..., description="Entity ID (environment-specific identifier)")
    key: str = Field(..., description="Entity key (environment-agnostic identifier)")
    name: str = Field(
        ..., description="Entity name (displayName, name, or firstName/lastName for User)"
    )
    type: str = Field(
        ..., description="Entity type (e.g., 'Environment', 'User', 'Application', 'Controller')"
    )


class UserInfo(BaseModel):
    """User information from token validation."""

    id: str = Field(..., description="User ID")
    username: str = Field(..., description="Username")
    email: Optional[str] = Field(default=None, description="User email")
    firstName: Optional[str] = Field(default=None, description="First name")
    lastName: Optional[str] = Field(default=None, description="Last name")
    roles: Optional[List[str]] = Field(default=None, description="User roles")


class AuthResult(BaseModel):
    """Authentication result."""

    authenticated: bool = Field(..., description="Whether authentication was successful")
    user: Optional[UserInfo] = Field(default=None, description="User information if authenticated")
    error: Optional[str] = Field(default=None, description="Error message if authentication failed")


class LogEntry(BaseModel):
    """Log entry structure."""

    timestamp: str = Field(..., description="ISO timestamp")
    level: LogLevel = Field(..., description="Log level")
    environment: str = Field(..., description="Environment name (extracted by backend)")
    application: str = Field(..., description="Application identifier (clientId)")
    clientId: Optional[str] = Field(
        default=None, description="Pipeline/client credential identifier"
    )
    applicationId: Optional["ForeignKeyReference"] = Field(
        default=None, description="Application reference (foreign key object)"
    )
    userId: Optional["ForeignKeyReference"] = Field(
        default=None, description="User reference (foreign key object)"
    )
    message: str = Field(..., description="Log message")
    context: Optional[Dict[str, Any]] = Field(default=None, description="Additional context")
    correlationId: Optional[str] = Field(default=None, description="Correlation ID for tracing")
    requestId: Optional[str] = Field(default=None, description="Request ID")
    sessionId: Optional[str] = Field(default=None, description="Session ID")
    stackTrace: Optional[str] = Field(default=None, description="Stack trace for errors")
    ipAddress: Optional[str] = Field(default=None, description="IP address")
    userAgent: Optional[str] = Field(default=None, description="User agent")
    hostname: Optional[str] = Field(default=None, description="Hostname")

    # Indexed context fields (top-level for fast queries)
    sourceId: Optional[str] = Field(default=None, description="ExternalDataSource.id")
    sourceDisplayName: Optional[str] = Field(default=None, description="Human-readable source name")
    externalSystemId: Optional[str] = Field(default=None, description="ExternalSystem.id")
    externalSystemDisplayName: Optional[str] = Field(
        default=None, description="Human-readable system name"
    )
    recordId: Optional[str] = Field(default=None, description="ExternalRecord.id")
    recordDisplayName: Optional[str] = Field(
        default=None, description="Human-readable record identifier"
    )

    # Credential context (for performance analysis)
    credentialId: Optional[str] = Field(default=None, description="Credential ID")
    credentialType: Optional[str] = Field(
        default=None, description="Credential type (apiKey, oauth2, etc.)"
    )

    # Request/Response metrics
    requestSize: Optional[int] = Field(default=None, description="Request body size in bytes")
    responseSize: Optional[int] = Field(default=None, description="Response body size in bytes")
    durationMs: Optional[int] = Field(default=None, description="Duration in milliseconds")
    durationSeconds: Optional[float] = Field(default=None, description="Duration in seconds")
    timeout: Optional[float] = Field(default=None, description="Request timeout in seconds")
    retryCount: Optional[int] = Field(default=None, description="Number of retry attempts")

    # Error classification
    errorCategory: Optional[str] = Field(
        default=None, description="Error category: network, timeout, auth, validation, server"
    )
    httpStatusCategory: Optional[str] = Field(
        default=None, description="HTTP status category: 2xx, 4xx, 5xx"
    )


class RoleResult(BaseModel):
    """Role query result."""

    userId: str = Field(..., description="User ID")
    roles: List[str] = Field(..., description="List of user roles")
    environment: str = Field(..., description="Environment name")
    application: str = Field(..., description="Application name")


class PermissionResult(BaseModel):
    """Permission query result."""

    userId: str = Field(..., description="User ID")
    permissions: List[str] = Field(..., description="List of user permissions")
    environment: str = Field(..., description="Environment name")
    application: str = Field(..., description="Application name")


class ClientTokenResponse(BaseModel):
    """Client token response."""

    success: bool = Field(..., description="Whether token request was successful")
    token: str = Field(..., description="Client token")
    expiresIn: int = Field(..., description="Token expiration in seconds")
    expiresAt: str = Field(..., description="Token expiration ISO timestamp")


class ClientLoggingOptions(BaseModel):
    """Options for client logging.

    Supports overwriting application context for dataplane use cases where external
    applications need logging on their behalf.
    """

    maskSensitiveData: Optional[bool] = Field(default=None, description="Enable data masking")
    # Application context overwrites (for dataplane use cases)
    application: Optional[str] = Field(
        default=None, description="Override application name (for dataplane logging)"
    )
    environment: Optional[str] = Field(
        default=None, description="Override environment name (for dataplane logging)"
    )

    # Indexed context
    sourceId: Optional[str] = Field(default=None, description="ExternalDataSource.id")
    sourceDisplayName: Optional[str] = Field(default=None, description="Human-readable source name")
    externalSystemId: Optional[str] = Field(default=None, description="ExternalSystem.id")
    externalSystemDisplayName: Optional[str] = Field(
        default=None, description="Human-readable system name"
    )
    recordId: Optional[str] = Field(default=None, description="ExternalRecord.id")
    recordDisplayName: Optional[str] = Field(
        default=None, description="Human-readable record identifier"
    )

    # Credential context
    credentialId: Optional[str] = Field(default=None, description="Credential ID")
    credentialType: Optional[str] = Field(default=None, description="Credential type")

    # Request metrics
    responseSize: Optional[int] = Field(default=None, description="Response body size in bytes")
    durationMs: Optional[int] = Field(default=None, description="Duration in milliseconds")
    durationSeconds: Optional[float] = Field(default=None, description="Duration in seconds")
    timeout: Optional[float] = Field(default=None, description="Request timeout in seconds")
    retryCount: Optional[int] = Field(default=None, description="Retry count")

    # Error classification
    errorCategory: Optional[str] = Field(default=None, description="Error category")
    httpStatusCategory: Optional[str] = Field(default=None, description="HTTP status category")


class CircuitBreakerConfig(BaseModel):
    """Circuit breaker configuration for HTTP logging."""

    failureThreshold: Optional[int] = Field(
        default=3, description="Number of consecutive failures before opening circuit (default: 3)"
    )
    resetTimeout: Optional[int] = Field(
        default=60, description="Seconds to wait before resetting circuit (default: 60)"
    )


class DataClientConfigResponse(BaseModel):
    """DataClient configuration returned by client-token endpoint.

    Contains all necessary configuration for browser-side DataClient initialization.
    """

    baseUrl: str = Field(..., description="API base URL (derived from request)")
    controllerUrl: str = Field(..., description="MISO Controller URL (from misoClient config)")
    controllerPublicUrl: Optional[str] = Field(
        default=None, description="Public controller URL for browser environments (if set)"
    )
    clientId: str = Field(..., description="Client ID (from misoClient config)")
    clientTokenUri: str = Field(..., description="Client token endpoint URI")


class ClientTokenEndpointResponse(BaseModel):
    """Client token endpoint response.

    Includes token, expiration, and DataClient configuration.
    """

    token: str = Field(..., description="Client token string")
    expiresIn: int = Field(..., description="Token expiration time in seconds")
    config: Optional[DataClientConfigResponse] = Field(
        default=None, description="DataClient configuration (included when includeConfig is true)"
    )


class ClientTokenEndpointOptions(BaseModel):
    """Options for createClientTokenEndpoint."""

    clientTokenUri: Optional[str] = Field(
        default="/api/v1/auth/client-token",
        description="Client token endpoint URI (default: '/api/v1/auth/client-token')",
    )
    expiresIn: Optional[int] = Field(
        default=1800, description="Token expiration time in seconds (default: 1800)"
    )
    includeConfig: Optional[bool] = Field(
        default=True, description="Whether to include DataClient config in response (default: true)"
    )
