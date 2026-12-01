# First Contribution

From a fresh clone to an open PR. Each step links the how-to with the details

## 1. Set Up

```bash
git clone https://github.com/genlayerlabs/genlayer-testing-suite.git
cd genlayer-testing-suite
uv lock --check
uv sync --extra sim
uv run pre-commit install
uv run gltest tests/gltest_cli/ tests/gltest/ tests/glsim/
```

The suites pass on a clean checkout. See [setup.md](../howto/setup.md)

## 2. Branch

Branch from the dev branch of the line the change ships in: a fix for the current stable line from the one named in
`support/ci/ACTIVE_DEV_BRANCH`, a feature from the next line, see [pr.md](../howto/pr.md#target-branch):

```bash
git switch -c fix/<short-name> "origin/$(cat support/ci/ACTIVE_DEV_BRANCH)"
```

## 3. Change and Test

Make the change with its test in the suite of the component it covers, then run the suites again. Update `README.md`,
`docs/direct-runner.md` or `docs/studio-runner.md` if users see the change. See [testing.md](../howto/testing.md)

## 4. Commit

```bash
git commit -m "fix(direct): sync message datetime on vm.warp 🐛"
```

See [committing.md](../howto/committing.md). Do not touch the version: releases set it

## 5. Open the PR

```bash
gh pr create --base "$(cat support/ci/ACTIVE_DEV_BRANCH)"
```

Use the next line's dev branch as `--base` for a feature. `gh` pushes the branch, to a fork if you cannot push to the
repository

Walk [review-ready.md](../howto/review-ready.md) before asking for review. A maintainer runs `/run-e2e` and lands it,
see [pr.md](../howto/pr.md)
