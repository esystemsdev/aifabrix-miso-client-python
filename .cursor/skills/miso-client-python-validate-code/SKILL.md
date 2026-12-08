---
name: miso-client-python-validate-code
description: >-
  Audit Miso Client Python source against repository rules and track actionable fixes. Use for
  /validate-code or an explicit SDK code-quality audit.
---

# Miso Client Python validate code

Start with `.cursor/rules/project-rules.mdc` and follow
`.cursor/commands/validate-code.md`. Keep assessment read-only when the request is a review.
When implementation is requested, create or update the improvement plan, fix the
authorized issues and run the relevant Make checks.

## Inputs

- Requested review scope, such as a diff or the full SDK.
- Whether the request includes implementing the findings.
