"""glsim contracts see the files their runners map, each its own."""

import io
import os
import zipfile
from collections.abc import Iterator

import pytest

from glsim.engine import SimEngine
from glsim.state import StateStore

SOURCE = """\
import genlayer as gl


class Reader(gl.contract.Contract):
    def __init__(self):
        pass

    @gl.public.view
    def read(self) -> str:
        with open("/contract/data/name.txt") as f:
            return f.read()
"""


def _package(name: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("runner.json", '{ "Depends": "py-genlayer-multi:latest" }')
        archive.writestr("contract/__init__.py", SOURCE)
        archive.writestr("contract/data/name.txt", name)
    return buffer.getvalue()


@pytest.fixture
def engine() -> Iterator[SimEngine]:
    engine = SimEngine(StateStore())
    engine.activate()
    try:
        yield engine
    finally:
        engine.deactivate()


def test_each_package_reads_its_own_files(engine):
    first, _ = engine.deploy_from_code(_package("first"), b"")
    second, _ = engine.deploy_from_code(_package("second"), b"")

    assert engine.call_method(first, "read") == "first"
    assert engine.call_method(second, "read") == "second"
    assert engine.call_method(first, "read") == "first"


def test_files_are_gone_after_deactivation(engine):
    address, _ = engine.deploy_from_code(_package("x"), b"")
    assert engine.call_method(address, "read") == "x"
    engine.deactivate()
    assert not os.path.exists("/contract/data/name.txt")
