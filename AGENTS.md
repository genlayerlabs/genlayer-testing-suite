# GenLayer Testing Suite

pytest-based testing framework for GenLayer intelligent contracts, published as `genlayer-test`, built on genlayer-py

Before changing this repository, read the matching page in `docs/contributing/`:
a task has a how-to, a design question has an explanation

## Invariants

1. Every change targets the `vX.Y-dev` branch of its line; `main` and `vX.Y` only move by automation and
   `support/scripts/release.sh --promote`
2. Never edit the version in `pyproject.toml`, `glsim/__init__.py`, `uv.lock` or `CHANGELOG.md` by hand:
   `support/scripts/release.sh` owns them
3. Run `uv lock --check` before any unlocked `uv sync` or `uv run`, which silently rewrites a stale `uv.lock`
4. glsim and its tests import fastapi and starlette: sync with `--extra sim`, or collection fails with
   `No module named 'starlette'`

## Layout

| Path | Holds |
|---|---|
| `gltest/contracts/` | `Contract` proxy with generated methods, `ContractFactory` deployment, `.call()` / `.transact()` / `.analyze()` |
| `gltest/clients.py`, `accounts.py` | Cached genlayer-py clients and network accounts |
| `gltest/assertions.py` | `tx_execution_succeeded()`, `tx_execution_failed()` |
| `gltest/artifacts/` | Contract discovery and code packing, multi-file contracts with `runner.json` |
| `gltest/direct/` | Direct mode: runs contract Python in-process against the downloaded GenLayer SDK, no WASM or simulator |
| `gltest/fees/`, `validators/`, `helpers/` | Fee profiling, custom and mock validators, `take_snapshot` / `load_fixture` |
| `gltest_cli/` | `gltest` CLI and the pytest plugin |
| `gltest_cli/config/` | `gltest.config.yaml` and CLI flags merged into `GeneralConfig`; network presets in `constants.py` |
| `glsim/` | Lightweight simulator: a FastAPI JSON-RPC server speaking the Studio protocol |
| `tests/gltest_cli/`, `tests/gltest/`, `tests/glsim/`, `tests/gltest_direct/` | Suites per component |
| `tests/examples/` | Example contracts and tests against a live network |
| `docs/direct-runner.md`, `docs/studio-runner.md` | User guides for both modes |
| `docs/api-references/` | Generated API reference, synced to genlayer-docs |
| `support/scripts/` | Release tooling, branch policy and API reference generation |
| `support/ci/` | Data read by CI, such as `ACTIVE_DEV_BRANCH` |

## Tutorial
- [first-contribution.md](docs/contributing/tutorial/first-contribution.md) — clone, change, test, commit, open the PR

## How-To
- [setup.md](docs/contributing/howto/setup.md) — uv dev environment, git hooks, editable install into another project
- [testing.md](docs/contributing/howto/testing.md) — the CI suites, direct mode, glsim, the example suite, networks
- [committing.md](docs/contributing/howto/committing.md) — conventional commits and how each type moves the version
- [pr.md](docs/contributing/howto/pr.md) — target branch, required checks, cross-repo E2E, landing
- [review-ready.md](docs/contributing/howto/review-ready.md) — the checks a change must pass before it is put up for review
- [logging.md](docs/contributing/howto/logging.md) — the `gltest` and `gltest_cli` loggers

## How-To/Releasing
- [release.md](docs/contributing/howto/releasing/release.md) — release candidates, finals, promotion and recovery
- [new-line.md](docs/contributing/howto/releasing/new-line.md) — opening `vX.Y-dev` / `vX.Y` and switching the active line

## How-To/Extending
- [add-a-skill.md](docs/contributing/howto/extending/add-a-skill.md) — agent skills in `.agents/`, the symlink, skill vs how-to

## How-To/Docs
- [style.md](docs/contributing/howto/docs/style.md) — prose conventions for docs, comments and commit bodies

## Explanation
- [docs-layout.md](docs/contributing/explanation/docs-layout.md) — the 4 kinds of page and where each belongs
- [release-trains.md](docs/contributing/explanation/release-trains.md) — the current trains, why dev and stable branches,
  fast-forwards only
