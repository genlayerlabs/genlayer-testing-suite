"""
Pytest plugin for direct GenLayer contract testing.

Provides fixtures:
- direct_vm: VMContext for Foundry-style cheatcodes
- direct_deploy: Factory for deploying contracts

Usage:
    def test_transfer(direct_vm, direct_deploy):
        token = direct_deploy("contracts/Token.py")
        direct_vm.sender = alice
        token.transfer(bob, 100)
        assert token.balances[bob] == 100
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from .loader import (
    DEFAULT_EMBEDDINGS,
    EMBEDDINGS_ENV,
    EMBEDDINGS_MODES,
    check_embeddings_mode,
    create_address,
    create_test_addresses,
    deploy_contract,
)
from .vm import VMContext


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--embeddings",
        choices=EMBEDDINGS_MODES,
        default=None,
        help=(
            "How direct mode embeds text with genlayer_embeddings: real runs the "
            f"model, mock hashes the text (default: ${EMBEDDINGS_ENV}, else "
            f"{DEFAULT_EMBEDDINGS})"
        ),
    )


def _embeddings_for(request: pytest.FixtureRequest) -> str | None:
    marker = request.node.get_closest_marker("embeddings")
    if marker is not None:
        if len(marker.args) != 1 or marker.kwargs:
            raise pytest.UsageError(
                f"{request.node.nodeid}: use @pytest.mark.embeddings('real' or 'mock')"
            )
        return check_embeddings_mode(marker.args[0], "@pytest.mark.embeddings")
    return request.config.getoption("--embeddings", default=None)


@pytest.fixture
def direct_vm(request: pytest.FixtureRequest) -> Iterator[VMContext]:
    """
    Provides a fresh VMContext for each test.
    The VM is automatically activated for the test scope.
    """
    ctx = VMContext()
    ctx.sender = create_address("default_sender")
    ctx.embeddings = _embeddings_for(request)

    with ctx.activate():
        yield ctx


@pytest.fixture
def direct_deploy(direct_vm: VMContext) -> Callable[..., Any]:
    """
    Factory fixture for deploying contracts directly.

    Usage:
        def test_example(direct_deploy):
            token = direct_deploy("path/to/Token.py", initial_supply=1000)
    """

    def _deploy(
        contract_path: str,
        *args: Any,
        sdk_version: str | None = None,
        **kwargs: Any,
    ) -> Any:
        path = Path(contract_path)

        if not path.is_absolute():
            if path.exists():
                path = path.resolve()
            else:
                for base in [
                    Path.cwd(),
                    Path.cwd() / "contracts",
                    Path.cwd() / "intelligent-contracts",
                ]:
                    candidate = base / contract_path
                    if candidate.exists():
                        path = candidate.resolve()
                        break

        return deploy_contract(
            path, direct_vm, *args, sdk_version=sdk_version, **kwargs
        )

    return _deploy


@pytest.fixture
def direct_alice() -> Any:
    """Test address: Alice."""
    return create_address("alice")


@pytest.fixture
def direct_bob() -> Any:
    """Test address: Bob."""
    return create_address("bob")


@pytest.fixture
def direct_charlie() -> Any:
    """Test address: Charlie."""
    return create_address("charlie")


@pytest.fixture
def direct_owner() -> Any:
    """Test address: Owner (default sender)."""
    return create_address("default_sender")


@pytest.fixture
def direct_accounts() -> list:
    """List of 10 test addresses."""
    return create_test_addresses(10)


def pytest_configure(config):
    """Register markers for direct tests."""
    config.addinivalue_line(
        "markers",
        "direct: mark test as using direct contract execution (no simulator)",
    )
    config.addinivalue_line(
        "markers",
        "embeddings(mode): run genlayer_embeddings models for real or mock them "
        "with text hashes in this test; mode is 'real' or 'mock'",
    )


def pytest_collection_modifyitems(config, items):
    """Auto-mark tests using direct fixtures."""
    for item in items:
        if "direct_vm" in item.fixturenames or "direct_deploy" in item.fixturenames:
            item.add_marker(pytest.mark.direct)
