"""Transaction decoder for glsim.

Decodes raw signed Ethereum transactions and extracts GenLayer payloads
using the genlayer_py SDK decoders.
"""

from __future__ import annotations

import rlp
from eth_abi.abi import decode as abi_decode
from eth_account import Account as EthAccount
from eth_utils.crypto import keccak
from genlayer_py.abi import calldata
from genlayer_py.consensus.consensus_main.decoder import (
    decode_add_transaction_data,
    decode_tx_data,
)

# addTransaction(address,address,uint256,uint256,bytes) selector
ADD_TX_SELECTOR_V5 = keccak(
    text="addTransaction(address,address,uint256,uint256,bytes)"
)[:4].hex()

# addTransaction(address,address,uint256,uint256,bytes,uint256) selector
ADD_TX_SELECTOR_V6 = keccak(
    text="addTransaction(address,address,uint256,uint256,bytes,uint256)"
)[:4].hex()

# addTransaction(AddTransactionParams) selector
ADD_TX_SELECTOR_WITH_FEES = keccak(
    text=(
        "addTransaction((address,address,uint256,uint256,uint256,uint256,uint256,"
        "(uint256,uint256,uint256,uint256,uint256,uint256,uint256[],uint256,uint256,uint256),"
        "bytes,(uint8,bool,uint256,address,bytes32,uint256,bytes)[]))"
    )
)[:4].hex()

# Backward-compatible alias kept for older imports.
ADD_TX_SELECTOR = ADD_TX_SELECTOR_V5

ADD_TX_ARGUMENT_TYPES_V5 = ("address", "address", "uint256", "uint256", "bytes")
ADD_TX_ARGUMENT_TYPES_V6 = (
    "address",
    "address",
    "uint256",
    "uint256",
    "bytes",
    "uint256",
)
ADD_TX_ARGUMENT_TYPES_WITH_FEES = (
    (
        "(address,address,uint256,uint256,uint256,uint256,uint256,"
        "(uint256,uint256,uint256,uint256,uint256,uint256,uint256[],uint256,uint256,uint256),"
        "bytes,(uint8,bool,uint256,address,bytes32,uint256,bytes)[])"
    ),
)

# NewTransaction(bytes32,address,address) event topic
NEW_TRANSACTION_TOPIC = (
    "0x" + keccak(text="NewTransaction(bytes32,address,address)").hex()
)

# Consensus main contract address (matches localnet chain config)
CONSENSUS_CONTRACT_ADDR = "0xb7278A61aa25c888815aFC32Ad3cC52fF24fE575"

# Zero address = deploy target
ADDRESS_ZERO = "0x" + "00" * 20


def _format_add_transaction_result(abi_decoded: tuple) -> dict:
    encoded_tx_data_bytes = abi_decoded[4]
    encoded_tx_data = "0x" + encoded_tx_data_bytes.hex()
    decoded_tx_data = decode_tx_data(encoded_tx_data_bytes)
    return {
        "sender_address": abi_decoded[0],
        "recipient_address": abi_decoded[1],
        "num_of_initial_validators": abi_decoded[2],
        "max_rotations": abi_decoded[3],
        "tx_data": {
            "encoded": encoded_tx_data,
            "decoded": decoded_tx_data,
        },
        "valid_until": abi_decoded[5] if len(abi_decoded) > 5 else None,
    }


def _format_fee_aware_add_transaction_result(params: tuple) -> dict:
    encoded_tx_data_bytes = params[8]
    encoded_tx_data = "0x" + encoded_tx_data_bytes.hex()
    decoded_tx_data = decode_tx_data(encoded_tx_data_bytes)
    return {
        "sender_address": params[0],
        "recipient_address": params[1],
        "num_of_initial_validators": params[2],
        "max_rotations": params[3],
        "tx_data": {
            "encoded": encoded_tx_data,
            "decoded": decoded_tx_data,
        },
        "valid_until": params[4],
        "salt_nonce": params[5],
        "user_value": params[6],
        "fees_distribution": {
            "leaderTimeunitsAllocation": params[7][0],
            "validatorTimeunitsAllocation": params[7][1],
            "appealRounds": params[7][2],
            "executionBudgetPerRound": params[7][3],
            "executionConsumed": params[7][4],
            "totalMessageFees": params[7][5],
            "rotations": list(params[7][6]),
            "maxPriceGenPerTimeUnit": params[7][7],
            "storageFeeMaxGasPrice": params[7][8],
            "receiptFeeMaxGasPrice": params[7][9],
        },
        "message_allocations": [
            {
                "messageType": allocation[0],
                "onAcceptance": allocation[1],
                "parentIndex": allocation[2],
                "recipient": allocation[3],
                "callKey": allocation[4],
                "budget": allocation[5],
                "feeParams": allocation[6],
            }
            for allocation in params[9]
        ],
    }


def _decode_add_transaction_data_compat(input_data: bytes) -> dict:
    selector = input_data[:4].hex()

    if selector == ADD_TX_SELECTOR_WITH_FEES:
        decoded = abi_decode(ADD_TX_ARGUMENT_TYPES_WITH_FEES, input_data[4:])
        return _format_fee_aware_add_transaction_result(decoded[0])

    if selector == ADD_TX_SELECTOR_V5:
        decoded = abi_decode(ADD_TX_ARGUMENT_TYPES_V5, input_data[4:])
        return _format_add_transaction_result(decoded)

    if selector == ADD_TX_SELECTOR_V6:
        decoded = abi_decode(ADD_TX_ARGUMENT_TYPES_V6, input_data[4:])
        return _format_add_transaction_result(decoded)

    # Fall back to upstream SDK decoder for unexpected selectors/future ABI variants.
    return decode_add_transaction_data("0x" + input_data.hex())


def decode_raw_transaction(raw_hex: str) -> dict:
    """Decode a raw signed Ethereum transaction.

    Returns dict with: from, to, data (bytes), nonce, value, gas, hash.
    """
    if raw_hex.startswith("0x"):
        raw_bytes = bytes.fromhex(raw_hex[2:])
    else:
        raw_bytes = bytes.fromhex(raw_hex)

    sender = EthAccount.recover_transaction(raw_hex)

    # Decode RLP fields (legacy tx: nonce, gasPrice, gas, to, value, data, v, r, s)
    decoded = rlp.decode(raw_bytes)
    nonce = int.from_bytes(decoded[0], "big") if decoded[0] else 0
    to_addr = "0x" + decoded[3].hex() if decoded[3] else None
    value = int.from_bytes(decoded[4], "big") if decoded[4] else 0
    data = decoded[5]

    tx_hash = "0x" + keccak(raw_bytes).hex()

    return {
        "from": sender,
        "to": to_addr,
        "data": data,
        "nonce": nonce,
        "value": value,
        "hash": tx_hash,
    }


def decode_genlayer_payload(input_data: bytes) -> dict:
    """Decode addTransaction ABI call data into GenLayer tx fields.

    The input_data is the 'data' field from the raw Ethereum transaction,
    which is ABI-encoded as addTransaction() in either 5-arg or 6-arg form.

    Uses genlayer_py decoders to further decode the inner RLP payload.

    Returns dict with:
        sender, recipient, n_validators, max_rotations,
        tx_type ("deploy"|"call"), decoded_tx_data,
        and for deploy: code (bytes), constructor_args
        and for call: call_data (decoded calldata dict)
    """
    result = _decode_add_transaction_data_compat(input_data)

    decoded_tx = result["tx_data"]["decoded"]
    tx_type = decoded_tx.get("type", "call") if decoded_tx else "call"

    return {
        "sender": result["sender_address"],
        "recipient": result["recipient_address"],
        "n_validators": result["num_of_initial_validators"],
        "max_rotations": result["max_rotations"],
        "valid_until": result.get("valid_until"),
        "salt_nonce": result.get("salt_nonce"),
        "user_value": result.get("user_value"),
        "fees_distribution": result.get("fees_distribution"),
        "message_allocations": result.get("message_allocations", []),
        "tx_type": tx_type,
        "decoded_tx_data": decoded_tx,
        "raw_tx_data": bytes.fromhex(result["tx_data"]["encoded"][2:]),
    }


def decode_gen_call_data(hex_data: str) -> tuple:
    """Decode gen_call RLP data → (calldata_bytes, leader_only).

    The SDK sends: hex(rlp([calldata_bytes, leader_only_flag]))
    """
    if hex_data.startswith("0x"):
        raw = bytes.fromhex(hex_data[2:])
    else:
        raw = bytes.fromhex(hex_data)

    decoded = rlp.decode(raw)
    calldata_bytes = decoded[0]
    leader_only = decoded[1] == b"\x01" if len(decoded) > 1 else False
    return calldata_bytes, leader_only


def decode_calldata_bytes(raw: bytes) -> dict:
    """Decode ULEB128 calldata bytes into a dict.

    Uses genlayer_py.abi.calldata.decode().
    """
    decoded = calldata.decode(raw)
    if decoded is None:
        return {"method": None, "args": [], "kwargs": {}}

    # A call's dict names its method, see calldata_method; a constructor's has none
    if isinstance(decoded, dict):
        return decoded
    return {"method": None, "args": [decoded], "kwargs": {}}


def calldata_method(cd: dict) -> str | None:
    """Method name of call calldata: the SDK keys it by "", older callers by "method"."""
    return cd.get("", cd.get("method"))


def encode_calldata_result(value) -> bytes:
    """Encode a Python value as calldata bytes."""
    return calldata.encode(value)


def encode_result_bytes(value) -> bytes:
    """Encode success result with status prefix: 0x00 + calldata.encode(value).

    This matches GenVM's result format expected by result_to_user_friendly_json().
    """
    return bytes([0]) + calldata.encode(value)


def encode_error_bytes(error_msg: str) -> bytes:
    """Encode error result with status prefix: 0x01 + error_msg as UTF-8.

    This matches GenVM's rollback/error format.
    """
    return bytes([1]) + error_msg.encode("utf-8")


def pad_address(addr: str) -> str:
    """Pad an address to 32 bytes (64 hex chars) for event topics."""
    if addr.startswith("0x"):
        addr = addr[2:]
    return addr.lower().zfill(64)
