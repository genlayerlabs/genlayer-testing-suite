import base64
import inspect
import types
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from eth_account.signers.local import LocalAccount
from eth_typing import HexStr
from genlayer_py.abi import calldata
from genlayer_py.exceptions import GenLayerError
from genlayer_py.types import SimConfig

from gltest.clients import get_gl_client
from gltest.fees import maybe_record_fee_observation
from gltest.types import (
    CalldataEncodable,
    ProtocolTransactionStatus,
    TransactionContext,
    TransactionHashVariant,
)
from gltest_cli.config.general import get_general_config

from .contract_functions import ContractFunction
from .stats_collector import SimulationConfig, StatsCollector
from .wait import wait_for_transaction_receipt, wait_until_from_status


class SchemaMethod(Protocol):
    def __call__(
        self, args: list[CalldataEncodable] | None = None
    ) -> ContractFunction: ...


def _fees_with_value(
    fees: dict[str, Any] | None, fee_value: int | None
) -> dict[str, Any] | None:
    if fee_value is None:
        return fees
    return {**(fees or {}), "feeValue": fee_value}


def _fee_kwargs(
    call: Callable,
    fees: dict[str, Any] | None,
    fee_value: int | None,
) -> dict[str, Any]:
    if "fee_value" in inspect.signature(call).parameters:
        return {"fees": fees, "fee_value": fee_value}
    return {"fees": _fees_with_value(fees, fee_value)}


def _sim_config(transaction_context: TransactionContext | None) -> SimConfig | None:
    if not transaction_context:
        return None
    unknown = transaction_context.keys() - (
        SimConfig.__required_keys__ | SimConfig.__optional_keys__
    )
    if unknown:
        raise ValueError(f"Invalid transaction_context keys: {sorted(unknown)}")
    # SimConfig marks every key required, but only the keys the caller set are sent
    return cast(SimConfig, dict(transaction_context))


def read_contract_wrapper(
    self,
    method_name: str,
    args: list[CalldataEncodable] | None = None,
) -> ContractFunction:
    """
    Wrapper to the contract read method.
    """

    def call_method(
        transaction_hash_variant: TransactionHashVariant = TransactionHashVariant.LATEST_NONFINAL,
        transaction_context: TransactionContext | None = None,
    ):
        client = get_gl_client()
        return client.read_contract(
            address=self.address,
            function_name=method_name,
            account=self.account,
            args=args,
            transaction_hash_variant=transaction_hash_variant,
            sim_config=_sim_config(transaction_context),
        )

    return ContractFunction(
        method_name=method_name,
        read_only=True,
        call_method=call_method,
    )


def _decode_simulation_result(receipt: dict[str, Any]) -> Any:
    """Decode Studio's execution receipt or glsim's legacy leader receipt."""
    studio_receipt = "execution_result" in receipt
    if not studio_receipt:
        leader_receipt = receipt["consensus_data"]["leader_receipt"]
        if isinstance(leader_receipt, list):
            leader_receipt = leader_receipt[0]
        receipt = leader_receipt
    result = base64.b64decode(receipt["result"], validate=True)
    status = receipt["execution_result"]
    if status != "SUCCESS" or (studio_receipt and (not result or result[0] != 0)):
        detail = result[1:].decode("utf-8", errors="replace") if studio_receipt else ""
        raise GenLayerError(f"Write simulation failed ({status}): {detail}")
    return calldata.decode(result[1:] if studio_receipt else result)


def write_contract_wrapper(
    self,
    method_name: str,
    args: list[CalldataEncodable] | None = None,
) -> ContractFunction:
    """
    Wrapper to the contract write method.
    """

    def call_method(
        transaction_hash_variant: TransactionHashVariant = TransactionHashVariant.LATEST_NONFINAL,
        transaction_context: TransactionContext | None = None,
        value: int = 0,
        fees: dict[str, Any] | None = None,
        fee_value: int | None = None,
    ):
        client = get_gl_client()
        receipt = client.simulate_write_contract(
            address=self.address,
            function_name=method_name,
            account=self.account,
            args=args,
            value=value,
            **_fee_kwargs(client.simulate_write_contract, fees, fee_value),
            transaction_hash_variant=transaction_hash_variant,
            sim_config=_sim_config(transaction_context),
        )
        return _decode_simulation_result(receipt)

    def transact_method(
        value: int = 0,
        consensus_max_rotations: int | None = None,
        fees: dict[str, Any] | None = None,
        fee_value: int | None = None,
        wait_until: Literal["decided", "finalized"] | None = None,
        wait_transaction_status: ProtocolTransactionStatus = ProtocolTransactionStatus.ACCEPTED,
        wait_interval: int | None = None,
        wait_retries: int | None = None,
        wait_triggered_transactions: bool = False,
        wait_triggered_transactions_status: ProtocolTransactionStatus = ProtocolTransactionStatus.ACCEPTED,
        transaction_context: TransactionContext | None = None,
    ):
        """
        Transact the contract method.
        """
        general_config = get_general_config()
        actual_wait_interval = (
            wait_interval
            if wait_interval is not None
            else general_config.get_default_wait_interval()
        )
        actual_wait_retries = (
            wait_retries
            if wait_retries is not None
            else general_config.get_default_wait_retries()
        )
        leader_only = (
            general_config.get_leader_only()
            if general_config.check_studio_based_rpc()
            else False
        )
        client = get_gl_client()
        sim_config = _sim_config(transaction_context)
        tx_hash = client.write_contract(
            address=self.address,
            function_name=method_name,
            account=self.account,
            value=value,
            consensus_max_rotations=consensus_max_rotations,
            leader_only=leader_only,
            args=args,
            **_fee_kwargs(client.write_contract, fees, fee_value),
            sim_config=sim_config,
        )
        receipt = wait_for_transaction_receipt(
            client,
            transaction_hash=tx_hash,
            wait_until=wait_until or wait_until_from_status(wait_transaction_status),
            interval=actual_wait_interval,
            retries=actual_wait_retries,
        )
        maybe_record_fee_observation(
            kind="method", method_name=method_name, receipt=receipt
        )
        if wait_triggered_transactions:
            triggered_transactions = receipt.get("triggered_transactions", [])
            for triggered_transaction in triggered_transactions:
                wait_for_transaction_receipt(
                    client,
                    transaction_hash=triggered_transaction,
                    wait_until=wait_until_from_status(
                        wait_triggered_transactions_status
                    ),
                    interval=actual_wait_interval,
                    retries=actual_wait_retries,
                )
        return receipt

    def analyze_method(
        provider: str,
        model: str,
        config: dict[str, Any] | None = None,
        plugin: str | None = None,
        plugin_config: dict[str, Any] | None = None,
        runs: int = 100,
        genvm_datetime: str | None = None,
    ):
        """
        Analyze the contract method using StatsCollector.
        """
        collector = StatsCollector(
            contract_address=self.address,
            method_name=method_name,
            account=self.account,
            args=args,
        )
        sim_config = SimulationConfig(
            provider=provider,
            model=model,
            config=config,
            plugin=plugin,
            plugin_config=plugin_config,
            genvm_datetime=genvm_datetime,
        )
        sim_results = collector.run_simulations(sim_config, runs)
        return collector.analyze_results(sim_results, runs, sim_config)

    return ContractFunction(
        method_name=method_name,
        read_only=False,
        call_method=call_method,
        transact_method=transact_method,
        analyze_method=analyze_method,
    )


def contract_function_factory(method_name: str, read_only: bool) -> Callable:
    """
    Create a function that interacts with a specific contract method.
    """
    if read_only:
        return lambda self, args=None: read_contract_wrapper(self, method_name, args)
    return lambda self, args=None: write_contract_wrapper(self, method_name, args)


@dataclass
class Contract:
    """
    Class to interact with a contract, its methods
    are implemented dynamically at build time.
    """

    address: str
    account: LocalAccount | None = None
    _schema: Mapping[str, Any] | None = None

    if TYPE_CHECKING:
        # Schema methods are set per instance by _build_methods_from_schema
        def __getattr__(self, name: str) -> SchemaMethod: ...

    @classmethod
    def new(
        cls,
        address: str,
        schema: Mapping[str, Any],
        account: LocalAccount | None = None,
    ) -> "Contract":
        """
        Build the methods from the schema.
        """
        if not isinstance(schema, dict) or "methods" not in schema:
            raise ValueError("Invalid schema: must contain 'methods' field")
        instance = cls(address=address, _schema=schema, account=account)
        instance._build_methods_from_schema()
        return instance

    def _build_methods_from_schema(self):
        """
        Build the methods from the schema.
        """
        if self._schema is None:
            raise ValueError("No schema provided")
        for method_name, method_info in self._schema["methods"].items():
            if not isinstance(method_info, dict) or "readonly" not in method_info:
                raise ValueError(
                    f"Invalid method info for '{method_name}': must contain 'readonly' field"
                )
            method_func = contract_function_factory(
                method_name, method_info["readonly"]
            )
            bound_method = types.MethodType(method_func, self)
            setattr(self, method_name, bound_method)

    def appeal(
        self,
        tx_hash: str,
        value: int = 0,
        wait_transaction_status: ProtocolTransactionStatus = ProtocolTransactionStatus.ACCEPTED,
        wait_until: Literal["decided", "finalized"] | None = None,
        wait_interval: int | None = None,
        wait_retries: int | None = None,
    ):
        """
        Appeal a transaction. Triggers re-execution through consensus.

        Args:
            tx_hash: Hash of the transaction to appeal
            value: Appeal bond value (in wei)
            wait_transaction_status: Status to wait for after appeal
            wait_interval: Polling interval override
            wait_retries: Max retries override

        Returns:
            Transaction receipt after re-acceptance
        """
        general_config = get_general_config()
        actual_wait_interval = (
            wait_interval
            if wait_interval is not None
            else general_config.get_default_wait_interval()
        )
        actual_wait_retries = (
            wait_retries
            if wait_retries is not None
            else general_config.get_default_wait_retries()
        )
        client = get_gl_client()
        client.appeal_transaction(
            transaction_id=HexStr(tx_hash),
            account=self.account,
            value=value,
        )
        return wait_for_transaction_receipt(
            client,
            transaction_hash=tx_hash,
            wait_until=wait_until or wait_until_from_status(wait_transaction_status),
            interval=actual_wait_interval,
            retries=actual_wait_retries,
        )

    def connect(self, account: LocalAccount) -> "Contract":
        """
        Create a new instance of the contract with the same methods and a different account.
        """
        new_contract = self.__class__(
            address=self.address, account=account, _schema=self._schema
        )
        new_contract._build_methods_from_schema()
        return new_contract
