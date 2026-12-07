"""
Mock implementation of _genlayer_wasi module.

Provides drop-in replacements for WASI functions that contracts use:
- storage_read / storage_write
- get_balance / get_self_balance
- gl_call

This module is injected into sys.modules before importing contracts.
"""

from __future__ import annotations

import io
import os
import struct
import threading
import warnings
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .vm import VMContext

from .sdk_compat import import_calldata

# Thread-local VM context for parallel test safety
_local = threading.local()

# Original os.fdopen reference (saved once at module load)
_original_fdopen = os.fdopen


def set_vm(vm: VMContext) -> None:
    """Set the active VM context for WASI operations."""
    _local.vm = vm
    _local.fd_counter = 100
    _local.fd_buffers = {}


def get_vm() -> VMContext:
    """Get the active VM context."""
    vm = getattr(_local, "vm", None)
    if vm is None:
        raise RuntimeError("No VM context active. Call VMContext.activate() first.")
    return vm


def get_vm_or_none() -> VMContext | None:
    return getattr(_local, "vm", None)


type _State = tuple[VMContext, int, dict]


def save_state() -> _State | None:
    """The active VM context and its fds, None without one."""
    vm = getattr(_local, "vm", None)
    if vm is None:
        return None
    return vm, _local.fd_counter, _local.fd_buffers


def restore_state(state: _State) -> None:
    """Make a saved context active again, closing what replaced it."""
    clear_vm()
    _local.vm, _local.fd_counter, _local.fd_buffers = state


def clear_vm() -> None:
    """Clear the VM context and clean up resources."""
    if hasattr(_local, "fd_buffers"):
        for buf in _local.fd_buffers.values():
            buf.close()
        _local.fd_buffers.clear()
    _local.vm = None
    _local.fd_counter = 100


def storage_read(slot: bytes, off: int, buf: bytearray, /) -> None:
    """Read from storage slot into buffer."""
    vm = get_vm()
    data = vm._storage.do_read(slot, off, len(buf))
    buf[:] = data


def storage_write(slot: bytes, off: int, what: bytes, /) -> None:
    """Write to storage slot."""
    vm = get_vm()
    vm._storage.do_write(slot, off, what)


def get_balance(address: bytes, /) -> int:
    """Get balance of an address."""
    vm = get_vm()
    return vm._balances.get(address, 0)


def get_self_balance() -> int:
    """Get balance of current contract."""
    vm = get_vm()
    contract_addr = vm._contract_address
    if contract_addr is None:
        return 0
    addr_bytes = (
        bytes(contract_addr) if hasattr(contract_addr, "__bytes__") else contract_addr
    )
    return vm._balances.get(addr_bytes, 0)


_CROSS_CONTRACT_OPS = frozenset(
    {
        "DeployContract",
        "EmitInternalDeployMessage",
        "CallContract",
        "PostMessage",
        "EmitInternalMessage",
    }
)


def gl_call(data: bytes, /) -> int:
    """
    Execute a GenVM call operation.

    Returns file descriptor for reading response, or 2^32-1 on failure.
    """
    vm = get_vm()
    fd_buffers = getattr(_local, "fd_buffers", {})

    try:
        calldata = import_calldata()
        request = calldata.decode(data)
    except Exception as e:
        vm._trace(f"gl_call decode error: {e}")
        return 2**32 - 1

    # Enforce: cross-contract calls are forbidden inside nondet context
    # (eq_principle / run_nondet). GenVM raises SystemError: 6 (forbidden).
    if vm._in_nondet and isinstance(request, dict):
        for op in _CROSS_CONTRACT_OPS:
            if op in request:
                raise RuntimeError(
                    f"Cross-contract call ({op}) is forbidden inside "
                    f"eq_principle/run_nondet. GenVM raises SystemError: 6 "
                    f"(forbidden) for this. Move the cross-contract call "
                    f"outside the nondet block."
                )

    response = _handle_gl_call(vm, request)

    if response is None:
        return 2**32 - 1

    # If response is already bytes (from RunNondet), use directly
    # RunNondet handles its own ResultCode prefix for sub-VM result format
    if isinstance(response, bytes):
        encoded = response
    else:
        # Regular responses (web, llm, etc) are just calldata-encoded
        # The SDK's _decode_nondet expects plain {"ok": ...} format
        try:
            calldata = import_calldata()
            encoded = calldata.encode(response)
        except Exception as e:
            vm._trace(f"gl_call encode error: {e}")
            return 2**32 - 1

    fd_counter = getattr(_local, "fd_counter", 100)
    fd = fd_counter
    _local.fd_counter = fd_counter + 1

    buf = io.BytesIO(encoded)
    fd_buffers[fd] = buf
    _local.fd_buffers = fd_buffers

    return fd


def _handle_gl_call(vm: VMContext, request: Any) -> Any:
    """Handle a gl_call request and return the response."""
    if not isinstance(request, dict):
        return None

    if "Return" in request:
        vm._return_value = request["Return"]
        vm._returned = True
        return None

    if "UserError" in request:
        raise ContractRollback(request["UserError"])

    if "Rollback" in request:
        raise ContractRollback(request["Rollback"])

    if "Trace" in request:
        trace_data = request["Trace"]
        if "Message" in trace_data:
            vm._trace(trace_data["Message"])
        return {"ok": None}

    if "Sandbox" in request:
        warnings.warn(
            "gl.sandbox is not fully isolated in direct test mode.",
            RuntimeWarning,
            stacklevel=3,
        )
        return {"ok": None}

    if "RunNondet" in request:
        return _handle_run_nondet(vm, request["RunNondet"])

    if "GetWebsite" in request or "WebRequest" in request:
        web_data = request.get("GetWebsite") or request.get("WebRequest", {})
        return _handle_web_request(vm, web_data)

    if "WebRender" in request:
        return _handle_web_render(vm, request["WebRender"])

    if "ExecPrompt" in request:
        prompt_data = request["ExecPrompt"]
        return _handle_llm_request(vm, prompt_data)

    # Cross-contract calls: delegate to hook if installed (glsim mode)
    hook = vm._gl_call_hook
    if hook is not None:
        result = hook(vm, request)
        if result is not None:
            return result

    vm._trace(f"Unknown gl_call request type: {list(request.keys())}")
    return None


def _handle_web_request(vm: VMContext, data: Any) -> Any:
    """Handle web request using mocks.

    Accepts two mock formats:
    1. Full: {"method": "GET", "response": {"status": 200, "headers": {}, "body": b"..."}}
    2. Flat: {"method": "GET", "status": 200, "body": "..."}  (auto-adapted)
    """
    url = data.get("url", "")
    method = data.get("method", "GET")

    mock_data = vm._match_web_mock(url, method)
    if mock_data is not None:
        # Full format: already has "response" wrapper
        if "response" in mock_data:
            return {"ok": {"response": mock_data["response"]}}
        # Flat format: auto-adapt {status, body} → SDK response format
        body = mock_data.get("body", "")
        if isinstance(body, str):
            body = body.encode("utf-8")
        return {
            "ok": {
                "response": {
                    "status": mock_data.get("status", 200),
                    "headers": {},
                    "body": body,
                }
            }
        }

    # Strict mock mode: fail fast on unmocked requests (no live fallthrough)
    if vm._strict_mock_mode:
        registered = [f"{r.get('method', 'GET')} {p.pattern}" for p, r in vm._web_mocks]
        raise MockNotFoundError(
            f"[strict] No web mock for {method} {url}\n"
            f"  Registered: {registered or '(none)'}"
        )

    # Live handler fallback (glsim mode)
    live_handler = vm._live_web_handler
    if live_handler is not None:
        return live_handler(data)

    registered = [f"{r.get('method', 'GET')} {p.pattern}" for p, r in vm._web_mocks]
    raise MockNotFoundError(
        f"No web mock for {method} {url}\n" f"  Registered: {registered or '(none)'}"
    )


def _handle_web_render(vm: VMContext, data: Any) -> Any:
    """Handle WebRender (gl.nondet.web.render) using web mocks.

    WebRender returns ``{text: str}`` for text/html mode. We reuse web
    mocks: the mock body becomes the rendered text.
    """
    url = data.get("url", "")
    mode = data.get("mode", "text")

    mock_data = vm._match_web_mock(url, "GET")
    if mock_data is not None:
        body = mock_data.get("body", "")
        if "response" in mock_data:
            body = mock_data["response"].get("body", "")
        if isinstance(body, bytes):
            body = body.decode("utf-8", errors="replace")
        if mode == "screenshot":
            return {"ok": {"image": b""}}
        return {"ok": {"text": body}}

    # Strict mock mode: fail fast on unmocked requests
    if vm._strict_mock_mode:
        registered = [f"GET {p.pattern}" for p, r in vm._web_mocks]
        raise MockNotFoundError(
            f"[strict] No web mock for WebRender {url}\n"
            f"  Registered: {registered or '(none)'}"
        )

    # Live handler fallback — do a GET, return body as text
    live_handler = vm._live_web_handler
    if live_handler is not None:
        resp = live_handler({"url": url, "method": "GET", "headers": {}, "body": None})
        resp_data = resp.get("ok", {}).get("response", {})
        body = resp_data.get("body", b"")
        if isinstance(body, bytes):
            body = body.decode("utf-8", errors="replace")
        if mode == "screenshot":
            return {"ok": {"image": b""}}
        return {"ok": {"text": body}}

    registered = [f"GET {p.pattern}" for p, r in vm._web_mocks]
    raise MockNotFoundError(
        f"No web mock for WebRender {url}\n" f"  Registered: {registered or '(none)'}"
    )


def _handle_llm_request(vm: VMContext, data: Any) -> Any:
    """Handle LLM prompt request using mocks.

    Answers with the model's text in every response format, as GenVM does: the
    SDK parses it itself for exec_prompt(response_format='json').
    """
    import json as _json

    prompt = data.get("prompt", "")

    response = vm._match_llm_mock(prompt)
    if response is not None:
        # A non-text mock, a dict from mock_llm or glsim JSON-RPC, answers as JSON
        if not isinstance(response, str):
            response = _json.dumps(response)
        return {"ok": response}

    # Strict mock mode: fail fast on unmocked requests
    if vm._strict_mock_mode:
        registered = [p.pattern for p, _ in vm._llm_mocks]
        raise MockNotFoundError(
            f"[strict] No LLM mock for prompt: {prompt[:100]}...\n"
            f"  Registered: {registered or '(none)'}"
        )

    # Live handler fallback (glsim mode)
    live_handler = vm._live_llm_handler
    if live_handler is not None:
        return live_handler(data)

    registered = [p.pattern for p, _ in vm._llm_mocks]
    raise MockNotFoundError(
        f"No LLM mock for prompt: {prompt[:100]}...\n"
        f"  Registered: {registered or '(none)'}"
    )


_DIRECT_MARKER = b"__GLSIM_DIRECT__"


def _handle_run_nondet(vm: VMContext, data: Any) -> Any:
    """Handle RunNondet request by executing the leader function directly.

    In direct mode, we skip the leader/validator consensus and just run
    the leader function, returning its result.
    """
    # Shipped as a GenVM runner library, put on sys.path at runtime
    import cloudpickle  # pyright: ignore[reportMissingImports]

    calldata = import_calldata()

    data_leader = data.get("data_leader")
    if not data_leader:
        raise ValueError("RunNondet missing data_leader")

    # Check for cloudpickle bypass marker (set by engine._install_cloudpickle_bypass)
    if data_leader[: len(_DIRECT_MARKER)] == _DIRECT_MARKER:
        key = struct.unpack("!Q", data_leader[len(_DIRECT_MARKER) :])[0]
        leader_fn = cloudpickle._glsim_direct_registry.pop(key)
    else:
        leader_fn = cloudpickle.loads(data_leader)

    vm._in_nondet = True
    try:
        result = leader_fn(None)
        # Wrap result in Return format (code 0 + calldata)
        return bytes([0]) + calldata.encode(result)
    except Exception as e:
        # Wrap error in UserError format (code 1 + message)
        error_msg = str(e)
        return bytes([1]) + error_msg.encode("utf-8")
    finally:
        vm._in_nondet = False


def patched_fdopen(fd_arg: int, mode: str = "r", *args, **kwargs):
    """Patched os.fdopen that intercepts mock file descriptors."""
    fd_buffers = getattr(_local, "fd_buffers", {})

    if fd_arg in fd_buffers:
        buf = fd_buffers.pop(fd_arg)
        buf.seek(0)
        return buf

    return _original_fdopen(fd_arg, mode, *args, **kwargs)


class ContractRollback(Exception):
    """Raised when a contract ends with a user error it did not raise as an exception.

    That is ``gl.vm.UserError.immediate``, or ``gl.rollback`` of older SDKs.
    ``data`` is the error's calldata, ``message`` its text.
    """

    def __init__(self, data: Any):
        self.data = data
        self.message = data if isinstance(data, str) else repr(data)
        super().__init__(self.message)


class MockNotFoundError(Exception):
    """Raised when no mock is found for a nondet operation."""


__all__ = (
    "get_balance",
    "get_self_balance",
    "gl_call",
    "storage_read",
    "storage_write",
)
