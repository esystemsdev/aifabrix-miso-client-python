# Backend client-token endpoint for any app

For the Miso 359 signing-key path, see [Managed identity and legacy compatibility](managed-identity.md).
Existing client ID/secret authentication remains supported until Miso retires it; SDK removal follows later.

This endpoint is for legacy client-token deployments. Workloads using the
server-only Keycloak transport use managed identity and get HTTP 403 from the
FastAPI or Flask client-token helper. See [Secret initialization with Miso](client-credential-bootstrap.md).

## Client token policy

The client token is sent **only to the controller origin**. `HttpClient` classifies every
request by target: a relative path or an absolute URL on `controller_url`,
`controllerPrivateUrl` or `controllerPublicUrl` is a controller request and carries
`x-client-token`; any other absolute URL (an LLM provider, a CRM, a webhook) is sent on a
credential-free transport with exactly the headers the caller passed, minus any SDK
credential header. A provider's 401 is returned as the provider's error and never touches
the client token or the managed runtime.

In legacy mode, Miso Controller requests use the `x-client-token` header. Only the
configured client-token URI (for example `POST /api/v1/auth/token`) receives
`x-client-id` and `x-client-secret`. The SDK fetches the client token and reuses it
until renewal.

---

This page shows minimal backend code you can add to **any** Python app so the frontend can get a client token (and optional DataClient config) from a single route. The SDK handles:

- **Token issuance** – your server calls the Miso Controller with client credentials and returns the token to the client.
- **Origin validation (CORS)** – optional; reject requests whose `Origin`/`Referer` is not in an allow list.
- **Audit logging** – request, success, failure, and origin validation failures are logged.

Browser activity-listener session-refresh controls are **browser runtime concerns** and are not part of `miso-client-python` runtime behavior. This document covers request-driven server-side token endpoints and controller contract usage only.

Request-driven parity scope for Python SDK runtime:

- `401` recovery remains request-triggered and bounded; concurrent `401` paths share single-flight refresh behavior.
- `403/422` paths remain deterministic and do not enter restore/refresh loops.
- Refresh API boundary remains strict: `refresh_session_token()` for cookie/session refresh and `refresh_device_code_token(refresh_token)` for device flow.

---

## Token reuse and concurrent calls

Reuse one SDK client per application identity on its owning event loop. In local
or legacy credential mode, the client holds a successful token in memory until
its refresh deadline; Redis is not required. Concurrent callers awaiting the
same token mint share its result, including an authentication or transport error.
A later call can retry immediately after a failed attempt completes. The SDK does
not add a failure cooldown or automatically retry the failed operation.

Cancelling one caller does not cancel the mint for other callers. Closing the
client cancels and awaits its outstanding mint. Clearing token state prevents a
late response from restoring or returning that invalidated token; callers waiting
on that response receive an authentication error and may retry afterward.

Sharing applies per client instance. Creating a client for every operation requires
a fresh token mint. Legacy remote `init_secrets()` bootstrap retains its snapshot
refresh, cancellation and cooldown behavior.

## Live token lifecycle tests

The repository's `tests/integration/test_client_token_lifecycle.py` exercises real
controller token issuance and validation. It uses the existing integration-test
CLI authentication preflight and is also collected by `make test-integration`.

Register the existing test application in your active development environment:

```bash
af auth status --validate
af app register miso-test
```

Use that registration's credentials in the usual `.env` (`MISO_CLIENTID`,
`MISO_CLIENTSECRET`, `MISO_CONTROLLER_URL`), or supply dedicated environment
variables `MISO_TOKEN_E2E_CLIENT_ID`, `MISO_TOKEN_E2E_CLIENT_SECRET` and
`MISO_TOKEN_E2E_CONTROLLER_URL`. The dedicated variables override `.env` and the
CLI controller selection for this test file. Keep credential values out of source
control and command history. Register once and reuse the test application.

```bash
make test-token-lifecycle-e2e
```

The five tests cover 24 concurrent successful callers sharing one mint, 24 denied
callers sharing one real 401 followed by successful retry, cancellation of one
waiter, invalidation of a late response, and shutdown cleanup. Successful tokens
are checked through the controller's token-validation endpoint. The denial test
uses an intentionally wrong secret locally, then restores it; it does not rotate
or modify registered credentials.

HTTP hooks count real traffic and briefly pause delivery of real responses for
race tests. No response or network transport is mocked. Counts, HTTP statuses and
correlation IDs are saved in `.temp/validation/52-live-e2e.xml`; tokens and secrets
are not recorded. Missing credentials or controller failures fail the suite rather
than skipping tests. These tests validate the local SDK against a live controller;
they do not constitute a Dataplane worker deployment or operations-flow test.

## Environment variables

Create a `.env` in your project (or set in your environment):

```env
# Required
MISO_CLIENTID=your-client-id
MISO_CLIENTSECRET=your-client-secret
MISO_CONTROLLER_URL=https://controller.aifabrix.ai

# Optional: CORS – comma-separated allowed origins (e.g. frontend URLs)
# If set, requests with Origin/Referer not in this list get 403
MISO_ALLOWED_ORIGINS=http://localhost:3000,http://localhost:5173,http://localhost:*
```

---

## FastAPI

Copy this into your FastAPI app. The client is initialized at startup and the single route returns token + config.

```python
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Request
from miso_client import (
    MisoClient,
    load_config,
    create_fastapi_client_token_endpoint,
)

miso_client: Optional[MisoClient] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global miso_client
    config = load_config()
    miso_client = MisoClient(config)
    await miso_client.initialize()
    yield
    if miso_client:
        await miso_client.close()


app = FastAPI(lifespan=lifespan)


@app.post("/api/v1/auth/client-token")
async def client_token(request: Request):
    """Returns client token + DataClient config. Origin validated if MISO_ALLOWED_ORIGINS is set."""
    handler = create_fastapi_client_token_endpoint(miso_client)
    return await handler(request)
```

Run: `uvicorn your_module:app --reload`

---

## Flask

Copy this into your Flask app. The client is initialized on first request.

```python
import asyncio
from flask import Flask
from miso_client import (
    MisoClient,
    load_config,
    create_flask_client_token_endpoint,
)

app = Flask(__name__)


def get_miso_client() -> MisoClient:
    if not hasattr(get_miso_client, "_client"):
        config = load_config()
        client = MisoClient(config)
        asyncio.run(client.initialize())
        get_miso_client._client = client
    return get_miso_client._client


@app.post("/api/v1/auth/client-token")
def client_token():
    """Returns client token + DataClient config. Origin validated if MISO_ALLOWED_ORIGINS is set."""
    client = get_miso_client()
    handler = create_flask_client_token_endpoint(client)
    data, status_code = handler()
    return data, status_code
```

Run: `flask run` or `python -m flask run`

---

## Response shape

Success (200):

```json
{
  "token": "eyJ...",
  "expiresIn": 1800,
  "config": {
    "baseUrl": "http://localhost:8000",
    "controllerUrl": "https://controller.aifabrix.ai",
    "controllerPublicUrl": "https://controller.aifabrix.ai",
    "clientId": "your-client-id",
    "clientTokenUri": "/api/v1/auth/client-token"
  }
}
```

Errors:

- **403** – Origin validation failed (when `MISO_ALLOWED_ORIGINS` is set and request origin is not allowed).
- **503** – MisoClient not initialized.
- **500** – Controller error or misconfiguration.

---

## Token exchange (user tokens)

When your app has a **delegated token** (from an external identity provider), you can exchange it for a Keycloak token and use it with the SDK:

```python
from miso_client import MisoClient, load_config

client = MisoClient(load_config())
await client.initialize()

# Exchange a delegated token for Keycloak token
result = await client.exchange_token(delegated_token)
keycloak_token = result.accessToken  # use for validate_token, get_roles, etc.

is_valid = await client.validate_token(keycloak_token)
user = await client.get_user(keycloak_token)
```

The exchange request is sent with the client token (`x-client-token`) and the delegated token as `Authorization: Bearer <delegated_token>`. Only the returned Keycloak token should be used for subsequent SDK calls.

---

## Validate application token (client token)

Dataplane and other services that receive an application token (e.g. `x-client-token`) can validate it with the controller without sending the SDK’s own client token. The SDK caches successful results to avoid extra calls.

```python
from miso_client import MisoClient, load_config, ValidateClientTokenResponse

client = MisoClient(load_config())
await client.initialize()

# Token to validate (e.g. from request header or body)
app_token = request.headers.get("x-client-token")

result: ValidateClientTokenResponse = await client.validate_client_token(app_token)
if result.data.authenticated:
    app_id = result.data.application.id if result.data.application else None
    expires_at = result.data.expiresAt
    # Proceed with request
else:
    # Invalid or expired application token
    pass
```

- **Endpoint:** `POST /api/v1/auth/validate-client-token` (no auth required; the token in the request is what is validated).
- **Options:** Pass `send_as_header=True` to send the token in the `x-client-token` header instead of the request body.
- **Errors:** `MisoClientError` with `status_code` 400 (token missing) or 401 (invalid/expired).

---

## Using the token in the frontend

`POST` your backend route (e.g. `POST /api/v1/auth/client-token`). The browser sends the `Origin` header automatically. Use the returned `token` and `config.controllerUrl` (or `controllerPublicUrl`) to call the Miso Controller from the client (e.g. with the JavaScript/TypeScript SDK or fetch).

---

## Optional: config in code

If you prefer not to use env vars for config:

```python
from miso_client import MisoClient, create_fastapi_client_token_endpoint
from miso_client.models.config import MisoClientConfig

config = MisoClientConfig(
    controller_url="https://controller.aifabrix.ai",
    client_id="my-app",
    client_secret="secret",
    allowedOrigins=[
        "http://localhost:3000",
        "http://localhost:*",
    ],
)
client = MisoClient(config)
# Then await client.initialize() in your startup/lifespan
```

Use this `client` when creating the endpoint: `create_fastapi_client_token_endpoint(client)` or `create_flask_client_token_endpoint(client)`.

## Optional runtime initialization

[Secret initialization](client-credential-bootstrap.md) adds opt-in client-credential
bootstrap using `MISO_AUTH_MODE=client-credentials`. It mints once, then renews through
validated snapshot tokens. Default/local mode retains ordinary configuration and token
renewal. Bootstrap mode requires the controller's v1 bootstrap endpoint.
