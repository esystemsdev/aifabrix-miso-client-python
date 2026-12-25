# Managed identity and legacy compatibility

This SDK supports two explicit server authentication paths during the Miso 359 transition.
Existing `load_config()` / `MisoClientConfig(client_id=..., client_secret=...)` applications
continue using the legacy controller token endpoint. `load_managed_config()` or an explicit
`managed_identity=ManagedIdentityConfig(...)` selects app-owned signing. A missing key or rejected
managed token never switches to legacy authentication.

The explicit certificate options from SDK 5.3 remain supported for existing certificate-based
installations. For Miso 359, use the signed assertion configuration shown here.

Miso retires its legacy endpoints and stored secrets after consumers migrate. A later SDK
release removes compatibility. There is no rollback or automatic downgrade.

## Managed startup

Builder must create and register the application's public key before this version starts.
Docker mounts the app's own volume at `/mnt/miso-key`; the SDK reads only
`/mnt/miso-key/signing-key.pem`, an owner-owned mode-0600 PKCS #8 EC P-256 file. It does not
create, copy, rotate or provision keys. Missing keys fail `initialize()` with
`ManagedIdentityError.code == "signing_key_missing"` before any token request.

```python
from miso_client import MisoClient, load_managed_config

config = load_managed_config("dataplane")  # application key is an application constant
client = MisoClient(config)
await client.initialize()
try:
    result = await client.http_client.get("/api/v1/applications/self/status")
finally:
    await client.disconnect()
```

Required settings are `MISO_CONTROLLER_URL`, `MISO_CLIENTID` (or `MISO_CLIENT_ID`),
`KEYCLOAK_SERVER_URL`, `KEYCLOAK_REALM` and `KEYCLOAK_CLIENT_ID`. The primary MISO_CLIENTID wins
over its alias. KEYCLOAK_CLIENT_ID is Miso's audience, not this caller's client ID.
`KEYCLOAK_PUBLIC_SERVER_URL`, when set, supplies the public issuer base. Token/JWKS requests use
the configured internal KEYCLOAK_SERVER_URL. The assertion audience and the token issuer check
always use the public issuer base. Managed destinations require HTTPS and reject URL userinfo,
query and fragment settings. One exception: behind SSL offload, KEYCLOAK_SERVER_URL may be plain
`http://` when KEYCLOAK_PUBLIC_SERVER_URL is set to the public `https://` address; without it,
KEYCLOAK_SERVER_URL is the issuer and must stay HTTPS. No endpoint comes from a token's claims or `jku` header.

Legacy secret settings may remain during transition. The managed loader logs their names only;
server calls ignore them. Retained secrets are usable only through the separate legacy browser
helper while its server route is supported. Never expose `get_environment_token()` to browsers:
on a managed client it returns a managed service access token.

## Azure signing

Install `miso-client[azure]`. Set `MISO_CLIENT_KEY_ID` to the app's versionless Key Vault key URL,
for example `https://app.vault.azure.net/keys/signing`. Use the app's managed identity; existing
`AZURE_CLIENT_ID` selects a user-assigned managed identity when necessary. No default credential
chain or client-secret fallback is used. Provision the key and sign/read-public-key rights under
Miso's 276.6 contract before deploying; the SDK makes no access-policy or provisioning changes.

The adapter resolves the latest EC P-256 public key on sign-in, computes its RFC 7638 thumbprint,
and uses the same resolved version for remote ES256 signing. The private key remains in Key Vault.
It uses the Azure SDK's [CryptographyClient.sign](https://learn.microsoft.com/en-us/python/api/azure-keyvault-keys/azure.keyvault.keys.crypto.aio.cryptographyclient?view=azure-python)
operation with a SHA-256 digest. Optional Azure packages are not imported for Docker or legacy clients.

## Tokens and principal selection

A unique ES256 `private_key_jwt` assertion (maximum 60 seconds, realm issuer audience) authenticates
the OAuth `client_credentials` grant. Keycloak access tokens are verified separately using RS256,
trusted JWKS, issuer, audience, expiry, subject, authorized client (`azp`) and `typ=Bearer`.
No refresh-token grant is used. Tokens are cached by audience inside an isolated issuer/client
manager, renewed before actual expiry, and limited to five minutes. Concurrent acquisitions share
one operation; cancelling one waiter does not cancel the others. A rejected assertion reloads
the key once and retries only if its thumbprint changed. Repeated denial on the same key is terminal
until the key changes. Rotation is an operator action, never a scheduled SDK action.

Managed requests use request-local credentials without shared cookies or authorization defaults.

```python
# A user remains the user; 401/403 never retries as the server.
await client.http_client.authenticated_request("GET", "/api/v1/auth/user", user_token)

# Public requests acquire no application token.
await client.http_client.get("/api/v1/auth/login", principal="anonymous", params={"redirect": redirect})

# Cross-application calls explicitly bind a receiver and trusted destination.
config = load_managed_config("dataplane", receivers={"other-app": "https://other.example.test"})
other_client = MisoClient(config)
await other_client.initialize()
try:
    await other_client.http_client.get("https://other.example.test/api/status", receiver="other-app")
finally:
    await other_client.disconnect()
```

Conflicting client-token/secret/authorization/cookie headers are refused. Redirects cannot carry
managed credentials. Ordinary external provider calls remain on the existing plain transport;
no managed token is added without an explicit trusted receiver. Do not copy managed tokens into
manual external headers. Human cookie refresh forwards only the human cookie in managed mode.

## Receiver authorization

Use `ManagedReceiver` for incoming managed calls. An unverified decoded claim is not authorization.
The receiver must know its own installation IDs from authoritative bootstrap/deployment context.

```python
from miso_client import ManagedReceiver

receiver = ManagedReceiver(client, application_id, environment_id, cache_ttl=60)
policy = await receiver.authorize(caller_token, "users:sync")
# Apply the business operation's resource/row restrictions using policy and trusted request context.
```

The verifier checks every caller token locally, then authenticates to Miso with the receiver's
own managed token. It sends `{"token": caller_token}` to `/api/v1/auth/validate`; Miso decides the
caller's active binding and current grants. Caller-supplied application/environment overrides
are not sent. The returned receiver installation must match the configured IDs.

Successful policy is cached for at most 60 seconds and never beyond caller or policy expiry.
Each receiver instance isolates its policy by exact verified token and receiver installation;
forged claims cannot hit another token's cache entry. TTL above 60 is rejected. Expired policy,
wrong binding, 401/403, malformed responses and issuer/policy outages grant nothing. Existing
user authorization helpers are not a substitute for this receiver API. `authorize` requires an
exact permission; it does not invent wildcard grants or replace application resource checks.

## Managed configuration bootstrap

```python
from miso_client import init_secrets, load_managed_config

runtime = await init_secrets(config=load_managed_config("dataplane"))
try:
    database_url = runtime.secrets.require("DATABASE_URL")
    context = runtime.context
    client = runtime.client
finally:
    await runtime.close()
```

Managed bootstrap accepts the strict configuration-only snapshot: protocolVersion, issuedAt,
context, configuration, refreshAfter and expiresAt. Legacy token fields, authentication settings,
private-key material and managed credential references are rejected. Keycloak renewal and the
configuration lease are independent; renewed access tokens cannot revive expired secrets.
Missing required configuration fails explicitly. `init_secrets()` without a managed config
retains the existing local/client-credential behavior and strict legacy snapshot parser.

## Release evidence

Run the installed-wheel adapter with Miso's isolated test suite to check Keycloak assertion
acceptance, bootstrap, token renewal, signing-key denial and role revocation. Set
`MISO_MANAGED_SDK_PYTHON` to the absolute path of the interpreter with the wheel installed
and `MISO_MANAGED_SDK_ADAPTER` to the absolute path of
`scripts/validate_managed_live_adapter.py`. Run `pnpm run test-live-managed-identity`
from the Miso 359 checkout. The fixture starts its own Keycloak and PostgreSQL instances.

Azure sign permissions, deployed receiver authorization and consumer migration need evidence
from their own environments. Miso's retirement and consumer evidence gate the later cleanup
release.
