from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from gltest.types import (
    ProtocolTransactionStatus,
    TransactionContext,
    TransactionHashVariant,
)


@dataclass
class ContractFunction:
    method_name: str
    read_only: bool
    call_method: Callable | None = None
    analyze_method: Callable | None = None
    transact_method: Callable | None = None

    def call(
        self,
        transaction_hash_variant: TransactionHashVariant = TransactionHashVariant.LATEST_NONFINAL,
        transaction_context: TransactionContext | None = None,
        *,
        value: int = 0,
        fees: dict[str, Any] | None = None,
        fee_value: int | None = None,
    ):
        """Read a view method or preview a write on a simulation-capable chain."""
        if self.call_method is None:
            raise ValueError(f"Method {self.method_name!r} cannot be called")
        if self.read_only:
            if value != 0 or fees is not None or fee_value is not None:
                raise ValueError("Value and fee options require a write method")
            return self.call_method(
                transaction_hash_variant=transaction_hash_variant,
                transaction_context=transaction_context,
            )
        return self.call_method(
            transaction_hash_variant=transaction_hash_variant,
            transaction_context=transaction_context,
            value=value,
            fees=fees,
            fee_value=fee_value,
        )

    def transact(
        self,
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
        """Executes a state-changing contract method through consensus. Returns the transaction receipt."""
        if self.read_only or self.transact_method is None:
            raise ValueError("Cannot transact read-only method")
        return self.transact_method(
            value=value,
            consensus_max_rotations=consensus_max_rotations,
            fees=fees,
            fee_value=fee_value,
            wait_until=wait_until,
            wait_transaction_status=wait_transaction_status,
            wait_interval=wait_interval,
            wait_retries=wait_retries,
            wait_triggered_transactions=wait_triggered_transactions,
            wait_triggered_transactions_status=wait_triggered_transactions_status,
            transaction_context=transaction_context,
        )

    def analyze(
        self,
        provider: str,
        model: str,
        config: dict[str, Any] | None = None,
        plugin: str | None = None,
        plugin_config: dict[str, Any] | None = None,
        runs: int = 100,
        genvm_datetime: str | None = None,
    ):
        """Runs statistical analysis of method behavior across multiple executions."""
        if self.read_only or self.analyze_method is None:
            raise ValueError("Cannot analyze read-only method")
        return self.analyze_method(
            provider=provider,
            model=model,
            config=config,
            plugin=plugin,
            plugin_config=plugin_config,
            runs=runs,
            genvm_datetime=genvm_datetime,
        )
