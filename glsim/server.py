"""FastAPI JSON-RPC 2.0 server for glsim."""

from __future__ import annotations

import base64
import re
import traceback
from collections.abc import Collection
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .browser_guard import TRUSTED_ORIGIN_REGEX, rejection_reason
from .consensus import run_consensus
from .engine import SimEngine
from .state import DEFAULT_CHAIN_ID, StateStore, Transaction, TxStatus
from .tx_decoder import (
    ADDRESS_ZERO,
    CONSENSUS_CONTRACT_ADDR,
    NEW_TRANSACTION_TOPIC,
    calldata_method,
    decode_calldata_bytes,
    decode_gen_call_data,
    decode_genlayer_payload,
    decode_raw_transaction,
    encode_calldata_result,
    encode_error_bytes,
    encode_result_bytes,
    pad_address,
)

# ---------------------------------------------------------------------------
# JSON-RPC helpers
# ---------------------------------------------------------------------------


def _ok(result: Any, req_id: Any) -> dict:
    return {"jsonrpc": "2.0", "result": result, "id": req_id}


def _error(code: int, message: str, req_id: Any = None) -> dict:
    return {"jsonrpc": "2.0", "error": {"code": code, "message": message}, "id": req_id}


# Standard JSON-RPC error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
CONTRACT_ERROR = -32000  # application-level


# ---------------------------------------------------------------------------
# RPC method implementations
# ---------------------------------------------------------------------------


def _rpc_ping(state: StateStore, engine: SimEngine, params: dict) -> Any:
    return "pong"


def _rpc_sim_deploy(state: StateStore, engine: SimEngine, params: dict) -> Any:
    code_path = params.get("code_path") or params.get(0)
    if not code_path:
        raise ValueError("code_path is required")

    args = params.get("args", [])
    kwargs = params.get("kwargs", {})
    sender = params.get("sender")

    deployer = sender or "0x0000000000000000000000000000000000000001"
    _apply_time_context(engine, state)
    tx_hash = state.generate_tx_hash(f"deploy:{code_path}")
    tx = Transaction(
        hash=tx_hash,
        from_address=deployer,
        to_address=None,
        type="deploy",
        args=args,
        kwargs=kwargs,
        block_number=state.block_number + 1,
    )
    state.add_transaction(tx)

    try:
        contract_addr, _instance = engine.deploy(code_path, args, kwargs, sender)
        tx.status = TxStatus.FINALIZED
        tx.to_address = contract_addr
        tx.result = contract_addr
        state.next_block()
        return {"contract_address": contract_addr, "tx_hash": tx_hash}
    except Exception as exc:
        tx.status = TxStatus.FAILED
        tx.error = str(exc)
        state.next_block()
        raise


def _rpc_sim_call(state: StateStore, engine: SimEngine, params: dict) -> Any:
    to = params.get("to")
    method = params.get("method")
    if not to or not method:
        raise ValueError("'to' and 'method' are required")

    args = params.get("args", [])
    kwargs = params.get("kwargs", {})
    sender = params.get("sender")

    caller = sender or "0x0000000000000000000000000000000000000001"
    _apply_time_context(engine, state)
    tx_hash = state.generate_tx_hash(f"call:{to}:{method}")
    tx = Transaction(
        hash=tx_hash,
        from_address=caller,
        to_address=to,
        type="call",
        method=method,
        args=args,
        kwargs=kwargs,
        block_number=state.block_number + 1,
    )
    state.add_transaction(tx)

    # Snapshot contract storage so we can rollback on failure
    storage_snapshot = {
        addr: {k: (s, bytearray(buf)) for k, (s, buf) in mgr._parts.items()}
        for addr, mgr in engine._storages.items()
    }

    try:
        result = engine.call_method(to, method, args, kwargs, sender)
        tx.status = TxStatus.FINALIZED
        tx.result = result
        state.next_block()
        return {"result": result, "tx_hash": tx_hash}
    except Exception as exc:
        # Rollback contract storage — transaction should not mutate state
        for addr, parts in storage_snapshot.items():
            mgr = engine._storages.get(addr)
            if mgr is not None:
                mgr._parts = parts
        tx.status = TxStatus.FAILED
        tx.error = str(exc)
        state.next_block()
        raise


def _rpc_sim_read(state: StateStore, engine: SimEngine, params: dict) -> Any:
    to = params.get("to")
    method = params.get("method")
    if not to or not method:
        raise ValueError("'to' and 'method' are required")

    args = params.get("args", [])
    kwargs = params.get("kwargs", {})
    _apply_time_context(engine, state)
    result = engine.call_method(to, method, args, kwargs)
    return {"result": result}


def _rpc_sim_fund_account(state: StateStore, engine: SimEngine, params: dict) -> Any:
    # SDK sends positional: [address, amount]
    address = params.get("account_address") or _positional(params, 0)
    amount = params.get("amount")
    if amount is None:
        amount = _positional(params, 1)
    if not address or amount is None:
        raise ValueError("'account_address' and 'amount' are required")
    state.fund_account(address, int(amount))
    return {"balance": state.get_balance(address)}


def _rpc_sim_get_balance(state: StateStore, engine: SimEngine, params: dict) -> Any:
    address = params.get("account_address")
    if not address:
        raise ValueError("'account_address' is required")
    return state.get_balance(address)


def _rpc_sim_get_tx_by_hash(state: StateStore, engine: SimEngine, params: dict) -> Any:
    tx_hash = params.get("transaction_hash")
    if not tx_hash:
        raise ValueError("'transaction_hash' is required")
    tx = state.get_transaction(tx_hash)
    if tx is None:
        return None
    return _tx_to_dict(tx)


def _rpc_sim_get_tx_receipt(state: StateStore, engine: SimEngine, params: dict) -> Any:
    tx_hash = params.get("transaction_hash")
    if not tx_hash:
        raise ValueError("'transaction_hash' is required")
    tx = state.get_transaction(tx_hash)
    if tx is None:
        return None
    status_hex = "0x1" if tx.status == TxStatus.FINALIZED else "0x0"
    receipt = {
        "transactionHash": tx.hash,
        "blockNumber": hex(tx.block_number),
        "status": status_hex,
        "from": tx.from_address,
        "to": tx.to_address,
        "contractAddress": tx.to_address if tx.type == "deploy" else None,
        "logs": [],
        "gasUsed": "0x5208",
        "cumulativeGasUsed": "0x5208",
    }
    if tx.consensus_data:
        receipt["consensus_data"] = tx.consensus_data
    if tx.error:
        receipt["error"] = tx.error
    return receipt


def _rpc_sim_get_contract_schema(
    state: StateStore, engine: SimEngine, params: dict
) -> Any:
    address = params.get("contract_address")
    if not address:
        raise ValueError("'contract_address' is required")
    schema = engine.get_schema(address)
    if schema is None:
        raise ValueError(f"No contract at {address}")
    return schema


def _rpc_gen_get_transaction_status(
    state: StateStore, engine: SimEngine, params: dict
) -> Any:
    tx_identifier = (
        params.get("txId") or params.get("transaction_hash") or _positional(params, 0)
    )
    if isinstance(tx_identifier, dict):
        tx_identifier = tx_identifier.get("txId") or tx_identifier.get(
            "transaction_hash"
        )
    if not tx_identifier:
        raise ValueError("transaction hash is required")

    tx = None
    try:
        gl_id = (
            int(tx_identifier, 16)
            if isinstance(tx_identifier, str)
            else int(tx_identifier)
        )
        tx = state.get_tx_by_gl_id(gl_id)
    except (ValueError, TypeError):
        pass

    if tx is None and isinstance(tx_identifier, str):
        tx = state.get_tx_by_eth_hash(tx_identifier)
    if tx is None:
        tx = state.get_transaction(tx_identifier)
    if tx is None and isinstance(tx_identifier, str):
        tx = state.get_transaction(tx_identifier.lower())
    if tx is None:
        raise ValueError(f"Transaction {tx_identifier} not found")

    return tx.status.value


def _rpc_eth_chain_id(state: StateStore, engine: SimEngine, params: dict) -> Any:
    return hex(state.chain_id)


def _rpc_net_version(state: StateStore, engine: SimEngine, params: dict) -> Any:
    return str(state.chain_id)


def _rpc_eth_block_number(state: StateStore, engine: SimEngine, params: dict) -> Any:
    return hex(state.block_number)


def _resolve_block_number(state: StateStore, block_identifier: Any) -> int:
    """Resolve block identifier into a concrete block number."""
    if block_identifier is None:
        return state.block_number

    if isinstance(block_identifier, str):
        tag = block_identifier.lower()
        if tag in ("latest", "pending", "safe", "finalized"):
            return state.block_number
        if tag == "earliest":
            return 0
        if tag.startswith("0x"):
            return int(tag, 16)
        return int(tag, 10)

    if isinstance(block_identifier, int):
        return block_identifier

    raise ValueError("invalid block identifier")


def _rpc_eth_get_block_by_number(
    state: StateStore, engine: SimEngine, params: dict
) -> Any:
    """Return a minimal Ethereum-compatible block object."""
    block_identifier = params.get("block_number") or _positional(params, 0)
    include_transactions = params.get("include_transactions")
    if include_transactions is None:
        include_transactions = bool(_positional(params, 1))

    block_number = _resolve_block_number(state, block_identifier)
    if block_number < 0 or block_number > state.block_number:
        return None

    block_hash = f"0x{block_number:064x}"
    parent_hash = f"0x{max(block_number - 1, 0):064x}"
    effective_now = datetime.now(UTC) + timedelta(seconds=state._time_offset_seconds)
    timestamp_hex = hex(int(effective_now.timestamp()))

    block_txs = sorted(
        (tx for tx in state.transactions.values() if tx.block_number == block_number),
        key=lambda tx: tx.created_at,
    )

    if include_transactions:
        transactions = [
            {
                "hash": tx.eth_tx_hash or tx.hash,
                "nonce": "0x0",
                "blockHash": block_hash,
                "blockNumber": hex(block_number),
                "transactionIndex": hex(index),
                "from": tx.raw_sender or tx.from_address,
                "to": CONSENSUS_CONTRACT_ADDR,
                "value": "0x0",
                "gas": "0x5208",
                "gasPrice": "0x0",
                "input": "0x",
            }
            for index, tx in enumerate(block_txs)
        ]
    else:
        transactions = [tx.eth_tx_hash or tx.hash for tx in block_txs]

    return {
        "number": hex(block_number),
        "hash": block_hash,
        "parentHash": parent_hash,
        "nonce": "0x0000000000000000",
        "sha3Uncles": "0x" + "00" * 32,
        "logsBloom": "0x" + "00" * 256,
        "transactionsRoot": "0x" + "00" * 32,
        "stateRoot": "0x" + "00" * 32,
        "receiptsRoot": "0x" + "00" * 32,
        "miner": "0x" + "00" * 20,
        "difficulty": "0x0",
        "totalDifficulty": "0x0",
        "extraData": "0x",
        "size": "0x0",
        "gasLimit": "0x1c9c380",
        "gasUsed": "0x0",
        "timestamp": timestamp_hex,
        "transactions": transactions,
        "uncles": [],
        # Explicitly mark as non-EIP1559 for legacy-fee flows.
        "baseFeePerGas": None,
    }


def _rpc_eth_get_balance(state: StateStore, engine: SimEngine, params: dict) -> Any:
    address = params.get("account_address") or _positional(params, 0)
    if not address:
        raise ValueError("address is required")
    bal = state.get_balance(address)
    return hex(bal)


def _rpc_eth_get_tx_count(state: StateStore, engine: SimEngine, params: dict) -> Any:
    address = params.get("address") or _positional(params, 0)
    if not address:
        raise ValueError("address is required")
    return hex(state.get_nonce(address))


def _rpc_eth_gas_price(state: StateStore, engine: SimEngine, params: dict) -> Any:
    return "0x0"


def _rpc_eth_estimate_gas(state: StateStore, engine: SimEngine, params: dict) -> Any:
    return "0x5208"


def _rpc_sim_get_fee_config(state: StateStore, engine: SimEngine, params: dict) -> Any:
    """Return a Studio-compatible fee config for SDK fee helpers.

    GLSim stays gasless by default, but exposing the same RPC shape lets SDKs
    build and test fee-aware calldata without a real FeeManager deployment.
    """
    return {
        "enabled": False,
        "policy": {
            "genPerTimeUnit": "0",
            "storageUnitPrice": "0",
            "receiptGasPrice": "0",
            "messageFeeParamsBudgetFloor": "0",
            "intrinsicGas": "21000",
            "bootloaderOverhead": "60000",
            "fixedProposeReceiptGas": "210000",
            "gasPerChangedSlot": "1000",
            "calldataGasPerByte": "16",
        },
    }


def _hex_bytes(value: Any) -> Any:
    if isinstance(value, bytes):
        return "0x" + value.hex()
    return value


def _normalise_message_allocation(allocation: dict[str, Any]) -> dict[str, Any]:
    return {key: _hex_bytes(value) for key, value in allocation.items()}


def _int_field(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, str):
        return int(value, 16) if value.startswith("0x") else int(value)
    return int(value)


def _fee_accounting_from_parts(
    *,
    fee_value: Any,
    fees_distribution: dict[str, Any] | None,
    message_allocations: list[dict[str, Any]] | None,
) -> dict[str, Any] | None:
    if not fee_value and not fees_distribution:
        return None

    distribution = fees_distribution or {}
    total_message_fees = _int_field(distribution.get("totalMessageFees"))
    paid_fee_value = _int_field(fee_value)
    primary_budget = max(0, paid_fee_value - total_message_fees)
    message_refund = total_message_fees
    primary_refund = primary_budget

    return {
        "status": "active",
        "source": "glsim",
        "paid_fee_value": paid_fee_value,
        "primary_fee_budget": primary_budget,
        "primary_fee_required": 0,
        "primary_fee_consumed": 0,
        "primary_fee_refunded": primary_refund,
        "execution_fee_consumed": 0,
        "message_fee_budget": total_message_fees,
        "message_fee_consumed": 0,
        "message_fee_refunded": message_refund,
        "total_refunded": primary_refund + message_refund,
        "fees_distribution": distribution,
        "message_allocations": [
            _normalise_message_allocation(allocation)
            for allocation in (message_allocations or [])
        ],
    }


def _fee_accounting_for_tx(tx: Transaction) -> dict[str, Any] | None:
    """Return Studio-like transaction-side fee accounting for fee-aware GLSim txs.

    GLSim does not model validator reward distribution. This mirrors the
    user-facing deposit/budget/refund shape so SDK and app tests can assert
    fee-aware calldata handling without depending on the real node.
    """
    return _fee_accounting_from_parts(
        fee_value=tx.fee_value,
        fees_distribution=tx.fees_distribution,
        message_allocations=tx.message_allocations,
    )


# ---------------------------------------------------------------------------
# SDK-compatible RPC methods
# ---------------------------------------------------------------------------


def _rpc_eth_send_raw_transaction(
    state: StateStore, engine: SimEngine, params: dict
) -> Any:
    raw_hex = _positional(params, 0)
    if not raw_hex:
        raise ValueError("raw transaction hex is required")

    # Extract optional sim_config (validators with mock_web_response)
    sim_config = _positional(params, 1)

    # Decode the raw Ethereum transaction
    eth_tx = decode_raw_transaction(raw_hex)
    eth_tx_hash = eth_tx["hash"]

    # Decode GenLayer payload from the tx input data
    gl_payload = decode_genlayer_payload(eth_tx["data"])
    decoded = gl_payload["decoded_tx_data"]
    tx_type = gl_payload["tx_type"]
    sender = gl_payload["sender"]
    recipient = gl_payload["recipient"]
    # Allocate GenLayer tx ID
    gl_tx_id = state.allocate_gl_tx_id()
    internal_hash = state.generate_tx_hash(f"gl:{gl_tx_id}")
    user_value = (
        gl_payload["user_value"]
        if gl_payload.get("user_value") is not None
        else eth_tx["value"]
    )

    tx = Transaction(
        hash=internal_hash,
        from_address=sender,
        to_address=recipient if recipient != ADDRESS_ZERO else None,
        type=tx_type,
        block_number=state.block_number + 1,
        gl_tx_id=gl_tx_id,
        eth_tx_hash=eth_tx_hash,
        raw_sender=eth_tx["from"],
        num_validators=gl_payload["n_validators"],
        value=user_value,
        fee_value=max(0, eth_tx["value"] - user_value),
        valid_until=gl_payload.get("valid_until"),
        salt_nonce=gl_payload.get("salt_nonce"),
        fees_distribution=gl_payload.get("fees_distribution"),
        message_allocations=gl_payload.get("message_allocations", []),
        message_allocations_count=len(gl_payload.get("message_allocations", [])),
    )
    state.add_transaction(tx)
    state.register_tx_mappings(tx)

    # Install web mocks and apply time context before executing
    _install_sim_config_mocks(engine, sim_config)
    _apply_time_context(engine, state, sim_config)
    captured_triggered_ops: list[dict] = []

    if tx_type == "deploy":
        code_hex = decoded.get("code", "")
        code_bytes = (
            bytes.fromhex(code_hex[2:])
            if code_hex.startswith("0x")
            else code_hex.encode()
        )
        constructor_args = decoded.get("constructor_args")
        calldata_bytes = b""
        if constructor_args:
            calldata_bytes = encode_calldata_result(constructor_args)
        tx.calldata_bytes = calldata_bytes

        def execute_deploy() -> tuple[Any, bytes]:
            nonlocal captured_triggered_ops
            engine.reset_triggered_ops()
            addr, _ = engine.deploy_from_code(code_bytes, calldata_bytes, sender)
            captured_triggered_ops = engine.get_triggered_ops()
            return addr, b""

        consensus = run_consensus(
            engine, execute_deploy, engine.num_validators, engine.max_rotations
        )
        tx.status = consensus.status
        if consensus.error:
            tx.error = consensus.error
            tx.result_bytes = encode_error_bytes(consensus.error)
        else:
            tx.to_address = consensus.result
            tx.result = consensus.result
    else:
        # Call
        call_data = decoded.get("call_data")
        if call_data is None:
            _clear_sim_config_mocks(engine)
            state.next_block()
            raise ValueError("No calldata in transaction")
        calldata_bytes = encode_calldata_result(call_data)
        tx.calldata_bytes = calldata_bytes

        def execute_call() -> tuple[Any, bytes]:
            nonlocal captured_triggered_ops
            engine.reset_triggered_ops()
            result, _ = engine.call_from_calldata(recipient, calldata_bytes, sender)
            captured_triggered_ops = engine.get_triggered_ops()
            return result, encode_result_bytes(result)

        consensus = run_consensus(
            engine, execute_call, engine.num_validators, engine.max_rotations
        )
        tx.status = consensus.status
        if consensus.error:
            tx.error = consensus.error
            tx.result_bytes = encode_error_bytes(consensus.error)
        else:
            tx.result = consensus.result
            tx.result_bytes = consensus.result_bytes

    if tx.status == TxStatus.FINALIZED and captured_triggered_ops:
        _materialize_triggered_transactions(
            state=state,
            parent_tx=tx,
            triggered_ops=captured_triggered_ops,
        )

    tx.consensus_votes = _build_consensus_votes(consensus.votes, tx.num_validators)
    tx.consensus_rotation = consensus.rotation

    _clear_sim_config_mocks(engine)
    state.next_block()
    return eth_tx_hash


def _rpc_eth_get_transaction_receipt(
    state: StateStore, engine: SimEngine, params: dict
) -> Any:
    """Ethereum-format receipt with NewTransaction event log.

    web3.py calls this internally from wait_for_transaction_receipt().
    The SDK extracts the gl_tx_id from the NewTransaction event topics.
    """
    tx_hash = _positional(params, 0) or params.get("transaction_hash")
    if not tx_hash:
        raise ValueError("transaction hash is required")

    # Look up by eth_tx_hash first, then by internal hash
    tx = state.get_tx_by_eth_hash(tx_hash)
    if tx is None:
        tx = state.get_transaction(tx_hash)
    if tx is None:
        return None

    status_hex = "0x1" if tx.status == TxStatus.FINALIZED else "0x0"
    block_hex = hex(tx.block_number)
    block_hash = "0x" + "00" * 32

    # Build NewTransaction event log
    gl_tx_id_topic = "0x" + tx.gl_tx_id.to_bytes(32, "big").hex()
    recipient_topic = "0x" + pad_address(tx.to_address or ADDRESS_ZERO)
    sender_topic = "0x" + pad_address(tx.raw_sender or tx.from_address)

    logs = (
        [
            {
                "address": CONSENSUS_CONTRACT_ADDR,
                "blockNumber": block_hex,
                "blockHash": block_hash,
                "transactionHash": tx.eth_tx_hash or tx_hash,
                "transactionIndex": "0x0",
                "logIndex": "0x0",
                "removed": False,
                "topics": [
                    NEW_TRANSACTION_TOPIC,
                    gl_tx_id_topic,
                    recipient_topic,
                    sender_topic,
                ],
                "data": "0x",
            }
        ]
        if tx.gl_tx_id
        else []
    )

    return {
        "transactionHash": tx.eth_tx_hash or tx_hash,
        "transactionIndex": "0x0",
        "blockNumber": block_hex,
        "blockHash": block_hash,
        "cumulativeGasUsed": "0x5208",
        "gasUsed": "0x5208",
        "status": status_hex,
        "from": tx.raw_sender or tx.from_address,
        "to": CONSENSUS_CONTRACT_ADDR,
        "contractAddress": None,
        "logs": logs,
        "logsBloom": "0x" + "00" * 256,
    }


def _rpc_eth_get_transaction_by_hash(
    state: StateStore, engine: SimEngine, params: dict
) -> Any:
    """GenLayer Studio localnet format for transaction data.

    SDK's get_transaction() calls this with gl_tx_id hex.
    Returns status as string name (e.g. "FINALIZED"), consensus_data with
    leader_receipt, data.calldata as base64.
    """
    tx_hash = _positional(params, 0) or params.get("transaction_hash")
    if not tx_hash:
        raise ValueError("transaction hash is required")

    # Try to parse as gl_tx_id (hex number)
    tx = None
    try:
        gl_id = int(tx_hash, 16) if isinstance(tx_hash, str) else tx_hash
        tx = state.get_tx_by_gl_id(gl_id)
    except (ValueError, TypeError):
        pass

    # Fall back to eth_tx_hash or internal hash
    if tx is None:
        tx = state.get_tx_by_eth_hash(tx_hash)
    if tx is None:
        tx = state.get_transaction(tx_hash)
    if tx is None:
        return None

    # Encode calldata as base64 for the response
    calldata_b64 = (
        base64.b64encode(tx.calldata_bytes).decode() if tx.calldata_bytes else ""
    )
    result_b64 = base64.b64encode(tx.result_bytes).decode() if tx.result_bytes else ""

    # Build consensus_data
    node_config = {
        "address": "0x" + "00" * 20,
        "provider": "glsim",
        "model": "direct",
        "config": {},
        "plugin": "glsim",
        "plugin_config": {},
        "stake": 1,
    }

    execution_result = "ERROR" if tx.error else "SUCCESS"
    leader_receipt = {
        "execution_result": execution_result,
        "mode": "leader",
        "calldata": calldata_b64,
        "result": result_b64,
        "eq_outputs": {},
        "genvm_result": {"stdout": "", "stderr": tx.error or ""},
        "contract_state": {},
        "pending_transactions": tx.triggered_transactions,
        "gas_used": 0,
        "vote": None,
        "node_config": node_config,
    }

    validators = []
    votes = {}
    if tx.consensus_votes:
        # Real consensus data from consensus simulation
        for v_addr, vote in tx.consensus_votes.items():
            validators.append(
                {
                    **leader_receipt,
                    "mode": "validator",
                    "vote": vote,
                    "node_config": {**node_config, "address": v_addr},
                }
            )
        votes = dict(tx.consensus_votes)
    else:
        # Synthetic fallback for sim_deploy/sim_call paths
        for i in range(tx.num_validators):
            v_addr = f"0x{i:040x}"
            validators.append(
                {
                    **leader_receipt,
                    "mode": "validator",
                    "vote": "agree" if tx.status == TxStatus.FINALIZED else None,
                    "node_config": {**node_config, "address": v_addr},
                }
            )
            if tx.status == TxStatus.FINALIZED:
                votes[v_addr] = "agree"

    consensus_data = {
        "leader_receipt": [leader_receipt],
        "validators": validators,
        "votes": votes,
    }

    status_name = tx.status.value  # "FINALIZED", "PENDING", "FAILED"
    tx_type = 0 if tx.type == "deploy" else 2

    effective_now = datetime.now(UTC) + timedelta(seconds=state._time_offset_seconds)
    now = effective_now.isoformat()
    fee_accounting = _fee_accounting_for_tx(tx)

    return {
        "hash": tx_hash,
        "status": status_name,
        "from_address": tx.from_address,
        "to_address": tx.to_address or ADDRESS_ZERO,
        "type": tx_type,
        "nonce": 0,
        "value": tx.value,
        "fee_value": tx.fee_value,
        "valid_until": tx.valid_until,
        "salt_nonce": tx.salt_nonce,
        "fees_distribution": tx.fees_distribution,
        **(
            {
                "message_allocations": [
                    _normalise_message_allocation(allocation)
                    for allocation in tx.message_allocations
                ]
            }
            if tx.message_allocations
            else {}
        ),
        "message_allocations_count": tx.message_allocations_count,
        **({"fee_accounting": fee_accounting} if fee_accounting else {}),
        "gaslimit": 0,
        "r": 0,
        "s": 0,
        "v": 0,
        "created_at": now,
        "data": {
            "calldata": calldata_b64,
            **({"contract_address": tx.to_address} if tx.type == "deploy" else {}),
        },
        "triggered_transactions": tx.triggered_transactions,
        "consensus_data": consensus_data,
    }


def _rpc_gen_call(state: StateStore, engine: SimEngine, params: dict) -> Any:
    """Read-only contract call (SDK's read_contract).

    SDK sends: params=[{"type": "read", "to": addr, "from": sender, "data": hex_rlp}]
    Returns: hex-encoded calldata result WITHOUT 0x prefix.
    """
    req = _positional(params, 0)
    if not req or not isinstance(req, dict):
        raise ValueError("params must be [{type, to, from, data}]")

    to = req.get("to")
    data_hex = req.get("data")
    sender = req.get("from")
    sim_config = req.get("sim_config")

    if not to or not data_hex:
        raise ValueError("'to' and 'data' are required")

    # Decode RLP: [calldata_bytes, leader_only_flag]
    calldata_bytes, _leader_only = decode_gen_call_data(data_hex)

    cd = decode_calldata_bytes(calldata_bytes)
    method = calldata_method(cd)
    args = cd.get("args", [])
    kwargs = cd.get("kwargs", {})

    if not method:
        raise ValueError("No method in calldata")

    _install_sim_config_mocks(engine, sim_config)
    _apply_time_context(engine, state, sim_config)
    schema = engine.get_sdk_schema(to) or {}
    read_only = schema.get("methods", {}).get(method, {}).get("readonly", False)
    snapshot_id = None if read_only else engine.create_snapshot()
    try:
        result = engine.call_method(to, method, args, kwargs, sender)
    finally:
        _clear_sim_config_mocks(engine)
        if snapshot_id is not None:
            engine.restore_snapshot(snapshot_id)
            engine._snapshots.pop(snapshot_id, None)

    # Encode result as calldata and return hex WITHOUT 0x prefix
    result_bytes = encode_calldata_result(result)
    return result_bytes.hex()


def _rpc_gen_get_contract_schema(
    state: StateStore, engine: SimEngine, params: dict
) -> Any:
    """Get contract schema in SDK ContractSchema format."""
    address = _positional(params, 0) or params.get("contract_address")
    if not address:
        raise ValueError("contract address is required")

    schema = engine.get_sdk_schema(address)
    if schema is None:
        raise ValueError(f"No contract at {address}")
    return schema


def _rpc_gen_get_contract_schema_for_code(
    state: StateStore, engine: SimEngine, params: dict
) -> Any:
    """Get contract schema from hex-encoded source code."""
    code_hex = _positional(params, 0)
    if not code_hex:
        raise ValueError("hex-encoded contract code is required")

    if code_hex.startswith("0x"):
        code_bytes = bytes.fromhex(code_hex[2:])
    else:
        code_bytes = bytes.fromhex(code_hex)

    return engine.get_sdk_schema_for_code(code_bytes)


def _rpc_sim_call_sdk(state: StateStore, engine: SimEngine, params: dict) -> Any:
    """SDK-format sim_call (simulate_write_contract).

    SDK sends: params=[{"type": "write", "to": addr, "from": sender, "data": hex_rlp}]
    """
    req = _positional(params, 0)
    if isinstance(req, dict) and "to" in req and "data" in req:
        to = req.get("to")
        data_hex = req.get("data")
        sender = req.get("from")
        sim_config = req.get("sim_config")
        if not isinstance(to, str) or not isinstance(data_hex, str):
            raise ValueError("'to' and 'data' must be hex strings")

        calldata_bytes, _leader_only = decode_gen_call_data(data_hex)
        cd = decode_calldata_bytes(calldata_bytes)
        method = calldata_method(cd)
        args = cd.get("args", [])
        kwargs = cd.get("kwargs", {})

        if not method:
            raise ValueError("No method in calldata")

        _install_sim_config_mocks(engine, sim_config)
        _apply_time_context(engine, state, sim_config)
        snapshot_id = engine.create_snapshot()
        previous_value = engine.vm._value
        try:
            engine.vm._value = _int_field(req.get("value", 0))
            engine.vm._refresh_gl_message()
            result = engine.call_method(to, method, args, kwargs, sender)
        finally:
            _clear_sim_config_mocks(engine)
            engine.restore_snapshot(snapshot_id)
            engine._snapshots.pop(snapshot_id, None)
            engine.vm._value = previous_value
            engine.vm._refresh_gl_message()
        result_bytes = encode_calldata_result(result)

        # Return a simplified transaction receipt
        calldata_b64 = base64.b64encode(calldata_bytes).decode()
        result_b64 = base64.b64encode(result_bytes).decode()
        fees = req.get("fees")
        if not isinstance(fees, dict):
            fees = {}
        fee_accounting = _fee_accounting_from_parts(
            fee_value=fees.get("feeValue", fees.get("fee_value", req.get("value", 0))),
            fees_distribution=fees.get("distribution"),
            message_allocations=fees.get("messageAllocations")
            or fees.get("message_allocations"),
        )
        receipt = {
            "status": "FINALIZED",
            "result": result,
            "consensus_data": {
                "leader_receipt": [
                    {
                        "execution_result": "SUCCESS",
                        "calldata": calldata_b64,
                        "result": result_b64,
                    }
                ],
            },
        }
        if fee_accounting:
            receipt["fee_accounting"] = fee_accounting
            receipt["genvm_result"] = {"fee_accounting": fee_accounting}
        return receipt

    # Fall through to existing sim_call format
    return _rpc_sim_call(state, engine, params)


def _rpc_sim_estimate_transaction_fees(
    state: StateStore, engine: SimEngine, params: dict
) -> Any:
    """Studio-compatible fee-estimate RPC for SDK one-call helpers.

    GLSim remains gasless; this method validates the simulated write path and
    returns a preset that preserves the provided fee distribution/allocations.
    """
    req = _positional(params, 0)
    if not isinstance(req, dict):
        raise ValueError("sim_estimateTransactionFees expects a request object")

    receipt = _rpc_sim_call_sdk(state, engine, params)
    if not isinstance(receipt, dict):
        raise ValueError(
            "sim_estimateTransactionFees requires SDK-format sim_call params"
        )

    fees = req.get("fees")
    if not isinstance(fees, dict):
        fees = {}
    distribution = fees.get("distribution") or {}
    message_allocations = (
        fees.get("messageAllocations") or fees.get("message_allocations") or []
    )
    fee_value = fees.get("feeValue", fees.get("fee_value", req.get("value", 0)))
    fee_accounting = receipt.get("fee_accounting") or _fee_accounting_from_parts(
        fee_value=fee_value,
        fees_distribution=distribution,
        message_allocations=message_allocations,
    )

    return {
        "feeAccounting": fee_accounting,
        "recommendedPreset": {
            "distribution": distribution,
            "messageAllocations": [
                _normalise_message_allocation(allocation)
                for allocation in message_allocations
            ],
            "feeValue": str(_int_field(fee_value)),
        },
    }


# ---------------------------------------------------------------------------
# Dispatch table
# ---------------------------------------------------------------------------


def _rpc_sim_create_snapshot(state: StateStore, engine: SimEngine, params: dict) -> Any:
    """Create a state snapshot, return snapshot ID."""
    return engine.create_snapshot()


def _rpc_sim_restore_snapshot(
    state: StateStore, engine: SimEngine, params: dict
) -> Any:
    """Restore state to a snapshot. Returns True on success."""
    snapshot_id = _positional(params, 0)
    if snapshot_id is None:
        raise ValueError("snapshot_id is required")
    return engine.restore_snapshot(snapshot_id)


def _rpc_sim_install_mocks(state: StateStore, engine: SimEngine, params: dict) -> Any:
    """Install persistent mocks that survive across transactions.

    When strict=true, unmocked web/LLM requests raise an error instead of
    falling through to live handlers.
    """
    llm_mocks = params.get("llm_mocks", {})
    web_mocks = params.get("web_mocks", {})
    strict = params.get("strict", False)
    engine._persistent_llm_mocks = llm_mocks
    engine._persistent_web_mocks = web_mocks
    engine.vm._strict_mock_mode = bool(strict)
    _reinstall_persistent_mocks(engine)
    return {"llm": len(llm_mocks), "web": len(web_mocks), "strict": bool(strict)}


def _rpc_sim_get_mocks(state: StateStore, engine: SimEngine, params: dict) -> Any:
    """Return currently installed persistent mocks."""
    return {
        "llm": dict(engine._persistent_llm_mocks),
        "web": dict(engine._persistent_web_mocks),
        "strict": engine.vm._strict_mock_mode,
    }


def _rpc_sim_increase_time(state: StateStore, engine: SimEngine, params: dict) -> Any:
    """Advance time by seconds. Cumulative, like Anvil's evm_increaseTime."""
    seconds = _positional(params, 0) or params.get("seconds")
    if seconds is None:
        raise ValueError("seconds is required")
    total = state.increase_time(int(seconds))
    return {
        "total_offset_seconds": total,
        "effective_datetime": state.get_effective_datetime(),
    }


def _rpc_sim_set_time(state: StateStore, engine: SimEngine, params: dict) -> Any:
    """Set effective time to an absolute ISO datetime."""
    iso_datetime = _positional(params, 0) or params.get("datetime")
    if not iso_datetime:
        raise ValueError("datetime (ISO format) is required")
    total = state.set_time(str(iso_datetime))
    return {
        "total_offset_seconds": total,
        "effective_datetime": state.get_effective_datetime(),
    }


def _rpc_sim_get_time(state: StateStore, engine: SimEngine, params: dict) -> Any:
    """Get current effective datetime and offset."""
    return {
        "total_offset_seconds": state._time_offset_seconds,
        "effective_datetime": state.get_effective_datetime(),
    }


RPC_METHODS = {
    "ping": _rpc_ping,
    # Simple sim_* methods (test helpers / direct access)
    "sim_deploy": _rpc_sim_deploy,
    "sim_call": _rpc_sim_call_sdk,  # SDK-compatible sim_call with fallback
    "sim_estimateTransactionFees": _rpc_sim_estimate_transaction_fees,
    "sim_read": _rpc_sim_read,
    "sim_fundAccount": _rpc_sim_fund_account,
    "sim_getBalance": _rpc_sim_get_balance,
    "sim_getFeeConfig": _rpc_sim_get_fee_config,
    "sim_getTransactionByHash": _rpc_sim_get_tx_by_hash,
    "sim_getTransactionReceipt": _rpc_sim_get_tx_receipt,
    "sim_getContractSchema": _rpc_sim_get_contract_schema,
    "sim_createSnapshot": _rpc_sim_create_snapshot,
    "sim_restoreSnapshot": _rpc_sim_restore_snapshot,
    "sim_installMocks": _rpc_sim_install_mocks,
    "sim_getMocks": _rpc_sim_get_mocks,
    "sim_increaseTime": _rpc_sim_increase_time,
    "sim_setTime": _rpc_sim_set_time,
    "sim_getTime": _rpc_sim_get_time,
    # Ethereum-compatible RPCs
    "eth_chainId": _rpc_eth_chain_id,
    "net_version": _rpc_net_version,
    "eth_blockNumber": _rpc_eth_block_number,
    "eth_getBlockByNumber": _rpc_eth_get_block_by_number,
    "eth_getBalance": _rpc_eth_get_balance,
    "eth_getTransactionCount": _rpc_eth_get_tx_count,
    "eth_gasPrice": _rpc_eth_gas_price,
    "eth_estimateGas": _rpc_eth_estimate_gas,
    "eth_sendRawTransaction": _rpc_eth_send_raw_transaction,
    "eth_getTransactionReceipt": _rpc_eth_get_transaction_receipt,
    "eth_getTransactionByHash": _rpc_eth_get_transaction_by_hash,
    # GenLayer-specific RPCs
    "gen_call": _rpc_gen_call,
    "gen_getTransactionStatus": _rpc_gen_get_transaction_status,
    "gen_getContractSchema": _rpc_gen_get_contract_schema,
    "gen_getContractSchemaForCode": _rpc_gen_get_contract_schema_for_code,
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _positional(params: dict, idx: int) -> Any:
    """Get positional param from a dict that may have integer keys."""
    return params.get(idx)


def _apply_time_context(
    engine: SimEngine, state: StateStore, sim_config: dict | None = None
) -> None:
    """Apply time offset or explicit genvm_datetime to the VM before execution.

    Priority: explicit genvm_datetime in sim_config > global time offset > wall clock.
    """
    if sim_config and isinstance(sim_config, dict):
        genvm_dt = sim_config.get("genvm_datetime")
        if genvm_dt:
            engine.vm.warp(str(genvm_dt))
            return
    if state._time_offset_seconds != 0:
        engine.vm.warp(state.get_effective_datetime())


def _install_sim_config_mocks(engine: SimEngine, sim_config: dict | None) -> None:
    """Extract mock_web_response and mock_llm_response from sim_config validators."""
    if not sim_config or not isinstance(sim_config, dict):
        return
    validators = sim_config.get("validators")
    if not validators or not isinstance(validators, list):
        return
    # Use first validator's mocks (all validators share same mocks)
    pc = validators[0].get("plugin_config", {})
    # Web mocks
    web_mocks = pc.get("mock_web_response", {}).get("nondet_web_request", {})
    for url, resp_data in web_mocks.items():
        engine.vm.mock_web(re.escape(url), resp_data)
    # LLM mocks
    llm_mocks = pc.get("mock_response", {}).get("response", {})
    for prompt_key, response_text in llm_mocks.items():
        engine.vm.mock_llm(prompt_key, response_text)


def _build_consensus_votes(votes: list, num_validators: int) -> dict:
    """Convert vote list to {address: vote} dict."""
    result = {}
    for i, vote in enumerate(votes):
        v_addr = f"0x{i:040x}"
        result[v_addr] = vote
    return result


def _clear_sim_config_mocks(engine: SimEngine) -> None:
    """Clear any mocks installed from sim_config, then re-apply persistent mocks."""
    engine.vm._web_mocks.clear()
    engine.vm._web_mocks_hit.clear()
    engine.vm._llm_mocks.clear()
    engine.vm._llm_mocks_hit.clear()
    _reinstall_persistent_mocks(engine)


def _reinstall_persistent_mocks(engine: SimEngine) -> None:
    """Re-apply persistent mocks set via sim_installMocks."""
    for pattern, resp in engine._persistent_llm_mocks.items():
        engine.vm.mock_llm(pattern, resp)
    for url_pat, resp in engine._persistent_web_mocks.items():
        engine.vm.mock_web(url_pat, resp)


def _tx_to_dict(tx: Transaction) -> dict:
    d = asdict(tx)
    d["status"] = tx.status.value
    return d


def _materialize_triggered_transactions(
    *,
    state: StateStore,
    parent_tx: Transaction,
    triggered_ops: list[dict],
) -> None:
    """Create synthetic child transactions for cross-contract deploy operations.

    This mirrors Studio's triggered transaction graph enough for frontend
    polling flows that follow deployment chains.
    """
    deploy_addresses = [
        str(op.get("address", "")).lower()
        for op in triggered_ops
        if op.get("type") == "deploy" and op.get("address")
    ]
    if not deploy_addresses:
        return

    created_hashes: list[str] = []
    for idx, deploy_addr in enumerate(deploy_addresses):
        child_hash = state.generate_tx_hash(
            f"trigger:{parent_tx.hash}:{idx}:{deploy_addr}"
        )
        child_tx = Transaction(
            hash=child_hash,
            from_address=parent_tx.to_address or parent_tx.from_address,
            to_address=deploy_addr,
            status=TxStatus.FINALIZED,
            type="deploy",
            block_number=parent_tx.block_number + idx + 1,
            gl_tx_id=state.allocate_gl_tx_id(),
            raw_sender=parent_tx.raw_sender or parent_tx.from_address,
            num_validators=parent_tx.num_validators,
        )
        child_tx.result = deploy_addr
        child_tx.consensus_votes = dict(parent_tx.consensus_votes)
        state.add_transaction(child_tx)
        state.register_tx_mappings(child_tx)
        created_hashes.append(child_hash)

    # Studio-style graph:
    # parent (factory call) -> first deploy (campaign)
    # first deploy (campaign) -> remaining deploys (e.g. shards)
    parent_tx.triggered_transactions = [created_hashes[0]]
    if len(created_hashes) > 1:
        first_child = state.get_transaction(created_hashes[0])
        if first_child is not None:
            first_child.triggered_transactions = created_hashes[1:]


def _normalize_params(params) -> dict:
    """Convert list params to dict with integer keys, pass dicts through."""
    if params is None:
        return {}
    if isinstance(params, list):
        return dict(enumerate(params))
    return params


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_app(
    num_validators: int = 1,
    max_rotations: int = 3,
    chain_id: int = DEFAULT_CHAIN_ID,
    llm_provider: str | None = None,
    use_browser: bool = False,
    verbose: bool = False,
    seed: str | None = None,
    embeddings: str | None = None,
    allowed_origins: Collection[str] = (),
) -> FastAPI:
    """Create and configure the glsim FastAPI app.

    ``embeddings`` is ``"real"`` or ``"mock"``, see ``VMContext.embeddings``;
    None defers to GLTEST_EMBEDDINGS, then the default.

    ``allowed_origins`` lists website origins that may call the server from a
    browser, on top of local pages and browser extensions.
    """

    web_handler = None
    llm_handler = None
    try:
        from .live_io import create_llm_handler, create_web_handler

        web_handler = create_web_handler(use_browser=use_browser)
        llm_handler = create_llm_handler(provider_config=llm_provider)
    except ImportError:
        pass

    state = StateStore(chain_id=chain_id, seed=seed)
    engine = SimEngine(
        state,
        web_handler=web_handler,
        llm_handler=llm_handler,
        num_validators=num_validators,
        max_rotations=max_rotations,
        embeddings=embeddings,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        engine.activate()
        yield
        engine.deactivate()

    # Browsers send origins without a trailing slash
    allowed_origins = [origin.rstrip("/") for origin in allowed_origins]

    app = FastAPI(title="glsim", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_origin_regex=TRUSTED_ORIGIN_REGEX,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.store = state
    app.state.engine = engine
    app.state.verbose = verbose

    # -- Health endpoint --
    @app.get("/health")
    async def health():
        return {"status": "ok", "block_number": state.block_number}

    # -- JSON-RPC endpoint --
    @app.post("/api")
    async def json_rpc(request: Request):
        rejection = rejection_reason(request, allowed_origins)
        if rejection is not None:
            status_code, message = rejection
            return JSONResponse(
                _error(INVALID_REQUEST, message), status_code=status_code
            )

        try:
            body = await request.json()
        except Exception:
            return JSONResponse(_error(PARSE_ERROR, "Parse error"))

        # Batch support
        if isinstance(body, list):
            results = [
                _handle_single(body_item, state, engine, verbose) for body_item in body
            ]
            return JSONResponse(results)

        return JSONResponse(_handle_single(body, state, engine, verbose))

    return app


def _handle_single(
    body: dict, state: StateStore, engine: SimEngine, verbose: bool
) -> dict:
    req_id = body.get("id")

    if (
        not isinstance(body, dict)
        or body.get("jsonrpc") != "2.0"
        or "method" not in body
    ):
        return _error(INVALID_REQUEST, "Invalid JSON-RPC 2.0 request", req_id)

    method_name = body["method"]
    handler = RPC_METHODS.get(method_name)
    if handler is None:
        return _error(METHOD_NOT_FOUND, f"Method not found: {method_name}", req_id)

    params = _normalize_params(body.get("params"))

    try:
        result = handler(state, engine, params)
        return _ok(result, req_id)
    except (ValueError, AttributeError, FileNotFoundError) as exc:
        return _error(CONTRACT_ERROR, str(exc), req_id)
    except Exception as exc:
        if verbose:
            traceback.print_exc()
        return _error(INTERNAL_ERROR, str(exc), req_id)


# ---------------------------------------------------------------------------
# Server runner
# ---------------------------------------------------------------------------


def run_server(app: FastAPI, host: str = "127.0.0.1", port: int = 4000) -> None:
    """Run the glsim server with uvicorn."""
    import uvicorn

    uvicorn.run(app, host=host, port=port)
