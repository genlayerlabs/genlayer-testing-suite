"""
The VM filesystem of a contract's runners, materialized as host directories.

While a VM context is active, absolute paths under the top directories they
map resolve there for ``open``, ``os.stat``, ``os.listdir``, ``os.scandir``
and what builds on them, read-only as in GenVM, and the variables the runners
set are in ``os.environ``. A contract call sees only its own contract's.
"""

from __future__ import annotations

import builtins
import errno
import glob
import hashlib
import io
import os
import posix
import posixpath
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .runners import CONTRACT_RUNNER, Mapped, Plan, split_normalize_path

# They configure the interpreter, which is the host's: PYTHONPATH becomes
# sys.path, and exported they would break Python subprocesses of the test
INTERPRETER_ENV = frozenset({"PYTHONHOME", "PYTHONPATH"})


@dataclass(frozen=True)
class RunnerRoot:
    """A materialized VM filesystem and the environment the runners built.

    ``layers`` are host directories that together stand for ``/``: the files
    the contract's own runner maps, then those of the runners it uses, which
    contracts on the same runners share.
    """

    layers: tuple[str, ...]
    env: dict[str, str]
    sys_path: tuple[str, ...]
    top: frozenset[str]


def _materialize_layer(files: Mapping[str, Mapped], cache_dir: Path) -> str:
    """Lay ``files`` out under ``cache_dir``, keyed by content and published
    by an atomic rename, so concurrent workers share it."""
    key = hashlib.sha256()
    for path in sorted(files):
        source = files[path].source
        key.update(path.encode() + b"\0")
        if isinstance(source, bytes):
            key.update(b"b" + hashlib.sha256(source).digest())
        else:
            key.update(b"p" + os.path.abspath(source).encode() + b"\0")
    layer = cache_dir / key.hexdigest()[:32]
    if layer.is_dir():
        return str(layer)

    cache_dir.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(dir=cache_dir, prefix=".tmp-"))
    try:
        for path, mapped in files.items():
            target = tmp / path.lstrip("/")
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(mapped.source, bytes):
                target.write_bytes(mapped.source)
            else:
                target.symlink_to(os.path.abspath(mapped.source))
        try:
            os.rename(tmp, layer)
        except OSError:
            if not layer.is_dir():
                raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return str(layer)


def materialize(plan: Plan, cache_dir: Path, *, interpreter: str) -> RunnerRoot:
    """Lay ``plan``'s files out under ``cache_dir``, without the files the
    ``interpreter`` runner maps: host CPython stands in for it.

    Files are symlinks to their sources, or written when they are bytes.
    """
    files = plan.files(without_runner=interpreter)
    own = {p: m for p, m in files.items() if m.runner == CONTRACT_RUNNER}
    shared = {p: m for p, m in files.items() if m.runner != CONTRACT_RUNNER}
    layers = tuple(
        _materialize_layer(part, cache_dir) for part in (own, shared) if part
    )

    sys_path = []
    for entry in plan.env.get("PYTHONPATH", "").split(":"):
        if not entry.startswith("/"):
            continue
        rel = "/".join(split_normalize_path(entry, True))
        sys_path.extend(
            f"{layer}/{rel}" for layer in layers if os.path.isdir(f"{layer}/{rel}")
        )
    return RunnerRoot(
        layers=layers,
        env={k: v for k, v in plan.env.items() if k not in INTERPRETER_ENV},
        sys_path=tuple(sys_path),
        top=frozenset(path.split("/", 2)[1] for path in files),
    )


# Compared by identity, as the frames of nested contexts may be equal values
@dataclass(eq=False)
class _Frame:
    """The roots of one active VM context, each list most recent last."""

    loaded: list[RunnerRoot] = field(default_factory=list)
    # Roots of the contract calls in progress; the latest hides every load
    # of this frame and of enclosing ones, see _view
    running: list[RunnerRoot] = field(default_factory=list)
    # sys.path entries this context added
    added: set[str] = field(default_factory=set)


# Innermost VM context last
_frames: list[_Frame] = []
# sys.path entries added while no VM context was active
_unscoped_paths: set[str] = set()
# os.environ values the overlay replaced, None for unset
_saved_env: dict[str, str | None] = {}


def _view() -> Iterator[RunnerRoot]:
    """The roots whose files and environment are visible, nearest first.

    A contract call in progress sees only its own root, behind the roots
    contexts activated inside it loaded; test code sees every loaded root.
    """
    for frame in reversed(_frames):
        if frame.running:
            yield frame.running[-1]
            return
        yield from reversed(frame.loaded)


def current_root() -> RunnerRoot | None:
    """The first root of ``_view``: the latest loaded in contexts activated
    inside the call in progress, else that call's, else the latest loaded."""
    return next(_view(), None)


def _lexists(path: str) -> bool:
    try:
        posix.lstat(path)
    except (OSError, ValueError):
        return False
    return True


def _host_paths(text: str) -> list[str] | None:
    """Where an absolute VM path exists: in every layer of the first root that
    has it, so a directory several layers fill lists them all. Empty when the
    VM view owns its top directory yet lacks it, None when the host owns it."""
    rel = posixpath.normpath(text).lstrip("/")
    first = rel.split("/", 1)[0]
    # Kept, so a file named as a directory still fails
    slash = "/" if text.endswith("/") else ""
    owned = False
    for root in _view():
        if first in root.top:
            owned = True
            found = [
                f"{layer}/{rel}{slash}"
                for layer in root.layers
                if _lexists(f"{layer}/{rel}")
            ]
            if found:
                return found
    return [] if owned else None


def _fspath(path: Any) -> tuple[str, bool] | None:
    """``path`` as an absolute text path and whether it was bytes, or None."""
    if not _frames or isinstance(path, int):
        return None
    try:
        raw = os.fspath(path)
    except TypeError:
        return None
    text = os.fsdecode(raw) if isinstance(raw, bytes) else raw
    return (text, isinstance(raw, bytes)) if text.startswith("/") else None


def _not_found(path: Any) -> OSError:
    return FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)


def translate(path: Any) -> Any:
    """The host path of ``path`` when it is absolute and in the VM view,
    see ``_view``; otherwise ``path`` itself.

    Raises FileNotFoundError when the VM view owns the path's top directory
    but lacks the path: the host's file of that name is not the VM's.
    """
    parsed = _fspath(path)
    if parsed is None:
        return path
    text, is_bytes = parsed
    found = _host_paths(text)
    if found is None:
        return path
    if not found:
        raise _not_found(path)
    return os.fsencode(found[0]) if is_bytes else found[0]


def _read_only(path: Any) -> OSError:
    return OSError(errno.EROFS, os.strerror(errno.EROFS), path)


def _translate_access(path: Any, write: bool) -> Any:
    """``translate``, failing writes into the VM view as read-only."""
    try:
        host = translate(path)
    except FileNotFoundError:
        if write:
            raise _read_only(path) from None
        raise
    if write and host is not path:
        raise _read_only(path)
    return host


def _writes(mode: Any) -> bool:
    return isinstance(mode, str) and any(c in mode for c in "wax+")


_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


class _VirtualDirEntry:
    """An ``os.DirEntry`` of a VM directory: its path is the VM one, and the
    layers' symlinks are the regular files they stand for."""

    def __init__(self, entry: os.DirEntry[Any], parent: Any):
        self._entry = entry
        self.name = entry.name
        self.path = posixpath.join(parent, entry.name)

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        return self._entry.is_dir()

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        return self._entry.is_file()

    def is_symlink(self) -> bool:
        return False

    def is_junction(self) -> bool:
        return False

    def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
        return self._entry.stat()

    def inode(self) -> int:
        return self._entry.stat().st_ino

    def __fspath__(self) -> Any:
        return self.path

    def __repr__(self) -> str:
        return f"<DirEntry {self.name!r}>"


class _VirtualScandir:
    """``os.scandir`` of a VM directory, merged across layers."""

    def __init__(self, scandir: Callable[..., Any], hosts: list[Any], parent: Any):
        self._iterators = [scandir(host) for host in hosts]
        self._entries = self._merge(parent)

    def _merge(self, parent: Any) -> Iterator[_VirtualDirEntry]:
        seen = set()
        for iterator in self._iterators:
            for entry in iterator:
                if entry.name not in seen:
                    seen.add(entry.name)
                    yield _VirtualDirEntry(entry, parent)

    def __iter__(self) -> _VirtualScandir:
        return self

    def __next__(self) -> _VirtualDirEntry:
        return next(self._entries)

    def close(self) -> None:
        for iterator in self._iterators:
            iterator.close()

    def __enter__(self) -> _VirtualScandir:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def _patches() -> dict[tuple[Any, str], Any]:
    """Wrappers of the functions installed now, so patches made before the VM
    context, such as a test's own mocks, stay in effect behind them."""
    inner_open = builtins.open
    inner_io_open = io.open
    inner_open_code = io.open_code
    names = ["open", "stat", "lstat", "listdir", "scandir", "access"]
    if hasattr(os, "listxattr"):
        names.append("listxattr")
    inner_os = {name: getattr(os, name) for name in names}

    def opener(inner: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(file: Any, mode: Any = "r", *args: Any, **kwargs: Any) -> Any:
            host = _translate_access(file, _writes(mode))
            return inner(host, mode, *args, **kwargs)

        return wrapper

    def open_code(path: Any) -> Any:
        return inner_open_code(translate(path))

    def os_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> Any:
        host = _translate_access(path, bool(flags & _WRITE_FLAGS))
        return inner_os["open"](host, flags, *args, **kwargs)

    def stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        host = translate(path)
        if host is not path:
            # The layers' symlinks are regular files in the VM
            kwargs.pop("follow_symlinks", None)
        return inner_os["stat"](host, *args, **kwargs)

    def lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        host = translate(path)
        if host is not path:
            return inner_os["stat"](host, *args, **kwargs)
        return inner_os["lstat"](path, *args, **kwargs)

    def access(path: Any, mode: int, *args: Any, **kwargs: Any) -> Any:
        try:
            host = _translate_access(path, bool(mode & os.W_OK))
        except OSError:
            return False
        return inner_os["access"](host, mode, *args, **kwargs)

    def merged_hosts(path: Any) -> list[Any] | None:
        """Every layer's host path of a VM directory, None for a host one."""
        parsed = _fspath(path)
        if parsed is None:
            return None
        hosts = _host_paths(parsed[0])
        if hosts is None:
            return None
        if not hosts:
            raise _not_found(path)
        return [os.fsencode(h) for h in hosts] if parsed[1] else hosts

    def listdir(path: Any = ".") -> Any:
        hosts = merged_hosts(path)
        if not hosts:
            return inner_os["listdir"](path)
        return list(dict.fromkeys(n for h in hosts for n in inner_os["listdir"](h)))

    def scandir(path: Any = ".") -> Any:
        hosts = merged_hosts(path)
        if not hosts:
            return inner_os["scandir"](path)
        return _VirtualScandir(inner_os["scandir"], hosts, os.fspath(path))

    def plain(name: str) -> Callable[..., Any]:
        inner = inner_os[name]

        def wrapper(path: Any, *args: Any, **kwargs: Any) -> Any:
            return inner(translate(path), *args, **kwargs)

        return wrapper

    patches: dict[tuple[Any, str], Any] = {
        (builtins, "open"): opener(inner_open),
        (io, "open"): opener(inner_io_open),
        (io, "open_code"): open_code,
        (os, "open"): os_open,
        (os, "stat"): stat,
        (os, "lstat"): lstat,
        (os, "listdir"): listdir,
        (os, "scandir"): scandir,
        (os, "access"): access,
    }
    if "listxattr" in inner_os:
        patches[(os, "listxattr")] = plain("listxattr")
    # Python 3.13's pathlib globs through functions bound when glob is imported
    globber = getattr(glob, "_StringGlobber", None)
    if globber is not None:
        patches[(globber, "lstat")] = staticmethod(lstat)
        patches[(globber, "scandir")] = staticmethod(scandir)
    return patches


def _reapply_env() -> None:
    for name, old in _saved_env.items():
        if old is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = old
    _saved_env.clear()
    merged: dict[str, str] = {}
    for root in reversed(list(_view())):
        merged.update(root.env)
    for name, value in merged.items():
        _saved_env[name] = os.environ.get(name)
        os.environ[name] = value


def _add_sys_path(root: RunnerRoot) -> None:
    added = _frames[-1].added if _frames else _unscoped_paths
    for entry in reversed(root.sys_path):
        if entry not in sys.path:
            sys.path.insert(0, entry)
            added.add(entry)


def add_root(root: RunnerRoot) -> None:
    """Load ``root`` for the rest of the active VM context, ahead of earlier
    loads. A contract call in progress sees only its own root, see ``_view``.

    Without an active context only its sys.path entries are added, until the
    next context ends: nothing translates paths or overlays the environment.
    """
    _add_sys_path(root)
    if _frames:
        loaded = _frames[-1].loaded
        loaded[:] = [r for r in loaded if r.layers != root.layers]
        loaded.append(root)
        _reapply_env()


@contextmanager
def use_root(root: RunnerRoot | None) -> Iterator[None]:
    """Run a call of ``root``'s contract: only its files and environment are
    visible."""
    if root is None or not _frames:
        yield
        return
    _add_sys_path(root)
    running = _frames[-1].running
    running.append(root)
    _reapply_env()
    try:
        yield
    finally:
        # Only this call's entry: the same root may run calls nested in it
        for i in range(len(running) - 1, -1, -1):
            if running[i] is root:
                del running[i]
                break
        _reapply_env()


def forget_paths(paths: set[str]) -> None:
    """Stop tracking sys.path entries that were removed."""
    for frame in _frames:
        frame.added -= paths
    _unscoped_paths.difference_update(paths)


def nested() -> bool:
    """Whether the innermost VM context is activated inside another."""
    return len(_frames) > 1


def paths_to_drop() -> set[str]:
    """sys.path entries for the outermost VM context to drop at exit: those
    any context added, and those added outside any.

    A nested context drops none: classes it loaded outlive it, and must keep
    the modules the enclosing context goes on importing.
    """
    if nested():
        return set()
    return _unscoped_paths.union(*(frame.added for frame in _frames))


@contextmanager
def activation(pycache_prefix: str | None = None) -> Iterator[None]:
    """A VM context's scope: path translation on, its roots dropped at exit.

    Bytecode caches go under ``pycache_prefix``, or are not written, never
    next to the sources in the layers.
    """
    frame = _Frame()
    with ExitStack() as stack:
        for (owner, name), wrapper in _patches().items():
            stack.enter_context(patch.object(owner, name, wrapper))
        if pycache_prefix is None:
            stack.enter_context(patch.object(sys, "dont_write_bytecode", True))
        else:
            stack.enter_context(patch.object(sys, "pycache_prefix", pycache_prefix))
        _frames.append(frame)
        try:
            yield
        finally:
            _frames.remove(frame)
            # Entries it added and did not drop belong to the enclosing scope
            (_frames[-1].added if _frames else _unscoped_paths).update(frame.added)
            _reapply_env()
