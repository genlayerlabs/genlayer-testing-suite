"""Contract execution engine for glsim.

Wraps gltest.direct to provide persistent contract deployment and execution.
Unlike test mode, the VM context persists across requests and web/LLM calls
can be routed to real services.
"""

from __future__ import annotations

import builtins
import copy
import hashlib
import inspect
import io
import struct
import sys
import tempfile
import threading
import zipfile
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from gltest.direct.loader import (
    _allocate_contract,
    _patch_run_nondet_for_direct_mode,
    create_address,
    deploy_contract,
    load_contract_class,
)
from gltest.direct.sdk_compat import (
    import_address,
    import_calldata,
    import_vm_result_abi,
    sync_message_context,
)
from gltest.direct.vm import InmemManager, VMContext
from gltest.direct.wasi_mock import ContractRollback, MockNotFoundError

from .state import StateStore
from .tx_decoder import (
    calldata_method,
    decode_calldata_bytes,
    encode_calldata_result,
)

_real_open = builtins.open


class CalleeVMError(BaseException):
    """A cross-contract call hit a VM error the caller did not opt to catch.

    GenVM traps the caller then, so this derives from ``BaseException``: contract
    code's ``except Exception`` must not swallow it on its way to the top level.
    """


class ContractVMError(RuntimeError):
    """A top-level call or deploy aborted by a callee's VM error."""


class HarnessError(BaseException):
    """Carries a harness failure in a callee, such as a missing mock, past
    contract code to the top level, which re-raises ``error``."""

    def __init__(self, error: Exception):
        super().__init__(error)
        self.error = error


class SimEngine:
    """Persistent contract execution engine."""

    def __init__(
        self,
        state: StateStore,
        web_handler: Callable | None = None,
        llm_handler: Callable | None = None,
        num_validators: int = 1,
        max_rotations: int = 3,
    ):
        self.state = state
        self.num_validators = num_validators
        self.max_rotations = max_rotations
        # Mocks installed via sim_installMocks, reapplied after each clear
        self._persistent_llm_mocks: dict[str, Any] = {}
        self._persistent_web_mocks: dict[str, Any] = {}
        self.vm = VMContext()
        self.vm.sender = create_address("default_deployer")
        # Keep contract-visible chain id aligned with RPC chain id.
        self.vm._chain_id = state.chain_id
        self._activated = False
        self._activation_ctx: AbstractContextManager[Any] | None = None
        self._web_handler = web_handler
        self._llm_handler = llm_handler
        # Map contract address -> instance
        self._instances: dict[str, Any] = {}
        # Map contract address -> class (for schema extraction)
        self._classes: dict[str, type] = {}
        # Cache: resolved path -> contract class (avoid SDK re-import errors)
        self._class_cache: dict[str, type] = {}
        # Cache: code content hash -> contract class (matches deploy ↔ schema)
        self._code_hash_cache: dict[str, type] = {}
        # Per-contract isolated storage
        self._storages: dict[str, InmemManager] = {}
        # PostMessage queue (fire-and-forget calls executed after current call)
        self._post_queue: list[dict] = []
        self._call_depth: int = 0
        self._draining: bool = False
        # Cross-contract activity captured during a top-level call.
        # Used to expose Studio-like triggered transaction graphs.
        self._captured_triggered_ops: list[dict[str, Any]] = []
        # Virtual filesystem: /contract/ → extracted temp dir (for ZIP packages)
        self._vfs_contract_dir: str | None = None
        # Snapshots
        self._snapshots: dict[int, dict] = {}
        self._snapshot_counter: int = 0
        # Serialise engine operations so background consensus doesn't
        # collide with concurrent gen_call reads.
        self._exec_lock = threading.Lock()

    def activate(self) -> None:
        """Activate the VM context (call once at startup)."""
        if self._activated:
            return
        activation_ctx = self.vm.activate()
        activation_ctx.__enter__()
        self._activation_ctx = activation_ctx
        self._activated = True
        self._install_cloudpickle_bypass()
        self.install_cross_contract_hook()
        self._install_vfs_open_patch()

    def deactivate(self) -> None:
        """Deactivate the VM context (call at shutdown)."""
        if self._activation_ctx is None:
            return
        self._activation_ctx.__exit__(None, None, None)
        self._activated = False
        self._activation_ctx = None
        builtins.open = _real_open

    def create_snapshot(self) -> int:
        """Snapshot engine + state store. Returns snapshot ID."""
        self._snapshot_counter += 1
        sid = self._snapshot_counter
        self._snapshots[sid] = {
            "state_accounts": copy.deepcopy(self.state.accounts),
            "state_contracts": {k: v.address for k, v in self.state.contracts.items()},
            "state_transactions": dict(self.state.transactions),
            "state_block_number": self.state.block_number,
            "state_next_gl_tx_id": self.state._next_gl_tx_id,
            "state_gl_to_hash": dict(self.state._gl_to_hash),
            "state_eth_hash_to_hash": dict(self.state._eth_hash_to_hash),
            "instances_keys": set(self._instances.keys()),
            "storages": {
                key: manager.snapshot() for key, manager in self._storages.items()
            },
            "classes_keys": set(self._classes.keys()),
            "state_time_offset": self.state._time_offset_seconds,
            "post_queue": copy.deepcopy(self._post_queue),
            "captured_triggered_ops": copy.deepcopy(self._captured_triggered_ops),
        }
        return sid

    def restore_snapshot(self, snapshot_id: int) -> bool:
        """Restore engine + state to a previous snapshot."""
        snap = self._snapshots.get(snapshot_id)
        if snap is None:
            return False

        self.state.accounts = copy.deepcopy(snap["state_accounts"])
        self.state.block_number = snap["state_block_number"]
        self.state._next_gl_tx_id = snap["state_next_gl_tx_id"]
        self.state._gl_to_hash = dict(snap["state_gl_to_hash"])
        self.state._eth_hash_to_hash = dict(snap["state_eth_hash_to_hash"])
        self.state.transactions = dict(snap["state_transactions"])
        self.state._time_offset_seconds = snap.get("state_time_offset", 0)
        self._post_queue = copy.deepcopy(snap["post_queue"])
        self._captured_triggered_ops = copy.deepcopy(snap["captured_triggered_ops"])

        # Remove contracts/instances added after snapshot
        for key in list(self._instances.keys()):
            if key not in snap["instances_keys"]:
                del self._instances[key]
        for key in list(self._storages.keys()):
            if key not in snap["storages"]:
                del self._storages[key]
        for key, storage_data in snap["storages"].items():
            manager = self._storages.get(key)
            if manager is not None:
                manager.restore(storage_data)
        for key in list(self._classes.keys()):
            if key not in snap["classes_keys"]:
                del self._classes[key]
        for key in list(self.state.contracts.keys()):
            if key not in snap["state_contracts"]:
                del self.state.contracts[key]

        return True

    def deploy(
        self,
        code_path: str,
        args: list | None = None,
        kwargs: dict | None = None,
        sender: str | None = None,
    ) -> tuple[str, Any]:
        """Deploy a contract, return (address, instance)."""
        args = args or []
        kwargs = kwargs or {}

        path = Path(code_path).resolve()
        if not path.exists():
            for base in [Path.cwd(), Path.cwd() / "contracts"]:
                candidate = base / code_path
                if candidate.exists():
                    path = candidate.resolve()
                    break

        if not path.exists():
            raise FileNotFoundError(f"Contract not found: {code_path}")

        # Generate contract address
        deployer = sender or "0x" + self.vm._to_bytes(self.vm.sender).hex()
        nonce = self.state.get_nonce(deployer)
        contract_addr = self.state.generate_contract_address(deployer, nonce)
        self.state.increment_nonce(deployer)

        addr_key = contract_addr.lower()
        addr_bytes = bytes.fromhex(contract_addr[2:])
        self.vm._contract_address = addr_bytes

        if sender:
            self.vm.sender = (
                bytes.fromhex(sender[2:]) if sender.startswith("0x") else sender
            )

        self._install_live_handlers()
        self._ensure_direct_mode_runtime_patches()

        # Give this contract its own storage
        storage = InmemManager()
        self._storages[addr_key] = storage
        self.vm._storage = storage

        # Set genlayer.message so __init__ can read contract_address if needed
        self._set_message_context(
            contract_address=addr_bytes,
            sender=self.vm.sender,
        )

        # Deploy: reuse cached class for same file to avoid SDK re-import errors
        path_key = str(path)
        cached_cls = self._class_cache.get(path_key)
        try:
            if cached_cls is not None:
                instance = _allocate_contract(cached_cls, self.vm, *args, **kwargs)
            else:
                self._reset_contract_registry()
                instance = deploy_contract(
                    path, self.vm, *args, sdk_version=None, **kwargs
                )
        except CalleeVMError as e:
            raise ContractVMError(str(e)) from None
        except HarnessError as e:
            raise e.error from None

        # deploy_contract() may clobber vm._contract_address with sha256(path) —
        # restore the real address and sync genlayer.message.
        self.vm._contract_address = addr_bytes
        self._sync_message_contract_address(addr_bytes)

        self._instances[addr_key] = instance

        # Extract and cache the source contract class, not the storage proxy class.
        type_desc = getattr(instance, "__dict__", {}).get("__type_desc__")
        contract_cls = getattr(type_desc, "cls", None)
        if contract_cls is None:
            contract_cls = type(instance)
            for cls in type(instance).__mro__:
                if hasattr(cls, "__annotations__") and cls.__module__.startswith(
                    "_contract_"
                ):
                    contract_cls = cls
                    break
        self._classes[addr_key] = contract_cls
        self._class_cache[path_key] = contract_cls
        # Also cache by content hash for gen_getContractSchemaForCode
        try:
            code_hash = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
            self._code_hash_cache[code_hash] = contract_cls
        except OSError:
            pass

        # Register in state
        schema = self._extract_schema(contract_cls)
        self.state.register_contract(contract_addr, str(path), instance, schema)

        return contract_addr, instance

    def call_method(
        self,
        contract_address: str,
        method_name: str,
        args: list | None = None,
        kwargs: dict | None = None,
        sender: str | None = None,
    ) -> Any:
        """Call a method on a deployed contract."""
        args = args or []
        kwargs = kwargs or {}
        addr = contract_address.lower()

        instance = self._instances.get(addr)
        if instance is None:
            raise ValueError(f"No contract deployed at {contract_address}")

        if sender:
            self.vm.sender = (
                bytes.fromhex(sender[2:]) if sender.startswith("0x") else sender
            )

        self._install_live_handlers()
        self._ensure_direct_mode_runtime_patches()

        # Swap to this contract's storage and address
        addr_bytes = bytes.fromhex(addr[2:])
        self.vm._contract_address = addr_bytes
        storage = self._storages.get(addr)
        if storage is not None:
            self.vm._storage = storage

        # Update genlayer.message so contract code can read contract_address/sender
        self._set_message_context(
            contract_address=addr_bytes,
            sender=self.vm.sender,
        )
        self._sync_message_contract_address(addr_bytes)

        method = getattr(instance, method_name, None)
        if method is None:
            raise AttributeError(f"Contract has no method '{method_name}'")

        self._call_depth += 1
        try:
            result = method(*args, **kwargs)
        except CalleeVMError as e:
            raise ContractVMError(str(e)) from None
        except HarnessError as e:
            raise e.error from None
        finally:
            self._call_depth -= 1

        # Once the parent call completes, execute every message it emitted.
        # Messages emitted by a drained child are appended and handled by the
        # same loop, while _draining prevents recursive drain loops.
        if self._call_depth == 0 and not self._draining and self._post_queue:
            self._drain_post_queue()

        return result

    def _drain_post_queue(self) -> None:
        self._draining = True
        try:
            while self._post_queue:
                msg = self._post_queue.pop(0)
                print(
                    f"[PostMessage DRAIN] executing {msg['method']} on {msg['address']} (sender={msg.get('sender')})"
                )
                try:
                    self.call_method(
                        msg["address"],
                        msg["method"],
                        msg.get("args", []),
                        msg.get("kwargs", {}),
                        sender=msg.get("sender"),
                    )
                    print(f"[PostMessage DRAIN] {msg['method']} completed OK")
                except Exception as e:
                    print(f"[PostMessage DRAIN] {msg['method']} ERROR: {e}")
                    self.vm._trace(f"PostMessage error: {e}")
        finally:
            self._draining = False

    def get_schema(self, contract_address: str) -> dict | None:
        """Get the ABI/schema for a deployed contract."""
        contract = self.state.get_contract(contract_address)
        if contract and contract.schema:
            return contract.schema

        cls = self._classes.get(contract_address.lower())
        if cls:
            return self._extract_schema(cls)

        return None

    def _extract_schema(self, cls: type) -> dict:
        """Extract a JSON schema from a contract class."""
        methods = []
        for name in dir(cls):
            if name.startswith("_"):
                continue
            obj = getattr(cls, name, None)
            if obj is None or not callable(obj):
                continue

            sig = None
            try:
                sig = inspect.signature(obj)
            except (ValueError, TypeError):
                continue

            params = []
            for pname, param in sig.parameters.items():
                if pname == "self":
                    continue
                ptype = "any"
                if param.annotation != inspect.Parameter.empty:
                    ptype = getattr(param.annotation, "__name__", str(param.annotation))
                params.append({"name": pname, "type": ptype})

            ret_type = "any"
            if sig.return_annotation != inspect.Signature.empty:
                ret_type = getattr(
                    sig.return_annotation, "__name__", str(sig.return_annotation)
                )

            methods.append(
                {
                    "name": name,
                    "params": params,
                    "return_type": ret_type,
                }
            )

        return {"class_name": cls.__name__, "methods": methods}

    def deploy_from_code(
        self,
        code_bytes: bytes,
        calldata_bytes: bytes,
        sender: str | None = None,
    ) -> tuple[str, Any]:
        """Deploy a contract from raw Python source bytes (as sent by SDK).

        Handles both single-file (.py) and multi-file (ZIP package) contracts.
        Uses content-hash-based filenames so the same contract code always
        maps to the same path (enabling class cache hits and avoiding the
        SDK's single-contract-per-module restriction).
        """
        code_hash = hashlib.sha256(code_bytes).hexdigest()[:16]
        tmp_path = self._unpack_contract_code(code_bytes, code_hash)

        # Decode constructor calldata
        args = []
        kwargs = {}
        if calldata_bytes:
            cd = decode_calldata_bytes(calldata_bytes)
            args = cd.get("args", [])
            kwargs = cd.get("kwargs", {})

        addr, instance = self.deploy(tmp_path, args, kwargs, sender)
        # Cache by content hash too (so gen_getContractSchemaForCode hits cache)
        cls = self._classes.get(addr.lower())
        if cls is not None:
            self._code_hash_cache[code_hash] = cls
        return addr, instance

    def _unpack_contract_code(self, code_bytes: bytes, code_hash: str) -> str:
        """Write contract code to temp path. Unpacks ZIP packages to directory."""
        if code_bytes[:2] == b"PK":
            # ZIP package — extract to temp dir
            extract_dir = Path(tempfile.gettempdir()) / f"glsim_pkg_{code_hash}"
            if not extract_dir.exists():
                extract_dir.mkdir(parents=True, exist_ok=True)
                with zipfile.ZipFile(io.BytesIO(code_bytes)) as zf:
                    zf.extractall(extract_dir)
            # Set VFS mapping so /contract/* reads redirect here
            contract_dir = extract_dir / "contract"
            if contract_dir.is_dir():
                self._vfs_contract_dir = str(contract_dir)
            # Entry point: contract/__init__.py (standard gltest ZIP layout)
            entry = contract_dir / "__init__.py"
            if not entry.exists():
                # Fallback: look for any __init__.py
                for p in extract_dir.rglob("__init__.py"):
                    entry = p
                    break
            return str(entry)
        # Single .py file
        tmp_path = str(Path(tempfile.gettempdir()) / f"glsim_contract_{code_hash}.py")
        Path(tmp_path).write_bytes(code_bytes)
        return tmp_path

    def _install_vfs_open_patch(self) -> None:
        """Patch builtins.open to redirect /contract/ reads to extracted temp dir."""
        engine = self

        def patched_open(filename, *args, **kwargs):
            fname = str(filename)
            vfs_dir = engine._vfs_contract_dir
            if vfs_dir and fname.startswith("/contract/"):
                redirected = fname.replace("/contract/", vfs_dir + "/", 1)
                return _real_open(redirected, *args, **kwargs)
            return _real_open(filename, *args, **kwargs)

        builtins.open = patched_open

    def call_from_calldata(
        self,
        contract_address: str,
        calldata_bytes: bytes,
        sender: str | None = None,
    ) -> tuple[Any, bytes]:
        """Call a contract method using raw calldata bytes.

        Returns (result, result_encoded_bytes).
        """
        cd = decode_calldata_bytes(calldata_bytes)
        method = calldata_method(cd)
        args = cd.get("args", [])
        kwargs = cd.get("kwargs", {})

        if not method:
            raise ValueError("No method in calldata")

        result = self.call_method(contract_address, method, args, kwargs, sender)
        result_bytes = encode_calldata_result(result)
        return result, result_bytes

    def reset_triggered_ops(self) -> None:
        """Clear captured cross-contract ops for a new top-level transaction."""
        self._captured_triggered_ops.clear()

    def get_triggered_ops(self) -> list[dict[str, Any]]:
        """Return a copy of captured cross-contract ops from the latest call."""
        return list(self._captured_triggered_ops)

    def get_sdk_schema(self, contract_address: str) -> dict | None:
        """Get schema in SDK-compatible ContractSchema format."""
        contract = self.state.get_contract(contract_address)
        if contract is not None:
            try:
                return self.get_sdk_schema_for_code(
                    Path(contract.code_path).read_bytes()
                )
            except OSError:
                pass

        cls = self._classes.get(contract_address.lower())
        if cls is None:
            return None
        return self._extract_sdk_schema(cls)

    def get_sdk_schema_for_code(self, code: bytes) -> dict:
        """Extract schema from source code without deploying."""
        code_hash = hashlib.sha256(code).hexdigest()[:16]

        # Check code-hash cache first (populated by deploy_from_code)
        cached_cls = self._code_hash_cache.get(code_hash)
        if cached_cls is not None:
            schema = self._extract_sdk_schema(cached_cls)
            if schema["methods"]:
                return schema

        # Check path-based cache
        tmp_path = str(Path(tempfile.gettempdir()) / f"glsim_contract_{code_hash}.py")
        Path(tmp_path).write_bytes(code)
        path = Path(tmp_path).resolve()
        path_key = str(path)

        cached_cls = self._class_cache.get(path_key)
        if cached_cls is not None:
            schema = self._extract_sdk_schema(cached_cls)
            if schema["methods"]:
                return schema

        # Load the class without deploying
        from gltest.direct.loader import load_contract_class

        self._reset_contract_registry()
        vm = VMContext()
        with vm.activate():
            cls = load_contract_class(path, vm, sdk_version=None)
        self._class_cache[path_key] = cls
        self._code_hash_cache[code_hash] = cls
        return self._extract_sdk_schema(cls)

    def _extract_sdk_schema(self, cls: type) -> dict:
        """Extract schema in SDK ContractSchema format.

        Format: {
            "ctor": {"params": [...], "kwparams": {}},
            "methods": {"name": {"params": [...], "kwparams": {}, "ret": str, "readonly": bool}}
        }
        """
        ctor_params = []
        ctor_kwparams = {}
        methods = {}

        # Find __init__ for constructor params
        init = getattr(cls, "__init__", None)
        if init:
            try:
                sig = inspect.signature(init)
                for pname, param in sig.parameters.items():
                    if pname == "self":
                        continue
                    ptype = "any"
                    if param.annotation != inspect.Parameter.empty:
                        ptype = getattr(
                            param.annotation, "__name__", str(param.annotation)
                        )
                    if param.default != inspect.Parameter.empty:
                        ctor_kwparams[pname] = ptype
                    else:
                        ctor_params.append(ptype)
            except (ValueError, TypeError):
                pass

        # Extract public methods (marked with @gl.public.write or @gl.public.view)
        for name in dir(cls):
            if name.startswith("_"):
                continue
            obj = getattr(cls, name, None)
            if obj is None or not callable(obj):
                continue

            # Only include methods marked as public by the SDK
            if not getattr(obj, "__gl_public__", False):
                continue

            try:
                sig = inspect.signature(obj)
            except (ValueError, TypeError):
                continue

            params = []
            kwparams = {}
            for pname, param in sig.parameters.items():
                if pname == "self":
                    continue
                ptype = "any"
                if param.annotation != inspect.Parameter.empty:
                    ptype = getattr(param.annotation, "__name__", str(param.annotation))
                if param.default != inspect.Parameter.empty:
                    kwparams[pname] = ptype
                else:
                    params.append(ptype)

            ret_type = "any"
            if sig.return_annotation != inspect.Signature.empty:
                ret_type = getattr(
                    sig.return_annotation, "__name__", str(sig.return_annotation)
                )

            readonly = getattr(obj, "__gl_readonly__", False)

            methods[name] = {
                "params": params,
                "kwparams": kwparams,
                "ret": ret_type,
                "readonly": readonly,
            }

        return {
            "ctor": {"params": ctor_params, "kwparams": ctor_kwparams},
            "methods": methods,
        }

    @staticmethod
    def _reset_contract_registry() -> None:
        """Reset the genlayer SDK's global contract class registry.

        The SDK only allows one Contract subclass per loaded module.
        """
        mod = sys.modules.get("genlayer.contract")
        if mod is None:
            return
        if hasattr(mod, "__known_contract__"):
            mod.__dict__["__known_contract__"] = None

    def _install_live_handlers(self) -> None:
        """Install live web/LLM handlers on the VM context."""
        if self._web_handler:
            self.vm._live_web_handler = self._web_handler
        if self._llm_handler:
            self.vm._live_llm_handler = self._llm_handler

    def install_cross_contract_hook(self) -> None:
        """Install gl_call hooks for current and rc7 cross-contract calls."""
        engine = self

        def hook(vm, request):
            if "EmitInternalDeployMessage" in request:
                return engine._handle_deploy_in_contract(
                    vm, request["EmitInternalDeployMessage"]
                )
            if "DeployContract" in request:
                return engine._handle_deploy_in_contract(vm, request["DeployContract"])
            if "CallContract" in request:
                return engine._handle_call_in_contract(vm, request["CallContract"])
            if "EmitInternalMessage" in request:
                return engine._handle_post_in_contract(
                    vm, request["EmitInternalMessage"]
                )
            if "PostMessage" in request:
                return engine._handle_post_in_contract(vm, request["PostMessage"])
            if "ExternalCall" in request:
                return engine._handle_external_call(vm, request["ExternalCall"])
            return None

        self.vm._gl_call_hook = hook

    @staticmethod
    def _salted_address(vm: Any, parent: bytes, salt_nonce: int) -> Any:
        """Deterministic address of a contract deployed by ``parent`` with a salt.

        Current SDKs (``gl.contract.deploy(salted=...)``) derive it from the
        settlement-chain factory in ``gl.message.create2``; older SDKs
        (``salt_nonce=``) used ``create2_address(deployer, salt, chain_id)``.
        """
        # The GenLayer SDK is downloaded and put on sys.path at runtime
        from genlayer._internal import (  # pyright: ignore[reportMissingImports]
            create2_address,
        )

        Address = import_address()
        parent_addr = Address(parent)
        if len(inspect.signature(create2_address).parameters) >= 4:
            create2 = vm.get_create2_raw()
            return create2_address(
                create2["deployer"], create2["code_hash"], parent_addr, salt_nonce
            )
        return create2_address(parent_addr, salt_nonce, vm._chain_id)

    def _handle_external_call(self, vm: Any, data: dict) -> bytes | None:
        """Answer EVM view calls glsim can simulate.

        Only the settlement-chain factory's ``predictGhostAddress(uint256,address)``
        is supported, which ``gl.contract.Salted.resolve()`` uses to predict
        salted deploy addresses. Returns the raw ABI-encoded result.
        """
        # The GenLayer SDK is downloaded and put on sys.path at runtime
        from genlayer.types.keccak import (  # pyright: ignore[reportMissingImports]
            Keccak256,
        )

        address = data.get("address")
        if address is None:
            return None
        address_bytes = getattr(address, "as_bytes", address)
        payload = bytes(data.get("calldata", b""))
        selector = Keccak256(b"predictGhostAddress(uint256,address)").digest()[:4]
        if (
            bytes(address_bytes) != bytes(vm._create2_deployer)
            or payload[:4] != selector
            or len(payload) < 4 + 64
        ):
            return None
        salt_nonce = int.from_bytes(payload[4:36], "big")
        sender = payload[36 + 12 : 68]
        predicted = self._salted_address(vm, sender, salt_nonce)
        return bytes(12) + predicted.as_bytes

    def _handle_deploy_in_contract(self, vm: Any, data: dict) -> bytes:
        """Handle gl.contract.deploy() from within a running contract."""
        calldata = import_calldata()
        Address = import_address()
        self._ensure_direct_mode_runtime_patches()

        code = data.get("code", b"")
        calldata_obj = data.get("calldata", {})
        args = calldata_obj.get("args", [])
        kwargs = calldata_obj.get("kwargs", {})
        salt_nonce = int(data.get("salt_nonce", 0) or 0)

        # Write code to temp file (handles ZIP packages too)
        code_hash = hashlib.sha256(code).hexdigest()[:16]
        tmp_path = self._unpack_contract_code(code, code_hash)

        # Generate child address:
        # - deterministic create2-style when salt_nonce != 0
        # - nonce-based otherwise
        deployer = (
            "0x" + vm._contract_address.hex()
            if isinstance(vm._contract_address, bytes)
            else str(vm._contract_address)
        )
        if salt_nonce != 0:
            child_addr = self._salted_address(
                vm, bytes.fromhex(deployer[2:]), salt_nonce
            ).as_hex
        else:
            nonce = self.state.get_nonce(deployer)
            child_addr = self.state.generate_contract_address(deployer, nonce)
            self.state.increment_nonce(deployer)

        addr_key = child_addr.lower()
        child_addr_bytes = bytes.fromhex(child_addr[2:])

        # Save parent context
        parent_storage = vm._storage
        parent_contract_address = vm._contract_address

        # Set up child storage
        child_storage = InmemManager()
        self._storages[addr_key] = child_storage
        vm._storage = child_storage
        vm._contract_address = child_addr_bytes

        # Swap genlayer.message to child context (like _handle_call_in_contract does)
        # so that child's __init__ sees the correct contract_address & sender.
        saved_message = self._swap_message_context(
            vm,
            sender=parent_contract_address,
            contract_address=child_addr_bytes,
        )
        self._sync_message_contract_address(child_addr_bytes)

        try:
            # Deploy child contract.
            # We avoid deploy_contract() here because it overrides
            # vm._contract_address with a SHA256 hash (for test isolation),
            # which corrupts the address for any nested child deploys
            # during __init__.  Instead, load the class directly and
            # allocate an instance with the correct vm state.
            path = Path(tmp_path).resolve()
            path_key = str(path)
            cached_cls = self._class_cache.get(path_key)

            if cached_cls is not None:
                instance = _allocate_contract(cached_cls, vm, *args, **kwargs)
            else:
                self._reset_contract_registry()
                contract_cls = load_contract_class(path, vm, sdk_version=None)
                _patch_run_nondet_for_direct_mode()
                instance = _allocate_contract(contract_cls, vm, *args, **kwargs)

            self._instances[addr_key] = instance

            # Cache the class
            contract_cls = type(instance)
            for cls in type(instance).__mro__:
                if hasattr(cls, "__annotations__") and cls.__module__.startswith(
                    "_contract_"
                ):
                    contract_cls = cls
                    break
            self._classes[addr_key] = contract_cls
            self._class_cache[path_key] = contract_cls
            self._code_hash_cache[code_hash] = contract_cls

            # Register in state
            schema = self._extract_schema(contract_cls)
            self.state.register_contract(child_addr, str(path), instance, schema)
            self._captured_triggered_ops.append(
                {
                    "type": "deploy",
                    "address": child_addr,
                }
            )

        finally:
            # Restore parent context
            vm._storage = parent_storage
            vm._contract_address = parent_contract_address
            self._restore_message_context(saved_message)
            # Restore parent as the "known" contract class
            self._reset_contract_registry()

        return calldata.encode(Address(child_addr_bytes))

    def _handle_call_in_contract(self, vm: Any, data: dict) -> bytes:
        """Handle gl.contract.get_at().view().method() from within a running contract."""
        calldata = import_calldata()
        Address = import_address()
        UserError, ResultCode = import_vm_result_abi()
        self._ensure_direct_mode_runtime_patches()

        address: Any = data.get("address")
        calldata_obj = data.get("calldata", {})
        method_name = calldata_method(calldata_obj)
        args = calldata_obj.get("args", [])
        kwargs = calldata_obj.get("kwargs", {})
        catch_vm_error = bool(data.get("catch_vm_error", False))

        def vm_error(message: str) -> bytes:
            # GenVM traps the caller on a callee VM error unless it opted to catch it
            if not catch_vm_error:
                raise CalleeVMError(message)
            return bytes([ResultCode.VM_ERROR]) + message.encode("utf-8")

        if not isinstance(method_name, str):
            return vm_error("No method in calldata")

        # Normalize address
        if isinstance(address, Address):
            addr_key = "0x" + address.as_bytes.hex()
        elif isinstance(address, bytes):
            addr_key = "0x" + address.hex()
        else:
            addr_key = str(address)
        addr_key = addr_key.lower()

        instance = self._instances.get(addr_key)
        if instance is None:
            print(
                f"[cross-contract] MISS: {addr_key} not in _instances ({list(self._instances.keys())})"
            )
            return vm_error(f"Contract not found at {addr_key}")

        # Save parent context
        parent_storage = vm._storage
        parent_contract_address = vm._contract_address

        # Swap to target contract context
        target_storage = self._storages.get(addr_key)
        if target_storage is not None:
            vm._storage = target_storage
        vm._contract_address = bytes.fromhex(addr_key[2:])

        # Swap genlayer.message context
        saved_message = self._swap_message_context(
            vm,
            sender=parent_contract_address,
            contract_address=bytes.fromhex(addr_key[2:]),
        )

        try:
            method = getattr(instance, method_name)
            result = method(*args, **kwargs)
            encoded = calldata.encode(result)
            print(
                f"[cross-contract] {addr_key}.{method_name}() → OK (result type={type(result).__name__})"
            )
            return bytes([ResultCode.RETURN]) + encoded
        except (UserError, ContractRollback) as e:
            print(f"[cross-contract] {addr_key}.{method_name}() → USER ERROR: {e.data}")
            return bytes([ResultCode.USER_ERROR]) + calldata.encode(e.data)
        except MockNotFoundError as e:
            # A harness failure, not a contract one: contract code must not catch it
            raise HarnessError(e) from e
        except (Exception, CalleeVMError) as e:
            print(f"[cross-contract] {addr_key}.{method_name}() → ERROR: {e!r}")
            return vm_error(f"{addr_key}.{method_name}(): {e}")
        finally:
            vm._storage = parent_storage
            vm._contract_address = parent_contract_address
            self._restore_message_context(saved_message)

    def _handle_post_in_contract(self, vm: Any, data: dict) -> dict:
        """Handle gl.contract.get_at().emit().method() — enqueue for after current call."""
        Address = import_address()

        address: Any = data.get("address")
        calldata_obj = data.get("calldata", {})
        method_name = calldata_method(calldata_obj)
        args = calldata_obj.get("args", [])
        kwargs = calldata_obj.get("kwargs", {})
        print(f"[PostMessage] enqueueing {method_name} to {address}")

        if isinstance(address, Address):
            addr_key = "0x" + address.as_bytes.hex()
        elif isinstance(address, bytes):
            addr_key = "0x" + address.hex()
        else:
            addr_key = str(address).lower()

        if method_name and self._instances.get(addr_key) is not None:
            sender = vm._contract_address
            self._post_queue.append(
                {
                    "address": addr_key,
                    "method": method_name,
                    "args": args,
                    "kwargs": kwargs,
                    "sender": (
                        "0x" + sender.hex()
                        if isinstance(sender, bytes)
                        else str(sender)
                    ),
                }
            )
            self._captured_triggered_ops.append(
                {
                    "type": "post",
                    "address": addr_key,
                    "method": method_name,
                }
            )

        return {"ok": None}

    @staticmethod
    def _swap_message_context(
        vm: Any, sender: Any, contract_address: Any
    ) -> dict | None:
        """Swap genlayer.message for cross-contract calls. Returns saved state."""
        message = sys.modules.get("genlayer.message")
        if message is None:
            return None
        try:
            Address = import_address()

            if isinstance(sender, bytes):
                sender = Address(sender)
            if isinstance(contract_address, bytes):
                contract_address = Address(contract_address)

            fields = (
                "contract_address",
                "sender_address",
                "origin_address",
                "value",
                "chain_id",
            )
            saved = {
                field: getattr(message, field)
                for field in fields
                if hasattr(message, field)
            }
            sync_message_context(
                contract_address=contract_address,
                sender_address=sender,
            )
            return saved
        except ImportError:
            return None

    @staticmethod
    def _set_message_context(contract_address: Any, sender: Any) -> None:
        """Set genlayer.message for top-level calls (call_method / deploy)."""
        if "genlayer.message" not in sys.modules:
            return
        try:
            Address = import_address()

            if isinstance(contract_address, bytes):
                contract_address = Address(contract_address)
            if isinstance(sender, bytes):
                sender = Address(sender)

            sync_message_context(
                contract_address=contract_address,
                sender_address=sender,
            )
        except ImportError:
            pass

    @staticmethod
    def _restore_message_context(saved: dict | None) -> None:
        """Restore genlayer.message after cross-contract call."""
        if saved is None:
            return
        if sys.modules.get("genlayer.message") is None:
            return
        sync_message_context(**saved)

    @staticmethod
    def _install_cloudpickle_bypass() -> None:
        """Monkey-patch cloudpickle.dumps to bypass serialization in direct mode.

        CampaignIC (and other contracts) may have C-level descriptors that
        cloudpickle can't serialize. In direct/in-process mode, serialization
        is unnecessary — we store the callable in a registry and return a
        marker that wasi_mock._handle_run_nondet() can look up.
        """
        try:
            # Optional: present only when the runtime provides it
            import cloudpickle  # pyright: ignore[reportMissingImports]
        except ImportError:
            return
        if hasattr(cloudpickle, "_glsim_direct_registry"):
            return  # already installed

        cloudpickle._glsim_direct_registry = {}
        cloudpickle._glsim_direct_counter = 0
        _original_dumps = cloudpickle.dumps

        def _bypass_dumps(obj, protocol=None, buffer_callback=None):
            try:
                return _original_dumps(
                    obj, protocol=protocol, buffer_callback=buffer_callback
                )
            except Exception:
                cloudpickle._glsim_direct_counter += 1
                key = cloudpickle._glsim_direct_counter
                cloudpickle._glsim_direct_registry[key] = obj
                return b"__GLSIM_DIRECT__" + struct.pack("!Q", key)

        cloudpickle.dumps = _bypass_dumps

    @staticmethod
    def _sync_message_contract_address(addr_bytes: bytes) -> None:
        """Update genlayer.message.contract_address to match vm._contract_address."""
        if "genlayer.message" not in sys.modules:
            return
        try:
            Address = import_address()
            new_addr = Address(addr_bytes)
            sync_message_context(contract_address=new_addr)
        except ImportError:
            pass

    @staticmethod
    def _ensure_direct_mode_runtime_patches() -> None:
        """Keep direct-mode run_nondet patch active even on class-cache deploy paths."""
        _patch_run_nondet_for_direct_mode()
