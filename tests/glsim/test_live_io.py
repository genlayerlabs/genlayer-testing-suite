from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import ClassVar

import pytest

from glsim.live_io import (
    _normalize_local_runtime_url,
    _sanitize_json_str,
    create_llm_handler,
    create_web_handler,
)


def test_normalize_local_runtime_url_rewrites_docker_host_alias():
    url = "http://host.docker.internal:3340/api/twitter?x=1"
    normalized = _normalize_local_runtime_url(url)
    assert normalized == "http://127.0.0.1:3340/api/twitter?x=1"


def test_create_web_handler_rewrites_docker_host_alias_for_httpx(monkeypatch):
    captured: dict[str, str] = {}

    class _FakeResponse:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "application/json"}
        content = b'{"ok":true}'

    class _FakeClient:
        def __init__(self, timeout: int, follow_redirects: bool):
            assert timeout == 30
            assert follow_redirects is True

        def request(self, method: str, url: str, headers: dict, content: bytes | None):
            captured["method"] = method
            captured["url"] = url
            return _FakeResponse()

    monkeypatch.setitem(sys.modules, "httpx", SimpleNamespace(Client=_FakeClient))

    handler = create_web_handler(use_browser=False)
    result = handler(
        {
            "url": "http://host.docker.internal:3340/api/twitter",
            "method": "GET",
            "headers": {},
            "body": None,
        }
    )

    assert captured["method"] == "GET"
    assert captured["url"] == "http://127.0.0.1:3340/api/twitter"
    assert result["ok"]["response"]["status"] == 200


def test_llm_handler_answers_json_prompts_with_text(monkeypatch):
    sent: list[dict] = []

    class _FakeResponse:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return {"choices": [{"message": {"content": '{"score": 7}'}}]}

    class _FakeClient:
        def __init__(self, timeout: int):
            pass

        def post(self, url: str, headers: dict, json: dict) -> _FakeResponse:
            sent.append(json)
            return _FakeResponse()

    monkeypatch.setitem(sys.modules, "httpx", SimpleNamespace(Client=_FakeClient))
    monkeypatch.setenv("OPENAI_API_KEY", "test")

    handler = create_llm_handler("openai:gpt-test")
    result = handler({"prompt": "rate", "response_format": "json", "images": []})

    # The SDK parses JSON-mode answers itself
    assert result == {"ok": '{"score": 7}'}
    assert sent[0]["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize(
    ("answer", "sanitized"),
    [
        ('  {"a": 1}\n', '{"a": 1}'),
        ('```json\n{"a": 1}\n```', '{"a": 1}'),
        ("```\n[1, 2]\n```", "[1, 2]"),
        ('{"a": [1, 2', '{"a": [1, 2]}'),
        ('{"a": "unterminated', '{"a": "unterminated"}'),
        ('{"a": "esc\\', '{"a": "esc"}'),
        ('{"a": "\\u00', '{"a": ""}'),
        ('{"a":', '{"a":null}'),
        ('{"a"', '{"a":null}'),
        ('{"a": 1,', '{"a": 1}'),
        ('{"a": -', '{"a": -0}'),
        ('{"a": 1.', '{"a": 1.0}'),
        ('{"a": 1e', '{"a": 1e0}'),
        ('{"a": tr', '{"a": true}'),
        ('{"a": nu', '{"a": null}'),
        ('{"a": {"b": "}"', '{"a": {"b": "}"}}'),
        ("", "{}"),
    ],
)
def test_sanitize_json_matches_genvm_providers(answer, sanitized):
    assert _sanitize_json_str(answer) == sanitized


def test_llm_handler_sanitizes_json_answers_only(monkeypatch):
    answer = '```json\n{"score": 7\n```'

    class _FakeResponse:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return {"content": [{"text": answer}]}

    class _FakeClient:
        def __init__(self, timeout: int):
            pass

        def post(self, url: str, headers: dict, json: dict) -> _FakeResponse:
            return _FakeResponse()

    monkeypatch.setitem(sys.modules, "httpx", SimpleNamespace(Client=_FakeClient))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")

    handler = create_llm_handler("anthropic:claude-test")

    assert handler({"prompt": "rate", "response_format": "json"}) == {
        "ok": '{"score": 7}'
    }
    assert handler({"prompt": "rate", "response_format": "text"}) == {"ok": answer}
