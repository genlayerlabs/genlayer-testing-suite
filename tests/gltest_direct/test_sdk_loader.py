"""Unit tests for direct-runner GenVM version and artifact resolution."""

import io
import json
import sys
import tarfile
import urllib.error
import zipfile
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from gltest.direct import runner_root, sdk_loader
from gltest.direct.runners import RunnerError


class _FakeResponse:
    """Minimal context-manager stand-in for urllib's HTTP response."""

    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


class TestResolveVersion:
    """resolve_version() precedence: explicit > current release > cache fallback."""

    def test_env_var_takes_precedence(self, monkeypatch):
        monkeypatch.setenv(sdk_loader.GENVM_VERSION_ENV, "v1.2.3")
        monkeypatch.setattr(sdk_loader, "list_cached_versions", lambda: ["v0.2.16"])
        monkeypatch.setattr(sdk_loader, "_query_latest_version", lambda: "v0.9.9")

        assert sdk_loader.resolve_version() == "v1.2.3"

    def test_current_release_wins_over_stale_cached_version(self, monkeypatch):
        monkeypatch.delenv(sdk_loader.GENVM_VERSION_ENV, raising=False)
        monkeypatch.setattr(sdk_loader, "list_cached_versions", lambda: ["v0.2.16"])
        monkeypatch.setattr(sdk_loader, "_query_latest_version", lambda: "v0.6.0-rc3")

        assert sdk_loader.resolve_version() == "v0.6.0-rc3"

    def test_offline_falls_back_to_newest_cached_version(self, monkeypatch, capsys):
        monkeypatch.delenv(sdk_loader.GENVM_VERSION_ENV, raising=False)
        monkeypatch.setattr(sdk_loader, "list_cached_versions", lambda: ["v0.6.0-rc0"])

        def _offline():
            raise OSError("network down")

        monkeypatch.setattr(sdk_loader, "_query_latest_version", _offline)

        assert sdk_loader.resolve_version() == "v0.6.0-rc0"
        assert "checking the local cache" in capsys.readouterr().err

    def test_offline_without_cache_uses_current_fallback(self, monkeypatch):
        monkeypatch.delenv(sdk_loader.GENVM_VERSION_ENV, raising=False)
        monkeypatch.setattr(sdk_loader, "list_cached_versions", list)
        monkeypatch.setattr(sdk_loader, "_query_latest_version", lambda: None)

        assert sdk_loader.resolve_version() == sdk_loader.FALLBACK_VERSION

    def test_falls_back_to_latest_when_no_cache(self, monkeypatch):
        monkeypatch.delenv(sdk_loader.GENVM_VERSION_ENV, raising=False)
        monkeypatch.setattr(sdk_loader, "list_cached_versions", list)
        monkeypatch.setattr(sdk_loader, "_query_latest_version", lambda: "v0.9.9")

        assert sdk_loader.resolve_version() == "v0.9.9"

    def test_loads_resolve_the_latest_release_once(self, monkeypatch):
        monkeypatch.delenv(sdk_loader.GENVM_VERSION_ENV, raising=False)
        monkeypatch.setattr(sdk_loader, "_latest_release", None)
        queries = iter(["v0.9.9", "v1.0.0"])
        monkeypatch.setattr(sdk_loader, "_query_latest_version", lambda: next(queries))

        assert sdk_loader._release_version(None) == "v0.9.9"
        assert sdk_loader._release_version(None) == "v0.9.9"
        assert sdk_loader._release_version("v0.1.0") == "v0.1.0"
        monkeypatch.setenv(sdk_loader.GENVM_VERSION_ENV, "v0.2.0")
        assert sdk_loader._release_version(None) == "v0.2.0"


class TestQueryLatestVersionAuth:
    """The release lookup authenticates when a token is present."""

    def _capture(self, monkeypatch):
        seen = {}

        def fake_urlopen(req, *a, **k):
            seen["headers"] = dict(req.header_items())
            return _FakeResponse([])

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        return seen

    def test_sends_bearer_token(self, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "tok")
        seen = self._capture(monkeypatch)
        sdk_loader._query_latest_version()
        assert seen["headers"]["Authorization"] == "Bearer tok"

    def test_falls_back_to_gh_token(self, monkeypatch):
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.setenv("GH_TOKEN", "ghtok")
        seen = self._capture(monkeypatch)
        sdk_loader._query_latest_version()
        assert seen["headers"]["Authorization"] == "Bearer ghtok"

    def test_anonymous_without_token(self, monkeypatch):
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GH_TOKEN", raising=False)
        seen = self._capture(monkeypatch)
        sdk_loader._query_latest_version()
        assert "Authorization" not in seen["headers"]


class TestQueryLatestVersionTokenSafety:
    def test_token_not_forwarded_on_redirect(self, monkeypatch):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        seen = {}

        class Target(BaseHTTPRequestHandler):
            def do_GET(self):
                seen["target"] = self.headers.get("Authorization")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"[]")

            def log_message(self, format: str, *args: Any) -> None:
                pass

        target = HTTPServer(("127.0.0.1", 0), Target)

        class Origin(BaseHTTPRequestHandler):
            def do_GET(self):
                seen["origin"] = self.headers.get("Authorization")
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target.server_port}/x")
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:
                pass

        origin = HTTPServer(("127.0.0.1", 0), Origin)
        threads = [
            threading.Thread(target=s.serve_forever, daemon=True)
            for s in (origin, target)
        ]
        for t in threads:
            t.start()
        try:
            monkeypatch.setenv("GITHUB_TOKEN", "secret")
            monkeypatch.setattr(
                sdk_loader,
                "GITHUB_API_RELEASES",
                f"http://127.0.0.1:{origin.server_port}/releases",
            )
            sdk_loader._query_latest_version()
        finally:
            origin.shutdown()
            target.shutdown()
        assert seen["origin"] == "Bearer secret"
        assert seen["target"] is None


class TestQueryLatestVersionRejectedToken:
    def _urlopen(self, calls):
        releases = [
            {
                "tag_name": "v0.9.9",
                "prerelease": False,
                "assets": [{"name": "genvm-universal.tar.xz"}],
            }
        ]

        def fake(req, *a, **k):
            auth = dict(req.header_items()).get("Authorization")
            calls.append(auth)
            if auth:
                raise urllib.error.HTTPError(
                    req.full_url, 401, "Bad credentials", Message(), None
                )
            return _FakeResponse(releases)

        return fake

    def test_retries_anonymously_on_401(self, monkeypatch):
        calls = []
        monkeypatch.setenv("GITHUB_TOKEN", "bad")
        monkeypatch.setattr("urllib.request.urlopen", self._urlopen(calls))
        assert sdk_loader._query_latest_version() == "v0.9.9"
        assert calls == ["Bearer bad", None]

    def test_resolve_prefers_release_over_cache_on_401(self, monkeypatch):
        calls = []
        monkeypatch.delenv(sdk_loader.GENVM_VERSION_ENV, raising=False)
        monkeypatch.setenv("GITHUB_TOKEN", "bad")
        monkeypatch.setattr(sdk_loader, "list_cached_versions", lambda: ["v0.6.0-rc0"])
        monkeypatch.setattr("urllib.request.urlopen", self._urlopen(calls))
        assert sdk_loader.resolve_version() == "v0.9.9"

    def test_non_401_errors_are_not_retried(self, monkeypatch):
        calls = []
        monkeypatch.setenv("GITHUB_TOKEN", "tok")

        def fake(req, *a, **k):
            calls.append(1)
            raise urllib.error.HTTPError(
                req.full_url, 403, "rate limit", Message(), None
            )

        monkeypatch.setattr("urllib.request.urlopen", fake)
        with pytest.raises(urllib.error.HTTPError):
            sdk_loader._query_latest_version()
        assert len(calls) == 1


class TestGetLatestVersion:
    """get_latest_version() selects current RCs and skips unusable releases."""

    def test_skips_releases_without_a_bundle_asset(self, monkeypatch):
        releases = [
            {
                "tag_name": "v0.6.0-rc3",
                "prerelease": True,
                "assets": [{"name": sdk_loader.RUNNER_BUNDLE_ASSETS[0]}],
            },
            {
                "tag_name": "v0.2.16",
                "prerelease": False,
                "assets": [{"name": "genvm-universal.tar.xz"}],
            },
        ]
        monkeypatch.setattr(
            "urllib.request.urlopen", lambda *a, **k: _FakeResponse(releases)
        )

        assert sdk_loader.get_latest_version() == "v0.2.16"

    def test_accepts_renamed_runners_all_asset(self, monkeypatch):
        releases = [
            {
                "tag_name": "v0.3.0",
                "prerelease": False,
                "assets": [{"name": "genvm-runners-all.tar.xz"}],
            },
            {
                "tag_name": "v0.2.16",
                "prerelease": False,
                "assets": [{"name": "genvm-universal.tar.xz"}],
            },
        ]
        monkeypatch.setattr(
            "urllib.request.urlopen", lambda *a, **k: _FakeResponse(releases)
        )

        assert sdk_loader.get_latest_version() == "v0.3.0"

    def test_skips_drafts_and_assetless_releases(self, monkeypatch):
        releases = [
            {
                "tag_name": "v0.6.0-rc4",
                "prerelease": True,
                "draft": True,
                "assets": [{"name": sdk_loader.RUNNER_BUNDLE_ASSETS[0]}],
            },
            {
                "tag_name": "v0.6.0-rc3",
                "prerelease": True,
                "assets": [],
            },
            {
                "tag_name": "v0.2.16",
                "prerelease": False,
                "assets": [{"name": "genvm-universal.tar.xz"}],
            },
        ]
        monkeypatch.setattr(
            "urllib.request.urlopen", lambda *a, **k: _FakeResponse(releases)
        )

        assert sdk_loader.get_latest_version() == "v0.2.16"

    def test_uses_rc_when_no_stable_bundle_exists(self, monkeypatch):
        releases = [
            {
                "tag_name": "v0.6.0-rc3",
                "prerelease": True,
                "assets": [{"name": sdk_loader.RUNNER_BUNDLE_ASSETS[0]}],
            }
        ]
        monkeypatch.setattr(
            "urllib.request.urlopen", lambda *a, **k: _FakeResponse(releases)
        )
        assert sdk_loader.get_latest_version() == "v0.6.0-rc3"

    def test_returns_fallback_when_api_unreachable(self, monkeypatch, capsys):
        def _boom(*a, **k):
            raise OSError("network down")

        monkeypatch.setattr("urllib.request.urlopen", _boom)

        assert sdk_loader.get_latest_version() == sdk_loader.FALLBACK_VERSION
        assert "could not resolve latest GenVM version" in capsys.readouterr().err


class TestListCachedVersions:
    """list_cached_versions() orders versions numerically, newest first."""

    def test_orders_versions_numerically(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sdk_loader, "BUNDLE_CACHE_DIR", tmp_path / "bundles-v2")
        sdk_loader.BUNDLE_CACHE_DIR.mkdir()
        for version in ("v0.2.9", "v0.2.16", "v0.10.0"):
            (
                sdk_loader.BUNDLE_CACHE_DIR / f"genvm-universal-{version}.tar.xz"
            ).write_bytes(b"")

        assert sdk_loader.list_cached_versions() == ["v0.10.0", "v0.2.16", "v0.2.9"]

    def test_ignores_legacy_root_cache(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sdk_loader, "CACHE_DIR", tmp_path)
        monkeypatch.setattr(sdk_loader, "BUNDLE_CACHE_DIR", tmp_path / "bundles-v2")
        sdk_loader.BUNDLE_CACHE_DIR.mkdir()
        (tmp_path / "genvm-universal-v0.6.0-rc0.tar.xz").write_bytes(b"legacy")
        (sdk_loader.BUNDLE_CACHE_DIR / "genvm-universal-v0.6.0-rc3.tar.xz").write_bytes(
            b"current"
        )

        assert sdk_loader.list_cached_versions() == ["v0.6.0-rc3"]


class TestDownloadArtifacts:
    """download_artifacts() resolves whichever bundle asset a release ships."""

    @staticmethod
    def _http_404(url):
        return urllib.error.HTTPError(url, 404, "Not Found", Message(), None)

    def test_returns_cached_tarball_without_downloading(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sdk_loader, "CACHE_DIR", tmp_path)
        monkeypatch.setattr(sdk_loader, "BUNDLE_CACHE_DIR", tmp_path)
        cached = tmp_path / "genvm-universal-v0.2.16.tar.xz"
        cached.write_bytes(b"cached")

        def _fail(*a, **k):
            raise AssertionError("should not download a cached tarball")

        monkeypatch.setattr(sdk_loader, "_download_to", _fail)

        assert sdk_loader.download_artifacts("v0.2.16") == cached

    def test_uses_first_available_asset(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sdk_loader, "CACHE_DIR", tmp_path)
        monkeypatch.setattr(sdk_loader, "BUNDLE_CACHE_DIR", tmp_path)
        tried = []

        def _download(url, dest):
            tried.append(url)
            dest.write_bytes(b"bundle")

        monkeypatch.setattr(sdk_loader, "_download_to", _download)

        result = sdk_loader.download_artifacts("v0.3.0")

        assert result == tmp_path / "genvm-universal-v0.3.0.tar.xz"
        assert result.read_bytes() == b"bundle"
        assert tried == [
            f"{sdk_loader.GITHUB_RELEASES_URL}/download/v0.3.0/{sdk_loader.RUNNER_BUNDLE_ASSETS[0]}"
        ]

    def test_falls_back_to_old_asset_on_404(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sdk_loader, "CACHE_DIR", tmp_path)
        monkeypatch.setattr(sdk_loader, "BUNDLE_CACHE_DIR", tmp_path)
        tried = []

        def _download(url, dest):
            tried.append(url)
            # 404 every asset except the last so the loop walks the full list.
            if not url.endswith(sdk_loader.RUNNER_BUNDLE_ASSETS[-1]):
                raise self._http_404(url)
            dest.write_bytes(b"bundle")

        monkeypatch.setattr(sdk_loader, "_download_to", _download)

        result = sdk_loader.download_artifacts("v0.2.16")

        assert result.read_bytes() == b"bundle"
        assert [u.rsplit("/", 1)[-1] for u in tried] == list(
            sdk_loader.RUNNER_BUNDLE_ASSETS
        )

    def test_raises_when_no_asset_found(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sdk_loader, "CACHE_DIR", tmp_path)
        monkeypatch.setattr(sdk_loader, "BUNDLE_CACHE_DIR", tmp_path)

        def _download(url, dest):
            raise self._http_404(url)

        monkeypatch.setattr(sdk_loader, "_download_to", _download)

        try:
            sdk_loader.download_artifacts("v9.9.9")
        except FileNotFoundError as e:
            assert "v9.9.9" in str(e)
        else:
            raise AssertionError("expected FileNotFoundError")


class TestExtractLocalRunner:
    """Runner ZIP extraction cannot escape or poison the local cache."""

    @staticmethod
    def _runner_zip(root, members):
        archive = root / "runners" / "py-genlayer" / "ab" / "cd.zip"
        archive.parent.mkdir(parents=True)
        with zipfile.ZipFile(archive, mode="w") as bundle:
            for name, content in members.items():
                bundle.writestr(name, content)
        return archive

    def test_extracts_safe_runner_zip(self, monkeypatch, tmp_path):
        root = tmp_path / "prebuilt"
        self._runner_zip(root, {"runner.json": '{"Seq": []}'})
        monkeypatch.setattr(sdk_loader, "CACHE_DIR", tmp_path / "cache")

        extracted = sdk_loader._extract_local_runner(root, "py-genlayer", "abcd")

        assert (extracted / "runner.json").read_text() == '{"Seq": []}'

    def test_rejects_zip_traversal_and_removes_partial_cache(
        self, monkeypatch, tmp_path
    ):
        root = tmp_path / "prebuilt"
        self._runner_zip(root, {"../escape.py": "unsafe"})
        cache = tmp_path / "cache"
        monkeypatch.setattr(sdk_loader, "CACHE_DIR", cache)

        with pytest.raises(ValueError, match="unsafe runner zip member"):
            sdk_loader._extract_local_runner(root, "py-genlayer", "abcd")

        assert not (cache / "runners" / "py-genlayer" / "abcd").exists()
        assert not (cache / "runners" / "py-genlayer" / "escape.py").exists()


class TestPrepareRunnerRoot:
    """Runner graphs of a prebuilt tree, shaped like the shipped runners."""

    @staticmethod
    def _runner(tree, runner_id, action, files=None):
        name, runner_hash = runner_id.split(":")
        archive = tree / "runners" / name / runner_hash[:2] / f"{runner_hash[2:]}.zip"
        archive.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive, mode="w") as bundle:
            bundle.writestr("runner.json", json.dumps(action))
            for path, content in (files or {}).items():
                bundle.writestr(path, content)

    @pytest.fixture
    def tree(self, monkeypatch, tmp_path):
        tree = tmp_path / "prebuilt"
        self._runner(
            tree,
            "cpython:cp01",
            {
                "Seq": [
                    {"MapFile": {"file": "py/", "to": "/py/"}},
                    {"AddEnv": {"name": "PYTHONPATH", "val": "/py/std:/py/libs"}},
                    {
                        "When": {
                            "cond": "det",
                            "action": {"StartWasm": "cpython.det.wasm"},
                        }
                    },
                    {"When": {"cond": "!det", "action": {"StartWasm": "cpython.wasm"}}},
                ]
            },
            {
                "cpython.det.wasm": "",
                "cpython.wasm": "",
                "py/std/os.py": "",
                "py/libs/numpy/__init__.py": "wasm numpy",
            },
        )
        self._runner(
            tree,
            "py-genlayer:pg01",
            {
                "Seq": [
                    {
                        "With": {
                            "runner": "contract",
                            "action": {
                                "MapFile": {"file": "file", "to": "/contract.py"}
                            },
                        }
                    },
                    {"Depends": "py-lib-std:st01"},
                    {"Depends": "cpython:cp01"},
                ]
            },
        )
        self._runner(
            tree,
            "py-genlayer-multi:pm01",
            {
                "Seq": [
                    {
                        "With": {
                            "runner": "contract",
                            "action": {
                                "MapFile": {"file": "contract/", "to": "/contract/"}
                            },
                        }
                    },
                    {"Depends": "py-lib-std:st01"},
                    {"Depends": "cpython:cp01"},
                ]
            },
        )
        self._runner(
            tree,
            "py-lib-std:st01",
            {"MapFile": {"file": "/", "to": "/py/libs/"}},
            {"genlayer/__init__.py": "std"},
        )
        self._runner(
            tree,
            "py-lib-emb:em01",
            {
                "Seq": [
                    {"AddEnv": {"name": "MODELS", "val": ""}},
                    {"Depends": "models:mo01"},
                    {"Depends": "py-lib-std:st01"},
                    {"MapFile": {"file": "emb/", "to": "/py/libs/emb/"}},
                ]
            },
            {"emb/__init__.py": "emb"},
        )
        self._runner(
            tree,
            "models:mo01",
            {
                "Seq": [
                    {"MapFile": {"file": "model.json", "to": "/models/m/model.json"}},
                    {"AddEnv": {"name": "MODELS", "val": "/models/m:${MODELS}"}},
                ]
            },
            {"model.json": "{}"},
        )
        monkeypatch.setenv("GENVM_PREBUILT_DIR", str(tree))
        monkeypatch.setattr(sdk_loader, "CACHE_DIR", tmp_path / "cache")
        return tree

    def test_applies_the_dependency_graph(self, tree, tmp_path):
        contract = tmp_path / "c.py"
        contract.write_text(
            '# v0.4.0\n# {"Seq": [{"Depends": "py-lib-emb:latest"}, '
            '{"Depends": "py-genlayer:pg01"}]}\nsource\n'
        )

        root = sdk_loader.prepare_runner_root(contract)

        # The contract's own files, then the runners'
        own, shared = map(Path, root.layers)
        assert own.parent == shared.parent == tmp_path / "cache" / "roots"
        assert {p.name for p in own.iterdir()} == {"contract.py"}
        assert (own / "contract.py").read_text() == contract.read_text()
        assert (shared / "py/libs/genlayer/__init__.py").read_text() == "std"
        assert (shared / "py/libs/emb/__init__.py").read_text() == "emb"
        assert (shared / "models/m/model.json").read_text() == "{}"
        # cpython is the interpreter: host CPython replaces its files
        assert not (shared / "py/std").exists()
        assert not (shared / "py/libs/numpy").exists()
        assert root.env == {"MODELS": "/models/m:"}
        assert root.sys_path == (f"{shared}/py/libs",)
        assert sdk_loader.prepare_runner_root(contract) is root
        # Equal contents share the root, as temporary files of child deploys do
        copy = tmp_path / "copy.py"
        copy.write_text(contract.read_text())
        assert sdk_loader.prepare_runner_root(copy) is root
        # Other contents share only the runners' layer
        contract.write_text(contract.read_text() + "changed\n")
        changed = sdk_loader.prepare_runner_root(contract)
        assert changed.layers[0] != root.layers[0]
        assert changed.layers[1] == root.layers[1]
        assert (
            (Path(changed.layers[0]) / "contract.py").read_text().endswith("changed\n")
        )

    def test_package_maps_the_packed_files(self, tree, tmp_path):
        package = tmp_path / "pkg"
        (package / "sub").mkdir(parents=True)
        (package / "__init__.py").write_text("entry")
        (package / "other.py").write_text("other")
        (package / "sub" / "data.txt").write_text("data")
        (package / "runner.json").write_text('{"Depends": "py-genlayer-multi:pm01"}')

        root = sdk_loader.prepare_runner_root(package / "__init__.py")

        base = Path(root.layers[0])
        assert (base / "contract/__init__.py").read_text() == "entry"
        assert (base / "contract/other.py").read_text() == "other"
        assert (base / "contract/sub/data.txt").read_text() == "data"
        assert not (base / "contract/runner.json").exists()

    def test_packed_layout_maps_as_is(self, tree, tmp_path):
        packed = tmp_path / "packed"
        (packed / "contract").mkdir(parents=True)
        (packed / "contract" / "__init__.py").write_text("entry")
        (packed / "runner.json").write_text('{"Depends": "py-genlayer-multi:pm01"}')

        root = sdk_loader.prepare_runner_root(packed / "contract" / "__init__.py")

        assert (Path(root.layers[0]) / "contract/__init__.py").read_text() == "entry"

    def test_missing_runner_is_malformed(self, tree, tmp_path):
        contract = tmp_path / "c.py"
        contract.write_text('# {"Depends": "py-genlayer:zz99"}\n')
        with pytest.raises(RunnerError, match="py-genlayer:zz99` is not installed"):
            sdk_loader.prepare_runner_root(contract)

    def test_major_mismatch_comes_before_the_runners(self, tree, tmp_path):
        (tree / "executor" / "v0.4.0").mkdir(parents=True)
        contract = tmp_path / "c.py"
        contract.write_text('# v9.0.0\n# {"Depends": "py-genlayer:zz99"}\n')
        with pytest.raises(RunnerError) as error:
            sdk_loader.prepare_runner_root(contract)
        assert error.value.code == "invalid_contract major_mismatch"

    def test_only_python_contracts_run(self, tree, tmp_path):
        contract = tmp_path / "c.py"
        contract.write_text('# {"StartWasm": "file"}\n')
        with pytest.raises(NotImplementedError, match="start cpython"):
            sdk_loader.prepare_runner_root(contract)

    def test_setup_sdk_paths_puts_the_runner_libs_first(
        self, tree, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(sys, "path", list(sys.path))
        contract = tmp_path / "c.py"
        contract.write_text('# {"Depends": "py-genlayer:pg01"}\n')

        added = sdk_loader.setup_sdk_paths(contract)

        assert added == [Path(sys.path[0])]
        assert sys.path[0].endswith("/py/libs")
        runner_root.forget_paths(runner_root.paths_to_drop())

    def test_setup_sdk_paths_without_a_contract_loads_py_genlayer(
        self, tree, monkeypatch
    ):
        monkeypatch.setattr(sys, "path", list(sys.path))

        added = sdk_loader.setup_sdk_paths()

        assert (added[0] / "genlayer" / "__init__.py").read_text() == "std"
        runner_root.forget_paths(runner_root.paths_to_drop())

    def test_setup_sdk_paths_rejects_a_missing_contract(self, tree, tmp_path):
        with pytest.raises(FileNotFoundError, match=r"missing\.py"):
            sdk_loader.setup_sdk_paths(tmp_path / "missing.py")


class TestExtractReleaseTree:
    def test_replaces_an_incomplete_cached_extraction(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sdk_loader, "TREE_CACHE_DIR", tmp_path / "trees")
        version = "v0.6.0"
        stale_tree = tmp_path / "trees" / version
        stale_tree.mkdir(parents=True)
        (stale_tree / "partial-download").write_text("incomplete", encoding="utf-8")

        tarball = tmp_path / "bundle.tar.xz"
        payload = b"complete"
        with tarfile.open(tarball, "w:xz") as archive:
            info = tarfile.TarInfo("payload")
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))

        tree = sdk_loader._extract_release_tree(tarball, version)

        assert tree == stale_tree
        assert (tree / ".extracted").is_file()
        assert (tree / "payload").read_bytes() == payload
        assert not (tree / "partial-download").exists()


class TestContractVersion:
    """The GenVM version a contract declares, as GenVM's runner parser reads it."""

    @pytest.mark.parametrize(
        ("header", "version"),
        [
            ('# v0.4.0\n# { "Depends": "py-genlayer:latest" }\n', "v0.4.0"),
            ("#v0.2.0\n", "v0.2.0"),
            ("// v1.2.3\n", "v1.2.3"),
            ("-- v0.1.0\n", "v0.1.0"),
            ('# { "Depends": "py-genlayer:latest" }\n', None),
            # The header must start the file
            ("\n# v0.4.0\n", None),
            ("import genlayer\n", None),
        ],
    )
    def test_single_file_first_comment_line(self, tmp_path, header, version):
        contract = tmp_path / "contract.py"
        contract.write_text(header + "import genlayer as gl\n", encoding="utf-8")

        assert sdk_loader.parse_contract_version(contract) == version

    def test_package_version_file_beside_runner_json(self, tmp_path):
        (tmp_path / "runner.json").write_text("{}", encoding="utf-8")
        (tmp_path / "version").write_text("v0.4.0\n", encoding="utf-8")
        init = tmp_path / "__init__.py"
        init.write_text("# v9.9.9\n", encoding="utf-8")

        assert sdk_loader.parse_contract_version(init) == "v0.4.0"

    def test_runner_json_two_levels_up_is_not_a_package(self, tmp_path):
        (tmp_path / "runner.json").write_text("{}", encoding="utf-8")
        (tmp_path / "foo").mkdir()
        init = tmp_path / "foo" / "__init__.py"
        init.write_text("# v9.9.9\n", encoding="utf-8")

        assert sdk_loader.parse_contract_version(init) == "v9.9.9"

    def test_gpy_package_version_file(self, tmp_path):
        (tmp_path / "runner.json").write_text("{}", encoding="utf-8")
        (tmp_path / "version").write_text("v0.4.0", encoding="utf-8")
        init = tmp_path / "__init__.gpy"
        init.write_text("# v9.9.9\n", encoding="utf-8")

        assert sdk_loader.parse_contract_version(init) == "v0.4.0"

    def test_packed_package_version_file_at_archive_root(self, tmp_path):
        (tmp_path / "runner.json").write_text("{}", encoding="utf-8")
        (tmp_path / "version").write_text("v0.4.0", encoding="utf-8")
        (tmp_path / "contract").mkdir()
        init = tmp_path / "contract" / "__init__.py"
        init.write_text("import genlayer\n", encoding="utf-8")

        assert sdk_loader.parse_contract_version(init) == "v0.4.0"

    def test_package_without_version_file_takes_the_default(self, tmp_path):
        (tmp_path / "runner.json").write_text("{}", encoding="utf-8")
        init = tmp_path / "__init__.py"
        init.write_text("# v9.9.9\n", encoding="utf-8")

        assert sdk_loader.parse_contract_version(init) is None


class TestExecutorLineSelection:
    """A contract's version line picks the executor line, and so its runners."""

    @staticmethod
    def _runner(directory, runner_hash, ext):
        archive = (
            directory / "py-genlayer" / runner_hash[:2] / f"{runner_hash[2:]}{ext}"
        )
        archive.parent.mkdir(parents=True)
        if ext == ".zip":
            with zipfile.ZipFile(archive, mode="w") as bundle:
                bundle.writestr("line", directory.parent.name)
        else:
            with tarfile.open(archive, mode="w") as bundle:
                payload = directory.parent.name.encode()
                info = tarfile.TarInfo("line")
                info.size = len(payload)
                bundle.addfile(info, io.BytesIO(payload))

    @pytest.fixture
    def tree(self, monkeypatch, tmp_path):
        """Lines as a prebuilt GenVM tree lays them out: the newest one owns
        runners/, older ones keep theirs in executor/<version>/legacy-runners."""
        root = tmp_path / "tree"
        (root / "executor" / "v2.1.0" / "bin").mkdir(parents=True)
        self._runner(root / "runners", "aanew", ".zip")
        self._runner(root / "executor" / "v1.5.0" / "legacy-runners", "aaold", ".tar")
        self._runner(root / "executor" / "v1.2.0" / "legacy-runners", "aaolder", ".tar")
        self._runner(root / "executor" / "v1.5.0" / "legacy-runners", "bbold", ".tar")
        monkeypatch.setattr(sdk_loader, "CACHE_DIR", tmp_path / "cache")
        return root

    @staticmethod
    def _line(extracted):
        return (extracted / "line").read_text()

    @pytest.mark.parametrize("version", [None, "v2.0.0", "v2.9.9", "v*.*.*", "vx"])
    def test_newest_line_for_its_major_or_no_major(self, tree, version):
        extracted = sdk_loader._extract_local_runner(
            tree, "py-genlayer", "aanew", version
        )

        assert self._line(extracted) == "tree"

    def test_older_major_routes_to_its_newest_line(self, tree):
        extracted = sdk_loader._extract_local_runner(
            tree, "py-genlayer", "bbold", "v1.0.0"
        )

        assert self._line(extracted) == "v1.5.0"

    def test_runners_of_other_lines_are_not_visible(self, tree):
        # GenVM runs the newest line, whose runner set lacks this hash
        with pytest.raises(FileNotFoundError, match="aaold"):
            sdk_loader._extract_local_runner(tree, "py-genlayer", "aaold", "v2.0.0")
        with pytest.raises(FileNotFoundError, match="aanew"):
            sdk_loader._extract_local_runner(tree, "py-genlayer", "aanew", "v1.0.0")

    def test_major_the_bundle_does_not_ship_is_a_major_mismatch(self, tree):
        # The manager runs it on the newest line, whose executor rejects it
        with pytest.raises(RunnerError, match=r"v3\.0\.0.*major 3.*major 2") as error:
            sdk_loader._extract_local_runner(tree, "py-genlayer", "aanew", "v3.0.0")
        assert error.value.code == "invalid_contract major_mismatch"

    def test_tree_without_line_layout_is_searched_whole(self, monkeypatch, tmp_path):
        root = tmp_path / "flat"
        self._runner(root / "some" / "runners", "aanew", ".zip")
        monkeypatch.setattr(sdk_loader, "CACHE_DIR", tmp_path / "cache")

        extracted = sdk_loader._extract_local_runner(
            root, "py-genlayer", "aanew", "v0.4.0"
        )

        assert self._line(extracted) == "some"


class TestReleaseTreeLines:
    """Lines as a GenVM release tree ships them: runners/ serves the current
    lines, and executor/ names only the legacy line with its own runners."""

    @pytest.fixture
    def tree(self, monkeypatch, tmp_path):
        root = tmp_path / "release"
        TestExecutorLineSelection._runner(root / "runners", "kznew", ".zip")
        TestExecutorLineSelection._runner(
            root / "executor" / "v0.2.17" / "legacy-runners", "13old", ".tar"
        )
        monkeypatch.setattr(sdk_loader, "CACHE_DIR", tmp_path / "cache")
        return root

    @pytest.mark.parametrize("version", [None, "v0.1.0", "v0.2.0", "v0.4.0"])
    def test_every_major_0_contract_runs_on_the_current_runners(self, tree, version):
        extracted = sdk_loader._extract_local_runner(
            tree, "py-genlayer", "kznew", version
        )

        assert (extracted / "line").read_text() == "release"

    def test_major_of_the_current_runners_is_not_taken_from_legacy_lines(self, tree):
        # Nothing names the major runners/ serves, so it may well be 1
        extracted = sdk_loader._extract_local_runner(
            tree, "py-genlayer", "kznew", "v1.0.0"
        )

        assert (extracted / "line").read_text() == "release"

    def test_missing_runner_names_the_line_that_has_it(self, tree):
        with pytest.raises(FileNotFoundError, match=r"v0\.2\.17"):
            sdk_loader._extract_local_runner(tree, "py-genlayer", "13old", "v0.2.0")


class TestPrebuiltTreeLines:
    def test_lines_sharing_runners_all_serve_their_majors(self, monkeypatch, tmp_path):
        root = tmp_path / "prebuilt"
        for line in ("v3.0.0", "v4.0.0-rc1", "vendor"):
            (root / "executor" / line / "bin").mkdir(parents=True)
        TestExecutorLineSelection._runner(root / "runners", "aanew", ".zip")
        TestExecutorLineSelection._runner(
            root / "executor" / "v2.0.0" / "legacy-runners", "aaold", ".tar"
        )
        monkeypatch.setattr(sdk_loader, "CACHE_DIR", tmp_path / "cache")

        for version in ("v3.1.0", "v4.0.0"):
            extracted = sdk_loader._extract_local_runner(
                root, "py-genlayer", "aanew", version
            )
            assert (extracted / "line").read_text() == "prebuilt"
        with pytest.raises(RunnerError, match=r"major 5.*major 4"):
            sdk_loader._extract_local_runner(root, "py-genlayer", "aanew", "v5.0.0")

    @pytest.mark.parametrize(
        "lines", [("v0.3.0-rc2", "v0.3.0-rc11"), ("v0.3.0", "v0.3.0-rc11")]
    )
    def test_lines_differing_in_prerelease_only_are_rejected(
        self, monkeypatch, tmp_path, lines
    ):
        # The manager orders lines without the prerelease and refuses a
        # manifest with 2 of one major.minor.patch
        root = tmp_path / "prebuilt"
        for line in lines:
            TestExecutorLineSelection._runner(
                root / "executor" / line / "legacy-runners", "aaold", ".tar"
            )
        monkeypatch.setattr(sdk_loader, "CACHE_DIR", tmp_path / "cache")

        with pytest.raises(ValueError, match="differ in prerelease only"):
            sdk_loader._extract_local_runner(root, "py-genlayer", "aaold", "v0.3.0")


class TestEmbeddingsSelection:
    """A marker beats --embeddings, which beats GLTEST_EMBEDDINGS."""

    TESTS = """
        import pytest
        from gltest.direct.loader import embeddings_mode

        def test_default(direct_vm):
            print("mode", embeddings_mode(direct_vm))

        @pytest.mark.embeddings("mock")
        def test_marked_mock(direct_vm):
            assert embeddings_mode(direct_vm) == "mock"

        @pytest.mark.embeddings("real")
        def test_marked_real(direct_vm):
            assert embeddings_mode(direct_vm) == "real"
    """

    @pytest.mark.parametrize(
        ("args", "env", "mode"),
        [
            ([], None, "real"),
            ([], "mock", "mock"),
            (["--embeddings", "mock"], None, "mock"),
            (["--embeddings", "real"], "mock", "real"),
        ],
    )
    def test_option_beats_env_beats_default(
        self, pytester, monkeypatch, args, env, mode
    ):
        from gltest.direct.loader import EMBEDDINGS_ENV

        if env is None:
            monkeypatch.delenv(EMBEDDINGS_ENV, raising=False)
        else:
            monkeypatch.setenv(EMBEDDINGS_ENV, env)
        pytester.makepyfile(self.TESTS)
        result = pytester.runpytest("-s", *args)
        result.assert_outcomes(passed=3)
        result.stdout.fnmatch_lines([f"*mode {mode}*"])

    def test_bad_marker(self, pytester):
        pytester.makepyfile("""
            import pytest

            @pytest.mark.embeddings("fake")
            def test_it(direct_vm):
                pass
            """)
        result = pytester.runpytest()
        result.assert_outcomes(errors=1)
        result.stdout.fnmatch_lines(["*real, mock*"])
