from typing import Any, NotRequired, TypedDict

from genlayer_py.types import (
    CalldataAddress,
    CalldataEncodable,
    GenLayerTransaction,
    TransactionHashVariant,
    TransactionLifecycle,
)
from genlayer_py.types.transactions import ProtocolTransactionStatus

__all__ = [
    "CalldataAddress",
    "CalldataEncodable",
    "GenLayerTransaction",
    "MockedLLMResponse",
    "MockedWebResponse",
    "MockedWebResponseData",
    "ProtocolTransactionStatus",
    "TransactionContext",
    "TransactionHashVariant",
    "TransactionLifecycle",
    "TransactionStatus",
    "ValidatorConfig",
]

# gltest keeps `TransactionStatus` as part of its own public API for the test
# suites that already pass it to `wait_transaction_status`. Internal code uses
# the protocol name; new code should express waits with `wait_until` instead.
TransactionStatus = ProtocolTransactionStatus


class MockedLLMResponse(TypedDict, total=False):
    """Maps prompts to responses"""

    # Prompt -> raw JSON string response
    nondet_exec_prompt: dict[str, str]

    # Principle -> expected boolean
    eq_principle_prompt_comparative: dict[str, bool]
    eq_principle_prompt_non_comparative: dict[str, bool]


class MockedWebResponseData(TypedDict):
    """Mocked web response data with method for matching"""

    method: str  # GET, POST, PUT, DELETE, etc.
    status: int  # status code of the response
    body: str  # body of the response


class MockedWebResponse(TypedDict):
    """Maps urls to responses"""

    nondet_web_request: dict[str, MockedWebResponseData]


class ValidatorConfig(TypedDict):
    """Validator information."""

    stake: NotRequired[int]
    provider: str
    model: str
    config: dict[str, Any]
    plugin: str
    plugin_config: dict[str, Any]


class TransactionContext(TypedDict, total=False):
    """Context for transaction operations."""

    validators: list[ValidatorConfig]  # List to create virtual validators
    genvm_datetime: str  # ISO format datetime string
