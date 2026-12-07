"""The materialized VM filesystem and its scoped path and environment view."""

import builtins
import errno
import json
import os
import stat
import sys
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

import pytest

from gltest.direct import runner_root, runners
from gltest.direct.runners import Archive

INTERPRETER = "cpython:1"


def _read(path: str, mode: str = "r") -> str | bytes:
    with open(path, mode) as f:
        return f.read()


def _plan(tmp_path: Path, files: dict[str, bytes], env: dict[str, str]) -> runners.Plan:
    """A contract whose files land under /data, started by an interpreter
    runner that maps /py/std and sets ``env``."""
    sources = {}
    for name, content in files.items():
        path = tmp_path / "src" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        sources[name] = path
    interpreter = Archive(
        INTERPRETER,
        {
            "runner.json": json.dumps(
                {
                    "Seq": [
                        {"MapFile": {"file": "std/", "to": "/py/std/"}},
                        *({"AddEnv": {"name": k, "val": v}} for k, v in env.items()),
                        {"StartWasm": "py.wasm"},
                    ]
                }
            ).encode(),
            "std/os.py": b"wasm stdlib",
            "py.wasm": b"",
        },
    )
    top = Archive(
        "contract",
        {
            "runner.json": json.dumps(
                {
                    "Seq": [
                        {"MapFile": {"file": "d/", "to": "/data/"}},
                        {"MapFile": {"file": "lib/", "to": "/py/libs/"}},
                        {"MapFile": {"file": "inline", "to": "/inline"}},
                        {"Depends": INTERPRETER},
                    ]
                }
            ).encode(),
            "inline": b"bytes",
            **sources,
        },
    )
    return runners.interpret(top, lambda _: interpreter)


@pytest.fixture
def root(tmp_path) -> runner_root.RunnerRoot:
    plan = _plan(
        tmp_path,
        {"d/x.txt": b"x", "d/sub/y.txt": b"y", "lib/mod_in_root.py": b"V = 1\n"},
        {
            "PYTHONHOME": "/py/std",
            "PYTHONPATH": "/py/std:/py/libs:relative",
            "GLTEST_ROOT_PROBE": "/data/x.txt:${PYTHONHOME}",
        },
    )
    return runner_root.materialize(plan, tmp_path / "roots", interpreter=INTERPRETER)


class TestMaterialize:
    def test_layout(self, root, tmp_path):
        base = Path(root.layers[0])
        assert (base / "data/x.txt").is_symlink()
        assert (base / "data/x.txt").resolve() == tmp_path / "src/d/x.txt"
        assert (base / "inline").read_bytes() == b"bytes"
        # The interpreter's own files: host CPython stands in for them
        assert not (base / "py/std").exists()
        assert root.top == {"data", "py", "inline"}

    def test_sys_path_and_env(self, root):
        assert root.sys_path == (root.layers[0] + "/py/libs",)
        assert root.env == {"GLTEST_ROOT_PROBE": "/data/x.txt:/py/std"}

    def test_same_files_share_a_root(self, root, tmp_path):
        again = _plan(
            tmp_path,
            {"d/x.txt": b"x", "d/sub/y.txt": b"y", "lib/mod_in_root.py": b"V = 1\n"},
            {},
        )
        assert (
            runner_root.materialize(
                again, tmp_path / "roots", interpreter=INTERPRETER
            ).layers[0]
            == root.layers[0]
        )
        assert [p.name for p in (tmp_path / "roots").iterdir()] == [
            Path(root.layers[0]).name
        ]

    def test_a_concurrent_publish_wins(self, tmp_path, monkeypatch):
        plan = _plan(tmp_path, {"d/x.txt": b"x"}, {})
        real_rename = os.rename

        def rename_after_other_worker(src, dst):
            Path(dst).mkdir()
            (Path(dst) / "theirs").touch()
            real_rename(src, dst)

        monkeypatch.setattr(os, "rename", rename_after_other_worker)
        root = runner_root.materialize(
            plan, tmp_path / "roots", interpreter=INTERPRETER
        )
        assert (Path(root.layers[0]) / "theirs").exists()
        assert [p.name for p in (tmp_path / "roots").iterdir()] == [
            Path(root.layers[0]).name
        ]


class TestActivation:
    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch):
        monkeypatch.setattr(sys, "path", list(sys.path))
        monkeypatch.delenv("GLTEST_ROOT_PROBE", raising=False)
        yield
        # What a VM's deactivation would drop
        runner_root.forget_paths(set(runner_root._unscoped_paths))

    def test_paths_translate_only_while_active(self, root):
        real_open, real_stat = builtins.open, os.stat
        with runner_root.activation():
            runner_root.add_root(root)
            assert _read("/data/x.txt") == "x"
            assert _read("/data/sub/y.txt", "rb") == b"y"
            assert Path("/data/sub/y.txt").read_text() == "y"
            assert os.path.isfile("/data/x.txt") and os.path.isdir("/data/sub")
            assert os.path.exists(b"/data/x.txt")
            assert sorted(os.listdir("/data")) == ["sub", "x.txt"]
            assert sorted(e.name for e in os.scandir("/data/")) == ["sub", "x.txt"]
            assert sorted(p.name for p in Path("/data").iterdir()) == ["sub", "x.txt"]
            assert os.stat("/data/./sub/../x.txt").st_size == 1
            assert os.access("/inline", os.R_OK)
            fd = os.open("/inline", os.O_RDONLY)
            assert os.read(fd, 5) == b"bytes"
            os.close(fd)
            # Not mapped, or not absolute: the host's
            assert os.path.isdir("/proc")
            assert not os.path.exists("data/x.txt")
        assert not os.path.exists("/data/x.txt")
        assert builtins.open is real_open
        assert os.stat is real_stat

    def test_env_overlays_os_environ_while_active(self, root, monkeypatch):
        monkeypatch.setenv("PYTHONPATH", "host")
        with runner_root.activation():
            runner_root.add_root(root)
            assert os.environ["GLTEST_ROOT_PROBE"] == "/data/x.txt:/py/std"
            assert os.environ["PYTHONPATH"] == "host"
        assert "GLTEST_ROOT_PROBE" not in os.environ

    def test_host_value_comes_back(self, root, monkeypatch):
        monkeypatch.setenv("GLTEST_ROOT_PROBE", "host")
        with runner_root.activation():
            runner_root.add_root(root)
            assert os.environ["GLTEST_ROOT_PROBE"] != "host"
        assert os.environ["GLTEST_ROOT_PROBE"] == "host"

    def test_sys_path_comes_from_pythonpath(self, root):
        with runner_root.activation():
            runner_root.add_root(root)
            assert sys.path[0] == root.layers[0] + "/py/libs"
            assert runner_root.paths_to_drop() == {root.layers[0] + "/py/libs"}
            import mod_in_root  # pyright: ignore[reportMissingImports]

            assert mod_in_root.V == 1
            assert sys.dont_write_bytecode
            runner_root.forget_paths(runner_root.paths_to_drop())
        sys.modules.pop("mod_in_root")
        assert not (Path(root.layers[0]) / "py/libs/__pycache__").exists()

    def test_vm_files_are_read_only(self, root):
        with runner_root.activation():
            runner_root.add_root(root)
            for mode in ("w", "a", "r+", "x", "wb"):
                with pytest.raises(OSError) as error:
                    _read("/data/x.txt", mode)
                assert error.value.errno == errno.EROFS
            with pytest.raises(OSError):
                _read("/data/x.txt", "a")
            with pytest.raises(OSError):
                os.open("/data/x.txt", os.O_WRONLY)
            # A path the roots lack is the host's
            assert not os.path.exists("/data/new.txt")
        assert (Path(root.layers[0]) / "data/x.txt").read_text() == "x"

    def test_vm_files_are_regular_files(self, root):
        with runner_root.activation():
            runner_root.add_root(root)
            assert not os.path.islink("/data/x.txt")
            assert os.path.realpath("/data/sub/../x.txt") == "/data/x.txt"
            assert Path("/data/x.txt").resolve() == Path("/data/x.txt")
            with os.scandir("/data") as entries:
                by_name = {e.name: e for e in entries}
            assert by_name["x.txt"].path == "/data/x.txt"
            assert by_name["x.txt"].is_file() and not by_name["x.txt"].is_symlink()
            assert by_name["sub"].is_dir()
            assert [Path(d).as_posix() for d, _, _ in os.walk("/data")] == [
                "/data",
                "/data/sub",
            ]
            # A file is not a directory
            with pytest.raises(NotADirectoryError):
                _read("/data/x.txt/")

    def test_patches_made_before_activation_stay(self, root):
        with (
            patch("builtins.open", mock_open(read_data="mocked")),
            runner_root.activation(),
        ):
            runner_root.add_root(root)
            assert _read("/data/x.txt") == "mocked"

    def test_nested_activation_hands_its_paths_to_the_outer(self, root, tmp_path):
        other = runner_root.materialize(
            _plan(
                tmp_path / "o", {"lib/other_mod.py": b""}, {"PYTHONPATH": "/py/libs"}
            ),
            tmp_path / "roots",
            interpreter=INTERPRETER,
        )
        with runner_root.activation():
            runner_root.add_root(root)
            with runner_root.activation():
                runner_root.add_root(root)
                runner_root.add_root(other)
                assert runner_root.nested()
                assert runner_root.paths_to_drop() == set()
            assert not runner_root.nested()
            assert runner_root.paths_to_drop() == {
                root.layers[0] + "/py/libs",
                other.layers[0] + "/py/libs",
            }
            runner_root.forget_paths(runner_root.paths_to_drop())

    def test_running_contract_wins_over_later_loads(self, tmp_path):
        first = runner_root.materialize(
            _plan(
                tmp_path / "a", {"d/f": b"first", "d/only-first": b""}, {"K": "first"}
            ),
            tmp_path / "roots",
            interpreter=INTERPRETER,
        )
        second = runner_root.materialize(
            _plan(tmp_path / "b", {"d/f": b"second"}, {"K": "second"}),
            tmp_path / "roots",
            interpreter=INTERPRETER,
        )
        with runner_root.activation():
            runner_root.add_root(first)
            runner_root.add_root(second)
            assert _read("/data/f") == "second"
            assert os.environ["K"] == "second"
            # Test code sees the files of every loaded contract
            assert os.path.exists("/data/only-first")
            with runner_root.use_root(first):
                # A contract it deploys loads behind it
                runner_root.add_root(second)
                assert _read("/data/f") == "first"
                assert os.environ["K"] == "first"
            assert _read("/data/f") == "second"
        assert "K" not in os.environ

    def test_running_contract_sees_only_its_own_root(self, tmp_path):
        mine = runner_root.materialize(
            _plan(tmp_path / "a", {"d/own.txt": b"A"}, {"MINE": "a"}),
            tmp_path / "roots",
            interpreter=INTERPRETER,
        )
        theirs = runner_root.materialize(
            _plan(tmp_path / "b", {"d/secret.txt": b"B"}, {"THEIRS": "b"}),
            tmp_path / "roots",
            interpreter=INTERPRETER,
        )
        with runner_root.activation():
            runner_root.add_root(mine)
            runner_root.add_root(theirs)
            with runner_root.use_root(mine):
                with pytest.raises(FileNotFoundError):
                    _read("/data/secret.txt")
                assert not os.path.exists("/data/secret.txt")
                assert "THEIRS" not in os.environ
                assert os.environ["MINE"] == "a"
                assert os.listdir("/data") == ["own.txt"]
            assert os.environ["THEIRS"] == "b"
        assert "MINE" not in os.environ and "THEIRS" not in os.environ

    def test_missing_vm_path_never_reaches_the_host(self, root):
        host_open = mock_open(read_data="host")
        host_os_open = MagicMock(return_value=0)
        with (
            patch("builtins.open", host_open),
            patch("os.open", host_os_open),
            runner_root.activation(),
        ):
            runner_root.add_root(root)
            for mode in ("w", "a", "x", "r+"):
                with pytest.raises(OSError) as error:
                    _read("/data/new.txt", mode)
                assert error.value.errno == errno.EROFS
            with pytest.raises(OSError) as error:
                os.open("/data/new.txt", os.O_WRONLY | os.O_CREAT)
            assert error.value.errno == errno.EROFS
            with pytest.raises(FileNotFoundError):
                _read("/data/new.txt")
            with pytest.raises(FileNotFoundError):
                os.open("/data/new.txt", os.O_RDONLY)
            with pytest.raises(FileNotFoundError):
                os.listdir("/data/no-dir")
            with pytest.raises(FileNotFoundError):
                os.scandir(b"/data/no-dir")
            assert not os.access("/data/new.txt", os.R_OK)
            assert not os.path.exists("/data/new.txt")
            # The rest of the host stays the host's
            assert _read("/elsewhere") == "host"
        host_open.assert_called_once()
        host_os_open.assert_not_called()

    def test_empty_nested_activation_leaves_the_outer_frame(self, root):
        with runner_root.activation():
            with runner_root.activation():
                pass
            runner_root.add_root(root)
            assert _read("/data/x.txt") == "x"
            runner_root.forget_paths(runner_root.paths_to_drop())
        assert runner_root._frames == []
        assert "GLTEST_ROOT_PROBE" not in os.environ

    def test_nested_activation_restores_the_outer_view(self, root, tmp_path):
        other = runner_root.materialize(
            _plan(tmp_path / "o", {"d/x.txt": b"other"}, {"GLTEST_ROOT_PROBE": "o"}),
            tmp_path / "roots",
            interpreter=INTERPRETER,
        )
        with runner_root.activation():
            runner_root.add_root(root)
            with runner_root.activation():
                runner_root.add_root(other)
                assert _read("/data/x.txt") == "other"
            assert _read("/data/x.txt") == "x"
            assert os.environ["GLTEST_ROOT_PROBE"] == "/data/x.txt:/py/std"

    def test_without_activation_only_sys_path_changes(self, root):
        runner_root.add_root(root)
        assert sys.path[0] == root.layers[0] + "/py/libs"
        assert "GLTEST_ROOT_PROBE" not in os.environ
        assert not os.path.exists("/data/x.txt")
        # Dropped when the next VM context ends
        with runner_root.activation():
            assert runner_root.paths_to_drop() == {root.layers[0] + "/py/libs"}
            runner_root.forget_paths(runner_root.paths_to_drop())


class TestLayers:
    """The contract's own files over the files of the runners it uses."""

    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch):
        monkeypatch.setattr(sys, "path", list(sys.path))
        yield
        runner_root.forget_paths(set(runner_root._unscoped_paths))

    @staticmethod
    def _root(tmp_path: Path, own: bytes) -> runner_root.RunnerRoot:
        lib = Archive(
            "lib:1",
            {
                "runner.json": json.dumps(
                    {"MapFile": {"file": "src/", "to": "/py/libs/"}}
                ).encode(),
                "src/shared_mod.py": b"S = 1\n",
                "src/pkg/a.txt": b"a",
            },
        )
        interpreter = Archive(
            INTERPRETER,
            {
                "runner.json": json.dumps(
                    {
                        "Seq": [
                            {"AddEnv": {"name": "PYTHONPATH", "val": "/py/libs"}},
                            {"StartWasm": "py.wasm"},
                        ]
                    }
                ).encode(),
                "py.wasm": b"",
            },
        )
        top = Archive(
            "contract",
            {
                "runner.json": json.dumps(
                    {
                        "Seq": [
                            {"MapFile": {"file": "mine", "to": "/py/libs/pkg/b.txt"}},
                            {"Depends": "lib:1"},
                            {"Depends": INTERPRETER},
                        ]
                    }
                ).encode(),
                "mine": own,
            },
        )
        plan = runners.interpret(top, {a.id: a for a in (lib, interpreter)}.__getitem__)
        return runner_root.materialize(
            plan, tmp_path / "roots", interpreter=INTERPRETER
        )

    def test_directories_merge_across_layers(self, tmp_path):
        first = self._root(tmp_path, b"one")
        second = self._root(tmp_path, b"two")
        assert first.layers[1] == second.layers[1]
        assert first.sys_path == (
            f"{first.layers[0]}/py/libs",
            f"{first.layers[1]}/py/libs",
        )

        with runner_root.activation():
            runner_root.add_root(first)
            assert sorted(os.listdir("/py/libs/pkg")) == ["a.txt", "b.txt"]
            with os.scandir("/py/libs/pkg") as entries:
                assert sorted(e.path for e in entries) == [
                    "/py/libs/pkg/a.txt",
                    "/py/libs/pkg/b.txt",
                ]
            assert sorted(str(p) for p in Path("/py/libs").glob("**/*.txt")) == [
                "/py/libs/pkg/a.txt",
                "/py/libs/pkg/b.txt",
            ]
            assert _read("/py/libs/pkg/b.txt") == "one"
            with runner_root.use_root(second):
                assert _read("/py/libs/pkg/b.txt") == "two"
            import shared_mod  # pyright: ignore[reportMissingImports]

            assert shared_mod.S == 1
        sys.modules.pop("shared_mod")

    def test_files_look_regular_and_read_only(self, tmp_path):
        root = self._root(tmp_path, b"one")
        with runner_root.activation():
            runner_root.add_root(root)
            assert not Path("/py/libs/pkg/a.txt").is_symlink()
            assert stat.S_ISREG(
                os.stat("/py/libs/pkg/a.txt", follow_symlinks=False).st_mode
            )
            assert os.access("/py/libs/pkg/a.txt", os.R_OK)
            assert not os.access("/py/libs/pkg/a.txt", os.W_OK)
            with pytest.raises(OSError):
                Path("/py/libs/pkg/a.txt").write_text("x")

    def test_bytecode_goes_to_the_prefix(self, tmp_path):
        root = self._root(tmp_path, b"one")
        prefix = tmp_path / "pycache"
        with runner_root.activation(str(prefix)):
            runner_root.add_root(root)
            import shared_mod  # pyright: ignore[reportMissingImports]

            assert shared_mod.S == 1
            assert sys.pycache_prefix == str(prefix)
        sys.modules.pop("shared_mod")
        assert not list(Path(root.layers[1]).rglob("__pycache__"))
        assert list(prefix.rglob("shared_mod*.pyc"))
