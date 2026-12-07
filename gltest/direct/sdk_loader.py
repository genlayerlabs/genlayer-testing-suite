"""
SDK version loader for direct test runner.

Downloads the GenVM release, picks the executor line the contract's version
names, applies the contract's runner actions and lays out the files they map.
"""

import functools
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from . import runner_root, runners

CACHE_DIR = Path.home() / ".cache" / "gltest-direct"
GITHUB_RELEASES_URL = "https://github.com/genlayerlabs/genvm-manager/releases"
GITHUB_API_RELEASES = "https://api.github.com/repos/genlayerlabs/genvm-manager/releases"


# Download candidates, newest-scheme first. These bundles contain the runner
# archives required by the direct loader.
RUNNER_BUNDLE_ASSETS = ("genvm-runners-all.tar.xz", "genvm-universal.tar.xz")
GENVM_VERSION_ENV = "GENVM_VERSION"
FALLBACK_VERSION = "v0.6.0-rc16"

# v0.3 runner trees use .zip; the v0.2 legacy-runners tree uses .tar.
RUNNER_ARCHIVE_EXTS = (".tar", ".zip")
BUNDLE_CACHE_DIR = CACHE_DIR / "bundles-v2"
TREE_CACHE_DIR = CACHE_DIR / "trees-v2"

# The runner whose StartWasm host CPython stands in for
INTERPRETER_RUNNER = "cpython"


def _package_root(contract_path: Path) -> Path | None:
    """Root of the multi-file contract whose entry is contract_path, if it is one.

    In source form runner.json sits beside __init__.py; packed, the archive
    root holds runner.json and the sources under contract/.
    """
    if contract_path.name not in ("__init__.py", "__init__.gpy"):
        return None
    roots = [contract_path.parent]
    if contract_path.parent.name == "contract":
        roots.append(contract_path.parent.parent)
    return next((root for root in roots if (root / "runner.json").is_file()), None)


def parse_contract_version(contract_path: Path) -> str | None:
    """The GenVM version a contract declares, or None for the default.

    As GenVM reads it: a package's version file at its root, else the first
    comment line of the source, when it starts with ``v``.
    """
    package_root = _package_root(contract_path)
    if package_root is not None:
        version_file = package_root / "version"
        if not version_file.is_file():
            return None
        return version_file.read_text(encoding="utf-8").strip() or None

    with open(contract_path, encoding="utf-8") as f:
        first_line = f.readline().rstrip("\r\n")
    for prefix in ("//", "#", "--"):
        if first_line.startswith(prefix):
            rest = first_line[len(prefix) :].strip()
            return rest if rest.startswith("v") else None
    return None


def _declared_major(contract_version: str | None) -> int | None:
    """The major a version names; None for none, a wildcard or no number."""
    if contract_version is None:
        return None
    major = contract_version.strip().removeprefix("v").split(".")[0]
    return int(major) if major.isascii() and major.isdigit() else None


_LINE_NAME = re.compile(r"v(\d+)\.(\d+)\.(\d+)(-.+)?")

# An executor line: its version, None when the tree does not name it, and the
# runner directory it loads from
type _Line = tuple[tuple[int, int, int] | None, Path]


def _line_key(name: str) -> tuple[int, int, int] | None:
    """Version of an executor line's directory name, without the prerelease,
    which the manager leaves out of the order too."""
    match = _LINE_NAME.fullmatch(name)
    if match is None:
        return None
    major, minor, patch, _ = match.groups()
    return int(major), int(minor), int(patch)


def _executor_lines(root: Path) -> list[_Line] | None:
    """Executor lines of a GenVM tree, or None for a tree without that layout.

    A line keeps its own runners in executor/<version>/legacy-runners, or
    shares runners/. A prebuilt tree names every line under executor/; a
    release tree names only the legacy ones, and its runners/ serves lines of
    unknown version.
    """
    shared = root / "runners"
    lines: list[_Line] = []
    names: dict[tuple[int, int, int], str] = {}
    for line_dir in sorted(root.glob("executor/*")):
        key = _line_key(line_dir.name)
        if key is None or not line_dir.is_dir():
            continue
        if key in names:
            # As the manager refuses such a manifest
            raise ValueError(
                f"{root}: executor lines {names[key]} and {line_dir.name} differ "
                f"in prerelease only, and GenVM orders lines without it"
            )
        names[key] = line_dir.name
        legacy = line_dir / "legacy-runners"
        if legacy.is_dir():
            lines.append((key, legacy))
        elif shared.is_dir():
            lines.append((key, shared))
    if shared.is_dir() and all(runners != shared for _, runners in lines):
        lines.append((None, shared))
    return lines or None


def _select_line(root: Path, lines: list[_Line], contract_version: str | None) -> _Line:
    """The line the GenVM manager runs a contract on: the newest of its
    declared major, or the newest when it declares none.

    The manager runs a major no line ships on the newest line, whose executor
    rejects the contract with ``invalid_contract major_mismatch``.
    """

    # A line the tree does not name is its newest
    def newest(candidates: list[_Line]) -> _Line:
        return max(candidates, key=lambda line: (line[0] is None, line[0] or ()))

    major = _declared_major(contract_version)
    matching = [
        line
        for line in lines
        if major is None or line[0] is None or line[0][0] == major
    ]
    if not matching:
        # Every line is named, else the unnamed one would match
        key, _ = newest(lines)
        assert key is not None
        raise runners.RunnerError(
            runners.MAJOR_MISMATCH,
            f"contract declares GenVM {contract_version}, major {major}, but the "
            f"newest executor line of {root}, v{'.'.join(map(str, key))}, is "
            f"major {key[0]}",
        )
    return newest(matching)


def _fetch_releases(token: str | None) -> list:
    """Fetch the manager releases, authenticating with token when given."""
    req = urllib.request.Request(
        f"{GITHUB_API_RELEASES}?per_page=100",
        headers={
            "User-Agent": "gltest-direct",
            "Accept": "application/vnd.github+json",
        },
    )
    if token:
        # Unredirected: urllib forwards regular headers across redirects,
        # which would leak the token to whatever host is redirected to.
        req.add_unredirected_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _query_latest_version() -> str | None:
    """Newest suitable stable release, or newest RC when no stable exists."""
    # Unauthenticated API calls share a low per-IP rate limit (shared CI
    # runners hit HTTP 403); authenticate when a token is available.
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    try:
        releases = _fetch_releases(token)
    except urllib.error.HTTPError as exc:
        if exc.code != 401 or not token:
            raise
        # A rejected (expired/invalid) token must not make the lookup fail
        # when the anonymous request would succeed.
        releases = _fetch_releases(None)

    prerelease_candidate = None
    for release in releases:
        if release.get("draft"):
            continue
        asset_names = {asset.get("name") for asset in release.get("assets", [])}
        if not asset_names.intersection(RUNNER_BUNDLE_ASSETS):
            continue
        if release.get("prerelease"):
            prerelease_candidate = prerelease_candidate or release["tag_name"]
            continue
        return release["tag_name"]
    return prerelease_candidate


def get_latest_version() -> str:
    """Return current published release, or the RC fallback offline."""
    try:
        return _query_latest_version() or FALLBACK_VERSION
    except Exception as exc:
        print(
            f"Warning: could not resolve latest GenVM version ({exc}); "
            f"falling back to {FALLBACK_VERSION}",
            file=sys.stderr,
        )
        return FALLBACK_VERSION


def resolve_version() -> str:
    """Resolve GenVM version with explicit/current/offline-safe precedence.

    A cache is not authoritative: a stale cached RC must not shadow the
    current manager release.  The network-resolved release wins whenever it
    differs from the offline fallback; cached artifacts are retained as an
    offline fallback for development environments without network access.
    """
    pinned = os.environ.get(GENVM_VERSION_ENV)
    if pinned:
        return pinned
    try:
        latest = _query_latest_version()
        if latest:
            return latest
    except Exception as exc:
        print(
            f"Warning: could not resolve latest GenVM version ({exc}); "
            "checking the local cache",
            file=sys.stderr,
        )
    cached = list_cached_versions()
    if cached:
        return cached[0]
    return FALLBACK_VERSION


def _version_sort_key(version: str) -> tuple:
    """Numeric-component sort key so v0.2.16 ranks above v0.2.9."""
    return tuple(int(n) for n in re.findall(r"\d+", version))


def list_cached_versions() -> list[str]:
    """List all cached genvm versions, newest first."""
    if not BUNDLE_CACHE_DIR.exists():
        return []

    versions = []
    for f in BUNDLE_CACHE_DIR.glob("genvm-universal-*.tar.xz"):
        match = re.search(r"genvm-universal-(.+)\.tar\.xz", f.name)
        if match:
            versions.append(match.group(1))
    return sorted(versions, key=_version_sort_key, reverse=True)


def _download_to(url: str, dest: Path) -> None:
    """Stream url to dest, replacing it atomically on success."""
    print(f"Downloading {url}...")

    req = urllib.request.Request(url)
    req.add_header("User-Agent", "gltest-direct")

    with urllib.request.urlopen(req, timeout=300) as resp:
        total = int(resp.headers.get("Content-Length", 0))
        downloaded = 0

        with tempfile.NamedTemporaryFile(delete=False, dir=CACHE_DIR) as tmp:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                tmp.write(chunk)
                downloaded += len(chunk)
                if total:
                    pct = downloaded * 100 // total
                    print(
                        f"\r  {pct}% ({downloaded // 1024 // 1024}MB)",
                        end="",
                        flush=True,
                    )

            tmp_path = tmp.name

    print()
    os.rename(tmp_path, dest)


def download_artifacts(version: str) -> Path:
    """Download the GenVM runner bundle for version if not cached."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    BUNDLE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tarball_path = BUNDLE_CACHE_DIR / f"genvm-universal-{version}.tar.xz"
    if tarball_path.exists():
        return tarball_path

    last_error: Exception | None = None
    for asset in RUNNER_BUNDLE_ASSETS:
        url = f"{GITHUB_RELEASES_URL}/download/{version}/{asset}"
        try:
            _download_to(url, tarball_path)
            return tarball_path
        except urllib.error.HTTPError as e:
            if e.code == 404:
                last_error = e
                continue
            raise

    raise FileNotFoundError(
        f"No GenVM runner bundle for {version}; tried {', '.join(RUNNER_BUNDLE_ASSETS)}"
    ) from last_error


def _extract_zip(archive: zipfile.ZipFile, destination: Path) -> None:
    """Extract a runner zip without allowing members to escape the cache dir."""
    destination_root = destination.resolve()
    for member in archive.infolist():
        member_path = (destination / member.filename).resolve()
        if (
            member_path != destination_root
            and destination_root not in member_path.parents
        ):
            raise ValueError(f"unsafe runner zip member: {member.filename}")
    archive.extractall(destination)


def _extract_local_runner(
    root: Path,
    runner_type: str,
    runner_hash: str | None,
    contract_version: str | None = None,
) -> Path:
    """Extract a runner of the line contract_version selects from a GenVM tree.

    The tree is a prebuilt one (GENVM_PREBUILT_DIR) or an unpacked release.
    v0.3+ runners ship as .zip, the v0.2 legacy tree still ships .tar.
    """
    sub = (
        f"{runner_hash[:2]}/{runner_hash[2:]}"
        if runner_hash and runner_hash.lower() != "latest"
        else "*/*"
    )

    def find(runner_dirs: list[Path]) -> list[Path]:
        return sorted(
            hit
            for runners in runner_dirs
            for ext in RUNNER_ARCHIVE_EXTS
            for hit in runners.glob(f"{runner_type}/{sub}{ext}")
        )

    lines = _executor_lines(root)
    if lines is None:
        # Not a GenVM tree layout: one line, whatever runner dirs it has
        hits = find(sorted(d for d in root.glob("**/*runners*") if d.is_dir()))
        if not hits:
            raise FileNotFoundError(
                f"runner {runner_type}:{runner_hash} not under {root}"
            )
    else:
        _, runners = _select_line(root, lines, contract_version)
        hits = find([runners])
        if not hits:
            elsewhere = sorted(
                {
                    str(d.relative_to(root))
                    for _, d in lines
                    if d != runners and find([d])
                }
            )
            hint = f"; only {', '.join(elsewhere)} ships it" if elsewhere else ""
            raise FileNotFoundError(
                f"runner {runner_type}:{runner_hash} is not in "
                f"{runners.relative_to(root)} of {root}, the executor line GenVM "
                f"runs a contract declaring {contract_version or 'no version'} "
                f"on{hint}"
            )
    archive = hits[-1]
    # Exactly the archive's files: runner layers map every file here, and
    # extracted/, which older versions put on sys.path, holds bytecode caches
    dest = CACHE_DIR / "runners" / runner_type / (archive.parent.name + archive.stem)
    if not dest.exists():
        # Published by an atomic rename, as concurrent workers extract too
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(dir=dest.parent, prefix=f".{dest.name}."))
        try:
            if archive.suffix == ".zip":
                with zipfile.ZipFile(archive) as inner:
                    _extract_zip(inner, tmp)
            else:
                with tarfile.open(archive, "r:") as inner:
                    inner.extractall(tmp, filter="data")
            os.rename(tmp, dest)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            if not dest.is_dir():
                raise
    return dest


def _extract_release_tree(tarball_path: Path, version: str) -> Path:
    """Unpack a downloaded GenVM release tarball once (cached) into a local tree.

    genvm-manager ships the whole tree (bin/ lib/ runners/ executor/…), not a
    runner-only bundle, so we unpack it to a directory that looks exactly like a
    GENVM_PREBUILT_DIR and then resolve runners through the same globbing path.
    """
    tree = TREE_CACHE_DIR / version
    if (tree / ".extracted").exists():
        return tree
    if tree.exists():
        shutil.rmtree(tree)
    trees = TREE_CACHE_DIR
    trees.mkdir(parents=True, exist_ok=True)
    # Extract into a process-unique dir, mark it complete, then publish with an
    # atomic rename. Concurrent cold-cache extractions each use their own tmp and
    # race only on the final rename; the loser sees the winner's finished tree.
    tmp = Path(tempfile.mkdtemp(dir=trees, prefix=f".{version}."))
    try:
        with tarfile.open(tarball_path, "r:xz") as outer:
            outer.extractall(tmp, filter="data")
        (tmp / ".extracted").touch()
        os.replace(tmp, tree)
    except OSError:
        shutil.rmtree(tmp, ignore_errors=True)
        if (tree / ".extracted").exists():
            return tree  # another extraction published first
        raise
    return tree


def extract_runner(
    tarball_path: Path | None,
    runner_type: str,
    runner_hash: str | None = None,
    version: str | None = None,
    contract_version: str | None = None,
) -> Path:
    """Resolve a runner dir from a local prebuilt tree or a downloaded release,
    in the executor line contract_version selects."""
    tree = _genvm_tree(tarball_path, version)
    return _extract_local_runner(tree, runner_type, runner_hash, contract_version)


def _genvm_tree(tarball_path: Path | None, version: str | None) -> Path:
    """The prebuilt tree GENVM_PREBUILT_DIR names, else the unpacked release."""
    prebuilt = os.environ.get("GENVM_PREBUILT_DIR")
    if prebuilt:
        return Path(prebuilt)
    if tarball_path is None:
        raise ValueError("tarball_path is required unless GENVM_PREBUILT_DIR is set")
    if version is None:
        match = re.search(r"genvm-universal-(.+)\.tar\.xz", tarball_path.name)
        tree_version = match[1] if match else "unknown"
    else:
        tree_version = version
    return _extract_release_tree(tarball_path, tree_version)


def _check_major(tree: Path, contract_version: str | None) -> None:
    """Fail as the executor does, before any runner, when no line of ``tree``
    runs the major ``contract_version`` declares."""
    lines = _executor_lines(tree)
    if lines is not None:
        _select_line(tree, lines, contract_version)


@functools.cache
def _archive_from_dir(runner_id: str, directory: Path) -> runners.Archive:
    """An extracted runner; extractions never change, so it is read once."""
    files: dict[str, runners.Source] = {}
    for dirpath, _, filenames in os.walk(directory):
        for name in filenames:
            path = Path(dirpath, name)
            files[path.relative_to(directory).as_posix()] = path
    return runners.Archive(runner_id, files)


def contract_archive(contract_path: Path) -> runners.Archive:
    """The runner GenVM makes of a contract as gltest deploys it: a text file,
    or a package as ``compute_contract_code`` zips it.

    Its files are contents, not paths, so equal contracts share a root, as the
    temporary files of contracts deployed by contracts do.
    """
    package_root = _package_root(contract_path)
    if package_root is None:
        code = contract_path.read_bytes()
        return runners.text_contract_archive(code, code)
    if package_root != contract_path.parent:
        # Already in the packed layout, as glsim unpacks a deployed package
        files: dict[str, runners.Source] = {
            path.relative_to(package_root).as_posix(): path.read_bytes()
            for path in package_root.rglob("*")
            if path.is_file()
        }
        return runners.Archive(runners.CONTRACT_RUNNER, files)

    from gltest.artifacts.contract import compute_contract_code

    code = compute_contract_code(contract_path, package_root / "runner.json")
    assert isinstance(code, bytes)
    with zipfile.ZipFile(io.BytesIO(code)) as packed:
        files = {
            info.filename: packed.read(info)
            for info in packed.infolist()
            if not info.is_dir()
        }
    return runners.Archive(runners.CONTRACT_RUNNER, files)


def prepare_runner_root(
    contract_path: Path | None, version: str | None = None
) -> runner_root.RunnerRoot:
    """Apply a contract's runner actions in deterministic mode and materialize
    the files they map, from the executor line its version picks.

    Without a contract, the runners of an empty one on the latest py-genlayer.
    """
    if contract_path is None:
        contract_version = None
        contract = runners.text_contract_archive(_DEFAULT_CONTRACT, _DEFAULT_CONTRACT)
    else:
        contract_path = Path(contract_path)
        contract_version = parse_contract_version(contract_path)
        contract = contract_archive(contract_path)
    prebuilt = os.environ.get("GENVM_PREBUILT_DIR")
    release = None if prebuilt else _release_version(version)

    key = (_archive_key(contract), contract_version, release, prebuilt)
    cached = _prepared_roots.get(key)
    if cached is not None and all(map(os.path.isdir, cached.layers)):
        return cached

    tarball = None if release is None else download_artifacts(release)
    _check_major(_genvm_tree(tarball, release), contract_version)

    def resolve(runner_id: str) -> runners.Archive:
        name, _, runner_hash = runner_id.partition(":")
        # GenVM's debug mode resolves both to the newest
        if runner_hash == "test":
            runner_hash = "latest"
        try:
            directory = extract_runner(
                tarball, name, runner_hash, release, contract_version
            )
        except FileNotFoundError as e:
            raise runners.RunnerError(
                runners.MALFORMED, f"runner `{runner_id}` is not installed: {e}"
            ) from None
        # `latest` resolves to a hash, which names the extraction
        return _archive_from_dir(f"{name}:{directory.name}", directory)

    plan = runners.interpret(contract, resolve)
    interpreter = plan.start[0]
    if interpreter.partition(":")[0] != INTERPRETER_RUNNER:
        raise NotImplementedError(
            f"{contract_path}: its runners start {plan.start[1]} of {interpreter}; "
            f"direct mode runs only contracts that start {INTERPRETER_RUNNER}"
        )
    root = runner_root.materialize(plan, CACHE_DIR / "roots", interpreter=interpreter)
    _prepared_roots[key] = root
    return root


_prepared_roots: dict[tuple, runner_root.RunnerRoot] = {}
_DEFAULT_CONTRACT = b'# { "Depends": "py-genlayer:latest" }\n'
# What resolve_version() gave without a pin, resolved once per process
_latest_release: str | None = None


def _release_version(version: str | None) -> str:
    """``version``, else the release resolve_version() picks, asking the
    GitHub API at most once per process unless GENVM_VERSION pins one."""
    global _latest_release
    if version is not None:
        return version
    if os.environ.get(GENVM_VERSION_ENV):
        return resolve_version()
    if _latest_release is None:
        _latest_release = resolve_version()
    return _latest_release


def _archive_key(archive: runners.Archive) -> str:
    """Changes whenever a file of ``archive`` does."""
    digest = hashlib.sha256()
    for name in sorted(archive.files):
        source = archive.files[name]
        digest.update(name.encode() + b"\0")
        if isinstance(source, bytes):
            digest.update(hashlib.sha256(source).digest())
        else:
            stat = source.stat()
            digest.update(
                f"{os.path.abspath(source)}\0{stat.st_mtime_ns}\0{stat.st_size}".encode()
            )
    return digest.hexdigest()


def setup_sdk_paths(
    contract_path: Path | None = None,
    version: str | None = None,
) -> list[Path]:
    """Load a contract's runners, by default those of the latest py-genlayer,
    and put their libraries on sys.path.

    Returns the sys.path entries added. Inside an active VM context the
    runners' files and environment become visible too, see ``runner_root``.
    """
    if contract_path is not None and not Path(contract_path).exists():
        raise FileNotFoundError(f"Contract not found: {contract_path}")
    root = prepare_runner_root(contract_path, version)
    before = set(sys.path)
    runner_root.add_root(root)
    from .loader import apply_embeddings_mode

    apply_embeddings_mode()
    return [Path(p) for p in root.sys_path if p not in before]
