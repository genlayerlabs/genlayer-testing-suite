"""
Contract loader for direct test runner.

Handles:
- The contract's runner actions: its files, environment and SDK on sys.path
- Message context injection via stdin
- WASI mock installation
- Contract class discovery and instantiation
"""

from __future__ import annotations

import functools
import hashlib
import importlib.util
import os
import sys
import typing
import weakref
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .vm import VMContext

from .runner_root import RunnerRoot, current_root, use_root
from .sdk_compat import (
    import_address,
    import_calldata,
    import_lazy,
)

_DIRECT_IGNORED_TX_KWARGS = {
    "fees",
    "fee_value",
    "wait_until",
    "wait_transaction_status",
    "wait_interval",
    "wait_retries",
    "wait_triggered_transactions",
    "wait_triggered_transactions_status",
    "transaction_context",
    "consensus_max_rotations",
}


def load_contract_class(
    contract_path: Path,
    vm: VMContext,
    sdk_version: str | None = None,
) -> type[Any]:
    """
    Load a contract class from file.

    Sets up SDK paths, WASI mock, and message context.
    """
    contract_path = Path(contract_path).resolve()

    if not contract_path.exists():
        raise FileNotFoundError(f"Contract not found: {contract_path}")

    # 1. Setup WASI mock FIRST (before genlayer is imported)
    from . import wasi_mock

    wasi_mock.set_vm(vm)
    sys.modules["_genlayer_wasi"] = wasi_mock

    # 2. Apply the contract's runner actions: its files, environment and sys.path
    from . import runner_root
    from .sdk_loader import prepare_runner_root

    root = prepare_runner_root(contract_path, sdk_version)
    runner_root.add_root(root)

    # 3. Inject message context into fd 0 BEFORE importing contract
    #    (genlayer reads message from fd 0 at import time)
    _inject_message_to_fd0(vm)

    # 4. Patch get_type_hints for PEP 695 compat (Python 3.12.0-3.12.7)
    _patch_get_type_hints_for_pep695()

    # 5. Load the contract module, in its runners' files and environment even
    #    when a running contract deploys it
    with use_root(root):
        apply_embeddings_mode(vm, import_library=True)
        module = _load_module(contract_path)

    contract_cls = _find_contract_class(module)

    if contract_cls is None:
        raise ValueError(f"No contract class found in {contract_path}")

    _class_roots[contract_cls] = root
    return contract_cls


# The runner root each loaded contract class runs in
_class_roots: weakref.WeakKeyDictionary[type, RunnerRoot] = weakref.WeakKeyDictionary()


def class_root(contract_cls: type) -> RunnerRoot | None:
    """The runner root a contract class was loaded in, None if not loaded here."""
    for cls in contract_cls.__mro__:
        root = _class_roots.get(cls)
        if root is not None:
            return root
    return None


def contract_root(instance: Any) -> RunnerRoot | None:
    return class_root(type(instance))


# The runner root a captured validator's contract call ran in
_validator_roots: weakref.WeakKeyDictionary[Callable[..., Any], RunnerRoot] = (
    weakref.WeakKeyDictionary()
)


def validator_root(validator_fn: Callable[..., Any]) -> RunnerRoot | None:
    try:
        return _validator_roots.get(validator_fn)
    except TypeError:
        return None


def deploy_contract(
    contract_path: Path,
    vm: VMContext,
    *args: Any,
    sdk_version: str | None = None,
    **kwargs: Any,
) -> Any:
    """Deploy a contract and return an instance."""
    contract_path = Path(contract_path).resolve()
    kwargs = _drop_direct_transaction_kwargs(kwargs)

    addr_hash = hashlib.sha256(str(contract_path).encode()).digest()[:20]
    vm._contract_address = addr_hash

    contract_cls = load_contract_class(contract_path, vm, sdk_version)

    # Patch run_nondet to skip pickling in direct mode
    _patch_run_nondet_for_direct_mode()

    # Roundtrip args through calldata encode/decode to match production.
    # In production, constructor args are serialized via calldata before
    # reaching the contract. This catches type mismatches (e.g. int dict
    # keys, non-encodable objects) that work in direct mode but fail in
    # production.
    args, kwargs = _calldata_roundtrip_args(args, kwargs)

    instance = _allocate_contract(contract_cls, vm, *args, **kwargs)

    return _make_contract_proxy(instance)


def _drop_direct_transaction_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in kwargs.items()
        if key not in _DIRECT_IGNORED_TX_KWARGS
    }


_pep695_patched = False


def _patch_get_type_hints_for_pep695() -> None:
    """Patch typing.get_type_hints to handle PEP 695 scoped TypeVars.

    Python 3.12.0-3.12.7 has a bug where typing.get_type_hints() fails to
    resolve PEP 695 scoped TypeVars (e.g. ``class Foo[T, S]:``) when the
    module uses ``from __future__ import annotations``. The scoped TypeVars
    aren't included in globalns/localns during ForwardRef evaluation.

    This patch injects ``__type_params__`` into localns so the TypeVars
    can be found.
    """
    global _pep695_patched
    if _pep695_patched:
        return

    _original = typing.get_type_hints

    def _patched(
        obj: Any,
        globalns: dict[str, Any] | None = None,
        localns: Mapping[str, Any] | None = None,
        include_extras: bool = False,
    ) -> dict[str, Any]:
        if isinstance(obj, type) and hasattr(obj, "__type_params__"):
            extra = {tp.__name__: tp for tp in obj.__type_params__}
            localns = extra if localns is None else {**extra, **localns}
        return _original(
            obj, globalns=globalns, localns=localns, include_extras=include_extras
        )

    typing.get_type_hints = _patched
    _pep695_patched = True


def _patch_run_nondet_for_direct_mode() -> None:
    """Replace genlayer.vm.run_nondet with direct-mode versions.

    The SDK's run_nondet pickles leader_fn via cloudpickle to pass through
    the WASM boundary. In direct mode there's no WASM, and the closure
    captures unpicklable objects (hashlib.HASH, classmethod_descriptor).
    We bypass pickling by calling leader_fn() directly.
    """
    try:
        # SDK is downloaded at runtime
        import genlayer.vm as gl_vm  # pyright: ignore[reportMissingImports]
    except ImportError:
        return

    # A later contract may be the first to put genlayer_embeddings on the path
    apply_embeddings_mode()

    if getattr(gl_vm, "_direct_mode_patched", False):
        return

    run_nondet = _DirectRunNondet(import_lazy())
    gl_vm.run_nondet = run_nondet
    gl_vm.run_nondet_default = run_nondet
    gl_vm._direct_mode_patched = True


class _DirectRunNondet:
    """Runs the leader in-process and captures the validator for run_validator()."""

    def __init__(self, lazy_cls: Any) -> None:
        self._lazy_cls = lazy_cls

    def __call__(
        self,
        leader_fn: Callable[[], Any],
        validator_fn: Callable[[Any], bool],
        /,
        **kwargs: Any,
    ) -> Any:
        from . import wasi_mock

        vm = wasi_mock.get_vm()
        if vm._check_pickling:
            _validate_pickling(leader_fn, "leader_fn")
            _validate_pickling(validator_fn, "validator_fn")
        vm._in_nondet = True
        try:
            result = leader_fn()
        finally:
            vm._in_nondet = False
        vm._captured_validators.append((result, leader_fn, validator_fn))
        root = current_root()
        if root is not None:
            _validator_roots[validator_fn] = root
        return result

    # The SDK's @_lazy_api exposes `.lazy`, which returns a Lazy[T] wrapper
    def lazy(
        self,
        leader_fn: Callable[[], Any],
        validator_fn: Callable[[Any], bool],
        /,
        **kwargs: Any,
    ) -> Any:
        return self._lazy_cls(lambda: self(leader_fn, validator_fn, **kwargs))


EMBEDDINGS_ENV = "GLTEST_EMBEDDINGS"
EMBEDDINGS_MODES = ("real", "mock")
DEFAULT_EMBEDDINGS = "real"


def check_embeddings_mode(mode: str, source: str) -> str:
    if mode not in EMBEDDINGS_MODES:
        raise ValueError(
            f"{source}: embeddings mode must be one of {', '.join(EMBEDDINGS_MODES)}, "
            f"got {mode!r}"
        )
    return mode


def embeddings_mode(vm: VMContext | None = None) -> str:
    """The embeddings mode of ``vm``, else of the active VM, else of
    GLTEST_EMBEDDINGS, else the default."""
    if vm is None:
        from . import wasi_mock

        vm = wasi_mock.get_vm_or_none()
    if vm is not None and vm.embeddings is not None:
        return check_embeddings_mode(vm.embeddings, "VMContext.embeddings")
    env = os.environ.get(EMBEDDINGS_ENV)
    if env:
        return check_embeddings_mode(env, EMBEDDINGS_ENV)
    return DEFAULT_EMBEDDINGS


def apply_embeddings_mode(
    vm: VMContext | None = None, *, import_library: bool = False
) -> None:
    """Point genlayer_embeddings' model loaders at the real models or the mock.

    The real loaders reuse models built in earlier VM contexts. With
    ``import_library`` the library is imported when it is on the path, so a
    contract that imports the loaders by name gets the selected ones; the SDK
    reads the message from fd 0 then, so it must be in place.
    """
    mode = embeddings_mode(vm)
    # A runner library, put on sys.path at runtime
    gle: Any = sys.modules.get("genlayer_embeddings")
    if gle is None:
        if (
            not import_library
            or importlib.util.find_spec("genlayer_embeddings") is None
        ):
            return
        gle = importlib.import_module("genlayer_embeddings")

    real = getattr(gle, "_gltest_real_loaders", None)
    if real is None:
        real = _memoized_loaders(gle)
        gle._gltest_real_loaders = real
    if mode == "mock":
        gle.SentenceTransformer = _mock_sentence_transformer
        gle.SentenceTransformerFromPath = _mock_sentence_transformer
    else:
        gle.SentenceTransformer, gle.SentenceTransformerFromPath = real


# Models built by any import of genlayer_embeddings, by library and model file. VM
# deactivation evicts the SDK modules, and each new import would rebuild the
# model, for seconds, and keep the old one alive
_built_models: dict[tuple[str, str, str, int], Callable[[str], Any]] = {}


def _memoized_loaders(gle: Any) -> tuple[Callable[[str], Any], Callable[[str], Any]]:
    from .runner_root import translate

    build, build_from_path = gle.SentenceTransformer, gle.SentenceTransformerFromPath
    library = os.path.realpath(gle.model_wrappers.__file__)

    def memoized(kind: str, path: Any, make: Callable[[], Callable[[str], Any]]):
        try:
            host = os.path.realpath(translate(os.fspath(path)))
            key = (library, kind, host, os.stat(host).st_mtime_ns)
        except OSError:
            return make()
        embed = _built_models.get(key)
        if embed is None:
            embed = _built_models[key] = make()
        return embed

    @functools.wraps(build)
    def sentence_transformer(model: str) -> Callable[[str], Any]:
        # The model file GENLAYER_EMBEDDINGS_MODELS names
        desc = getattr(gle.model_wrappers, "_ALL_MODELS", {}).get(model)
        if desc is None:
            return build(model)
        return memoized(f"model {model}", desc["path"], lambda: build(model))

    @functools.wraps(build_from_path)
    def sentence_transformer_from_path(path: str) -> Callable[[str], Any]:
        return memoized("path", path, lambda: build_from_path(path))

    return sentence_transformer, sentence_transformer_from_path


def _mock_sentence_transformer(model: str) -> Callable[[str], Any]:
    """Deterministic 384-dim unit vectors from a hash of the text."""
    import numpy as np

    def _embed(text: str) -> Any:
        h = hashlib.sha512(text.encode()).digest()
        arr = np.frombuffer(h * 6, dtype=np.uint8)[:384].astype(np.float32)
        norm = np.linalg.norm(arr)
        if norm > 0:
            arr = arr / norm
        return arr

    return _embed


def _validate_pickling(fn: Any, label: str) -> None:
    """Try pickling a function via cloudpickle, warn on failure."""
    import warnings

    try:
        # Shipped as a GenVM runner library, put on sys.path at runtime
        import cloudpickle  # pyright: ignore[reportMissingImports]
    except ImportError:
        warnings.warn(
            f"cannot check that {label} is picklable: cloudpickle is not available",
            RuntimeWarning,
            stacklevel=3,
        )
        return

    try:
        cloudpickle.dumps(fn)
    except Exception as e:
        warnings.warn(
            f"{label} is not picklable (will fail in production): {e}",
            RuntimeWarning,
            stacklevel=3,
        )


def _inject_message_to_fd0(vm: VMContext) -> None:
    """Inject message context by replacing stdin (fd 0) with encoded message."""
    import tempfile

    try:
        calldata = import_calldata()
        Address = import_address()
    except ImportError:
        return

    # Convert addresses to Address type
    sender_addr = vm.sender
    if isinstance(sender_addr, bytes):
        sender_addr = Address(sender_addr)

    contract_addr = vm._contract_address
    if isinstance(contract_addr, bytes):
        contract_addr = Address(contract_addr)

    origin_addr = vm.origin
    if isinstance(origin_addr, bytes):
        origin_addr = Address(origin_addr)

    # Build message dict
    message_data = {
        "contract_address": contract_addr,
        "sender_address": sender_addr,
        "origin_address": origin_addr,
        "stack": [],
        "value": vm._value,
        "datetime": vm._datetime,
        "is_init": False,
        "chain_id": vm._chain_id,
        "create2": vm.get_create2_raw(),
        "entry_kind": 0,
        "entry_data": b"",
        "entry_stage_data": None,
    }

    # Encode the message
    encoded = calldata.encode(message_data)

    # Create a temp file with the encoded message
    fd, path = tempfile.mkstemp()
    try:
        os.write(fd, encoded)
        os.lseek(fd, 0, os.SEEK_SET)  # Reset to beginning

        # A later deploy must not save the previous deploy's message as stdin
        if vm._original_stdin_fd is None:
            vm._original_stdin_fd = os.dup(0)

        # Replace stdin with our temp file
        os.dup2(fd, 0)
    finally:
        os.close(fd)
        os.unlink(path)


def _load_module(contract_path: Path) -> Any:
    """Load a Python module from file path."""
    module_name = f"_contract_{contract_path.stem}"

    if module_name in sys.modules:
        del sys.modules[module_name]

    spec = importlib.util.spec_from_file_location(module_name, contract_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load module from {contract_path}")

    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module

    try:
        spec.loader.exec_module(module)
    except Exception as e:
        if module_name in sys.modules:
            del sys.modules[module_name]
        raise ImportError(f"Failed to load contract: {e}") from e

    return module


def _find_contract_class(module: Any) -> type[Any] | None:
    """Find the contract class in a module."""
    import dataclasses

    candidates = []

    for name in dir(module):
        if name.startswith("_"):
            continue

        obj = getattr(module, name)

        if not isinstance(obj, type):
            continue

        # Skip dataclasses - they're storage types, not contracts
        if dataclasses.is_dataclass(obj):
            continue

        # Highest priority: explicit __gl_contract__ marker
        if getattr(obj, "__gl_contract__", False):
            return obj

        # Second priority: inherits from Contract
        for base in obj.__mro__:
            if base.__name__ == "Contract":
                return obj

        # Third priority: has storage-like annotations
        # Collect as candidates but don't return immediately
        if hasattr(obj, "__annotations__"):
            annotations = obj.__annotations__
            storage_types = ("TreeMap", "DynArray", "Array", "u256", "Address")
            for ann in annotations.values():
                ann_str = str(ann)
                if any(st in ann_str for st in storage_types):
                    candidates.append(obj)
                    break

    # Return first candidate if no explicit contract found
    if candidates:
        return candidates[0]

    return None


def _calldata_roundtrip_args(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    """Roundtrip constructor args through calldata encode/decode.

    In production, constructor args are serialized via calldata before reaching
    the contract. This roundtrip enforces the same constraints in direct mode
    so type mismatches (e.g. int dict keys) fail fast instead of only surfacing
    at deploy time.
    """
    try:
        calldata = import_calldata()
    except ImportError:
        return args, kwargs

    # Build calldata object matching production format
    # (see genlayer_py.contracts.utils.make_calldata_object)
    obj: dict[str, Any] = {}
    if args:
        obj["args"] = list(args)
    if kwargs:
        obj["kwargs"] = kwargs

    if not obj:
        return args, kwargs

    encoded = calldata.encode(obj)
    decoded = calldata.decode(encoded)

    new_args = tuple(decoded.get("args", []))
    new_kwargs = decoded.get("kwargs", {})
    return new_args, new_kwargs


_proxy_class_cache: dict[type, type] = {}


def _make_contract_proxy(instance: Any) -> Any:
    """Wrap a contract instance in a proxy that roundtrips public method args.

    The proxy sits between test code and the real contract instance. Public
    method calls from tests go through calldata encode/decode (catching type
    mismatches like int dict keys). Internal self-calls inside the contract
    bypass the proxy entirely because ``self`` is the real instance.

    Everything else (storage properties, private attrs, setattr) passes
    through transparently to the real instance.
    """
    contract_cls = type(instance)

    proxy_cls = _proxy_class_cache.get(contract_cls)
    if proxy_cls is None:

        def _proxy_getattr(self: Any, name: str) -> Any:
            inst = object.__getattribute__(self, "_instance")
            attr = getattr(inst, name)
            if not name.startswith("_") and callable(attr):

                @functools.wraps(attr)
                def _wrapped(*args: Any, **kwargs: Any) -> Any:
                    kwargs = _drop_direct_transaction_kwargs(kwargs)
                    args, kwargs = _calldata_roundtrip_args(args, kwargs)
                    with use_root(contract_root(inst)):
                        return attr(*args, **kwargs)

                return _wrapped
            return attr

        def _proxy_setattr(self: Any, name: str, value: Any) -> None:
            if name == "_instance":
                object.__setattr__(self, name, value)
            else:
                setattr(object.__getattribute__(self, "_instance"), name, value)

        def _proxy_repr(self: Any) -> str:
            inst = object.__getattribute__(self, "_instance")
            return f"<CalldataProxy for {inst!r}>"

        proxy_cls = type(
            contract_cls.__name__,
            (),
            {
                "__slots__": ("_instance",),
                "__module__": contract_cls.__module__,
                "__qualname__": contract_cls.__qualname__,
                "__getattr__": _proxy_getattr,
                "__setattr__": _proxy_setattr,
                "__repr__": _proxy_repr,
            },
        )
        _proxy_class_cache[contract_cls] = proxy_cls

    proxy = object.__new__(proxy_cls)
    object.__setattr__(proxy, "_instance", instance)
    return proxy


def _allocate_contract(
    contract_cls: type[Any],
    vm: VMContext,
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Allocate and initialize a contract instance."""
    with use_root(class_root(contract_cls)):
        return _allocate_contract_in_root(contract_cls, vm, *args, **kwargs)


def _allocate_contract_in_root(
    contract_cls: type[Any],
    vm: VMContext,
    *args: Any,
    **kwargs: Any,
) -> Any:
    # Only the SDK imports fall back: an ImportError from the contract's
    # __init__ must propagate instead of running __init__ a second time.
    try:
        # SDK is downloaded at runtime
        from genlayer.storage import (  # pyright: ignore[reportMissingImports]
            ROOT_SLOT_ID,
        )
        from genlayer.storage._internal.generate import (  # pyright: ignore[reportMissingImports]
            ORIGINAL_INIT_ATTR,
            _BuilderCtx,
            _storage_build,
        )
    except ImportError:
        return _allocate_contract_via_root(contract_cls, vm, *args, **kwargs)

    td = _storage_build(_BuilderCtx.empty(), contract_cls)

    # Use the VM's storage manager
    slot = vm._storage.get_store_slot(ROOT_SLOT_ID)
    instance = td.get(slot, 0)

    # Find and call the original __init__
    init = getattr(td, "cls", None)
    if init is None:
        init = getattr(contract_cls, "__init__", None)
    else:
        init = getattr(init, "__init__", None)
    if init is not None:
        if hasattr(init, ORIGINAL_INIT_ATTR):
            init = getattr(init, ORIGINAL_INIT_ATTR)
        init(instance, *args, **kwargs)

    return instance


def _allocate_contract_via_root(
    contract_cls: type[object],
    vm: VMContext,
    *args: Any,
    **kwargs: Any,
) -> Any:
    try:
        # SDK is downloaded at runtime
        from genlayer.storage import Root  # pyright: ignore[reportMissingImports]
    except ImportError:
        return contract_cls(*args, **kwargs)

    Root.MANAGER = vm._storage

    root_slot = vm._storage.get_store_slot(b"\x00" * 32)

    instance: Any = contract_cls.__new__(contract_cls)

    if hasattr(instance, "_storage_slot"):
        instance._storage_slot = root_slot.indirect(0)
        instance._off = 0

    instance.__init__(*args, **kwargs)

    return instance


def create_address(seed: str) -> Any:
    """Create a deterministic address from seed string."""
    addr_bytes = hashlib.sha256(seed.encode()).digest()[:20]

    try:
        Address = import_address()
        return Address(addr_bytes)
    except ImportError:
        return addr_bytes


def create_test_addresses(count: int = 10) -> list:
    """Create a list of test addresses."""
    return [create_address(f"test_address_{i}") for i in range(count)]
