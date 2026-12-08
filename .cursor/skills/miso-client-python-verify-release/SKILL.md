---
name: miso-client-python-verify-release
description: >-
  Verify an existing Miso Client Python release on GitHub and PyPI. Use for read-only
  publication checks or monitoring an existing publish run.
---

# Miso Client Python verify release

Use the verification and reporting steps in `.cursor/commands/push-github.md`.
Match the published GitHub Release and successful workflow run to the merged PR and
exact tag commit, then check availability for the exact `miso-client` version on PyPI.
Report each verified link and any missing evidence. If publication has not started,
report its current state.

## Inputs

- Package version, GitHub Release tag or merged release PR.
- Read access to GitHub workflow evidence and the PyPI release record.
