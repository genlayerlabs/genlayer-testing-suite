# Testing

`gltest` is pytest with the plugin from `gltest_cli/` loaded, so every pytest option works

| Suite | Path | Needs | Runs in CI |
|---|---|---|---|
| CLI and config | `tests/gltest_cli/` | nothing | `Tests` |
| Framework | `tests/gltest/` | nothing | `Tests` |
| glsim | `tests/glsim/` | the `sim` extra; the GenLayer SDK, downloaded on first use | `Tests` |
| Direct mode, unit | `test_sdk_loader.py`, `test_runners.py`, `test_runner_root.py` in `tests/gltest_direct/` | nothing | `Tests` |
| Direct mode, integration | the rest of `tests/gltest_direct/` | the GenLayer SDK, downloaded on first use | no |
| Release policy | `tests/test_release_version.py` | nothing | `Tests` |
| Examples | `tests/examples/` | a running network and funded accounts | no |
| Cross-repo E2E | [genlayer-e2e](https://github.com/genlayerlabs/genlayer-e2e) | the full GenLayer stack | `E2E Tests`, on `/run-e2e`, see [pr.md](pr.md) |

`Tests` runs on every PR and push to a `vX.Y-dev` branch, with Python 3.12 and 3.13, next to the
[git hooks](setup.md#git-hooks) on the whole tree

## What `Tests` Runs

```bash
uv sync --extra sim
uv run gltest tests/gltest_cli/
uv run gltest tests/gltest/
uv run gltest tests/glsim/
uv run gltest tests/gltest_direct/test_sdk_loader.py tests/gltest_direct/test_runners.py tests/gltest_direct/test_runner_root.py
uv run pytest tests/test_release_version.py
```

The first 3 suites also run together: `uv run --extra sim gltest tests/gltest_cli/ tests/gltest/ tests/glsim/`. A single
test: `uv run gltest tests/gltest/assertions -k name -v`

glsim tests and direct mode resolve GenVM releases through the GitHub API; set `GITHUB_TOKEN` (or `GH_TOKEN`) to avoid
rate-limit 403s

## Direct Mode

```bash
uv run gltest tests/gltest_direct/
```

Runs contracts in-process with the `direct_vm` and `direct_deploy` fixtures; the first run downloads the GenLayer SDK.
The user guide is [direct-runner.md](../../direct-runner.md)

## Examples

The example suite resolves `contracts/` and `gltest.config.yaml` relative to the working directory, so it runs from
`tests/examples/`:

```bash
cd tests/examples
uv run --project ../.. gltest tests/
uv run --project ../.. gltest tests/ --network studionet
```

It needs a reachable network: `localnet` by default, a local Studio or glsim at `http://127.0.0.1:4000/api`. The config
resolves every `${VAR}` on load, so `ACCOUNT_PRIVATE_KEY_1` .. `ACCOUNT_PRIVATE_KEY_3` must be set on any network, from
the environment or `tests/examples/.env`, see `.env.sample`; only `testnet_bradbury` signs with them, and it is the only
testnet the example config defines. `.env` is git-ignored; never commit keys

## Networks and Paths

| Flag | Effect |
|---|---|
| `--network <name>` | `localnet` by default; `studio_devnet`, `studionet`, `testnet_bradbury`, `testnet_clarke` |
| `--rpc-url <url>` | Override the network's RPC endpoint |
| `--contracts-dir <dir>` | Where contracts are discovered, `contracts/` by default |
| `--artifacts-dir <dir>` | Where artifacts are written, `artifacts/` by default |
| `--leader-only` | Skip consensus for faster iteration |

The networks, their chain IDs and the full config are in [studio-runner.md](../../studio-runner.md#configuration)

## Writing Tests

1. Put tests in the suite of the component they cover: `tests/gltest/`, `tests/gltest_cli/`, `tests/glsim/` or
   `tests/gltest_direct/`
2. A test that downloads or needs a network stays out of the `Tests` steps; say in the PR how it was run
3. A bug fix lands with the test that fails without it
