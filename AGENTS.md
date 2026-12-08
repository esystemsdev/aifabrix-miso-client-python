# AI Fabrix Miso Client Python

This is the Python SDK for Miso Controller. Start with
[project rules](.cursor/rules/project-rules.mdc) for SDK contracts, test conventions and
managed identity compatibility. Use the repository Makefile and managed virtual
environment for Python validation. The ordered local gate is `make validate-silent`.

## Maintaining skills

Edit canonical skills under `.cursor/skills/<name>/SKILL.md`. Cursor reads them directly.
Each skill declares its name, description and an `Inputs` list. Keep the executable
workflows under `.cursor/commands/`.

- `pnpm run agent-skills:sync` refreshes Claude Code discovery files and the index below,
  and installs Codex pointers under `$CODEX_HOME/skills` or `~/.codex/skills`.
- `pnpm run agent-skills:sync:repo` refreshes only the repository files.
- `pnpm run agent-skills:check` checks repository outputs for drift without writing.
- `pnpm run agent-skills:test` runs the sync tests.

<!-- BEGIN GENERATED MISO-CLIENT-PYTHON SKILL INDEX -->
<!-- checksum: 6f732e227c20b2e60784ae74e9cbc7b8df4b141abbad143ee53d9c1ffc98f19a -->

<!-- prettier-ignore-start -->

## Task routes

Copied from `.cursor/rules/project-rules.mdc`. Open the listed file before starting the task; never guess rule file names.

| Task | Read or invoke |
| --- | --- |
| SDK implementation and tests | Architecture Patterns, Testing Conventions, and Security Guidelines in `.cursor/rules/project-rules.mdc` |
| Application authentication and bootstrap | Managed identity and transition scope below and `docs/managed-identity.md` |
| Validate a plan before coding | `$miso-client-python-validate-plan` |
| Validate completed work or archive readiness | `$miso-client-python-validate-implementation` |
| Run and repair the local quality gate | `$miso-client-python-validate-tests` |
| Review code against SDK rules | `$miso-client-python-validate-code` |
| Prepare or publish a release | `$miso-client-python-repair-release`, then `$miso-client-python-push-release-branch`, then `$miso-client-python-push-github` after merge |
| Verify a published release | `$miso-client-python-verify-release` |
| Edit skills or refresh adapters | `AGENTS.md` and `.cursor/skills/` |

## Miso Client Python skills

Canonical workflows live in `.cursor/skills/<name>/SKILL.md`. Read the canonical file before running a skill.

- `$miso-client-python-push-github` — Tag and publish an approved Miso Client Python version after its release PR merges. Use for /push-github or an explicit request to publish the Python package.
  - **Inputs:**
    - Approved package version and merged release PR or equivalent evidence.
    - Existing authorization for any tag, GitHub Release or publication action.
- `$miso-client-python-push-release-branch` — Prepare or promote a Miso Client Python release branch and draft PR. Use for /push-release- branch or authorized GitHub release-branch preparation.
  - **Inputs:**
    - Source branch and intended release version, when specified.
    - Optional silent mode and any existing authorization to commit, push or open the PR.
- `$miso-client-python-repair-release` — Prepare Miso Client Python changelog and version metadata locally. Use for /repair-release or a request to prepare a Python SDK release without publishing it.
  - **Inputs:**
    - Source branch and intended release changes.
    - Last published version or evidence from which to resolve it.
- `$miso-client-python-validate-code` — Audit Miso Client Python source against repository rules and track actionable fixes. Use for /validate-code or an explicit SDK code-quality audit.
  - **Inputs:**
    - Requested review scope, such as a diff or the full SDK.
    - Whether the request includes implementing the findings.
- `$miso-client-python-validate-implementation` — Validate whether a Miso Client Python plan was implemented. Use for /validate-implementation, an evidence check, or a request to verify archive readiness.
  - **Inputs:**
    - Plan number or path and the implementation under review.
    - Optional live environment and evidence when the plan requires qualification.
- `$miso-client-python-validate-plan` — Review and update a Miso Client Python plan before implementation. Use for /validate-plan or a request to check scope, applicable rules, and the definition of done.
  - **Inputs:**
    - Plan number or path. Use the active plan if it is unambiguous.
- `$miso-client-python-validate-tests` — Run and fix the Miso Client Python validation gate. Use for /validate-tests or when asked to make the repository's offline checks pass.
  - **Inputs:**
    - Optional failing test, gate or scope to start the diagnosis.
    - For explicitly requested live tests, the target controller and test identity setup.
- `$miso-client-python-verify-release` — Verify an existing Miso Client Python release on GitHub and PyPI. Use for read-only publication checks or monitoring an existing publish run.
  - **Inputs:**
    - Package version, GitHub Release tag or merged release PR.
    - Read access to GitHub workflow evidence and the PyPI release record.

<!-- prettier-ignore-end -->
<!-- END GENERATED MISO-CLIENT-PYTHON SKILL INDEX -->
