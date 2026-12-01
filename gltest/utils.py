from genlayer_py.types import GenLayerTransaction


def extract_contract_address(receipt: GenLayerTransaction) -> str:
    """Extract contract address from a deployment transaction receipt."""
    # genlayer-py sets tx_data_decoded to None when the input data does not decode
    for source in (receipt.get("tx_data_decoded"), receipt.get("data")):
        if source and source.get("contract_address"):
            return source["contract_address"]
    raise ValueError("Transaction receipt missing contract address")
