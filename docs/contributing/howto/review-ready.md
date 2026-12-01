# Review-Ready

What a change must satisfy before review, checked against the diff and shell

## Intent

1. It does what was asked. The PR traces each requirement to evidence; testing the wrong thing does not count
2. Prefer 1 change, reviewable in 1 sitting. Fix defects inside the diff; record those outside it without folding them
   in or dropping them

## Proof

3. Run locally everything that can run locally: `uv lock --check`, `uv run pre-commit run --all-files` (Black, ruff,
   pyright and the repository checks, see [setup.md](setup.md#git-hooks)) and
   [what `Tests` runs](testing.md#what-tests-runs), plus the direct mode integration or example tests the change
   touches. Use CI only for what cannot run locally
4. Fix ruff and pyright findings rather than suppressing them; a suppression names its rule and gives a reason
5. Map the diff to its tests and run all of them. A bug fix has a test that fails without it

Report a suite that did not run as unrun, never as passed

## The Artifact

6. Read the whole diff, including `uv.lock`
7. Leave no known defect, including false prose in comments, docstrings, `README.md` or docs
8. Land documentation in the same PR: `README.md`, `docs/direct-runner.md` or `docs/studio-runner.md` for user-visible
   behavior, `docs/contributing/` for workflows
9. Public API, fixture and CLI changes are additive on a line that already shipped a final; anything else waits for the
   next line, see [committing.md](committing.md)

An open PR with green checks completes the list. `E2E Tests`, approval and landing do not, see [pr.md](pr.md)
