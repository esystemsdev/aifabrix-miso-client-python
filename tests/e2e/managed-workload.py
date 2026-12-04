"""Exercise the installed SDK against disposable Miso/Keycloak; IPC contains no tokens."""

import asyncio
import json
import os
import ssl
import sys
from typing import Any
from unittest.mock import patch

import httpx

from miso_client import ManagedIdentityOptions, MisoClient, MisoClientConfig, init_secrets

stage = "startup"


async def get_roles(client: MisoClient) -> Any:
    return await client.request_with_auth_strategy(
        "GET", "/api/v1/auth/roles", client.create_auth_strategy(["client-token"])
    )


def assert_roles(result: dict[str, Any], fixture: dict[str, Any]) -> None:
    access = result["data"]
    assert access["application"] == fixture["application"]
    assert access["environment"] == fixture["environment"]
    assert "miso-controller-app-identity" in access["roles"]


async def assert_peer_denials(fixture: dict[str, Any], token: str) -> None:
    for wrong in (False, True):
        context = ssl.create_default_context(cafile=fixture["caPath"])
        if wrong:
            context.load_cert_chain(fixture["otherCertificatePath"], fixture["otherPrivateKeyPath"])
        async with httpx.AsyncClient(verify=context, trust_env=False) as http:
            response = await http.get(
                fixture["controllerUrl"] + "/api/v1/auth/roles",
                headers={"Authorization": token},
            )
            assert response.status_code == 401


async def assert_bootstrap(fixture: dict[str, Any], options: ManagedIdentityOptions) -> None:
    os.environ["MISO_CONTROLLER_URL"] = fixture["controllerUrl"]
    os.environ["MISO_CLIENTID"] = fixture["clientId"]
    runtime = await init_secrets(managed_identity=True, managed_identity_options=options)
    try:
        assert runtime.context is not None
        assert runtime.context.applicationId == fixture["applicationId"]
        assert runtime.context.environmentId == fixture["environmentId"]
        assert_roles(await get_roles(runtime.client), fixture)
    finally:
        await runtime.close()


async def assert_revoked(client: MisoClient) -> None:
    command = json.loads(await asyncio.to_thread(sys.stdin.readline))
    assert command == {"revoked": True}
    try:
        await get_roles(client)
    except Exception as exc:
        assert 403 in (
            getattr(exc, "status_code", None),
            getattr(getattr(exc, "response", None), "status_code", None),
        )
        return
    raise AssertionError("Miso accepted a revoked managed role")


async def run(fixture: dict[str, Any], observed: list[str]) -> None:
    global stage
    options = ManagedIdentityOptions(
        issuer_url=fixture["issuerUrl"],
        audience=fixture["audience"],
        certificate_path=fixture["certificatePath"],
        private_key_path=fixture["privateKeyPath"],
        ca_path=fixture["caPath"],
    )
    client = MisoClient(
        MisoClientConfig(
            controller_url=fixture["controllerUrl"],
            client_id=fixture["clientId"],
            managed_identity=True,
            managed_identity_options=options,
        )
    )
    try:
        stage = "roles"
        assert_roles(await get_roles(client), fixture)
        initial = observed[-1]
        stage = "peer"
        await assert_peer_denials(fixture, initial)
        stage = "bootstrap"
        await assert_bootstrap(fixture, options)
        # The disposable realm issues 30-second access tokens. Exercise real expiry-aware renewal.
        stage = "renewal"
        await asyncio.sleep(28)
        assert_roles(await get_roles(client), fixture)
        renewed = observed[-1]
        assert renewed != initial
        print("SDK_READY", flush=True)
        stage = "revocation"
        await assert_revoked(client)
        assert observed[-1] == renewed, "Revocation must deny the exact cached bearer"
        print("SDK_REVOKED", flush=True)
    finally:
        await client.disconnect()


def main() -> None:
    fixture = json.loads(sys.stdin.readline())
    observed: list[str] = []
    original = httpx.AsyncClient

    async def observe(request: httpx.Request) -> None:
        if str(request.url) == fixture["controllerUrl"] + "/api/v1/auth/roles":
            observed.append(request.headers.get("authorization", ""))

    def transport(**kwargs: Any) -> httpx.AsyncClient:
        # Observe real transport calls; do not mock issuance, certificates or the server.
        return original(**kwargs, event_hooks={"request": [observe]})

    with patch("httpx.AsyncClient", side_effect=transport):
        asyncio.run(run(fixture, observed))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("SDK_FAILED_" + stage, flush=True)
        sys.exit("Python managed identity E2E failed.")
