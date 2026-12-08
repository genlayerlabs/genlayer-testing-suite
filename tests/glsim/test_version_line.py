"""glsim runs a contract on the executor line its version line names."""

import io
import zipfile
from collections.abc import Iterator

import pytest

from glsim.engine import SimEngine
from glsim.state import StateStore
from gltest.direct import sdk_loader
from gltest.direct.runners import RunnerError

SOURCE = """\
import genlayer as gl


class Versioned(gl.contract.Contract):
    def __init__(self):
        pass

    @gl.public.view
    def ping(self) -> str:
        return "pong"
"""


@pytest.fixture
def engine(monkeypatch, tmp_path) -> Iterator[SimEngine]:
    # A release tree does not name the line its runners/ serves, so lay the
    # release's runners out as a prebuilt tree that names it v0.4.0
    version = sdk_loader.resolve_version()
    release = sdk_loader._extract_release_tree(
        sdk_loader.download_artifacts(version), version
    )
    prebuilt = tmp_path / "prebuilt"
    (prebuilt / "executor" / "v0.4.0").mkdir(parents=True)
    (prebuilt / "runners").symlink_to(release / "runners")
    monkeypatch.setenv("GENVM_PREBUILT_DIR", str(prebuilt))

    engine = SimEngine(StateStore())
    engine.activate()
    try:
        yield engine
    finally:
        engine.deactivate()


def _package(version: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("runner.json", '{ "Depends": "py-genlayer-multi:latest" }')
        archive.writestr("version", version)
        archive.writestr("contract/__init__.py", SOURCE)
    return buffer.getvalue()


def test_single_file_version_line(engine, tmp_path):
    shipped = tmp_path / "shipped.py"
    shipped.write_text('# v0.4.0\n# { "Depends": "py-genlayer:latest" }\n' + SOURCE)
    unshipped = tmp_path / "unshipped.py"
    unshipped.write_text('# v9.0.0\n# { "Depends": "py-genlayer:latest" }\n' + SOURCE)

    address, _ = engine.deploy(str(shipped))
    assert engine.call_method(address, "ping") == "pong"
    with pytest.raises(RunnerError, match=r"major_mismatch.*GenVM v9\.0\.0, major 9"):
        engine.deploy(str(unshipped))


def test_package_version_file(engine):
    address, _ = engine.deploy_from_code(_package("v0.4.0\n"), b"")
    assert engine.call_method(address, "ping") == "pong"
    with pytest.raises(RunnerError, match=r"major_mismatch.*GenVM v9\.0\.0, major 9"):
        engine.deploy_from_code(_package("v9.0.0"), b"")
