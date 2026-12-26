"""Explicit principal and destination selection before request execution."""

from typing import Any, Dict, Optional

import httpx

from ..models.managed_identity import ManagedIdentityConfig, ManagedIdentityError, trusted_url
from .managed_token_manager import ManagedTokenManager
from .request_target import origin_of

CREDENTIAL_HEADERS = {"authorization", "x-client-token", "x-client-id", "x-client-secret", "cookie"}


def _is_trusted_https(value: Optional[str]) -> bool:
    if not value:
        return False
    try:
        trusted_url(value)
    except ValueError:
        return False
    return True


class ManagedRequestAuth:
    """Keep credentials request-local and pin explicit cross-application destinations."""

    def __init__(
        self,
        config: ManagedIdentityConfig,
        controller: str,
        tokens: ManagedTokenManager,
        *,
        public_controller: Optional[str] = None,
    ) -> None:
        """Pin the controller transport.

        Args:
            config: Managed identity configuration.
            controller: Controller transport URL. HTTPS is required unless public_controller is a
                trusted HTTPS URL, which allows an internal http transport behind SSL offload, as
                for the internal Keycloak transport.
            tokens: Managed token manager.
            public_controller: Public controller URL, if configured.
        """
        self.config = config.model_copy(deep=True)
        self.controller = trusted_url(controller, _is_trusted_https(public_controller))
        self._base_url = httpx.URL(self.controller + "/")
        self.tokens = tokens

    def _resolve_target(self, url: str) -> httpx.URL:
        target = httpx.URL(url)
        if target.is_absolute_url or target.host:
            return target
        # Match HTTPX base-URL semantics while keeping the standalone request.
        return self._base_url.copy_with(
            raw_path=self._base_url.raw_path + target.raw_path.lstrip(b"/")
        )

    async def prepare(self, url: str, kwargs: Dict[str, Any]) -> bool:
        """Prepare one request; return whether it targets a trusted managed API."""
        principal = kwargs.pop("principal", None)
        receiver: Optional[str] = kwargs.pop("receiver", None)
        target = self._resolve_target(url)
        expected = self.config.receivers.get(receiver) if receiver else self.controller
        trusted = (
            expected is not None
            and not url.strip().startswith("//")
            and not target.userinfo
            and origin_of(str(target)) == origin_of(expected)
        )
        if receiver and not trusted:
            raise ManagedIdentityError("untrusted_receiver")
        if not trusted:
            if principal in ("managed", "bearer"):
                raise ManagedIdentityError("untrusted_request_target")
            return False
        principal = principal or "managed"
        if kwargs.get("auth") is not None or kwargs.get("cookies"):
            raise ManagedIdentityError("conflicting_credentials")
        headers = httpx.Headers(kwargs.get("headers", {}))
        present = {name.lower() for name in headers if name.lower() in CREDENTIAL_HEADERS}
        if principal == "bearer":
            authorization = headers.get_list("authorization")
            if (
                present != {"authorization"}
                or len(authorization) != 1
                or not authorization[0].startswith("Bearer ")
                or not authorization[0][len("Bearer ") :].strip()
                or "," in authorization[0]
            ):
                raise ManagedIdentityError("conflicting_credentials")
        elif principal in ("managed", "anonymous"):
            if present:
                raise ManagedIdentityError("conflicting_credentials")
            if principal == "managed":
                audience = receiver or self.config.controller_audience
                headers["Authorization"] = "Bearer " + await self.tokens.get_token(audience)
        else:
            raise ManagedIdentityError("invalid_principal")
        kwargs["headers"] = headers
        kwargs["follow_redirects"] = False
        return True

    async def request(
        self, client: httpx.AsyncClient, method: str, url: str, **kwargs: Any
    ) -> httpx.Response:
        """Send a standalone request so client cookies/default credentials cannot bleed across principals."""
        target = self._resolve_target(url)
        kwargs.pop("follow_redirects", None)
        kwargs.pop("auth", None)
        timeout = kwargs.pop("timeout", client.timeout)
        if not isinstance(timeout, httpx.Timeout):
            timeout = httpx.Timeout(timeout)
        extensions = dict(kwargs.pop("extensions", {}))
        extensions["timeout"] = timeout.as_dict()
        request = httpx.Request(method, target, extensions=extensions, **kwargs)
        return await client.send(request, auth=None, follow_redirects=False)
