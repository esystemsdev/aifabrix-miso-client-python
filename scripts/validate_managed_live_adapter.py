"""Exercise the installed SDK against Miso's isolated managed identity E2E fixture.

The Miso runner sends loopback URLs and disposable key paths over stdin. This
adapter reports only the phase and outcome. HTTP and signature verification
use real Keycloak and Miso endpoints over TLS.
"""

import asyncio
import json
import os
import ssl
import sys
import time
from pathlib import Path
from unittest.mock import patch

import httpx
import jwt

from miso_client import ManagedIdentityConfig, ManagedIdentityError, MisoClient, MisoClientConfig
from miso_client import init_secrets
from miso_client.errors import MisoClientError
from miso_client.models.config import AuditConfig

KEY_MOUNT = "/mnt/miso-key/signing-key.pem"


def loopback_url(value: str) -> httpx.URL:
    """Accept only the isolated runner's loopback HTTPS endpoints."""
    url = httpx.URL(value)
    if url.scheme != "https" or url.host not in ("127.0.0.1", "::1") or url.userinfo:
        raise ValueError("Invalid fixture endpoint")
    return url


def load_config(fixture: dict) -> MisoClientConfig:
    """Create a key-only SDK configuration for the fixture realm."""
    issuer = loopback_url(fixture["issuerUrl"])
    issuer_base, realm = str(issuer).rsplit("/realms/", 1)
    return MisoClientConfig(
        controller_url=str(loopback_url(fixture["controllerUrl"])),
        client_id=fixture["clientId"],
        audit=AuditConfig(enabled=False),
        managed_identity=ManagedIdentityConfig(
            application_key=fixture["application"],
            server_url=issuer_base,
            realm=realm,
            controller_audience=fixture["audience"],
        ),
    )


async def wait_for_renewal(runtime):
    """Wait for real expiry-driven renewal regardless of the fixture's configured TTL."""
    original = await runtime.get_token()
    # The SDK already verified this token. Read only exp to bound the test wait.
    expiry = jwt.decode(original, options={"verify_signature": False})["exp"]
    timeout = max(1.0, expiry - time.time() + 3)
    async with asyncio.timeout(timeout):
        while True:
            await asyncio.sleep(2)
            renewed = await runtime.get_token()
            if renewed != original:
                return renewed


async def exercise(fixture: dict) -> None:
    """Pass the ready/revoked handshake only after all SDK assertions pass."""
    phase = "startup"
    runtime = None
    original_client = httpx.AsyncClient
    original_open = os.open
    path = Path(fixture["privateKeyPath"])
    trust = ssl.create_default_context(cafile=fixture["caPath"])

    def tls_client(*args, **kwargs):
        return original_client(*args, **{**kwargs, "verify": trust})

    def fixture_open(filename, flags, *args, **kwargs):
        return original_open(path if filename == KEY_MOUNT else filename, flags, *args, **kwargs)

    try:
        config = load_config(fixture)
        with (
            patch("httpx.AsyncClient", side_effect=tls_client),
            patch("os.open", side_effect=fixture_open),
        ):
            phase = "bootstrap"
            runtime = await init_secrets(config=config)
            assert runtime.context is not None
            assert runtime.context.applicationId == fixture["applicationId"]
            assert runtime.context.environmentId == fixture["environmentId"]
            phase = "roles"
            roles = await runtime.client.http_client.get("/api/v1/auth/roles")
            assert roles.get("success") is True
            phase = "peer"
            correct_path, path = path, Path(fixture["otherPrivateKeyPath"])
            wrong_key_client = MisoClient(config)
            try:
                try:
                    await wrong_key_client.get_environment_token()
                except ManagedIdentityError as error:
                    assert error.code == "managed_client_denied"
                else:
                    raise AssertionError("Another workload's key was accepted")
            finally:
                await wrong_key_client.disconnect()
                path = correct_path
            phase = "renewal"
            renewed = await wait_for_renewal(runtime)
            assert (await runtime.client.http_client.get("/api/v1/auth/roles"))["success"] is True
            print("SDK_READY", flush=True)
            phase = "revocation"
            command = await asyncio.to_thread(sys.stdin.readline)
            assert json.loads(command) == {"revoked": True}
            try:
                await runtime.client.http_client.authenticated_request(
                    "GET", "/api/v1/auth/roles", renewed, auto_refresh=False
                )
            except MisoClientError as error:
                assert error.status_code == 403
            else:
                raise AssertionError("Revoked workload role remained usable")
            print("SDK_REVOKED", flush=True)
    except Exception:
        print(f"SDK_FAILED_{phase}", flush=True)
        raise SystemExit(1) from None
    finally:
        if runtime is not None:
            await runtime.close()


if __name__ == "__main__":
    asyncio.run(exercise(json.loads(sys.stdin.readline())))
