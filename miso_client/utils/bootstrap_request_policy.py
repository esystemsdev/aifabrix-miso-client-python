"""Keep managed application credentials on their configured controller origin.

Only controller targets reach this policy: :class:`~.request_target.RequestTarget`
sends every other origin on a credential-free transport before the pin is consulted.
"""

from __future__ import annotations

from typing import Any, Dict
from urllib.parse import unquote

import httpx

from ..models.bootstrap import BootstrapError
from .bootstrap_credentials import is_internal_http_host


class ManagedRequestPolicy:
    """Pin the controller origin once, independently of mutable client config."""

    def __init__(self, controller_url: str, *, pin_path: bool = False):
        self.origin = httpx.URL(controller_url)
        self._pin_path = pin_path
        trusted_protocol = self.origin.scheme == "https" or (
            self.origin.scheme == "http"
            and bool(self.origin.host)
            and is_internal_http_host(self.origin.host)
        )
        if not trusted_protocol or not self.origin.host or self.origin.userinfo:
            raise BootstrapError("invalid-bootstrap-settings")

    def prepare(self, base: httpx.URL, url: str, kwargs: Dict[str, Any]) -> None:
        """Reject credential forwarding and disable redirects before token lookup."""
        allowed = False
        try:
            target = httpx.URL(url)
            if not target.is_absolute_url:
                # HTTPX keeps the configured base path even for a request beginning with /.
                target = (
                    base.copy_with(
                        raw_path=base.raw_path.rstrip(b"/") + b"/" + target.raw_path.lstrip(b"/")
                    )
                    if self._pin_path
                    else base.join(target)
                )
            allowed = (
                not url.startswith("//")
                and not target.userinfo
                and all(
                    (candidate.scheme, candidate.host, candidate.port)
                    == (self.origin.scheme, self.origin.host, self.origin.port)
                    for candidate in (base, target)
                )
            )
            if allowed and self._pin_path:
                prefix = self.origin.path.rstrip("/")
                raw_path = target.raw_path.partition(b"?")[0].decode("ascii").lower()
                path = unquote(raw_path)
                allowed = (
                    (target.path == prefix or target.path.startswith(prefix + "/"))
                    and not any(code in raw_path for code in ("%25", "%2f", "%5c"))
                    and "\\" not in path
                    and not any(part in {".", ".."} for part in path.split("/"))
                )
        except (ValueError, httpx.InvalidURL):
            allowed = False  # Never expose malformed URLs through parser diagnostics.
        if not allowed or kwargs.get("auth") is not None:
            raise BootstrapError("untrusted-request-target")
        kwargs["follow_redirects"] = False
