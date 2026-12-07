from pathlib import Path

from starlette.testclient import TestClient

from glsim.engine import SimEngine
from glsim.server import create_app
from glsim.state import StateStore
from glsim.tx_decoder import encode_calldata_result

CONTRACTS = Path(__file__).parent
STORAGE_CONTRACT = str(CONTRACTS.parent / "examples" / "contracts" / "storage.py")
CROSS_CALL_CONTRACT = str(CONTRACTS / "cross_call_contract.py")


def _rpc(client: TestClient, method: str, params: dict) -> dict:
    body = client.post(
        "/api", json={"jsonrpc": "2.0", "method": method, "id": 1, "params": params}
    ).json()
    assert "result" in body, body
    return body["result"]


def test_view_call_into_another_contract():
    app = create_app(
        num_validators=1, llm_provider=None, use_browser=False, verbose=False
    )
    with TestClient(app) as client:
        storage = _rpc(
            client, "sim_deploy", {"code_path": STORAGE_CONTRACT, "args": ["stored"]}
        )["contract_address"]
        caller = _rpc(client, "sim_deploy", {"code_path": CROSS_CALL_CONTRACT})[
            "contract_address"
        ]
        result = _rpc(
            client,
            "sim_read",
            {"to": caller, "method": "read_storage", "args": [storage]},
        )["result"]

    assert result == "stored"


def test_call_from_calldata_reads_sdk_method_key(monkeypatch):
    engine = SimEngine(StateStore())
    calls = []

    def fake_call(address, method, args, kwargs, sender):
        calls.append((method, args, kwargs))
        return

    monkeypatch.setattr(engine, "call_method", fake_call)

    for calldata in (
        {"": "update_storage", "args": ["v04"], "kwargs": {"k": 1}},
        {"method": "update_storage", "args": ["legacy"]},
    ):
        engine.call_from_calldata("0x01", encode_calldata_result(calldata))

    assert calls == [
        ("update_storage", ["v04"], {"k": 1}),
        ("update_storage", ["legacy"], {}),
    ]


def test_view_call_errors_reach_the_caller_decoded():
    app = create_app(
        num_validators=1, llm_provider=None, use_browser=False, verbose=False
    )
    with TestClient(app) as client:
        caller, callee = (
            _rpc(client, "sim_deploy", {"code_path": CROSS_CALL_CONTRACT})[
                "contract_address"
            ]
            for _ in range(2)
        )
        user_error = _rpc(
            client, "sim_read", {"to": caller, "method": "relay_fail", "args": [callee]}
        )["result"]
        # The callee has no get_storage
        vm_error = _rpc(
            client,
            "sim_read",
            {"to": caller, "method": "relay_vm_error", "args": [callee]},
        )["result"]

    assert user_error == "user error: callee refused"
    assert vm_error.startswith("vm error: ")
    assert "get_storage" in vm_error


def _rpc_error(client: TestClient, method: str, params: dict) -> str:
    body = client.post(
        "/api", json={"jsonrpc": "2.0", "method": method, "id": 1, "params": params}
    ).json()
    assert "error" in body, body
    return body["error"]["message"]


def test_callee_vm_error_aborts_the_caller():
    app = create_app(
        num_validators=1, llm_provider=None, use_browser=False, verbose=False
    )
    with TestClient(app) as client:
        caller, callee = (
            _rpc(client, "sim_deploy", {"code_path": CROSS_CALL_CONTRACT})[
                "contract_address"
            ]
            for _ in range(2)
        )
        crash = _rpc_error(
            client,
            "sim_read",
            {"to": caller, "method": "relay_crash", "args": [callee]},
        )
        immediate = _rpc(
            client,
            "sim_read",
            {"to": caller, "method": "relay_immediate", "args": [callee]},
        )["result"]
        top_level_immediate = _rpc_error(
            client, "sim_read", {"to": callee, "method": "immediate", "args": []}
        )
        # Harness failures are never handed to the contract, even with catch_vm_error
        _rpc(client, "sim_installMocks", {"strict": True})
        unmocked = _rpc_error(
            client,
            "sim_read",
            {"to": caller, "method": "relay_ask_llm", "args": [callee]},
        )

    assert "missing" in crash
    assert immediate == "user error: immediate refusal"
    assert "immediate refusal" in top_level_immediate
    assert "No LLM mock" in unmocked


def test_user_error_after_schema_read_of_the_same_code():
    """The schema read loads the class in a nested VM context; deploys reuse it,
    so it must keep the SDK the engine's context runs."""
    code = Path(CROSS_CALL_CONTRACT).read_bytes()
    engine = SimEngine(StateStore())
    engine.activate()
    try:
        engine.get_sdk_schema_for_code(code)
        caller, _ = engine.deploy_from_code(code, b"")
        callee, _ = engine.deploy_from_code(code, b"")
        result = engine.call_method(caller, "relay_fail", [callee])
    finally:
        engine.deactivate()

    assert result == "user error: callee refused"
