"""Installed-wheel public API smoke with synthetic keys and isolated HTTP boundaries.

Run: <installed-wheel-python> -I /absolute/path/scripts/validate_managed_package.py
No live issuer, Azure service, deployment, or real credential is used.
"""

import asyncio
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt.algorithms import RSAAlgorithm

from miso_client import (
    ManagedIdentityConfig,
    ManagedIdentityError,
    ManagedReceiver,
    MisoClient,
    MisoClientConfig,
    __version__,
    init_secrets,
)

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "managed-identity"


def instant(seconds):
    return (
        datetime.fromtimestamp(seconds, timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


async def main():
    app_key = ec.generate_private_key(ec.SECP256R1())
    issuer_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    issuer = "https://keycloak.example.test/realms/miso"
    public = json.loads(RSAAlgorithm.to_jwk(issuer_key.public_key()))
    public.update(kid="issuer", alg="RS256", use="sig")
    calls = []
    oauth = json.loads((FIXTURES / "sdk-oauth-contract.json").read_text())
    policy_contract = json.loads((FIXTURES / "receiver-policy-contract.json").read_text())
    policy_denied = False

    def token(client_id="fixture-workload-key"):
        now = int(time.time())
        return jwt.encode(
            {
                "iss": issuer,
                "aud": ["miso-controller", "dataplane"],
                "azp": client_id,
                "sub": client_id + "-subject",
                "typ": "Bearer",
                "iat": now,
                "exp": now + 300,
            },
            issuer_key,
            algorithm="RS256",
            headers={"kid": "issuer"},
        )

    async def handle(request):
        calls.append(request)
        path = request.url.path
        if path.endswith("/certs"):
            return httpx.Response(200, json={"keys": [public]})
        if path.endswith("/openid-connect/token"):
            form = parse_qs(request.content.decode())
            expected = oauth["acquisition"]["request"]
            assert request.method == expected["method"]
            assert str(request.url) == expected["url"]
            assert set(form) == set(expected["form"])
            for name in set(form) - {"client_assertion"}:
                assert form[name] == [expected["form"][name]]
            claims = jwt.decode(
                form["client_assertion"][0],
                app_key.public_key(),
                algorithms=["ES256"],
                audience=issuer,
            )
            assert claims["iss"] == claims["sub"] == "fixture-workload-key"
            assert "client_secret" not in form
            return httpx.Response(
                200, json={"access_token": token(), "token_type": "Bearer", "expires_in": 300}
            )
        if path.endswith("/auth/token"):
            assert request.headers["x-client-id"] == "legacy-client"
            assert request.headers["x-client-secret"] == "synthetic-legacy-secret"
            return httpx.Response(
                201,
                json={
                    "success": True,
                    "data": {
                        "token": "legacy-token",
                        "expiresIn": 300,
                        "expiresAt": instant(time.time() + 300),
                    },
                },
            )
        if path.endswith("/auth/bootstrap"):
            is_legacy = "x-client-token" in request.headers
            if is_legacy:
                assert request.headers["x-client-token"] == "legacy-token"
                assert "authorization" not in request.headers
            else:
                assert request.headers["authorization"].startswith("Bearer ")
            now = int(time.time())
            data = {
                "protocolVersion": 1,
                "issuedAt": instant(now),
                "refreshAfter": instant(now + 120),
                "expiresAt": instant(now + 900),
                "context": {
                    "installationId": "installation",
                    "applicationId": "receiver-app",
                    "environmentId": "receiver-environment",
                },
                "configuration": {"TEST_CONFIGURATION": "synthetic"},
            }
            if is_legacy:
                data.update(
                    clientId="legacy-client",
                    clientToken="legacy-bootstrap-token",
                    clientTokenExpiresAt=instant(now + 300),
                )
            return httpx.Response(200, json={"success": True, "data": data})
        assert request.headers["authorization"].startswith("Bearer ")
        assert "x-client-token" not in request.headers
        if path.endswith("/auth/validate"):
            assert request.method == policy_contract["request"]["method"]
            assert set(json.loads(request.content)) == set(policy_contract["request"]["body"])
            if policy_denied:
                return httpx.Response(403, json={"success": False})
            data = {**policy_contract["response"], "expiresAt": instant(time.time() + 299)}
            return httpx.Response(200, json={"success": True, "data": data})
        return httpx.Response(200, json={"ok": True})

    original_client = httpx.AsyncClient

    def isolated_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handle)
        kwargs["trust_env"] = False
        return original_client(*args, **kwargs)

    with tempfile.TemporaryDirectory() as directory:
        file = Path(directory) / "signing-key.pem"
        file.write_bytes(
            app_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        file.chmod(0o600)
        original_open = os.open

        def isolated_open(path, flags, *args, **kwargs):
            target = str(file) if path == "/mnt/miso-key/signing-key.pem" else path
            return original_open(target, flags, *args, **kwargs)

        with (
            patch("os.open", side_effect=isolated_open),
            patch("httpx.AsyncClient", side_effect=isolated_client),
        ):
            config = MisoClientConfig(
                controller_url="https://controller.example.test",
                client_id="fixture-workload-key",
                managed_identity=ManagedIdentityConfig(
                    application_key="dataplane",
                    server_url="https://keycloak.example.test",
                    realm="miso",
                    controller_audience="miso-controller",
                ),
                audit={"enabled": False},
            )
            runtime = await init_secrets(config=config)
            try:
                assert runtime.secrets.require("TEST_CONFIGURATION") == "synthetic"
                assert await runtime.client.get_environment_token()
                receiver = ManagedReceiver(
                    runtime.client, "receiver-app", "receiver-environment", cache_ttl=0
                )
                policy = await receiver.authorize(token("caller-key"), "users:sync")
                assert policy.receiver.key == "dataplane"
                policy_denied = True
                try:
                    await receiver.authorize(token("caller-key"), "users:sync")
                except ManagedIdentityError as error:
                    assert error.code == "receiver_policy_denied"
                else:
                    raise AssertionError("Miso policy denial was accepted")
            finally:
                await runtime.close()
            legacy = MisoClient(
                MisoClientConfig(
                    controller_url="https://controller.example.test",
                    client_id="legacy-client",
                    client_secret="synthetic-legacy-secret",
                )
            )
            try:
                assert await legacy.get_environment_token() == "legacy-token"
            finally:
                await legacy.disconnect()
            with patch.dict(
                os.environ,
                {
                    "MISO_AUTH_MODE": "client-credentials",
                    "MISO_CONTROLLER_URL": "https://controller.example.test",
                    "MISO_CLIENTID": "legacy-client",
                    "MISO_CLIENTSECRET": "synthetic-legacy-secret",
                },
            ):
                legacy_runtime = await init_secrets()
                try:
                    assert legacy_runtime.secrets.require("TEST_CONFIGURATION") == "synthetic"
                    assert await legacy_runtime.get_token() == "legacy-bootstrap-token"
                finally:
                    await legacy_runtime.close()
    print(
        json.dumps(
            {
                "version": __version__,
                "managed_signing": "passed",
                "managed_bootstrap": "passed",
                "receiver": "passed",
                "receiver_denial": "passed",
                "legacy": "passed",
                "legacy_bootstrap": "passed",
                "network": "mocked",
                "requests": len(calls),
            }
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
