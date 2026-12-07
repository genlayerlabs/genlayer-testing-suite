# Pull Requests

## Target Branch

A PR targets the dev branch of the line its change ships in. 2 lines can be open at once; the open ones are listed in
[release-trains.md](../explanation/release-trains.md#current-train)

| Change | Base |
|---|---|
| Fix or feature for the current line | `vX.Y-dev` named in `support/ci/ACTIVE_DEV_BRANCH` |
| Breaking change, or work for the next line | the next `vX.Y-dev`, if it exists |
| Fix for an older line | that line's `vX.Y-dev`; port it forward in a separate PR |

1. A PR opened against `main` is retargeted to the branch in `support/ci/ACTIVE_DEV_BRANCH` by `Retarget main PRs`;
   check that this is the right line
2. Only the promotion PR targets a stable branch, see [release.md](releasing/release.md). `Branch Policy` enforces it
   for every line: it fails a PR into `vX.Y` whose head is not `vX.Y-dev`

## Checks

| Check | Gate | Trigger |
|---|---|---|
| `Tests` | required | every push to the PR |
| `Branch Policy` | required | every push to the PR |
| `E2E Tests` | advisory on a dev branch, required to promote | a `/run-e2e` comment by a member or collaborator |

`Tests` is the workflow: the suites on each Python version, `Pre-commit`, `Commit messages`, and `validate-end`, which
fails unless every other job succeeded. A ruleset requires job names, so `validate-end` is the 1 job of `Tests` to
require

`Commit messages` checks every commit message, the PR title, the subject of a squash merge, and the body against
`.github/pr-lint.toml`

`E2E Tests` runs the PR against the full stack from [genlayer-e2e](https://github.com/genlayerlabs/genlayer-e2e). Only
branches listed in its `release-trains.yaml` are enrolled; a PR into another branch gets *Request needs attention*.
Comment a plain `/run-e2e`; `/run-e2e all` is not needed and costs the shared runner budget

## Description

1. Title is a conventional commit, see [committing.md](committing.md)
2. Body says why, what changed for test authors, and how it was tested
3. Name the genlayer-py PR the change depends on, if any
4. Link the issue, if any
5. A `## Delivery Context` section, when present, holds 1 `Depends-On: <ref>` or `Closes <TEAM>-<n>` per line, and
   every `##` heading is in Title Case

## Landing

A maintainer lands a PR once it is [review-ready](review-ready.md), approved and green. The base is fast-forwarded to
the PR head, which GitHub marks as merged:

```bash
git push origin <head-sha>:refs/heads/vX.Y-dev
```

Never land with a merge commit: neither the merge button, GitHub auto-merge, nor the E2E App's `/merge` or
`/merge-train`. A merge commit is a commit no check ran on. Rebase the PR on its base first if it is behind
