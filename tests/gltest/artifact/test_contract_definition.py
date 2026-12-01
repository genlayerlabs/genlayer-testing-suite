from pathlib import Path

import pytest

from gltest.artifacts.contract import (
    compute_contract_code,
    find_contract_definition_from_name,
    find_contract_definition_from_path,
)
from gltest_cli.config.general import get_general_config

CONTRACTS_DIR = Path("tests/examples/contracts")


def test_single_file():
    general_config = get_general_config()
    general_config.set_contracts_dir(Path("."))
    contract_definition = find_contract_definition_from_name("PredictionMarket")

    assert contract_definition.contract_name == "PredictionMarket"

    # Assert complete contract definition
    expected_main_file_path = CONTRACTS_DIR / "football_prediction_market.py"
    expected_runner_file_path = None
    contract_code = compute_contract_code(
        expected_main_file_path, expected_runner_file_path
    )
    assert contract_definition.contract_code == contract_code
    assert str(contract_definition.main_file_path) == str(
        CONTRACTS_DIR / "football_prediction_market.py"
    )
    assert contract_definition.runner_file_path is None


def test_multiple_files():
    general_config = get_general_config()
    general_config.set_contracts_dir(Path("."))
    contract_definition = find_contract_definition_from_name("MultiFileContract")

    assert contract_definition.contract_name == "MultiFileContract"

    # Assert complete contract definition
    expected_main_file_path = CONTRACTS_DIR / "multi_file_contract/__init__.py"
    expected_runner_file_path = CONTRACTS_DIR / "multi_file_contract/runner.json"
    assert contract_definition.main_file_path == expected_main_file_path
    assert contract_definition.runner_file_path == expected_runner_file_path
    contract_code = compute_contract_code(
        expected_main_file_path, expected_runner_file_path
    )
    assert contract_definition.contract_code == contract_code


def test_class_is_not_intelligent_contract():
    general_config = get_general_config()
    general_config.set_contracts_dir(Path("."))

    with pytest.raises(FileNotFoundError):
        _ = find_contract_definition_from_name("NotICContract")


def test_current_style_gl_contract_base():
    general_config = get_general_config()
    general_config.set_contracts_dir(Path("tests/gltest/artifact/contracts"))

    contract_definition = find_contract_definition_from_name("CurrentStyleContract")

    assert contract_definition.contract_name == "CurrentStyleContract"
    assert contract_definition.main_file_path == (
        Path("tests/gltest/artifact/contracts") / "current_style_contract.py"
    )


def test_current_style_gl_contract_base_from_path():
    general_config = get_general_config()
    general_config.set_contracts_dir(Path("tests/gltest/artifact/contracts"))

    contract_definition = find_contract_definition_from_path(
        "current_style_contract.py"
    )

    assert contract_definition.contract_name == "CurrentStyleContract"
