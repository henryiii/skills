---
name: github-actions-lockfiles
description: Use when adopting, updating, or verifying GitHub Actions workflow dependency lockfiles with gh actions-lock.
license: MIT
---

# GitHub Actions workflow lockfiles

## Generate the lockfile

1. From the repository root, inspect `git status --short` and the `uses:` refs
   in `.github/workflows/`. For a migration, record the existing action SHAs
   so you can check that the migration keeps the same action code.
2. Check for the extension with `gh extension list`. Install it with
   `gh extension install github/gh-actions-lock` if needed. Generation
   and online verification require GitHub API access. Check
   `gh actions-lock --help` for flags supported by the installed version.
3. Run `gh actions-lock` to generate or update `.github/workflows/actions.lock`.
   It can rewrite workflow refs. For a partial rollout, pass the selected
   workflow paths. Run it without paths to prune entries for deleted workflows.
   Edit workflow refs as needed, then regenerate the lockfile with the extension.
4. Prefer exact release tags for covered step-level actions. If the tool
   leaves a workflow SHA in place, check whether an exact release tag points
   to the same commit. The old version comment can help identify the tag.
   Use the confirmed tag in the workflow and regenerate. A composite action
   can still use the SHA internally. Keep both generated entries if both refs
   are in use.
5. Review the workflow and lockfile together. For a migration, compare the
   generated `commit` values with the original SHAs. Check new transitive
   dependencies and changes to existing commits or repository IDs. Report
   any dependency update that the migration needs.

## Check coverage and verify

- Keep external job-level reusable workflow calls pinned to full SHAs. The
  called workflow uses the lockfile in its own repository at the called ref.
  Test callers as well as the reusable workflows. Keep container images pinned
  to digests where required.
- If a repo-owned workspace-local action (`./…`) calls other actions, check
  whether it can run at the workflow's commit. If it can, use
  `gh actions-lock --migrate-local-actions` to switch to `$/…`, then review
  the changes. If the warning comes from a third-party composite action,
  check for a fixed upstream release and report any gap at the selected version.
- Run `gh actions-lock --verify` to check coverage and provenance. If API
  access is unavailable, run `gh actions-lock --verify-local` for coverage
  and report that online verification is pending.
- Run the repository's existing workflow checks. For zizmor, use version
  1.32 or later and scan the repository or its `.github` directory so the
  lockfile is available. For example, use `uvx zizmor --persona=pedantic .github`.
  Review the warnings and check which refs the lockfile covers.

## Keep it current

Run `gh actions-lock` when workflows or their action refs change, and include
the generated lockfile in the same change. Existing Dependabot
`github-actions` updates can refresh entries for workflows already in the
lockfile. Use `--relock` when deliberately advancing floating refs. Investigate
unexpected ref movement and repository identity changes before accepting a new
pin.

[pypa/build #1297](https://github.com/pypa/build/pull/1297) shows a migration
that kept the existing action commits and used exact release tags. The top-level
refs for `actions/attest-build-provenance` and `actions/upload-artifact` used
tags while an upstream composite still used their SHAs. A local-action warning
led to an [upstream fix proposal](https://github.com/pypa/gh-action-pypi-publish/pull/435).

See [GitHub's lockfile guide](https://docs.github.com/en/actions/how-tos/secure-your-work/lock-workflow-dependencies)
for adoption, the [extension's troubleshooting guide](https://github.com/github/gh-actions-lock/blob/main/docs/troubleshooting.md)
for findings, and [GitHub's enforcement guide](https://docs.github.com/en/actions/how-tos/administer/enforce-workflow-lockfiles)
if the user requests a required check or enforcement policy.
