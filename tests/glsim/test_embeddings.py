"""glsim runs genlayer_embeddings from the contract's own runner, as GenVM does."""

import math
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from glsim.server import create_app

VECDB_CONTRACT = str(Path(__file__).parent / "vecdb_contract.py")
STORAGE_CONTRACT = (
    Path(__file__).parent.parent / "examples" / "contracts" / "storage.py"
)


def _request(client: TestClient, method: str, params: dict | list) -> dict:
    return client.post(
        "/api", json={"jsonrpc": "2.0", "method": method, "id": 1, "params": params}
    ).json()


def _result(client: TestClient, method: str, params: dict | list):
    body = _request(client, method, params)
    assert "result" in body, body
    return body["result"]


def _error(client: TestClient, method: str, params: dict) -> str:
    body = _request(client, method, params)
    assert "error" in body, body
    return body["error"]["message"]


def _client(embeddings: str | None):
    app = create_app(
        num_validators=1,
        llm_provider=None,
        use_browser=False,
        verbose=False,
        embeddings=embeddings,
    )
    with TestClient(app) as c:
        yield c


@pytest.fixture
def client():
    yield from _client("real")


@pytest.fixture
def mock_client():
    yield from _client("mock")


@pytest.fixture
def vecdb(client: TestClient) -> str:
    address = _result(client, "sim_deploy", {"code_path": VECDB_CONTRACT})[
        "contract_address"
    ]
    for x, y, value in ((2, 2, "diag"), (3, 0, "axis")):
        call(client, address, "insert", [x, y, value])
    return address


def call(client: TestClient, address: str, method: str, args: list) -> None:
    _result(client, "sim_call", {"to": address, "method": method, "args": args})


def read(client: TestClient, address: str, method: str, args: list):
    return _result(client, "sim_read", {"to": address, "method": method, "args": args})[
        "result"
    ]


def test_knn_ranks_persisted_keys_by_each_metric(client, vecdb):
    # Euclidean ranks the diagonal point nearer, Manhattan the axis one; the
    # contract's own metric doubles the Euclidean distance
    assert read(client, vecdb, "nearest", [0, 0]) == [
        f"diag:{math.sqrt(8):g}",
        "axis:3",
        f"diag:{2 * math.sqrt(8):g}",
    ]


def test_removal_frees_the_lowest_id_for_reuse(client, vecdb):
    call(client, vecdb, "remove", ["diag"])
    call(client, vecdb, "insert", [9, 9, "far"])

    assert read(client, vecdb, "ids", []) == ["0:far", "1:axis"]


def test_vecdb_survives_snapshot_restore(client, vecdb):
    snapshot = _result(client, "sim_createSnapshot", {})
    call(client, vecdb, "remove", ["diag"])
    call(client, vecdb, "insert", [0, 1, "near"])
    assert read(client, vecdb, "nearest", [0, 0])[0] == "near:1"

    assert _result(client, "sim_restoreSnapshot", [snapshot]) is True

    assert read(client, vecdb, "ids", []) == ["0:diag", "1:axis"]
    assert read(client, vecdb, "nearest", [0, 0])[0] == f"diag:{math.sqrt(8):g}"


def test_storage_holds_keys_to_the_declared_dtype_and_size(client, vecdb):
    assert "float64" in _error(
        client,
        "sim_call",
        {"to": vecdb, "method": "insert_raw", "args": [[1, 2], True]},
    )
    assert "bytes" in _error(
        client,
        "sim_call",
        {"to": vecdb, "method": "insert_raw", "args": [[1, 2, 3], False]},
    )


def test_in_memory_vecdb_needs_inmem_allocate(client, vecdb):
    assert "inmem_allocate" in _error(
        client, "sim_read", {"to": vecdb, "method": "construct_in_memory"}
    )
    assert read(client, vecdb, "allocate_in_memory", []) == ["a:1", "b:3"]


def test_real_model_ranks_by_meaning(client, vecdb):
    for text in ("a cat sleeps on the sofa", "interest rates went up again"):
        call(client, vecdb, "add_text", [text])

    [closest] = read(client, vecdb, "closest_text", ["the kitten naps on a couch"])
    assert closest.startswith("a cat sleeps on the sofa:")
    assert read(client, vecdb, "closest_text", ["interest rates went up again"]) == [
        "interest rates went up again:0"
    ]


def test_mock_embeds_by_hash(mock_client):
    address = _result(mock_client, "sim_deploy", {"code_path": VECDB_CONTRACT})[
        "contract_address"
    ]
    for text in ("hello", "world"):
        call(mock_client, address, "add_text", [text])

    assert read(mock_client, address, "closest_text", ["world"]) == ["world:0"]
    # The mock ignores the model; the real loader reads a generated model file
    assert read(
        mock_client, address, "embed_from_path", ["/models/all-MiniLM-L6-v2", "x"]
    ) == [384]


def test_models_are_mocked_when_embeddings_load_after_another_contract(mock_client):
    _result(
        mock_client,
        "sim_deploy",
        {"code_path": str(STORAGE_CONTRACT), "args": ["first"]},
    )
    address = _result(mock_client, "sim_deploy", {"code_path": VECDB_CONTRACT})[
        "contract_address"
    ]
    call(mock_client, address, "add_text", ["hello"])

    assert read(mock_client, address, "closest_text", ["hello"]) == ["hello:0"]
    assert read(
        mock_client, address, "embed_from_path", ["/models/all-MiniLM-L6-v2", "x"]
    ) == [384]
