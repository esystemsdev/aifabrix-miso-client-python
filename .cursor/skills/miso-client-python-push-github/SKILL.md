---
name: miso-client-python-push-github
description: >-
  Tag and publish an approved Miso Client Python version after its release PR merges. Use for
  /push-github or an explicit request to publish the Python package.
---

# Miso Client Python push github

Follow `.cursor/commands/push-github.md`. Verify the merged PR, the approved commit,
the release gates and remote tag state. Use the immutable release commit for publication
and apply the authorization already provided for the required GitHub actions.

## Inputs

- Approved package version and merged release PR or equivalent evidence.
- Existing authorization for any tag, GitHub Release or publication action.
