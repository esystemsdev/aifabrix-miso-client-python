# Managed identity SDK qualification

Run from the Python SDK repository after `make install-dev`:

```bash
bash tests/e2e/run-managed-identity.sh /absolute/path/to/aifabrix-miso-359
```

The Miso checkout must have its locked dependencies and Prisma clients generated.
Docker must be available. The runner uses Miso's existing disposable Keycloak and
PostgreSQL fixture; it does not use a developer login, shared database or deployed
controller. Its containers and temporary certificates are removed by the Miso
runner on exit.

The SDK runner compares the vendored OAuth contract fixture byte-for-byte with
Miso, builds a wheel, installs locked runtime dependencies and that wheel in an
isolated environment, and runs the installed-package smoke check. Miso then starts
`managed-workload.py` through the optional `MISO_MANAGED_SDK_PYTHON` and
`MISO_MANAGED_SDK_ADAPTER` test hooks. Fixture addresses and certificate paths go
through stdin. Tokens stay in memory and never appear in the IPC protocol.

The adapter exercises real certificate-bound issuance, role discovery, missing
and wrong peer-certificate denial, configuration-only bootstrap, expiry-aware
renewal, and denial of the same cached bearer after Miso commits grant revocation.
It observes real HTTP calls without mocking the issuer or receiving server.
Offline tests additionally cover legacy compatibility, concurrent acquisition,
credential replacement, tenant-claim non-selection, malformed responses and
origin isolation.

## Validation and deployment handoff

The local qualification is ready to be rerun by the validation owner using the
command above. For remote CI activation, first publish the Miso changes (including
`managed-identity-sdk.mts`), select an immutable reviewed commit, and make its private
repository and package dependencies available to the job. The job must check out
that exact commit and run this same command; missing fixtures or contract drift
fail the runner. Do not silently skip live checks or substitute the Miso main branch.

Per-consumer adoption and deployed ingress qualification remain rollout gates;
local fixture success is not a deployment approval.
