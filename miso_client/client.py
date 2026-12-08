"""MisoClient - Main SDK class for authentication, authorization, and logging.

This module contains the MisoClient class which provides a unified interface
for integrating with the Miso Controller.
"""

import asyncio
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional, cast

from .api.types.auth_types import (
    TokenExchangeResponse,
    ValidateClientTokenResponse,
)
from .models.config import AuthStrategy, MisoClientConfig, UserInfo
from .services.auth import AuthService
from .services.browser_session_refresh import SessionCookieMixin
from .services.cache import CacheService
from .services.encryption import EncryptionService
from .services.logger import LoggerService
from .services.permission import PermissionService
from .services.redis import RedisService
from .services.role import RoleService
from .utils.application_url_resolver import (
    resolve_public_application_url,
    resolve_public_origins,
)
from .utils.audit_log_queue import AuditLogQueue
from .utils.http_client import HttpClient
from .utils.internal_http_client import InternalHttpClient
from .utils.jwt_tools import extract_user_id

if TYPE_CHECKING:
    from .api.types.applications_types import (
        ApplicationStatusResponse,
        UpdateSelfStatusRequest,
        UpdateSelfStatusResponse,
    )
    from .models.encryption import EncryptResult
    from .services.application_context import ApplicationContextService


class MisoClient(SessionCookieMixin):
    """Main MisoClient SDK class for authentication, authorization, and logging.

    This client provides a unified interface for:
    - Token validation and user management
    - Role-based access control
    - Permission management
    - Application logging with Redis caching
    """

    def __init__(self, config: MisoClientConfig):
        """Initialize MisoClient with configuration."""
        self.config = config
        self._internal_http_client = InternalHttpClient(config)
        self.redis = RedisService(config.redis)
        self.logger = LoggerService(self._internal_http_client, self.redis)
        self.http_client = HttpClient(
            config, self.logger, internal_client=self._internal_http_client
        )

        from .api import ApiClient

        self.api_client = ApiClient(self.http_client)

        if config.audit and (config.audit.batchSize or config.audit.batchInterval):
            self.logger.audit_log_queue = AuditLogQueue(self.http_client, self.redis, config)
        self.logger.api_client = self.api_client

        from .utils.unified_logger_factory import set_default_logger_service

        set_default_logger_service(self.logger)

        self.cache = CacheService(self.redis)
        self.auth = AuthService(self.http_client, self.redis, self.cache, self.api_client)
        self.http_client.set_auth_service_for_refresh(self.auth)
        self.roles = RoleService(self.http_client, self.cache, self.api_client)
        self.permissions = PermissionService(self.http_client, self.cache, self.api_client)
        self.encryption = EncryptionService(self.http_client, config, self.cache)
        self._app_context_service: Optional["ApplicationContextService"] = None
        self.initialized = False

    # ==================== LIFECYCLE METHODS ====================

    async def initialize(self) -> None:
        """Initialize the client (connect to Redis if configured)."""
        if self.initialized:
            return
        if self.config.managed_identity is True:
            self.http_client.get_internal_client().validate_managed_credentials()
        managed = self.http_client.get_internal_client().managed_tokens
        if managed is not None:
            await managed.initialize()
        try:
            await self.redis.connect()
        except Exception:
            self.redis.connected = False
        self.initialized = True

    async def disconnect(self) -> None:
        """Disconnect from Redis."""
        await self.redis.disconnect()
        await self.http_client.close()
        self.initialized = False

    def is_initialized(self) -> bool:
        """Check if client is initialized."""
        return self.initialized

    # ==================== AUTHENTICATION METHODS ====================

    def get_token(self, req: object) -> str | None:
        """Extract Bearer token from request headers."""
        headers_obj: object
        if isinstance(req, dict):
            req_dict = cast(dict[str, Any], req)
            headers_obj = req_dict.get("headers", {})
        else:
            headers_obj = getattr(req, "headers", {})

        headers: dict[str, Any]
        if isinstance(headers_obj, dict):
            headers = cast(dict[str, Any], headers_obj)
        else:
            headers = {}
        auth_value = headers.get("authorization") or headers.get("Authorization")
        if not isinstance(auth_value, str):
            return None
        return auth_value[7:] if auth_value.startswith("Bearer ") else auth_value

    async def get_environment_token(self) -> str:
        """Get environment token using client credentials."""
        return await self.auth.get_environment_token()

    async def login(self, redirect: str, state: Optional[str] = None) -> Dict[str, Any]:
        """Initiate login flow."""
        return await self.auth.login(redirect, state)

    async def validate_token(
        self, token: str, auth_strategy: Optional[AuthStrategy] = None
    ) -> bool:
        """Validate token with controller."""
        return await self.auth.validate_token(token, auth_strategy=auth_strategy)

    async def get_user(
        self, token: str, auth_strategy: Optional[AuthStrategy] = None
    ) -> UserInfo | None:
        """Get user information from token."""
        return await self.auth.get_user(token, auth_strategy=auth_strategy)

    async def get_user_info(
        self, token: str, auth_strategy: Optional[AuthStrategy] = None
    ) -> UserInfo | None:
        """Get user information from GET /api/v1/auth/user endpoint."""
        return await self.auth.get_user_info(token, auth_strategy=auth_strategy)

    async def is_authenticated(
        self, token: str, auth_strategy: Optional[AuthStrategy] = None
    ) -> bool:
        """Check if user is authenticated."""
        return await self.auth.is_authenticated(token, auth_strategy=auth_strategy)

    async def exchange_token(self, delegated_token: str) -> TokenExchangeResponse:
        """Exchange a delegated token (from an identity provider) for a Keycloak token.

        Use the returned access token for subsequent authenticated calls
        (e.g. get_roles, get_permissions, validate_token).

        Args:
            delegated_token: Delegated token (from the configured identity provider) to exchange

        Returns:
            TokenExchangeResponse with effective Keycloak access token (accessToken field)

        Raises:
            MisoClientError: If request fails

        """
        return await self.auth.exchange_token(delegated_token)

    async def validate_client_token(
        self, token: str, *, send_as_header: bool = False
    ) -> ValidateClientTokenResponse:
        """Validate application token (x-client-token) with controller.

        Used by dataplane and other services. Results are cached to avoid
        extra controller calls.

        Args:
            token: Application token to validate
            send_as_header: If True, send token in x-client-token header;
                otherwise in body

        Returns:
            ValidateClientTokenResponse with validation result

        Raises:
            MisoClientError: If request fails (400 token missing, 401 invalid/expired)

        """
        return await self.auth.validate_client_token(token, send_as_header=send_as_header)

    async def logout(self, token: str) -> Dict[str, Any]:
        """Logout user by invalidating the access token."""
        user_id = extract_user_id(token)
        response = await self.auth.logout(token)
        if user_id:
            self.clear_user_token_refresh(user_id)
        await asyncio.gather(
            self.roles.clear_roles_cache(token),
            self.permissions.clear_permissions_cache(token),
            return_exceptions=True,
        )
        return response

    def register_user_token_refresh_callback(self, user_id: str, callback: Any) -> None:
        """Register refresh callback for a user."""
        self.http_client.register_user_token_refresh_callback(user_id, callback)

    def register_user_refresh_token(self, user_id: str, refresh_token: str) -> None:
        """Register refresh token for a user."""
        self.http_client.register_user_refresh_token(user_id, refresh_token)

    def clear_user_token_refresh(self, user_id: str) -> None:
        """Clear refresh callback and tokens for a user."""
        self.http_client.clear_user_token_refresh(user_id)

    # ==================== AUTHORIZATION METHODS ====================

    async def get_roles(
        self, token: str, auth_strategy: Optional[AuthStrategy] = None
    ) -> list[str]:
        """Get user roles (cached in Redis if available)."""
        return await self.roles.get_roles(token, auth_strategy=auth_strategy)

    async def has_role(
        self, token: str, role: str, auth_strategy: Optional[AuthStrategy] = None
    ) -> bool:
        """Check if user has specific role."""
        return await self.roles.has_role(token, role, auth_strategy=auth_strategy)

    async def has_any_role(
        self, token: str, roles: list[str], auth_strategy: Optional[AuthStrategy] = None
    ) -> bool:
        """Check if user has any of the specified roles."""
        return await self.roles.has_any_role(token, roles, auth_strategy=auth_strategy)

    async def has_all_roles(
        self, token: str, roles: list[str], auth_strategy: Optional[AuthStrategy] = None
    ) -> bool:
        """Check if user has all of the specified roles."""
        return await self.roles.has_all_roles(token, roles, auth_strategy=auth_strategy)

    async def refresh_roles(
        self, token: str, auth_strategy: Optional[AuthStrategy] = None
    ) -> list[str]:
        """Force refresh roles from controller (bypass cache)."""
        return await self.roles.refresh_roles(token, auth_strategy=auth_strategy)

    async def get_permissions(
        self, token: str, auth_strategy: Optional[AuthStrategy] = None
    ) -> list[str]:
        """Get user permissions (cached in Redis if available)."""
        return await self.permissions.get_permissions(token, auth_strategy=auth_strategy)

    async def has_permission(
        self, token: str, permission: str, auth_strategy: Optional[AuthStrategy] = None
    ) -> bool:
        """Check if user has specific permission."""
        return await self.permissions.has_permission(token, permission, auth_strategy=auth_strategy)

    async def has_any_permission(
        self, token: str, permissions: list[str], auth_strategy: Optional[AuthStrategy] = None
    ) -> bool:
        """Check if user has any of the specified permissions."""
        return await self.permissions.has_any_permission(
            token, permissions, auth_strategy=auth_strategy
        )

    async def has_all_permissions(
        self, token: str, permissions: list[str], auth_strategy: Optional[AuthStrategy] = None
    ) -> bool:
        """Check if user has all of the specified permissions."""
        return await self.permissions.has_all_permissions(
            token, permissions, auth_strategy=auth_strategy
        )

    async def refresh_permissions(
        self, token: str, auth_strategy: Optional[AuthStrategy] = None
    ) -> list[str]:
        """Force refresh permissions from controller (bypass cache)."""
        return await self.permissions.refresh_permissions(token, auth_strategy=auth_strategy)

    async def clear_permissions_cache(
        self, token: str, auth_strategy: Optional[AuthStrategy] = None
    ) -> None:
        """Clear cached permissions for a user."""
        return await self.permissions.clear_permissions_cache(token, auth_strategy=auth_strategy)

    # ==================== LOGGING METHODS ====================

    @property
    def log(self) -> LoggerService:
        """Get logger service for application logging."""
        return self.logger

    # ==================== ENCRYPTION METHODS ====================

    async def encrypt(self, plaintext: str, parameter_name: str) -> "EncryptResult":
        """Encrypt sensitive data via miso-controller."""
        return await self.encryption.encrypt(plaintext, parameter_name)

    async def decrypt(self, value: str, parameter_name: str) -> str:
        """Decrypt sensitive data via miso-controller."""
        return await self.encryption.decrypt(value, parameter_name)

    # ==================== CACHING METHODS ====================

    async def cache_get(self, key: str) -> Optional[Any]:
        """Get cached value."""
        return await self.cache.get(key)

    async def cache_set(self, key: str, value: Any, ttl: int) -> bool:
        """Set cached value with TTL."""
        return await self.cache.set(key, value, ttl)

    async def cache_delete(self, key: str) -> bool:
        """Delete cached value."""
        return await self.cache.delete(key)

    async def cache_delete_prefix(self, prefix: str) -> int:
        """Delete cached values whose keys start with prefix."""
        return await self.cache.delete_prefix(prefix)

    async def cache_clear(self) -> None:
        """Clear all cached values."""
        await self.cache.clear()

    # ==================== UTILITY METHODS ====================

    def get_config(self) -> MisoClientConfig:
        """Get current configuration."""
        return self.config.model_copy()

    def is_redis_connected(self) -> bool:
        """Check if Redis is connected."""
        return self.redis.is_connected()

    # ==================== AUTHENTICATION STRATEGY METHODS ====================

    def create_auth_strategy(
        self,
        methods: List[Literal["bearer", "client-token", "client-credentials", "api-key"]],
        bearer_token: Optional[str] = None,
        api_key: Optional[str] = None,
    ) -> AuthStrategy:
        """Create an authentication strategy object."""
        return AuthStrategy(methods=methods, bearerToken=bearer_token, apiKey=api_key)

    async def request_with_auth_strategy(
        self,
        method: Literal["GET", "POST", "PUT", "DELETE"],
        url: str,
        auth_strategy: AuthStrategy,
        data: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Any:
        """Make request with authentication strategy (priority-based fallback)."""
        return await self.http_client.request_with_auth_strategy(
            method, url, auth_strategy, data, **kwargs
        )

    # ==================== APPLICATION STATUS METHODS ====================

    def _get_app_context_service(self) -> "ApplicationContextService":
        """Get or create ApplicationContextService (lazy initialization)."""
        if self._app_context_service is None:
            from .services.application_context import ApplicationContextService

            self._app_context_service = ApplicationContextService(self._internal_http_client)
        return self._app_context_service

    async def update_my_application_status(
        self,
        body: "UpdateSelfStatusRequest",
        env_key: Optional[str] = None,
        auth_strategy: Optional[AuthStrategy] = None,
    ) -> "UpdateSelfStatusResponse":
        """Update own application status and URLs.

        Args:
            body: Update request (status, url, internalUrl, port)
            env_key: Environment key (if omitted, uses ApplicationContextService)
            auth_strategy: Optional authentication strategy

        Returns:
            UpdateSelfStatusResponse with success and application data

        Raises:
            ValueError: If env_key is omitted and application context cannot be resolved

        """

        resolved_env_key = env_key
        if resolved_env_key is None:
            context = self._get_app_context_service().get_application_context_sync()
            resolved_env_key = context.environment
            if not resolved_env_key or resolved_env_key == "unknown":
                raise ValueError(
                    "env_key is required when application context cannot be resolved "
                    "(clientId format: miso-controller-{env}-{app})"
                )

        return await self.api_client.applications.update_self_status(
            resolved_env_key, body, auth_strategy
        )

    async def get_application_status(
        self,
        env_key: Optional[str] = None,
        app_key: Optional[str] = None,
        auth_strategy: Optional[AuthStrategy] = None,
    ) -> "ApplicationStatusResponse":
        """Get application status and URLs.

        Args:
            env_key: Environment key (if both omitted, uses context for current app)
            app_key: Application key (if both omitted, uses context for current app)
            auth_strategy: Optional authentication strategy

        Returns:
            ApplicationStatusResponse with application metadata (no configuration)

        Raises:
            ValueError: If env_key/app_key cannot be resolved when both omitted

        """

        resolved_env_key = env_key
        resolved_app_key = app_key

        if resolved_env_key is None or resolved_app_key is None:
            context = self._get_app_context_service().get_application_context_sync()
            if resolved_env_key is None:
                resolved_env_key = context.environment
            if resolved_app_key is None:
                resolved_app_key = context.application
            if not resolved_env_key or not resolved_app_key:
                raise ValueError(
                    "env_key and app_key are required when application context cannot be resolved"
                )

        return await self.api_client.applications.get_application_status(
            resolved_env_key, resolved_app_key, auth_strategy
        )

    async def resolve_application_url(
        self,
        reference: str,
        env_key: Optional[str] = None,
        app_key: Optional[str] = None,
        auth_strategy: Optional[AuthStrategy] = None,
    ) -> str:
        """Resolve a public ``url://`` reference from current Controller state."""
        context = self._get_app_context_service().get_application_context_sync()
        resolved_env_key = env_key or context.environment
        resolved_app_key = app_key or context.application
        if not resolved_env_key or not resolved_app_key or resolved_env_key == "unknown":
            raise ValueError("URL resolution requires environment and application context")
        return await resolve_public_application_url(
            self, resolved_env_key, resolved_app_key, reference, auth_strategy
        )

    async def resolve_allowed_origins(
        self,
        origins: Optional[List[str]] = None,
        env_key: Optional[str] = None,
        app_key: Optional[str] = None,
        auth_strategy: Optional[AuthStrategy] = None,
    ) -> Optional[List[str]]:
        """Resolve logical CORS entries on each call so Controller cache purge is immediate."""
        configured = self.config.allowedOrigins if origins is None else origins
        if not configured:
            return configured
        context = self._get_app_context_service().get_application_context_sync()
        resolved_env_key = env_key or context.environment
        resolved_app_key = app_key or context.application
        if not resolved_env_key or not resolved_app_key or resolved_env_key == "unknown":
            if any("url://" in origin for origin in configured):
                raise ValueError("CORS URL resolution requires environment and application context")
            return configured
        own_status = await self.get_application_status(
            resolved_env_key, resolved_app_key, auth_strategy
        )
        current_declaration = own_status.logicalAllowedOrigins or configured
        if not any("url://" in origin for origin in current_declaration):
            return current_declaration
        return await resolve_public_origins(
            self,
            resolved_env_key,
            resolved_app_key,
            current_declaration,
            auth_strategy,
        )
