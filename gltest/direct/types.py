"""
Type definitions for direct test runner.

Reuses MockedLLMResponse and MockedWebResponse from gltest.types.
"""

from typing import Any, TypedDict

# Re-export from parent package for convenience
from ..types import (
    MockedLLMResponse,
    MockedWebResponse,
    MockedWebResponseData,
)


class DirectWebMock(TypedDict, total=False):
    """Web mock as direct mode reads it: flat fields, or a ready SDK ``response``."""

    method: str
    status: int
    body: str | bytes
    response: dict[str, Any]


WebMock = MockedWebResponseData | DirectWebMock

__all__ = [
    "DirectWebMock",
    "MockedLLMResponse",
    "MockedWebResponse",
    "MockedWebResponseData",
    "WebMock",
]
