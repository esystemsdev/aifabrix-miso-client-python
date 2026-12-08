---
name: miso-client-python-push-release-branch
description: >-
  Prepare or promote a Miso Client Python release branch and draft PR. Use for /push-release-
  branch or authorized GitHub release-branch preparation.
---

# Miso Client Python push release branch

Follow `.cursor/commands/push-release-branch.md`. Derive the target release line
from the prepared package version and validate the reviewed source. Preserve existing
work and review boundaries. Publication follows the separately approved merged PR.

## Inputs

- Source branch and intended release version, when specified.
- Optional silent mode and any existing authorization to commit, push or open the PR.
