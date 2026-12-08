---
name: miso-client-python-repair-release
description: >-
  Prepare Miso Client Python changelog and version metadata locally. Use for /repair-release or
  a request to prepare a Python SDK release without publishing it.
---

# Miso Client Python repair release

Follow `.cursor/commands/repair-release.md`. Verify the last published version,
reuse matching unpublished release metadata and check the version across all package
and changelog files. Keep this workflow local.

## Inputs

- Source branch and intended release changes.
- Last published version or evidence from which to resolve it.
