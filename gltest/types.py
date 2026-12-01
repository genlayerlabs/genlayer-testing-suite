from typing import Any, TypedDict

from genlayer_py.types import (
    CalldataAddress,
    CalldataEncodable,
    GenLayerTransaction,
    TransactionHashVariant,
)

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

try:
    # genlayer-py layers the consumer lifecycle over the raw protocol status.
    from genlayer_py.types.transactions import ProtocolTransactionStatus
except ImportError:  # genlayer-py before the lifecycle layering
    from genlayer_py.types import TransactionStatus as ProtocolTransactionStatus

try:
    from genlayer_py.types import TransactionLifecycle
except ImportError:  # genlayer-py before the lifecycle layering
    TransactionLifecycle = dict[str, Any]

# gltest keeps `TransactionStatus` as part of its own public API for the test
# suites that already pass it to `wait_transaction_status`. Internal code uses
# the protocol name; new code should express waits with `wait_until` instead.
TransactionStatus = ProtocolTransactionStatus


class MockedLLMResponse(TypedDict):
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

    provider: str
    model: str
    config: dict[str, Any]
    plugin: str
    plugin_config: dict[str, Any]


class TransactionContext(TypedDict, total=False):
    """Context for transaction operations."""

    validators: list[ValidatorConfig]  # List to create virtual validators
    genvm_datetime: str  # ISO format datetime string
