"""Contracts run in the files and environment their runners' actions build."""

import sys
import textwrap

import pytest

EMBEDDINGS_CONTRACT = textwrap.dedent("""\
    # v0.1.0
    # {
    #   "Seq": [
    #     { "Depends": "py-lib-genlayer-embeddings:latest" },
    #     { "Depends": "py-genlayer:latest" }
    #   ]
    # }

    import os
    import typing

    import genlayer as gl
    import genlayer_embeddings as gle
    import numpy as np
    from genlayer_embeddings import SentenceTransformer


    class Texts(gl.contract.Contract):
        db: gle.VecDB[np.float32, typing.Literal[384], str, gle.EuclideanDistance]

        def __init__(self):
            pass

        @gl.public.write
        def add(self, text: str) -> None:
            self.db.insert(SentenceTransformer("all-MiniLM-L6-v2")(text), text)

        @gl.public.view
        def nearest(self, text: str, k: int) -> list[str]:
            query = gle.SentenceTransformer("all-MiniLM-L6-v2")(text)
            return [el.value for el in self.db.knn(query, k)]

        @gl.public.view
        def models(self) -> str:
            return os.environ["GENLAYER_EMBEDDINGS_MODELS"]
    """)

SENTENCES = [
    "The cat is sleeping on the warm windowsill",
    "Stock markets fell sharply after the interest rate announcement",
    "I love writing small programs in Python",
    "The football team won the championship final last night",
]


@pytest.fixture
def embeddings_contract(tmp_path):
    path = tmp_path / "texts.py"
    path.write_text(EMBEDDINGS_CONTRACT)
    return path


def _filled(direct_deploy, path):
    contract = direct_deploy(str(path))
    for sentence in SENTENCES:
        contract.add(sentence)
    return contract


@pytest.mark.embeddings("real")
def test_real_model_finds_the_nearest_meaning(direct_deploy, embeddings_contract):
    contract = _filled(direct_deploy, embeddings_contract)

    assert contract.nearest("A kitten naps in the sun", 1) == [SENTENCES[0]]
    assert contract.nearest("Shares dropped when the central bank raised rates", 1) == [
        SENTENCES[1]
    ]
    assert contract.nearest("Coding scripts in a programming language", 1) == [
        SENTENCES[2]
    ]
    assert contract.nearest("The soccer club lifted the trophy", 1) == [SENTENCES[3]]
    # The model runner's AddEnv, seen by the contract
    assert contract.models() == "/models/all-MiniLM-L6-v2:"


@pytest.mark.embeddings("mock")
def test_mock_embeds_by_hash(direct_deploy, embeddings_contract):
    contract = _filled(direct_deploy, embeddings_contract)
    import genlayer_embeddings as gle  # pyright: ignore[reportMissingImports]

    assert gle.SentenceTransformer.__name__ == "_mock_sentence_transformer"
    assert contract.nearest(SENTENCES[2], 1) == [SENTENCES[2]]


def test_mock_by_attribute(direct_vm, direct_deploy, embeddings_contract):
    import numpy as np

    direct_vm.embeddings = "mock"
    direct_deploy(str(embeddings_contract))
    import genlayer_embeddings as gle  # pyright: ignore[reportMissingImports]

    embed = gle.SentenceTransformer("all-MiniLM-L6-v2")
    assert embed("x").shape == (384,)
    assert np.isclose(np.linalg.norm(embed("x")), 1.0)
    assert (
        gle.SentenceTransformerFromPath("/anything")("x").tolist()
        == embed("x").tolist()
    )


def test_real_model_is_built_once_per_process(embeddings_contract):
    from gltest.direct import loader
    from gltest.direct.vm import VMContext

    embedders = []
    for _ in range(2):
        vm = VMContext()
        vm.embeddings = "real"
        with vm.activate():
            loader.deploy_contract(embeddings_contract, vm)
            import genlayer_embeddings as gle  # pyright: ignore[reportMissingImports]

            embedders.append(gle.SentenceTransformer("all-MiniLM-L6-v2"))
        # Deactivation evicts the SDK, so the next VM imports it anew
        assert "genlayer_embeddings" not in sys.modules

    assert embedders[0] is embedders[1]


def test_unknown_mode_is_rejected(direct_vm):
    with pytest.raises(ValueError, match="real, mock"):
        direct_vm.embeddings = "fake"


def test_embeddings_env_var(monkeypatch, direct_vm, direct_deploy, embeddings_contract):
    from gltest.direct.loader import EMBEDDINGS_ENV, embeddings_mode

    monkeypatch.setenv(EMBEDDINGS_ENV, "mock")
    assert embeddings_mode(direct_vm) == "mock"
    direct_deploy(str(embeddings_contract))
    import genlayer_embeddings as gle  # pyright: ignore[reportMissingImports]

    assert gle.SentenceTransformer.__name__ == "_mock_sentence_transformer"

    monkeypatch.setenv(EMBEDDINGS_ENV, "bogus")
    with pytest.raises(ValueError, match=EMBEDDINGS_ENV):
        embeddings_mode(direct_vm)


def test_multi_file_contract_reads_its_own_files(direct_deploy, tmp_path):
    package = tmp_path / "pkg"
    (package / "data").mkdir(parents=True)
    (package / "runner.json").write_text('{ "Depends": "py-genlayer-multi:latest" }')
    (package / "data" / "greeting.txt").write_text("hello from the package")
    (package / "helper.py").write_text("WORD = 'helper'\n")
    (package / "__init__.py").write_text(textwrap.dedent("""\
            import os
            from pathlib import Path

            import genlayer as gl


            class Reader(gl.contract.Contract):
                greeting: str

                def __init__(self):
                    with open("/contract/data/greeting.txt") as f:
                        self.greeting = f.read()

                @gl.public.view
                def listing(self) -> list[str]:
                    return sorted(os.listdir("/contract"))

                @gl.public.view
                def helper(self) -> str:
                    return Path("/contract/helper.py").read_text()
            """))

    contract = direct_deploy(str(package / "__init__.py"))

    assert contract.greeting == "hello from the package"
    assert contract.listing() == ["__init__.py", "data", "helper.py"]
    assert contract.helper() == "WORD = 'helper'\n"
