import json

import pytest
from starlette.testclient import TestClient

from glsim.server import create_app

PING = {"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []}


@pytest.fixture
def client():
    with TestClient(create_app(num_validators=1)) as c:
        yield c


def _schema_request(marker) -> str:
    """Schema request whose contract source writes ``marker`` when it is loaded."""
    source = (
        "# v0.1.0\n"
        '# { "Depends": "py-genlayer:latest" }\n'
        f"open({str(marker)!r}, 'w').close()\n"
    )
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "gen_getContractSchemaForCode",
            "params": ["0x" + source.encode().hex()],
        }
    )


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://attacker.example", "Content-Type": "text/plain"},
        {"Origin": "https://attacker.example", "Content-Type": "application/json"},
        {"Origin": "null", "Content-Type": "application/json"},
        {"Content-Type": "text/plain"},
        {},
    ],
    ids=["form", "fetch", "opaque-origin", "form-without-origin", "no-headers"],
)
def test_website_cannot_run_contract_code(client, tmp_path, headers):
    marker = tmp_path / "executed"

    response = client.post("/api", content=_schema_request(marker), headers=headers)

    assert response.status_code in (403, 415)
    assert "error" in response.json()
    assert not marker.exists()


def test_marker_contract_runs_for_a_local_client(client, tmp_path):
    """Guards the test above: its payload does execute once accepted."""
    marker = tmp_path / "executed"

    client.post(
        "/api",
        content=_schema_request(marker),
        headers={"Content-Type": "application/json"},
    )

    assert marker.exists()


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:3000",
        "https://localhost",
        "http://app.localhost:5173",
        "http://127.0.0.1:8080",
        "http://[::1]:3000",
        "chrome-extension://nkbihfbeogaeaoehlefnkodbefgpgknn",
        "moz-extension://8c5d9c3e-0f0b-4c55-9d5b-0a2f8a1f7b11",
    ],
)
def test_trusted_origins_are_served(client, origin):
    response = client.post("/api", json=PING, headers={"Origin": origin})

    assert response.status_code == 200
    assert "result" in response.json()
    assert response.headers["access-control-allow-origin"] == origin


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost.attacker.example",
        "http://127.0.0.1.attacker.example",
        "http://attackerlocalhost",
        "http://attacker.example:4000",
        "file://",
    ],
)
def test_lookalike_origins_are_rejected(client, origin):
    response = client.post("/api", json=PING, headers={"Origin": origin})

    assert response.status_code == 403
    assert "access-control-allow-origin" not in response.headers


def test_preflight_is_refused_for_websites(client):
    def preflight(origin):
        return client.options(
            "/api",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )

    assert preflight("http://localhost:3000").status_code == 200
    assert preflight("https://attacker.example").status_code == 400


def test_allowed_origin_is_served():
    app = create_app(num_validators=1, allowed_origins=["https://app.example.com/"])
    with TestClient(app) as client:
        allowed, other = (
            client.post("/api", json=PING, headers={"Origin": origin}).status_code
            for origin in ("https://app.example.com", "https://other.example.com")
        )

    assert (allowed, other) == (200, 403)


def test_content_type_parameters_are_accepted(client):
    response = client.post(
        "/api",
        content=json.dumps(PING),
        headers={"Content-Type": "Application/JSON; charset=utf-8"},
    )

    assert response.status_code == 200
