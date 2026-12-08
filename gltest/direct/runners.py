"""
GenVM runner.json actions, interpreted as the v0.4 executor applies them.

Nothing here runs wasm: ``StartWasm`` is recorded, ``SetArgs`` and ``LinkWasm``
are only checked, and the result is a plan of files and environment for a
host process.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

# Executor limits, from runner_limits and top_limits in internal_constants.rs
ENV_NAME_LEN = 128
ENV_VALUE_LEN = 1048576
INIT_ACTION_DEPTH = 128
MAX_RUNNERS = 128
VFS_PATH_COMPONENTS = 128
VFS_PATH_LEN = 16384
# serde_json fails on the 128th nested array or object
JSON_RECURSION_LIMIT = 128

MALFORMED = "invalid_contract runner malformed"
INVALID_CONTRACT = "invalid_contract"
RUNNER_ABSENT = "invalid_contract runner absent"
MAJOR_MISMATCH = "invalid_contract major_mismatch"
NOT_UTF8_TEXT = "invalid_contract not_utf8_text"
OUT_OF_MEMORY = "out_of memory"

# The runner GenVM resolves `contract` to: the one being executed
CONTRACT_RUNNER = "contract"
# host_fns::CURRENT_MAJOR_STR, the version of a text contract that names none
CURRENT_MAJOR_STR = "v0.0.0"
# Rust's char::is_whitespace, which str::trim strips
_RUST_WHITESPACE = "".join(
    chr(c)
    for c in (
        *range(0x09, 0x0E),
        0x20,
        0x85,
        0xA0,
        0x1680,
        *range(0x2000, 0x200B),
        0x2028,
        0x2029,
        0x202F,
        0x205F,
        0x3000,
    )
)

_RESERVED_RUNNER_NAMES = ("contract", "chain", "custom")
_ENV_TEMPLATE = re.compile(r"\$\{([a-zA-Z0-9_]*|ENV\[[a-zA-Z0-9_]*\])\}")


class RunnerError(Exception):
    """A runner GenVM rejects, with the VM error code it fails with."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message

    def within(self, contexts: tuple[str, ...]) -> RunnerError:
        if not contexts:
            return self
        return RunnerError(
            self.code, f"{self.message} ({' <- '.join(reversed(contexts))})"
        )


def _malformed(message: str) -> RunnerError:
    return RunnerError(MALFORMED, message)


@dataclass(frozen=True)
class MapFile:
    to: str
    file: str


@dataclass(frozen=True)
class AddEnv:
    name: str
    val: str


@dataclass(frozen=True)
class SetArgs:
    args: tuple[str, ...]


@dataclass(frozen=True)
class Depends:
    runner: str


@dataclass(frozen=True)
class LinkWasm:
    path: str


@dataclass(frozen=True)
class StartWasm:
    path: str


@dataclass(frozen=True)
class When:
    cond: Literal["det", "!det"]
    action: Action


@dataclass(frozen=True)
class Seq:
    actions: tuple[Action, ...]


@dataclass(frozen=True)
class With:
    runner: str
    action: Action


type Action = MapFile | AddEnv | SetArgs | Depends | LinkWasm | StartWasm | When | Seq | With


class _Object(list):
    """A JSON object as its key-value pairs, duplicates kept."""


def _json_depth(value: Any) -> int:
    if isinstance(value, _Object):
        return 1 + max((_json_depth(v) for _, v in value), default=0)
    if isinstance(value, list):
        return 1 + max((_json_depth(v) for v in value), default=0)
    return 0


def _kind(value: Any) -> str:
    if isinstance(value, _Object):
        return "map"
    if isinstance(value, list):
        return "sequence"
    if isinstance(value, str):
        return f"string {json.dumps(value)}"
    if value is None:
        return "null"
    return f"{type(value).__name__} `{value}`"


def _str(value: Any) -> str:
    if not isinstance(value, str):
        raise _malformed(f"invalid type: {_kind(value)}, expected a string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise _malformed("lone surrogate in string") from None
    return value


def _struct(body: Any, fields: tuple[str, ...]) -> list[Any]:
    """Fields of a struct variant, which serde also accepts as a sequence."""
    if isinstance(body, _Object):
        found: dict[str, Any] = {}
        for key, value in body:
            if key not in fields:
                raise _malformed(
                    f"unknown field `{key}`, expected one of "
                    + ", ".join(f"`{f}`" for f in fields)
                )
            if key in found:
                raise _malformed(f"duplicate field `{key}`")
            found[key] = value
        for name in fields:
            if name not in found:
                raise _malformed(f"missing field `{name}`")
        return [found[name] for name in fields]
    if isinstance(body, list) and not isinstance(body, _Object):
        if len(body) != len(fields):
            raise _malformed(
                f"invalid length {len(body)}, expected struct with {len(fields)} elements"
            )
        return list(body)
    raise _malformed(f"invalid type: {_kind(body)}, expected a struct")


def _action(value: Any) -> Action:
    if not isinstance(value, _Object):
        raise _malformed(f"invalid type: {_kind(value)}, expected an action object")
    if not value:
        raise _malformed("expected an action, found an empty object")
    if len(value) > 1:
        raise _malformed(f"unexpected field `{value[1][0]}`")
    ((tag, body),) = value
    match tag:
        case "MapFile":
            to, file = _struct(body, ("to", "file"))
            return MapFile(to=_str(to), file=_str(file))
        case "AddEnv":
            name, val = _struct(body, ("name", "val"))
            return AddEnv(name=_str(name), val=_str(val))
        case "SetArgs":
            if not isinstance(body, list) or isinstance(body, _Object):
                raise _malformed(f"invalid type: {_kind(body)}, expected a sequence")
            return SetArgs(tuple(_str(arg) for arg in body))
        case "Depends":
            return Depends(_str(body))
        case "LinkWasm":
            return LinkWasm(_str(body))
        case "StartWasm":
            return StartWasm(_str(body))
        case "When":
            cond, action = _struct(body, ("cond", "action"))
            # serde also takes a unit variant as a map from its name to null
            if isinstance(cond, _Object) and len(cond) == 1 and cond[0][1] is None:
                cond = cond[0][0]
            match cond:
                case "det" | "!det":
                    return When(cond=cond, action=_action(action))
                case _:
                    raise _malformed(
                        f"unknown variant {_kind(cond)}, expected `det` or `!det`"
                    )
        case "Seq":
            if not isinstance(body, list) or isinstance(body, _Object):
                raise _malformed(f"invalid type: {_kind(body)}, expected a sequence")
            return Seq(tuple(_action(item) for item in body))
        case "With":
            runner, action = _struct(body, ("runner", "action"))
            return With(runner=_str(runner), action=_action(action))
        case _:
            raise _malformed(f"unknown variant `{tag}`")


def _children(action: Action) -> tuple[Action, ...]:
    match action:
        case When(action=inner) | With(action=inner):
            return (inner,)
        case Seq(actions=actions):
            return actions
        case _:
            return ()


def _strings(action: Action) -> tuple[str, ...]:
    match action:
        case MapFile(to=to, file=file):
            return (to, file)
        case AddEnv(name=name, val=val):
            return (name, val)
        case SetArgs(args=args):
            return args
        case Depends(runner=s) | LinkWasm(path=s) | StartWasm(path=s):
            return (s,)
        case With(runner=runner):
            return (runner,)
        case _:
            return ()


def validate(action: Action) -> None:
    """Reject nesting at INIT_ACTION_DEPTH and NUL in any action string."""
    stack = [(action, 0)]
    while stack:
        current, depth = stack.pop()
        if depth >= INIT_ACTION_DEPTH:
            raise _malformed("depth limit exceeded")
        if any("\0" in s for s in _strings(current)):
            raise _malformed("nul byte in string")
        stack.extend((child, depth + 1) for child in _children(current))


def _reject_constant(name: str) -> Any:
    raise _malformed(f"`{name}` is not JSON")


def parse_runner_json(text: str) -> Action:
    """Parse and validate a runner.json, as ``ArchiveCache::get_actions`` does."""
    try:
        data = json.loads(
            text, object_pairs_hook=_Object, parse_constant=_reject_constant
        )
    except json.JSONDecodeError as e:
        raise _malformed(str(e)) from None
    except RecursionError:
        raise _malformed("recursion limit exceeded") from None
    if _json_depth(data) >= JSON_RECURSION_LIMIT:
        raise _malformed("recursion limit exceeded")
    if not isinstance(data, _Object):
        raise _malformed(f"invalid type: {_kind(data)}, expected a runner.json object")

    pairs = _Object()
    seen_schema = False
    for key, value in data:
        if key != "$schema":
            pairs.append((key, value))
        elif seen_schema:
            raise _malformed("duplicate field `$schema`")
        else:
            seen_schema = True
    action = _action(pairs)
    validate(action)
    return action


def check_runner_id(runner_id: str) -> None:
    """Reject what ``parse_runner_id`` rejects, and ids direct mode cannot load."""
    if runner_id == CONTRACT_RUNNER:
        return
    if runner_id.startswith("chain:"):
        raise NotImplementedError(
            f"runner `{runner_id}`: direct mode cannot read runners from chain storage"
        )
    if runner_id.startswith("custom:"):
        raise _malformed(
            f"runner `{runner_id}` is not loaded: direct mode registers no custom runners"
        )
    name, sep, runner_hash = runner_id.partition(":")
    bad = (
        not sep
        or not name
        or not runner_hash
        or name in _RESERVED_RUNNER_NAMES
        or not all(c.isascii() and (c.isalnum() or c in "-_") for c in name)
        or not all(c.isascii() and (c.isalnum() or c in "-_=") for c in runner_hash)
    )
    if bad:
        raise _malformed(f"runner id `{runner_id}` doesn't match expected format")


def split_normalize_path(path: str, absolute: bool) -> list[str]:
    """``vfs::split_normalize_path``: drop empty and `.`, fold `..`."""
    result: list[str] = []
    for component in path.split("/"):
        if component in ("", "."):
            continue
        if component == "..":
            if not result:
                if not absolute:
                    result.append("..")
            elif result[-1] == "..":
                result.append("..")
            else:
                result.pop()
            continue
        result.append(component)
    return result


def check_mapping_target(to: str) -> None:
    normalized = split_normalize_path(to, True)
    if normalized and normalized[0] == "vm":
        raise _malformed(f"mapping into /vm/ is forbidden: {to}")
    if ".." in to.split("/"):
        raise _malformed(f"mapping path with a '..' component is forbidden: {to}")


type Source = Path | bytes


@dataclass(frozen=True)
class Mapped:
    """A file in the VM filesystem: where its contents come from, and the runner
    whose action mapped it."""

    source: Source
    runner: str


class Vfs:
    """The VM filesystem the actions build: a trie of directories and files."""

    def __init__(self) -> None:
        self._root: dict[str, Any] = {}

    def map_file(self, location: str, mapped: Mapped) -> None:
        components = split_normalize_path(location, True)
        if not components:
            raise _malformed(f"mapping destination `{location}` names no file")
        if len(components) > VFS_PATH_COMPONENTS:
            raise _malformed(
                f"mapping destination has {len(components)} components, at most "
                f"{VFS_PATH_COMPONENTS} are allowed"
            )
        size = sum(len(c.encode("utf-8")) for c in components) + len(components)
        if size > VFS_PATH_LEN:
            raise _malformed(
                f"mapping destination has {size} bytes, at most {VFS_PATH_LEN} are allowed"
            )
        node = self._root
        for component in components[:-1]:
            child = node.setdefault(component, {})
            if not isinstance(child, dict):
                raise RunnerError(
                    INVALID_CONTRACT,
                    f"mapping {location}: /{component} is a file, not a directory",
                )
            node = child
        name = components[-1]
        if isinstance(node.get(name), dict):
            raise RunnerError(
                INVALID_CONTRACT, f"mapping {location}: it is a directory, not a file"
            )
        node[name] = mapped

    def files(self) -> dict[str, Mapped]:
        """Every file, by its absolute path."""
        result: dict[str, Mapped] = {}
        stack: list[tuple[str, dict[str, Any]]] = [("", self._root)]
        while stack:
            prefix, node = stack.pop()
            for name, child in node.items():
                path = f"{prefix}/{name}"
                if isinstance(child, dict):
                    stack.append((path, child))
                else:
                    result[path] = child
        return result


@dataclass
class Archive:
    """A runner's file list, keyed by entry name."""

    id: str
    files: Mapping[str, Source]
    _actions: Action | None = field(default=None, init=False, repr=False)

    def get_file(self, name: str) -> Source:
        try:
            return self.files[name]
        except KeyError:
            raise _malformed(f"no file {name} (reading runner {self.id})") from None

    def read(self, name: str) -> bytes:
        source = self.get_file(name)
        return source if isinstance(source, bytes) else source.read_bytes()

    def actions(self) -> Action:
        if self._actions is None:
            try:
                text = self.read("runner.json").decode("utf-8")
            except UnicodeDecodeError:
                raise _malformed(
                    f"runner.json is not valid UTF-8 for runner {self.id}"
                ) from None
            try:
                self._actions = parse_runner_json(text)
            except RunnerError as e:
                raise e.within((f"parsing runner.json for runner {self.id}",)) from None
        return self._actions


def _rust_lines(text: str) -> Iterator[str]:
    """``str::lines``: split at `\\n` or `\\r\\n`, no trailing empty line; an
    unterminated last line keeps a `\\r`."""
    lines = text.split("\n")
    last = lines.pop()
    for line in lines:
        yield line.removesuffix("\r")
    if last:
        yield last


def text_contract_archive(code: bytes, file: Source) -> Archive:
    """The archive GenVM makes of a plain-text contract: its leading comment
    lines are the runner.json, the first one the version if it starts with `v`."""
    try:
        text = code.decode("utf-8")
    except UnicodeDecodeError:
        raise RunnerError(NOT_UTF8_TEXT, "contract is not UTF-8 text") from None
    prefix = next((p for p in ("//", "#", "--") if text.startswith(p)), None)
    if prefix is None:
        raise RunnerError(
            RUNNER_ABSENT, "contract does not start with a `//`, `#` or `--` header"
        )
    version = ""
    header = ""
    for i, line in enumerate(_rust_lines(text)):
        if not line.startswith(prefix):
            break
        line = line[len(prefix) :]
        if i == 0:
            if line.strip(_RUST_WHITESPACE).startswith("v"):
                version = line
                continue
            version = CURRENT_MAJOR_STR
        header += line
    return Archive(
        CONTRACT_RUNNER,
        {"file": file, "version": version.encode(), "runner.json": header.encode()},
    )


class Env:
    """``actions::Env``: variables AddEnv sets, `${NAME}` expanding earlier ones."""

    def __init__(self) -> None:
        self.vars: dict[str, str] = {}

    def set_patching(self, name: str, val: str) -> None:
        if len(name.encode("utf-8")) > ENV_NAME_LEN:
            raise _malformed(
                f"env var name is too long: {len(name.encode('utf-8'))} bytes"
            )
        for c in name:
            if not c.isascii() or c == "=" or ord(c) <= 0x20 or ord(c) == 0x7F:
                raise _malformed(f"env var name contains invalid character: {c!r}")

        try:
            new_val = self._expand(val)
        except RunnerError as e:
            raise e.within((f"expanding env var {json.dumps(name)}",)) from None

        if "\0" in new_val:
            raise _malformed(
                f"env var {json.dumps(name)} value contains invalid character: '\\0'"
            )
        self.vars[name] = new_val

    def _expand(self, template: str) -> str:
        out: list[str] = []
        size = 0

        def push(part: str) -> None:
            nonlocal size
            part_size = len(part.encode("utf-8"))
            if part_size > ENV_VALUE_LEN - size:
                raise _malformed(
                    f"template expansion exceeds limit of {ENV_VALUE_LEN} bytes"
                )
            size += part_size
            out.append(part)

        last = 0
        for match in _ENV_TEMPLATE.finditer(template):
            push(template[last : match.start()])
            name = match[1]
            value = self.vars.get(name)
            if value is None:
                if not name.startswith("ENV["):
                    raise _malformed(f"unknown variable `{name}`")
                value = ""
            push(value)
            last = match.end()
        push(template[last:])
        return "".join(out)


@dataclass
class Plan:
    """What applying a runner's actions sets up before its wasm would start."""

    vfs: Vfs
    env: dict[str, str]
    start: tuple[str, str]

    def files(self, *, without_runner: str | None = None) -> dict[str, Mapped]:
        return {
            path: mapped
            for path, mapped in self.vfs.files().items()
            if mapped.runner != without_runner
        }


type Resolver = Callable[[str], Archive]


def _map_archive_file(vfs: Vfs, arch: Archive, file: str, to: str) -> None:
    if not file.endswith("/"):
        check_mapping_target(to)
        vfs.map_file(to, Mapped(arch.get_file(file), arch.id))
        return
    prefix = "" if file == "/" else file
    base = to if to.endswith("/") else to + "/"
    for name in sorted(arch.files):
        if name.endswith("/") or not name.startswith(prefix):
            continue
        target = base + name[len(prefix) :]
        check_mapping_target(target)
        vfs.map_file(target, Mapped(arch.files[name], arch.id))


def interpret(top: Archive, resolve: Resolver, *, deterministic: bool = True) -> Plan:
    """Apply ``top``'s actions as ``Ctx::apply`` does, up to ``StartWasm``.

    ``resolve`` loads a ``name:hash`` runner. ``Depends`` applies a runner once,
    the topmost one counting as applied; at most MAX_RUNNERS distinct runners
    load. ``When`` tests ``deterministic``.
    """
    vfs = Vfs()
    env = Env()
    loaded: dict[str, Archive] = {top.id: top}
    visited = {top.id}

    def load(runner_id: str) -> Archive:
        check_runner_id(runner_id)
        if runner_id == CONTRACT_RUNNER:
            return top
        arch = resolve(runner_id)
        if arch.id not in loaded:
            if len(loaded) >= MAX_RUNNERS:
                raise RunnerError(
                    OUT_OF_MEMORY,
                    f"loading {arch.id}: at most {MAX_RUNNERS} runners load",
                )
            loaded[arch.id] = arch
        return loaded[arch.id]

    current = top
    contexts: tuple[str, ...] = ()
    # An Action to apply, or the (runner, contexts) to return to
    stack: list[Action | tuple[Archive, tuple[str, ...]]] = [top.actions()]
    while stack:
        work = stack.pop()
        if isinstance(work, tuple):
            current, contexts = work
            continue
        try:
            match work:
                case MapFile(to=to, file=file):
                    _map_archive_file(vfs, current, file, to)
                case AddEnv(name=name, val=val):
                    env.set_patching(name, val)
                case SetArgs():
                    # Host CPython takes no wasm arguments
                    pass
                case LinkWasm(path=path):
                    current.get_file(path)
                case StartWasm(path=path):
                    current.get_file(path)
                    return Plan(
                        vfs=vfs,
                        env=dict(env.vars),
                        start=(current.id, path),
                    )
                case When(cond=cond, action=action):
                    if (cond == "det") == deterministic:
                        stack.append(action)
                case Seq(actions=actions):
                    stack.extend(reversed(actions))
                case With(runner=runner_id, action=action):
                    arch = load(runner_id)
                    stack.append((current, contexts))
                    stack.append(action)
                    stack.append((arch, (*contexts, f"With {arch.id}")))
                case Depends(runner=runner_id):
                    arch = load(runner_id)
                    if arch.id not in visited:
                        visited.add(arch.id)
                        try:
                            action = arch.actions()
                        except RunnerError as e:
                            raise e.within(
                                (f"loading {arch.id} runner.json",)
                            ) from None
                        stack.append((current, contexts))
                        stack.append(action)
                        stack.append((arch, (*contexts, f"applying Depends {arch.id}")))
        except RunnerError as e:
            raise e.within(contexts) from None

    raise _malformed(f"actions of runner {top.id} never reach StartWasm")
