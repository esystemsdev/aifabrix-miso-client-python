#!/usr/bin/env bash
set -euo pipefail
sdk_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
miso_root="${1:?Pass the Miso fixture checkout path}"
miso_root="$(cd "$miso_root" && pwd)"
fixture="$miso_root/packages/miso-controller/tests"
test -f "$fixture/e2e/managed-identity-sdk.mts"
cmp "$sdk_root/tests/fixtures/managed-identity/sdk-oauth-contract.json" \
  "$fixture/fixtures/managed-identity/sdk-oauth-contract.json"
cmp "$sdk_root/tests/fixtures/managed-identity/receiver-policy-contract.json" \
  "$fixture/fixtures/managed-identity/receiver-policy-contract.json"
cd "$sdk_root"
mkdir -p .temp/validation
wheel_dir="$(mktemp -d "$sdk_root/.temp/validation/49-wheel.XXXXXX")"
venv/bin/python -m build --wheel --no-isolation --outdir "$wheel_dir"
python3 -m venv .temp/49-installed
.temp/49-installed/bin/python -m pip install --require-hashes -r requirements/runtime.lock
.temp/49-installed/bin/python -m pip install --no-deps --force-reinstall \
  "$wheel_dir"/*.whl
.temp/49-installed/bin/python -I scripts/validate_bootstrap_package.py
export MISO_MANAGED_SDK_PYTHON="$sdk_root/.temp/49-installed/bin/python"
export MISO_MANAGED_SDK_ADAPTER="$sdk_root/scripts/validate_managed_live_adapter.py"
cd "$miso_root"
pnpm run test-live-managed-identity
