---
name: miso-client-python-validate-tests
description: >-
  Run and fix the Miso Client Python validation gate. Use for /validate-tests or when asked to
  make the repository's offline checks pass.
---

# Miso Client Python validate tests

Follow `.cursor/commands/validate-tests.md`. Begin with `make validate-silent` and use
the logs in `.temp/validation/` to diagnose the first failure. Use the managed venv
and the locked dependencies. Run a live integration target only when requested and
its environment and test identity are known.

## Inputs

- Optional failing test, gate or scope to start the diagnosis.
- For explicitly requested live tests, the target controller and test identity setup.
