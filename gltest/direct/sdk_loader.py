"""
SDK version loader for direct test runner.

Handles downloading and extracting the correct genlayer-py-std version
based on contract header dependencies, similar to genvm-linter.
"""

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

RUNNER_TYPE = "py-genlayer"
STD_LIB_TYPE = "py-lib-genlayer-std"
CLOUDPICKLE_TYPE = "py-lib-cloudpickle"
EMBEDDINGS_TYPE = "py-lib-genlayer-embeddings"
PROTOBUF_TYPE = "py-lib-protobuf"


def parse_contract_header(contract_path: Path) -> dict[str, str]:
    """
    Parse contract file header to extract dependency hashes.

    Returns dict mapping dependency name to hash.
    """
    deps = {}
    with open(contract_path) as f:
        content = f.read(2000)

    pattern = r'"Depends":\s*"([^:]+):([^"]+)"'
    for match in re.finditer(pattern, content):
        name, hash_val = match.groups()
        deps[name] = hash_val

    return deps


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
    root: Path, runner_type: str, runner_hash: str | None
) -> Path:
    """Extract a runner from a local prebuilt GenVM tree (GENVM_PREBUILT_DIR); globs
    any *runners* dir so runners/ and executor/<ver>/legacy-runners/ both match.
    v0.3 runners ship as .zip, the v0.2 legacy tree still ships .tar."""
    sub = (
        f"{runner_hash[:2]}/{runner_hash[2:]}"
        if runner_hash and runner_hash.lower() != "latest"
        else "*/*"
    )
    hits = sorted(
        hit
        for ext in RUNNER_ARCHIVE_EXTS
        for hit in root.glob(f"**/*runners*/{runner_type}/{sub}{ext}")
    )
    if not hits:
        raise FileNotFoundError(f"runner {runner_type}:{runner_hash} not under {root}")
    archive = hits[-1]
    dest = (
        CACHE_DIR
        / "extracted"
        / "local"
        / runner_type
        / (archive.parent.name + archive.stem)
    )
    if not dest.exists():
        dest.mkdir(parents=True, exist_ok=True)
        try:
            if archive.suffix == ".zip":
                with zipfile.ZipFile(archive) as inner:
                    _extract_zip(inner, dest)
            else:
                with tarfile.open(archive, "r:") as inner:
                    inner.extractall(dest, filter="data")
        except Exception:
            shutil.rmtree(dest, ignore_errors=True)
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
) -> Path:
    """Resolve a runner dir from a local prebuilt tree or a downloaded release."""
    prebuilt = os.environ.get("GENVM_PREBUILT_DIR")
    if prebuilt:
        return _extract_local_runner(Path(prebuilt), runner_type, runner_hash)
    if tarball_path is None:
        raise ValueError("tarball_path is required unless GENVM_PREBUILT_DIR is set")
    if version is None:
        match = re.search(r"genvm-universal-(.+)\.tar\.xz", tarball_path.name)
        tree_version = match[1] if match else "unknown"
    else:
        tree_version = version
    tree = _extract_release_tree(tarball_path, tree_version)
    return _extract_local_runner(tree, runner_type, runner_hash)


def parse_runner_manifest(runner_dir: Path) -> dict[str, str]:
    """Parse runner.json to get transitive dependencies."""
    manifest_path = runner_dir / "runner.json"
    if not manifest_path.exists():
        return {}

    with open(manifest_path) as f:
        manifest = json.load(f)

    deps = {}
    seq = manifest.get("Seq", [])
    for item in seq:
        if "Depends" in item:
            dep = item["Depends"]
            if ":" in dep:
                name, hash_val = dep.split(":", 1)
                deps[name] = hash_val

    return deps


def setup_sdk_paths(
    contract_path: Path | None = None,
    version: str | None = None,
) -> list[Path]:
    """
    Setup sys.path with correct SDK versions for a contract.

    Returns list of paths added to sys.path.
    """
    contract_deps = {}
    if contract_path and contract_path.exists():
        contract_deps = parse_contract_header(contract_path)

    tarball: Path | None = None
    if not os.environ.get("GENVM_PREBUILT_DIR"):
        if version is None:
            version = resolve_version()
        tarball = download_artifacts(version)

    runner_hash = contract_deps.get(RUNNER_TYPE)
    runner_dir = extract_runner(tarball, RUNNER_TYPE, runner_hash, version)

    runner_deps = parse_runner_manifest(runner_dir)

    std_hash = runner_deps.get(STD_LIB_TYPE)
    std_dir: Path | None = None
    if std_hash:
        std_dir = extract_runner(tarball, STD_LIB_TYPE, std_hash, version)

    cloudpickle_hash = runner_deps.get(CLOUDPICKLE_TYPE)
    cloudpickle_dir: Path | None = None
    if cloudpickle_hash:
        cloudpickle_dir = extract_runner(
            tarball, CLOUDPICKLE_TYPE, cloudpickle_hash, version
        )

    embeddings_hash = contract_deps.get(EMBEDDINGS_TYPE)
    embeddings_dir: Path | None = None
    proto_dir: Path | None = None
    if embeddings_hash:
        embeddings_dir = extract_runner(
            tarball, EMBEDDINGS_TYPE, embeddings_hash, version
        )
        embeddings_deps = parse_runner_manifest(embeddings_dir)
        proto_hash = embeddings_deps.get(PROTOBUF_TYPE) or runner_deps.get(
            PROTOBUF_TYPE
        )
        if proto_hash:
            proto_dir = extract_runner(tarball, PROTOBUF_TYPE, proto_hash, version)

    added_paths = []

    # Helper to add path - tries both 'src' subdirectory and direct directory
    def add_sdk_path(sdk_dir: Path) -> None:
        src_path = sdk_dir / "src"
        path_to_add = src_path if src_path.exists() else sdk_dir

        if str(path_to_add) not in sys.path:
            sys.path.insert(0, str(path_to_add))
            added_paths.append(path_to_add)

    add_sdk_path(runner_dir)

    if std_dir:
        add_sdk_path(std_dir)

    if cloudpickle_dir:
        add_sdk_path(cloudpickle_dir)

    if embeddings_dir:
        add_sdk_path(embeddings_dir)

    if proto_dir:
        add_sdk_path(proto_dir)

    return added_paths
