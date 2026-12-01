# Setup

## Prerequisites

1. Python 3.12 or newer
2. [uv](https://docs.astral.sh/uv/)

## Dev Environment

```bash
git clone https://github.com/genlayerlabs/genlayer-testing-suite.git
cd genlayer-testing-suite
uv lock --check
uv sync --extra sim
```

`uv sync` creates `.venv/` from `uv.lock` with the `dev` group; run tools through `uv run`. The `sim` extra brings the
glsim dependencies (fastapi, uvicorn, httpx, eth-account, numpy); without it `tests/glsim/` fails collection with
`No module named 'starlette'`

Run `uv lock --check` before any unlocked `uv sync` or `uv run`: they silently rewrite a stale `uv.lock` and hide it.
After changing dependencies in `pyproject.toml`, run `uv lock` and commit `uv.lock`

## Git Hooks

```bash
uv run pre-commit install
```

`.pre-commit-config.yaml` formats Python with Black, fixes trailing whitespace and final newlines, checks local Markdown
links and checks commit messages, see [committing.md](committing.md). `uv run pre-commit run --all-files` runs them on
the whole tree, as CI does, with the `pre-commit` version from `uv.lock`

## Building

```bash
rm -rf dist build *.egg-info
uv build
```

writes the sdist and wheel to `dist/`, as `publish.yml` does

## Using a Local Checkout From Another Project

```bash
pip install -e path/to/genlayer-testing-suite --config-settings editable_mode=strict
```

An editable install picks up source changes without reinstalling; reinstall only after changing project metadata. In a
uv project use `uv add --editable path/to/genlayer-testing-suite` instead, adding `--extra sim` for glsim
