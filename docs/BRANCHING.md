# Branching and Release Trains

This repo follows the GenLayer release-train model.

## Current Train

- Current stable branch: `v0.30`
- Active integration branch: `v0.31-dev` (next stable target `v0.31`; new work
  targets this branch)
- Patch integration branch: `v0.30-dev` (patch releases of `v0.30`)
- `main`: default/static branch alias for the branch named in
  `support/ci/ACTIVE_DEV_BRANCH` (currently `v0.31-dev`)

Two integration branches are open at the same time. `support/ci/ACTIVE_DEV_BRANCH`
names only the branch that `main` is forwarded from and that PRs opened against
`main` are retargeted to. It does not decide where a PR belongs: the PR's target
is the train its change ships in. The file is the same on both branches and
moves to the next line together with the `genlayer-e2e` matrix (see `main`
below).

## Stable Branches

Stable branches are long-lived release lines. For semver-zero packages, each
minor line is treated as the release line, for example `v0.30` or `v0.31`.

A stable branch is protected by a ruleset that rejects any commit without a
green cross-repo `E2E Tests` check, and it only moves through
`support/scripts/release.sh --promote`, which fast-forwards it to a release commit that
was made and tested on its integration branch.

PRs do not target a stable branch directly. A commit that lands there first is
missing from the integration branch, so the next release commit can no longer be
fast-forwarded onto the stable branch. Every change for a line, a one-line fix
included, lands on its integration branch and ships with the next release.

When a new line opens, create its stable branch `vX.Y` at a commit that is
already in `vX.Y-dev`, for example the commit the integration branch was created
from. The ruleset does not apply to creating a branch, and the promotion PR
needs the stable branch as its base.

## Integration Branches

Every release line has an integration branch, named after the stable branch
plus `-dev`, for example `v0.30-dev`. All PRs for the line target it, and
release commits are only made there.

PRs into integration branches may run `E2E Tests` as advisory checks. They are
not the release gate.

## Starting a new line

A new line `vX.Y` starts as `vX.Y-dev`, cut from the integration branch of the
line before it. Two things have to be true before its first final:

- The previous line's first final (`.0`, for example `v0.30.0`) is in its
  history; its later patches are not required. The release tool derives the
  next version from the newest final tag it can reach: without it, it still
  computes a version of the previous line, and `support/scripts/release.sh` refuses the
  first final. A line cut after that final already has it. A line cut before it
  records it once, without taking its tree, before the line's first RC:

  ```bash
  git merge -s ours --no-commit vP.Q.0
  git checkout vP.Q.0 -- CHANGELOG.md
  git commit -m "build: merge vP.Q.0 into vX.Y-dev"
  ```

  Check first that the tag's changes reached the line as their own commits;
  `-s ours` drops anything that did not. After an RC of this line, keep its
  `CHANGELOG.md` and add the `vP.Q.0` section by hand instead. Open a PR with
  this commit as its head, get `Tests` and `E2E Tests` green on it, then an
  admin pushes that commit to `vX.Y-dev`, bypassing the linear-history ruleset.
  Do not merge the PR: squash or rebase drops the ancestry, and the merge button
  adds another merge commit. `--promote` checks it again against the tags on
  origin: if it fails, revert the release commit, merge, and cut it again.
- The stable branch `vX.Y` exists (see "Stable Branches").

The first release candidate of the line is forced with a keyword:
`support/scripts/release.sh minor --allow-major` gives `X.Y.0-rc.1`. After it, ask for
the version itself (`X.Y.0-rc.2`, then `X.Y.0`). A keyword counts from the last
release candidate and would skip a version, which the script refuses.

The line also needs at least one `feat` (or breaking) commit since the previous
final. With only fixes, history keeps deriving a version of the previous line
and the script refuses the final `X.Y.0`.

## Promotion and Release

When an integration train is ready, open a promotion PR from the integration
branch to the matching stable branch, for example `v0.30-dev` to `v0.30`.

That promotion PR is the release-readiness gate and must pass required
cross-repo `E2E Tests`. Because the stable branch rejects any commit without
that check, the final version bump is made on the integration branch before
promotion, never on the stable branch after it:

1. `support/scripts/release.sh X.Y.Z` on `vX.Y-dev` pushes the release commit
   (version files, `CHANGELOG.md`) to the integration branch, without a tag. It is now the head
   of the promotion PR. The script refuses if the stable branch is not an
   ancestor of the integration branch.
2. Hold every merge into `vX.Y-dev` until step 4 is done. A commit that lands
   after the release commit forces a new release commit and a new E2E run.
3. `Tests` and `E2E Tests` run on the release commit (comment
   `/run-e2e all` on the promotion PR).
4. `support/scripts/release.sh --promote X.Y.Z` fast-forwards `vX.Y` to that exact
   commit with a plain push and pushes the annotated tag `vX.Y.Z` on it. The
   tag push triggers the publish workflow.

Only `--promote` lands the promotion PR. It must not be merged with the merge
button, with GitHub auto-merge, by the E2E app's merge train (`/merge`,
`/merge-train` or its merge action) or by the Legatus self-merge loop.
A merge or squash commit is a new commit that `E2E Tests` did not run on, and a
squash also breaks ancestry between the two branches, so the next promotion PR
conflicts on the version lines. After the fast-forward GitHub marks the PR as merged by itself.

Run `--promote` from a checkout that has this version of the script: the
integration branch, or the stable branch once it has been promoted with it.

If a commit lands on the integration branch after the release commit and the
stable branch has not moved yet, revert the release commit and run step 1
again, so the tested commit and the changelog include that change.

If `--promote` stops after it moved the stable branch and before the tag is on
origin, run it again. It finds the release commit at the head of the stable
branch, checks it again and pushes only the tag, even when the integration
branch has moved on in the meantime. Do not revert anything in that case: the
stable branch already holds the release.

A release candidate may be cut earlier from the integration branch with
`support/scripts/release.sh X.Y.Z-rc.N`; RC tags use `vX.Y.Z-rc.N`, sit on the
integration branch, publish as PyPI prereleases, and never substitute for the
promotion PR's final release gate.

An older stable line that has no integration branch needs one to release:
create `vX.Y-dev` from `vX.Y`, land the fix there, and follow the same steps.

## `main`

`main` exists for GitHub UX and tools that require a stable default branch. It is
not a release branch and it is not the integration target.

This repo keeps `main` forwarded to the active integration branch using
automation. PRs opened against `main` are automatically retargeted to the branch
listed in `support/ci/ACTIVE_DEV_BRANCH`.

`Fast-forward main` reads that file from `main` itself, so a line cannot claim
`main` by naming itself. It pushes with the `MAIN_FORWARD_DEPLOY_KEY` deploy key
from the `forward-main` environment, which bypasses the PR rule on `main` but not
the rules against force pushes and deletion. `main` therefore only moves forward:
switch the file on the previous dev branch and let `main` reach that commit
before cutting the next line from it, or `main` is not an ancestor of the new
line.

When changing the active integration branch, update
`support/ci/ACTIVE_DEV_BRANCH`, the repo docs, and the corresponding
`genlayer-e2e` release-train matrix in the same change set.
