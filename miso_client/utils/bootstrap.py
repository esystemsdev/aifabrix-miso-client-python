"""Opt-in initialization with a legacy-compatible default and client-credential bootstrap."""

from __future__ import annotations

import asyncio
import os
from typing import FrozenSet, Iterable, Optional

import httpx

from ..models.bootstrap import BootstrapError
from ..models.config import MisoClientConfig
from ..models.managed_identity import ManagedIdentityError, ManagedIdentityOptions
from .bootstrap_credentials import validate_settings
from .bootstrap_runtime import SecretsRuntime
from .bootstrap_snapshot import ALLOWED_PRIVATE_BINDINGS
from .bootstrap_transport import BrokerTransport
from .config_loader import load_config
from .managed_token_manager import ManagedTokenManager


async def _initialize_local(runtime: SecretsRuntime) -> None:
    """Preserve the original local loader and token endpoint behavior."""
    config = load_config()
    config.runtime_guard = runtime.ensure_active
    await runtime.initialize_client(config, dict(os.environ))


async def _initialize_credentials(
    runtime: SecretsRuntime,
    http_client: Optional[httpx.AsyncClient],
) -> None:
    """Bootstrap before constructing any normal SDK services."""
    url = os.environ.get("MISO_CONTROLLER_URL", "")
    endpoint = validate_settings(url)
    runtime.attach_transport(
        BrokerTransport(
            endpoint,
            os.environ.get("MISO_CLIENTID", ""),
            os.environ.get("MISO_CLIENTSECRET", ""),
            http_client,
        )
    )
    await runtime.refresh()
    config = MisoClientConfig(
        controller_url=url,
        client_id=runtime.client_identifier,
        application_token_provider=runtime,
        runtime_guard=runtime.ensure_active,
    )
    await runtime.initialize_client(config)
    runtime.start_refresh()


async def init_secrets(
    *,
    http_client: Optional[httpx.AsyncClient] = None,
    managed_identity: bool = False,
    managed_identity_options: Optional[ManagedIdentityOptions] = None,
    config: Optional[MisoClientConfig] = None,
    allowed_private_bindings: Optional[Iterable[str]] = None,
) -> SecretsRuntime:
    """Initialize local secrets or an explicitly enabled client-credential runtime.

    Args:
        http_client: Optional broker client with trust_env=False and no event hooks; caller-owned.
        managed_identity: Acquire a certificate-bound Keycloak token for controller requests.
        managed_identity_options: TLS options for the explicit certificate mode from SDK 5.3.
        config: Explicit signed-JWT configuration for the Miso 359 path.
        allowed_private_bindings: Private credentials this application opts in to receiving in
            its managed snapshot. Only names in ALLOWED_PRIVATE_BINDINGS (today
            CERTIFICATE_PRIVATE_KEY, which Miso delivers to the Dataplane only) are accepted; any
            other name raises invalid-bootstrap-settings. Default: none, so every private key is
            refused.

    Returns:
        An initialized client and secret accessors with awaitable close.

    Raises:
        BootstrapError: Configuration, authentication or initialization failed.
    """
    allowed = _allowed_bindings(allowed_private_bindings)
    if config is not None:
        if managed_identity or managed_identity_options is not None:
            raise BootstrapError("invalid-auth-mode")
        return await _initialize_managed(config, http_client, allowed)
    if managed_identity:
        if http_client is not None:
            raise BootstrapError("invalid-bootstrap-http-client")
        return await _initialize_runtime(
            "managed-identity", None, managed_identity_options, allowed
        )
    mode = os.environ.get("MISO_AUTH_MODE", "local")
    if mode not in ("local", "client-credentials"):
        raise BootstrapError("invalid-auth-mode")
    return await _initialize_runtime(mode, http_client, None, allowed)


def _allowed_bindings(names: Optional[Iterable[str]]) -> FrozenSet[str]:
    """Accept only the SDK's fixed bindings; anything else is a configuration error."""
    if names is None:
        return frozenset()
    allowed = frozenset(names)
    if not allowed <= ALLOWED_PRIVATE_BINDINGS:
        raise BootstrapError("invalid-bootstrap-settings")
    return allowed


async def _initialize_runtime(
    mode: str,
    http_client: Optional[httpx.AsyncClient],
    managed_options: Optional[ManagedIdentityOptions] = None,
    allowed_private_bindings: FrozenSet[str] = frozenset(),
) -> SecretsRuntime:
    """Clean up partially initialized runtimes without retaining raw errors."""
    runtime = SecretsRuntime(allowed_private_bindings=allowed_private_bindings)
    failure: Optional[BootstrapError] = None
    try:
        if mode == "local":
            await _initialize_local(runtime)
        elif mode == "managed-identity":
            await _initialize_managed_identity(runtime, managed_options)
        else:
            await _initialize_credentials(runtime, http_client)
        return runtime
    except asyncio.CancelledError:
        await runtime.close()
        raise
    except BootstrapError as error:
        failure = BootstrapError(error.code, error.status_code, (), error.managed_code)
    except ManagedIdentityError as error:
        failure = BootstrapError.from_managed(error.code)
    except Exception:
        failure = BootstrapError("initialization-failed")
    await runtime.close()
    raise failure


async def _initialize_managed_identity(
    runtime: SecretsRuntime, options: Optional[ManagedIdentityOptions]
) -> None:
    """Read managed configuration using the same OAuth transport later used for API calls."""
    config = MisoClientConfig(
        controller_url=os.environ.get("MISO_CONTROLLER_URL", ""),
        client_id=os.environ.get("MISO_CLIENTID", ""),
        managed_identity=True,
        managed_identity_options=options,
        runtime_guard=runtime.ensure_active,
    )
    await runtime.initialize_client(config)
    await runtime.refresh()
    runtime.start_refresh()


async def _initialize_managed(
    config: MisoClientConfig,
    http_client: Optional[httpx.AsyncClient],
    allowed_private_bindings: FrozenSet[str] = frozenset(),
) -> SecretsRuntime:
    """Acquire managed configuration without installing a proprietary token provider."""
    signing = config.signing_identity
    if signing is None:
        raise BootstrapError("invalid-auth-mode")
    runtime = SecretsRuntime(allowed_private_bindings=allowed_private_bindings)
    tokens = ManagedTokenManager(signing, config.client_id)
    try:
        endpoint = validate_settings(config.controller_url)
        runtime.attach_transport(
            BrokerTransport(endpoint, config.client_id, "", http_client, tokens)
        )
        await tokens.initialize()
        await runtime.refresh()
        managed_config = config.model_copy(update={"runtime_guard": runtime.ensure_active})
        await runtime.initialize_client(managed_config)
        runtime.start_refresh()
        return runtime
    except BaseException:
        await tokens.close()
        await runtime.close()
        raise
