import pytest
from genlayer_py.types import GenLayerTransaction

from gltest.utils import extract_contract_address

ADDRESS = "0x" + "ab" * 20


@pytest.mark.parametrize(
    "receipt",
    [
        {"tx_data_decoded": {"contract_address": ADDRESS}},
        {"data": {"contract_address": ADDRESS}},
        {"tx_data_decoded": None, "data": {"contract_address": ADDRESS}},
        {
            "tx_data_decoded": {"contract_address": None},
            "data": {"contract_address": ADDRESS},
        },
    ],
)
def test_extract_contract_address(receipt: GenLayerTransaction):
    assert extract_contract_address(receipt) == ADDRESS


@pytest.mark.parametrize(
    "receipt",
    [{}, {"tx_data_decoded": None, "data": None}, {"data": {}}],
)
def test_extract_contract_address_missing(receipt: GenLayerTransaction):
    with pytest.raises(ValueError, match="missing contract address"):
        extract_contract_address(receipt)
